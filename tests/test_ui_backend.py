"""Бэкенд интерфейса: фоновый запуск с подтверждением, профили, история. Модель — имитация (fake_openai)."""

import json
import time
from pathlib import Path

import pytest

from polymcp import history, profiles
from polymcp.config import Settings
from polymcp.contracts import StepStatus
from polymcp.hub import load_config
from polymcp.runner import BackgroundRun

from fake_openai import serve

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def fake_llm():
    server = serve()
    yield f"http://127.0.0.1:{server.server_address[1]}/v1/"
    server.shutdown()


def settings(base_url: str) -> Settings:
    return Settings(provider="aitunnel", api_key="dummy", base_url=base_url, model="fake", timeout=10,
                    max_retries=0, servers_config="", reasoning={})


@pytest.fixture
def workspace(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "README.md").write_text("# Demo\n")
    config = tmp_path / "servers.json"
    config.write_text(json.dumps({
        "servers": {"files": {"command": "${PYTHON}", "args": [str(ROOT / "servers" / "files_server.py")],
                              "env": {"FILES_ROOT": str(ws)}, "description": "workspace files"}},
        "policy": {"write_mode": "confirm"},
    }))
    return ws, config


def wait_for(predicate, timeout=20.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


@pytest.mark.parametrize("approve", [True, False])
def test_background_run_waits_for_approval(fake_llm, workspace, approve):
    ws, config = workspace
    run = BackgroundRun(config, "Создай файл с приветствием", settings=settings(fake_llm))
    assert wait_for(lambda: run.pending is not None), run.error
    request = run.pending
    assert request.call.tool == "write_file" and not run.done
    assert not (ws / "notes" / "hello.md").exists()  # до ответа ничего не записано

    run.answer(request.id, approve, "" if approve else "не нужно")
    run.wait(20)
    assert run.done and run.trace is not None, run.error
    step = run.trace.steps[0]
    if approve:
        assert (ws / "notes" / "hello.md").read_text() == "# Hello\n"
        assert step.status is StepStatus.ok and step.attempts[0].approval == "approved"
    else:
        assert not (ws / "notes" / "hello.md").exists()
        assert step.status is StepStatus.blocked and "не нужно" in step.error
    assert any(kind == "approval" for _, kind, _ in run.events)


def test_background_run_read_only_task_needs_no_approval(fake_llm, workspace):
    _, config = workspace
    run = BackgroundRun(config, "Что лежит в папке?", settings=settings(fake_llm))
    run.wait(20)
    assert run.trace is not None and run.trace.steps[0].status is StepStatus.ok, run.error
    assert "README.md" in run.trace.steps[0].attempts[0].output
    assert not run.decided


def test_cancel_rejects_pending_change(fake_llm, workspace):
    ws, config = workspace
    run = BackgroundRun(config, "Создай файл", settings=settings(fake_llm))
    assert wait_for(lambda: run.pending is not None)
    run.cancel()
    run.wait(20)
    assert run.trace.steps[0].status is StepStatus.blocked
    assert not (ws / "notes").exists()


def test_user_profile_extends_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("POLYMCP_DATA_DIR", str(tmp_path / "data"))
    path = profiles.ensure_user_profile()
    names = {s.name for s in load_config(path)[0]}
    assert {"files", "web"} <= names

    profiles.add_server("timer", "uvx", "mcp-server-time --local-timezone 'Europe/Moscow'", "A=1\n# note\nB = two",
                        "time", assume_read_only=True)
    profiles.set_enabled("web", False)
    servers = {s.name: s for s in load_config(path)[0]}
    assert "web" not in servers and servers["timer"].args == ["mcp-server-time", "--local-timezone", "Europe/Moscow"]
    assert servers["timer"].env == {"A": "1", "B": "two"} and servers["timer"].assume_read_only
    assert servers["files"].args == ["servers/files_server.py"]  # базовый сервер без изменений
    assert load_config(path)[2] == ROOT  # cwd серверов — папка проекта, а не .polymcp
    assert oct(path.stat().st_mode)[-3:] == "600"

    profiles.set_enabled("timer", False)
    assert "timer" not in {s.name for s in load_config(path)[0]}
    profiles.set_enabled("web", True)
    profiles.remove_server("timer")
    assert profiles.user_servers() == {}

    with pytest.raises(ValueError):
        profiles.add_server("Bad Name", "x")
    with pytest.raises(ValueError):
        profiles.add_server("ok", "x", env="NOEQUALS")


def test_history_roundtrip(tmp_path, monkeypatch, fake_llm, workspace):
    monkeypatch.setenv("POLYMCP_DATA_DIR", str(tmp_path / "data"))
    _, config = workspace
    run = BackgroundRun(config, "Что лежит в папке?", settings=settings(fake_llm))
    run.wait(20)
    path = history.save(run.trace, "Мой профиль")
    [entry] = history.entries()
    assert entry.query == "Что лежит в папке?" and entry.profile == "Мой профиль" and entry.llm_calls > 0
    assert history.load(path).answer == run.trace.answer
    history.delete(path)
    assert history.entries() == []
