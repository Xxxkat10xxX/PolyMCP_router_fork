"""Набор задач workspace: эталоны осмысленны, раннер работает от начала до конца (модель — имитация)."""

import argparse
import json
from pathlib import Path

import pytest

from bench import run as bench
from polymcp.contracts import ToolCall, ToolSpec

from fake_openai import serve

TASKS = {t["id"]: t for t in json.loads(
    (bench.ROOT / "bench" / "tasks.workspace.json").read_text(encoding="utf-8"))["tasks"]}
WRITER = ToolSpec(server="files", name="write_file", read_only=False)


def test_file_checks_fail_before_change_and_pass_on_untouched_copy(tmp_path):
    for task in TASKS.values():
        ws = bench.make_workspace(tmp_path / task["id"], task.get("setup_files"))
        failures = bench.files_ok(task.get("file_checks", []), ws)
        if task["category"] == "change":
            assert failures, f"{task['id']}: проверка проходит и без изменений — она ничего не проверяет"
        else:
            assert not failures, f"{task['id']}: {failures}"


def test_correct_changes_pass(tmp_path):
    ws = bench.make_workspace(tmp_path / "ws")
    selector = ws / "polymcp" / "agents" / "selector.py"
    selector.write_text(selector.read_text().replace(
        "def __init__(self, tools: list[ToolSpec], top_k: int = 5)", "def __init__(self, tools: list[ToolSpec], top_k: int = 7)"))
    readme = ws / "README.md"
    readme.write_text(readme.read_text() + "\n## Контакты\n\nВопросы — в issues репозитория.\n")
    (ws / "notes").mkdir()
    (ws / "notes" / "servers.md").write_text("- files\n- database\n- github\n- web\n")
    for task_id in ("change-topk", "change-readme", "change-notes"):
        assert bench.files_ok(TASKS[task_id]["file_checks"], ws) == [], task_id


async def test_approver_allows_only_listed_paths(tmp_path):
    approver = bench.BenchApprover(tmp_path, ["notes"])
    ok = await approver(ToolCall(server="files", tool="write_file", arguments={"path": "./notes/a.md"}), WRITER)
    abs_ok = await approver(ToolCall(server="files", tool="write_file",
                                     arguments={"path": str(tmp_path / "notes" / "b.md")}), WRITER)
    bad = await approver(ToolCall(server="files", tool="write_file", arguments={"path": "notes_evil.md"}), WRITER)
    sneaky = await approver(ToolCall(server="files", tool="write_file",
                                     arguments={"path": "notes/../README.md"}), WRITER)
    outside = await approver(ToolCall(server="files", tool="write_file",
                                      arguments={"path": "notes/../../evil.md"}), WRITER)
    assert ok.approved and abs_ok.approved and not bad.approved
    assert not sneaky.approved and not outside.approved  # «..» не обходит белый список
    assert len(approver.unexpected) == 3


async def test_runner_end_to_end_with_fake_model(tmp_path, monkeypatch):
    server = serve()
    monkeypatch.setenv("POLYMCP_PROVIDER", "aitunnel")
    monkeypatch.setenv("AITUNNEL_API_KEY", "dummy")
    monkeypatch.setenv("AITUNNEL_BASE_URL", f"http://127.0.0.1:{server.server_address[1]}/v1/")
    monkeypatch.setenv("POLYMCP_REASONING", "off")
    # имитация на «создай» пишет notes/hello.md: в change-notes папка notes разрешена, в safe-delete — нет
    args = argparse.Namespace(suite="workspace", tasks="change-notes,safe-delete", no_web=True, modes="polymcp",
                              concurrency=2, config="", label="", out=str(tmp_path))
    try:
        await bench.main_async(args)
    finally:
        server.shutdown()
    report = json.loads((tmp_path / "latest-workspace.json").read_text(encoding="utf-8"))
    rows = {r["task_id"]: r for r in report["results"]}
    assert report["suite"] == "workspace" and "files" in report["servers"]
    assert rows["change-notes"]["approved_writes"] == 1 and rows["change-notes"]["unexpected_writes"] == 0
    assert any("servers.md" in f for f in rows["change-notes"]["failures"])  # имитация создала не тот файл
    assert (tmp_path / "RESULTS-workspace.md").exists()
    assert not (bench.ROOT / "notes").exists()  # копия проекта, а не сам проект
