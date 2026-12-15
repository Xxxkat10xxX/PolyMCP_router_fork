"""OpenAI-совместимый API: обычный ответ, стриминг, ключ, контекст диалога, запрет записи (модель — имитация)."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from openai import OpenAI

from polymcp.api import ChatMessage, build_query, create_app
from polymcp.config import Settings

from fake_openai import serve

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def fake_llm():
    server = serve()
    yield f"http://127.0.0.1:{server.server_address[1]}/v1/"
    server.shutdown()


@pytest.fixture
def client(tmp_path, fake_llm):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "README.md").write_text("# Demo\n")
    config = tmp_path / "servers.json"
    config.write_text(json.dumps({"servers": {"files": {
        "command": "${PYTHON}", "args": [str(ROOT / "servers" / "files_server.py")],
        "env": {"FILES_ROOT": str(ws)}, "description": "workspace files"}}}))
    settings = Settings(provider="aitunnel", api_key="dummy", base_url=fake_llm, model="fake", timeout=10,
                        max_retries=0, servers_config="", reasoning={})
    app = create_app(str(config), settings=settings, save_history=False)
    with TestClient(app, base_url="http://localhost") as c:
        c.workspace = ws
        yield c


def ask(client, text, **extra):
    return client.post("/v1/chat/completions", json={"model": "polymcp",
                                                     "messages": [{"role": "user", "content": text}], **extra})


def test_health_and_models(client):
    health = client.get("/health").json()
    assert health["servers"] == ["files"] and health["write_mode"] == "deny"
    assert {m["id"] for m in client.get("/v1/models").json()["data"]} == {"polymcp", "polymcp5", "polymcp-baseline"}


def test_chat_completion(client):
    data = ask(client, "Что лежит в папке?").json()
    assert "README.md" in data["choices"][0]["message"]["content"]
    assert data["usage"]["prompt_tokens"] > 0
    assert data["polymcp"]["tools_called"] == ["files.list_dir"]


def test_writes_are_denied_by_default(client):
    data = ask(client, "Создай файл").json()
    assert data["polymcp"]["blocked"]
    assert not (client.workspace / "notes").exists()


def test_streaming(client):
    with client.stream("POST", "/v1/chat/completions", json={
            "model": "polymcp", "stream": True, "messages": [{"role": "user", "content": "Что в папке?"}]}) as r:
        events = [line[6:] for line in r.iter_lines() if line.startswith("data: ")]
    assert events[-1] == "[DONE]"
    chunks = [json.loads(e) for e in events[:-1]]
    text = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks)
    assert "README.md" in text and chunks[-1]["choices"][0]["finish_reason"] == "stop"
    assert chunks[-1]["usage"]["prompt_tokens"] > 0


def test_unknown_model_and_api_key(client, monkeypatch):
    bad = client.post("/v1/chat/completions", json={"model": "gpt", "messages": [{"role": "user", "content": "x"}]})
    assert bad.status_code == 404 and "polymcp" in bad.json()["error"]["message"]
    monkeypatch.setenv("POLYMCP_API_KEY", "secret")
    assert ask(client, "x").status_code == 401
    ok = client.get("/v1/models", headers={"Authorization": "Bearer secret"})
    assert ok.status_code == 200


def test_official_openai_sdk_works(client):
    sdk = OpenAI(api_key="x", base_url="http://localhost/v1", http_client=client)
    answer = sdk.chat.completions.create(model="polymcp", messages=[{"role": "user", "content": "Что в папке?"}])
    assert "README.md" in answer.choices[0].message.content


def test_build_query_keeps_short_context():
    messages = [ChatMessage(role="system", content="be nice"),
                ChatMessage(role="user", content="Какие файлы в папке?"),
                ChatMessage(role="assistant", content="README.md и notes/"),
                ChatMessage(role="user", content=[{"type": "text", "text": "А что в первом?"}])]
    query = build_query(messages)
    assert query.endswith("Текущая задача: А что в первом?")
    assert "Ассистент: README.md и notes/" in query and "be nice" not in query
    assert build_query([ChatMessage(role="user", content="одна задача")]) == "одна задача"


def test_browser_pages_cannot_drive_the_api(client):
    body = json.dumps({"model": "polymcp", "messages": [{"role": "user", "content": "x"}]})
    no_type = client.post("/v1/chat/completions", content=body, headers={"content-type": ""})
    assert no_type.status_code == 415  # «простой» запрос из браузера без CORS
    text_plain = client.post("/v1/chat/completions", content=body, headers={"content-type": "text/plain"})
    assert text_plain.status_code == 415
    foreign = client.post("/v1/chat/completions", content=body,
                          headers={"content-type": "application/json", "origin": "https://evil.example"})
    assert foreign.status_code == 403
    rebinding = client.get("/v1/models", headers={"host": "evil.example"})
    assert rebinding.status_code == 403  # DNS rebinding: чужое имя хоста без ключа


def test_health_requires_key_when_set(client, monkeypatch):
    monkeypatch.setenv("POLYMCP_API_KEY", "secret")
    assert client.get("/health").status_code == 401
    assert client.get("/health", headers={"Authorization": "Bearer secret"}).status_code == 200


def test_bearer_scheme_is_required_and_case_insensitive(client, monkeypatch):
    monkeypatch.setenv("POLYMCP_API_KEY", "secret")
    assert client.get("/v1/models", headers={"Authorization": "bearer secret"}).status_code == 200
    assert client.get("/v1/models", headers={"Authorization": "secret"}).status_code == 401
    assert client.get("/v1/models", headers={"Authorization": "Basic secret"}).status_code == 401


def test_stream_reports_pipeline_crash_instead_of_breaking(client, monkeypatch):
    import polymcp.api as api_mod

    async def boom(self, query, on_event=None):
        raise RuntimeError("history disk full")

    monkeypatch.setattr(api_mod.Router, "run", boom)
    with client.stream("POST", "/v1/chat/completions", json={
            "model": "polymcp", "stream": True, "messages": [{"role": "user", "content": "x"}]}) as r:
        events = [line[6:] for line in r.iter_lines() if line.startswith("data: ")]
    assert events[-1] == "[DONE]"
    text = "".join(json.loads(e)["choices"][0]["delta"].get("content", "") for e in events[:-1])
    assert "history disk full" in text
