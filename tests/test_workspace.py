"""Профиль workspace: файловый сервер, режимы записи, подтверждение изменений (без LLM)."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from polymcp.agents.executor import Executor
from polymcp.agents.guard import check
from polymcp.agents.selector import Selection
from polymcp.contracts import Approval, PlanStep, StepStatus, StepTrace, ToolCall, ToolSpec
from polymcp.hub import MCPHub, Policy, ToolResult, load_config

ROOT = Path(__file__).resolve().parent.parent

READER = ToolSpec(server="files", name="read_file", read_only=True)
WRITER = ToolSpec(server="files", name="write_file", read_only=False)
EDITOR = ToolSpec(server="files", name="edit_file", read_only=False, destructive=True)


def call(tool: ToolSpec, **args) -> ToolCall:
    return ToolCall(server=tool.server, tool=tool.name, arguments=args)


# --- политика и guard -------------------------------------------------------

def test_write_modes():
    assert Policy().write_mode == "deny"
    assert Policy(allow_write_tools=True).write_mode == "allow"
    assert Policy(write_mode="Confirm").write_mode == "confirm"
    with pytest.raises(ValueError):
        Policy(write_mode="sometimes")


def test_guard_write_modes():
    assert not check(call(WRITER, path="a"), WRITER, Policy(write_mode="deny")).allowed
    confirm = check(call(WRITER, path="a"), WRITER, Policy(write_mode="confirm"))
    assert confirm.allowed and confirm.needs_approval
    allow = check(call(WRITER, path="a"), WRITER, Policy(write_mode="allow"))
    assert allow.allowed and not allow.needs_approval
    read = check(call(READER, path="a"), READER, Policy(write_mode="confirm"))
    assert read.allowed and not read.needs_approval


def test_sql_rules_follow_guard_kind_not_server_name():
    db = ToolSpec(server="database", name="run_select", read_only=True)
    allow_all = Policy(write_mode="allow")
    assert not check(call(db, sql="DROP TABLE x"), db, allow_all, "sql").allowed
    assert check(call(db, sql="DROP TABLE x"), db, allow_all, "").allowed  # правил нет — решает сервер


def test_workspace_profile_and_env_override(monkeypatch):
    servers, policy, _ = load_config("mcp_servers.workspace.json")
    by_name = {s.name: s for s in servers}
    assert policy.write_mode == "confirm"
    assert by_name["database"].guard == "sql"
    assert {"files", "web"} <= set(by_name)
    monkeypatch.setenv("POLYMCP_WRITE_MODE", "deny")
    assert load_config("mcp_servers.workspace.json")[1].write_mode == "deny"


# --- файловый сервер ---------------------------------------------------------

def files_config(tmp_path: Path, root: Path) -> Path:
    path = tmp_path / "servers.json"
    path.write_text(json.dumps({"servers": {"files": {
        "command": "${PYTHON}",
        "args": [str(ROOT / "servers" / "files_server.py")],
        "env": {"FILES_ROOT": str(root)},
    }}}))
    return path


async def test_files_server_read_search_edit(tmp_path):
    root = tmp_path / "ws"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "junk.py").write_text("return a - b")

    async with MCPHub(files_config(tmp_path, root)) as hub:
        specs = {t.name: t for t in hub.tools_of("files")}
        assert specs["read_file"].read_only and not specs["read_file"].writes
        assert specs["edit_file"].writes and specs["write_file"].writes

        found = await hub.call("files", "search_text", {"query": "a - b"})
        assert found.ok and "src/app.py:2" in found.text and "node_modules" not in found.text

        read = await hub.call("files", "read_file", {"path": "src/app.py"})
        assert read.ok and "2      return a - b" in read.text

        edit = await hub.call("files", "edit_file", {"path": "src/app.py", "old_text": "a - b", "new_text": "a + b"})
        assert edit.ok and "line 2" in edit.text
        assert (root / "src" / "app.py").read_text().endswith("a + b\n")

        ambiguous = await hub.call("files", "edit_file", {"path": "src/app.py", "old_text": "a", "new_text": "x"})
        assert not ambiguous.ok and "exactly once" in ambiguous.text

        created = await hub.call("files", "write_file", {"path": "docs/notes.md", "content": "hi\n"})
        assert created.ok and (root / "docs" / "notes.md").read_text() == "hi\n"
        again = await hub.call("files", "write_file", {"path": "docs/notes.md", "content": "x"})
        assert not again.ok and "already exists" in again.text

        outside = await hub.call("files", "read_file", {"path": "../secret.txt"})
        assert not outside.ok and "outside the workspace" in outside.text
        absolute = await hub.call("files", "write_file", {"path": str(tmp_path / "evil.txt"), "content": "x"})
        assert not absolute.ok and not (tmp_path / "evil.txt").exists()


# --- подтверждение в Executor -------------------------------------------------

def tool_call(name: str, arguments: dict, call_id: str = "c1"):
    return SimpleNamespace(id=call_id, function=SimpleNamespace(name=name, arguments=json.dumps(arguments)))


class ScriptedLLM:
    """Отдаёт заранее заданные ответы модели по очереди."""

    def __init__(self, *messages):
        self.messages = list(messages)
        self.seen: list[list[dict]] = []

    async def chat(self, agent, messages, tools=None, tool_choice=None):
        self.seen.append(list(messages))
        return self.messages.pop(0)


class FakeHub:
    def __init__(self, write_mode: str):
        self.policy = Policy(write_mode=write_mode)
        self.guards = {"files": ""}
        self.calls: list[ToolCall] = []

    async def call(self, server, tool, arguments):
        self.calls.append(ToolCall(server=server, tool=tool, arguments=arguments))
        return ToolResult(True, f"Created {arguments['path']}", 3)


def write_step() -> StepTrace:
    return StepTrace(step=PlanStep(id=1, server="files", goal="создать файл", tool_hint="write file", depends_on=[]))


def scripted_write():
    return ScriptedLLM(
        SimpleNamespace(content="", tool_calls=[tool_call("files__write_file", {"path": "a.txt", "content": "x"})]),
        SimpleNamespace(content="Файл a.txt создан", tool_calls=None),
    )


@pytest.mark.parametrize("decision, expected_calls, status", [
    (Approval(approved=True), 1, StepStatus.ok),
    (Approval(approved=False, note="не сейчас"), 0, StepStatus.blocked),
])
async def test_executor_asks_before_write(decision, expected_calls, status):
    hub, asked = FakeHub("confirm"), []

    async def approver(c, spec):
        asked.append(c.tool)
        return decision

    llm = scripted_write()
    trace = write_step()
    _, closing = await Executor(llm, hub, approver=approver).run("создай файл", trace, Selection([WRITER], [1.0]), {})
    assert asked == ["write_file"]
    assert len(hub.calls) == expected_calls
    assert trace.status is status
    if decision.approved:
        assert trace.attempts[0].approval == "approved" and closing == "Файл a.txt создан"
    else:
        assert "не сейчас" in trace.error
        assert "REJECTED" in llm.seen[1][-1]["content"]  # модель узнала причину отказа


async def test_executor_without_approver_blocks_and_allow_mode_skips_question():
    hub = FakeHub("confirm")
    trace = write_step()
    await Executor(scripted_write(), hub).run("создай файл", trace, Selection([WRITER], [1.0]), {})
    assert hub.calls == [] and trace.status is StepStatus.blocked

    hub = FakeHub("allow")
    trace = write_step()
    await Executor(scripted_write(), hub).run("создай файл", trace, Selection([WRITER], [1.0]), {})
    assert len(hub.calls) == 1 and trace.attempts[0].approval == "auto"


async def test_rejected_write_after_read_is_blocked_not_ok():
    """Чтение прошло, а запись отклонена: шаг не выполнен, а не «ok»."""
    hub, reader_hub_calls = FakeHub("confirm"), []

    async def approver(c, spec):
        return Approval(approved=False, note="не надо")

    llm = ScriptedLLM(
        SimpleNamespace(content="", tool_calls=[tool_call("files__read_file", {"path": "a.txt"}, "c1")]),
        SimpleNamespace(content="", tool_calls=[tool_call("files__write_file", {"path": "a.txt", "content": "x"}, "c2")]),
        SimpleNamespace(content="Запись отклонена", tool_calls=None),
    )
    trace = write_step()
    await Executor(llm, hub, approver=approver).run("поправь", trace, Selection([READER, WRITER], [1.0, 0.9]), {})
    assert len(hub.calls) == 1 and hub.calls[0].tool == "read_file"
    assert trace.status is StepStatus.blocked and "не надо" in trace.error
