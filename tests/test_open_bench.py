"""Открытые бенчмарки: перенесённые официальные проверки и сквозной прогон адаптера (модель — имитация)."""

import argparse
import json
import subprocess
from pathlib import Path

import pytest

from bench.open import agentbench_db as ab
from bench.open import gaia, swebench

from fake_openai import serve

ENTRY = {
    "_id": "db-test", "description": "How many medals did Norway win?", "type": ["counting"],
    "label": ["2"], "add_description": "The name of this table is medals, headers: Nation,Total.",
    "table": {"table_name": "medals", "table_info": {
        "columns": [{"name": "Nation", "type": "TEXT"}, {"name": "Total", "type": "INT"}],
        "rows": [["Norway", 2], ["Sweden", None], ["Finland", 5]]}},
}


# --- AgentBench: проверка ответов как в result_processor.py ---------------------------

@pytest.mark.parametrize("answer, truth, kind, expected", [
    ("['1.0']", "['1']", "counting", True),            # числа с допуском 0.01
    ("[(293.0,)]", "['293']", "aggregation-SUM", True),  # «сырой» ответ MySQL
    ("['a', 'b']", "['b', 'a']", "other", True),         # множество значений
    ("['a']", "['a', 'b']", "other", False),
    ("['45%']", "['45']", "other", True),                # проценты
    ("['1,000']", "['1000']", "other", True),            # разделители тысяч
    ("[None]", "['0']", "other", True),                  # особые значения
    ("['1.5', '2']", "['2.0', '1.5']", "ranking", True),
    ("abc", "abc", "INSERT", True),
])
def test_agentbench_compare_matches_official_semantics(answer, truth, kind, expected):
    assert ab.compare_results(answer, truth, kind) is expected


def test_agentbench_final_answer_and_gold_sql():
    assert ab.extract_final_answer("думаю…\nFinal Answer: [\"2\"]") == '["2"]'
    assert ab.extract_final_answer("нет ответа") is None
    assert ab.gold_sql({"label": "[\"INSERT INTO t VALUES ('1')\"]"}) == "INSERT INTO t VALUES ('1')"


def test_agentbench_table_hash_tracks_changes(tmp_path):
    engine = ab.Engine("sqlite")
    agent, gold = engine.create(tmp_path, "agent", ENTRY), engine.create(tmp_path, "gold", ENTRY)
    assert engine.tables_hash(agent, ENTRY) == engine.tables_hash(gold, ENTRY)
    engine.execute(gold, "INSERT INTO medals VALUES ('Denmark', '1')")
    assert engine.tables_hash(agent, ENTRY) != engine.tables_hash(gold, ENTRY)
    engine.execute(agent, "INSERT INTO `medals` (`Nation`, `Total`) VALUES ('Denmark', '1');")
    assert engine.tables_hash(agent, ENTRY) == engine.tables_hash(gold, ENTRY)  # порядок строк не важен


async def test_agentbench_adapter_end_to_end(tmp_path, monkeypatch):
    server = serve()
    monkeypatch.setenv("POLYMCP_PROVIDER", "aitunnel")
    monkeypatch.setenv("AITUNNEL_API_KEY", "dummy-key-123456")
    monkeypatch.setenv("AITUNNEL_BASE_URL", f"http://127.0.0.1:{server.server_address[1]}/v1/")
    monkeypatch.setenv("POLYMCP_REASONING", "off")
    data = tmp_path / "standard.jsonl"
    entry = {k: v for k, v in ENTRY.items() if k != "_id"}
    data.write_text(json.dumps(entry) + "\n")
    args = argparse.Namespace(data=str(data), types="", ids="", offset=0, limit=0, engine="sqlite",
                              modes="polymcp,baseline", concurrency=2, catalog="none", fault_rate=0.0, out=str(tmp_path))
    try:
        await ab.run(args)
    finally:
        server.shutdown()
    report = json.loads((tmp_path / "latest-agentbench-db.json").read_text())
    assert {r["mode"] for r in report["results"]} == {"polymcp", "baseline"}
    assert "db" in report["servers"]
    for row in report["results"]:  # имитация не пишет «Final Answer» — провал с понятной причиной
        assert not row["passed"] and any("Final Answer" in f for f in row["failures"])
        assert row["query"].startswith("How many medals")
        assert any(a["call"]["tool"] == "execute_sql" and a["ok"] for s in row["trace"]["steps"] for a in s["attempts"])


# --- GAIA: официальная оценка ----------------------------------------------------------

@pytest.mark.parametrize("answer, truth, expected", [
    ("$1,000", "1000", True),
    ("17%", "17", True),
    ("17.5", "17", False),
    ("Paris", "paris", True),
    ("The Beatles!", "the beatles", True),
    ("apple, banana", "apple,banana", True),
    ("banana, apple", "apple,banana", False),     # порядок в списке важен
    ("1, 2, 3", "1;2;3", True),
    ("a, b", "a, b, c", False),
    (None, "x", False),
])
def test_gaia_scorer(answer, truth, expected):
    assert gaia.question_scorer(answer, truth) is expected


def test_gaia_final_answer():
    assert gaia.extract_final_answer("…\nFINAL ANSWER: **egalitarian**") == "egalitarian"
    assert gaia.extract_final_answer("no template") is None


def test_gaia_requires_token_or_data(monkeypatch, tmp_path):
    monkeypatch.delenv("HF_TOKEN", raising=False)
    monkeypatch.setattr(gaia.common, "CACHE", tmp_path)
    with pytest.raises(SystemExit, match="HF_TOKEN"):
        gaia.load_tasks("")


# --- SWE-bench: патч в официальном формате ------------------------------------------------

def test_swebench_patch_includes_edits_and_new_files(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    run = lambda *a: subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True)  # noqa: E731
    run("init", "-q")
    run("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init")
    (repo / "a.py").write_text("x = 1\n")
    run("add", "a.py")
    run("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "a")
    (repo / "a.py").write_text("x = 2\n")
    (repo / "b.py").write_text("y = 1\n")
    patch = swebench.make_patch(repo)
    assert "-x = 1" in patch and "+x = 2" in patch and "b/b.py" in patch
