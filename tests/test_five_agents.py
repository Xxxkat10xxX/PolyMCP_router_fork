"""Две версии конвейера: 4 агента + алгоритмический отбор (основная) и 5 агентов (отбор моделью)."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from polymcp.agents.selector import LLMSelector, ToolChoice, ToolPick, keep_only
from polymcp.config import ConfigError, Settings
from polymcp.contracts import PlanStep, ToolSpec
from polymcp.hub import MCPHub
from polymcp.llm import LLM, LLMError
from polymcp.pipeline import Router

from fake_openai import serve

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = {"type": "object", "required": ["owner", "repo"], "properties": {
    "owner": {"type": "string"}, "repo": {"type": "string"}, "sha": {"type": "string"},
    "page": {"type": "number"}, "perPage": {"type": "number"}, "author": {"type": "string"}}}
TOOLS = [ToolSpec(server="gh", name=n, description=f"{n.replace('_', ' ')} in a repository", input_schema=SCHEMA)
         for n in ["list_commits", "list_issues", "get_me", "list_branches", "list_tags", "get_commit", "search_code"]]
STEP = PlanStep(id=1, server="gh", goal="история коммитов", tool_hint="list commits branch", depends_on=[])


class FakeLLM:
    def __init__(self, picks=None, error=False):
        self.picks, self.error, self.calls = picks or [], error, 0

    async def structured(self, agent, system, user, schema):
        self.calls += 1
        assert agent == "selector" and schema is ToolChoice
        assert "- list_commits:" in user and "params: owner*, repo*, sha" in user  # агент видит параметры
        if self.error:
            raise LLMError("model down")
        return ToolChoice(tools=[ToolPick(name=n, keep_properties=k) for n, k in self.picks])


async def test_agent_selects_tools_and_prunes_their_schemas():
    llm = FakeLLM([("gh__get_commit", ["sha"]), ("list_commits", ["sha", "perPage", "nope"]), ("missing", [])])
    selection = await LLMSelector(TOOLS, llm).select(STEP)
    assert [t.name for t in selection.tools] == ["get_commit", "list_commits"] and selection.method == "llm"
    get_commit, list_commits = selection.tools
    assert set(get_commit.input_schema["properties"]) == {"owner", "repo", "sha"}  # обязательные — всегда
    assert set(list_commits.input_schema["properties"]) == {"owner", "repo", "sha", "perPage"}
    assert selection.pruned_tokens < selection.raw_tokens  # «до» — полные схемы, «после» — урезанные агентом
    assert llm.calls == 1


async def test_agent_prunes_even_on_small_servers_and_falls_back():
    small = await LLMSelector(TOOLS[:3], FakeLLM([("get_me", ["page"])])).select(STEP)
    assert small.method == "llm" and set(small.tools[0].input_schema["properties"]) == {"owner", "repo", "page"}
    for llm in (FakeLLM([]), FakeLLM([("nope", [])]), FakeLLM(error=True)):
        selection = await LLMSelector(TOOLS, llm).select(STEP)
        assert selection.method == "llm-fallback" and selection.tools[0].name == "list_commits"


def test_keep_only_keeps_whole_schema_when_agent_names_nothing_real():
    assert keep_only(TOOLS[0], ["nope"]) is TOOLS[0]
    assert set(keep_only(TOOLS[0], []).input_schema["properties"]) == set(SCHEMA["properties"])


def test_selector_setting(monkeypatch):
    monkeypatch.setenv("AITUNNEL_API_KEY", "k" * 20)
    monkeypatch.setenv("POLYMCP_SELECTOR", "llm")
    assert Settings.from_env().selector == "llm"
    monkeypatch.setenv("POLYMCP_SELECTOR", "magic")
    with pytest.raises(ConfigError, match="bm25"):
        Settings.from_env()


@pytest.fixture(scope="module")
def fake_llm():
    server = serve()
    yield f"http://127.0.0.1:{server.server_address[1]}/v1/"
    server.shutdown()


async def test_four_and_five_agent_versions_side_by_side(tmp_path, fake_llm):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "README.md").write_text("# Demo\n")
    config = tmp_path / "servers.json"
    config.write_text(json.dumps({"servers": {"files": {
        "command": "${PYTHON}", "args": [str(ROOT / "servers" / "files_server.py")],
        "env": {"FILES_ROOT": str(ws)}, "description": "workspace files"}}}))
    settings = Settings(provider="aitunnel", api_key="dummy-key-123456", base_url=fake_llm, model="fake", timeout=10,
                        max_retries=0, servers_config="", reasoning={})
    llm = LLM(settings)
    async with MCPHub(config) as hub:
        four = await Router(hub, llm).run("Что лежит в папке?")
        five = await Router(hub, llm, selector_mode="llm").run("Что лежит в папке?")

    assert four.mode == "polymcp" and five.mode == "polymcp5"
    assert four.steps[0].selector == "bm25" and five.steps[0].selector == "llm"
    assert "selector" not in four.usage and five.usage["selector"].calls == 1
    assert five.llm_calls == four.llm_calls + 1  # пятый агент — лишний вызов модели на шаге
    assert "files__list_dir" in five.steps[0].candidates and four.answer == five.answer
    # пятый агент урезал схемы до обязательных параметров — модели уходит меньше, чем после одного алгоритма
    assert five.steps[0].schema_tokens_pruned < four.steps[0].schema_tokens_pruned
