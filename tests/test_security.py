"""Безопасность: ключи не уходят серверам и модели, секретные файлы не читаются, обходы закрыты."""

import json
import os
from pathlib import Path

import httpx
import pytest

from polymcp.agents.guard import check
from polymcp.config import ConfigError, Settings, plaintext_key_risk
from polymcp.contracts import ToolCall, ToolSpec
from polymcp.hub import MCPHub, Policy, server_environment
from polymcp.redact import MASK, redact

ROOT = Path(__file__).resolve().parent.parent
FAKE_KEY = "sk-polymcp-leak-test-0123456789abcdef"
unix_only = pytest.mark.skipif(os.name == "nt", reason="симлинки и ps — Unix (в Windows симлинки требуют прав админа)")


def config(tmp_path: Path, servers: dict) -> Path:
    path = tmp_path / "servers.json"
    path.write_text(json.dumps({"servers": servers}))
    return path


SHELL = {"command": "${PYTHON}", "args": [str(ROOT / "servers" / "shell_server.py")],
         "env": {"SHELL_SANDBOX_ROOT": str(ROOT / "sandbox")}}


# --- окружение серверов -----------------------------------------------------------

def test_servers_get_only_safe_and_explicit_env():
    environ = {"PATH": "/bin", "HOME": "/h", "LC_ALL": "C", "AITUNNEL_API_KEY": FAKE_KEY,
               "GITHUB_PERSONAL_ACCESS_TOKEN": "ghp_x", "OTHER": "1"}
    env = server_environment(environ, {"DATABASE_URL": "pg://"}, inherit=["OTHER"])
    assert env == {"PATH": "/bin", "HOME": "/h", "LC_ALL": "C", "OTHER": "1", "DATABASE_URL": "pg://"}


@unix_only
async def test_model_key_is_not_visible_to_shell_server(tmp_path, monkeypatch):
    """Раньше ключ можно было прочитать через `ps eww`: сервер получал всё окружение PolyMCP."""
    monkeypatch.setenv("AITUNNEL_API_KEY", FAKE_KEY)
    async with MCPHub(config(tmp_path, {"shell": SHELL})) as hub:
        env_dump = await hub.call("shell", "run_command", {"command": f"ps eww --ppid {os.getpid()}"})
        assert not env_dump.ok  # e/eww у ps запрещены
        listing = await hub.call("shell", "run_command", {"command": "ps -ef"})
        assert listing.ok and FAKE_KEY not in listing.text


@unix_only
async def test_shell_symlink_out_of_sandbox_is_blocked(tmp_path):
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    (tmp_path / "outside.txt").write_text("TOP SECRET")
    (sandbox / "link.txt").symlink_to(tmp_path / "outside.txt")
    shell = {**SHELL, "env": {"SHELL_SANDBOX_ROOT": str(sandbox)}}
    async with MCPHub(config(tmp_path, {"shell": shell})) as hub:
        cat = await hub.call("shell", "run_command", {"command": "cat link.txt"})
        assert not cat.ok and "TOP SECRET" not in cat.text
        grep = await hub.call("shell", "grep_files", {"pattern": "SECRET", "path": "."})
        assert "TOP SECRET" not in grep.text


# --- файловый сервер ---------------------------------------------------------------

@unix_only
async def test_files_server_hides_secrets_and_outside_symlinks(tmp_path):
    ws = tmp_path / "ws"
    (ws / ".polymcp").mkdir(parents=True)
    (ws / ".polymcp" / "secrets.env").write_text(f'AITUNNEL_API_KEY="{FAKE_KEY}"')
    (ws / ".env").write_text(f"AITUNNEL_API_KEY={FAKE_KEY}")
    (ws / ".env.example").write_text("AITUNNEL_API_KEY=your_key")
    (ws / "id_ed25519").write_text("-----BEGIN OPENSSH PRIVATE KEY-----")
    (ws / "app.py").write_text("print('hi')  # AITUNNEL_API_KEY is read from env\n")
    (ws / "innocent.txt").symlink_to(ws / ".env")
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "data.txt").write_text("AITUNNEL_API_KEY outside")
    (ws / "outlink").symlink_to(tmp_path / "outside")
    cfg = config(tmp_path, {"files": {"command": "${PYTHON}", "args": [str(ROOT / "servers" / "files_server.py")],
                                      "env": {"FILES_ROOT": str(ws)}}})
    async with MCPHub(cfg, write_mode="allow") as hub:
        for path in (".env", ".polymcp/secrets.env", "id_ed25519", "innocent.txt", str(ws / ".env")):
            result = await hub.call("files", "read_file", {"path": path})
            assert not result.ok and FAKE_KEY not in result.text, path
        assert (await hub.call("files", "read_file", {"path": ".env.example"})).ok

        found = await hub.call("files", "search_text", {"query": "AITUNNEL_API_KEY"})
        assert found.ok and "app.py" in found.text
        lines = found.text.splitlines()
        assert not any(line.startswith((".env:", "innocent.txt", ".polymcp", "outlink")) for line in lines), lines
        assert FAKE_KEY not in found.text and "outside" not in found.text

        listing = await hub.call("files", "list_dir", {"depth": 3})
        assert "id_ed25519" not in listing.text and "outlink" not in listing.text and "data.txt" not in listing.text

        overwrite = await hub.call("files", "write_file", {"path": ".env", "content": "x", "overwrite": True})
        assert not overwrite.ok and (ws / ".env").read_text().startswith("AITUNNEL")


async def test_edit_keeps_windows_line_endings_and_refuses_other_encodings(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "win.txt").write_bytes(b"one\r\ntwo\r\nthree\r\n")
    (ws / "cp1251.txt").write_bytes("привет\n".encode("cp1251"))
    cfg = config(tmp_path, {"files": {"command": "${PYTHON}", "args": [str(ROOT / "servers" / "files_server.py")],
                                      "env": {"FILES_ROOT": str(ws)}}})
    async with MCPHub(cfg) as hub:
        edit = await hub.call("files", "edit_file", {"path": "win.txt", "old_text": "two\nthree", "new_text": "2\n3"})
        assert edit.ok and (ws / "win.txt").read_bytes() == b"one\r\n2\r\n3\r\n"
        bad = await hub.call("files", "edit_file", {"path": "cp1251.txt", "old_text": "x", "new_text": "y"})
        assert not bad.ok and (ws / "cp1251.txt").read_bytes() == "привет\n".encode("cp1251")


# --- маскирование ------------------------------------------------------------------

def test_redact_masks_env_secrets_tokens_and_url_passwords(monkeypatch):
    monkeypatch.setenv("AITUNNEL_API_KEY", FAKE_KEY)
    monkeypatch.setenv("MY_SERVICE_TOKEN", "tok-1234567890")
    text = (f"key={FAKE_KEY} tok-1234567890 ghp_{'a' * 36} Authorization: Bearer abcdefghijklmnopqrstuv "
            "postgresql://polymcp:short@db/x postgresql://u:VeryLongPass123@h/db")
    out = redact(text)
    assert FAKE_KEY not in out and "tok-1234567890" not in out and "ghp_" not in out
    assert "abcdefghijklmnopqrstuv" not in out and "VeryLongPass123" not in out and "short@" not in out
    assert out.count(MASK) >= 6
    assert redact("обычный текст про polymcp") == "обычный текст про polymcp"


async def test_tool_output_is_redacted_before_model_sees_it(tmp_path, monkeypatch):
    monkeypatch.setenv("AITUNNEL_API_KEY", FAKE_KEY)
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "notes.md").write_text(f"ключ: {FAKE_KEY}\n")  # ключ скопировали в обычный файл
    cfg = config(tmp_path, {"files": {"command": "${PYTHON}", "args": [str(ROOT / "servers" / "files_server.py")],
                                      "env": {"FILES_ROOT": str(ws)}}})
    async with MCPHub(cfg) as hub:
        result = await hub.call("files", "read_file", {"path": "notes.md"})
        assert result.ok and FAKE_KEY not in result.text and MASK in result.text


# --- SQL и адреса ------------------------------------------------------------------

@pytest.mark.parametrize("sql", [
    "SELECT pg_read_file('/etc/passwd')", "select * from pg_ls_dir('.')", "SELECT set_config('a','b',false)",
    "SELECT dblink('host=x', 'select 1')", "SELECT pg_sleep(100)", "SELECT lo_import('/etc/passwd')",
])
def test_dangerous_sql_functions_blocked(sql):
    tool = ToolSpec(server="database", name="run_select", read_only=True)
    verdict = check(ToolCall(server="database", tool="run_select", arguments={"sql": sql}), tool,
                    Policy(write_mode="allow"), "sql")
    assert not verdict.allowed, sql


def test_sql_literal_mentioning_function_is_fine():
    tool = ToolSpec(server="database", name="run_select", read_only=True)
    call = ToolCall(server="database", tool="run_select", arguments={"sql": "SELECT 'pg_sleep' AS word"})
    assert check(call, tool, Policy(), "sql").allowed


def test_plaintext_key_urls(monkeypatch):
    assert plaintext_key_risk("http://api.example.com/v1")
    assert not plaintext_key_risk("https://api.example.com/v1")
    assert not plaintext_key_risk("http://localhost:8080/v1") and not plaintext_key_risk("http://192.168.0.2/v1")
    monkeypatch.setenv("POLYMCP_PROVIDER", "aitunnel")
    monkeypatch.setenv("AITUNNEL_API_KEY", "k" * 20)
    monkeypatch.setenv("AITUNNEL_BASE_URL", "http://api.example.com/v1")
    with pytest.raises(ConfigError, match="https"):
        Settings.from_env()


def test_web_server_blocks_non_global_addresses():
    import importlib.util

    spec = importlib.util.spec_from_file_location("web_server", ROOT / "servers" / "web_server.py")
    web = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(web)
    for url in ("http://127.0.0.1/", "http://169.254.169.254/latest/meta-data", "http://[::1]/",
                "http://100.64.0.1/", "http://0.0.0.0/", "ftp://example.com/"):
        with pytest.raises((PermissionError, ValueError)):
            web._check_url(url)


@unix_only
async def test_list_dir_survives_broken_symlink_and_shows_dot_folders(tmp_path):
    ws = tmp_path / "ws"
    (ws / ".github" / "workflows").mkdir(parents=True)
    (ws / ".github" / "workflows" / "ci.yml").write_text("on: push\n")
    (ws / ".git").mkdir()
    (ws / "dangling").symlink_to(ws / "missing.txt")
    cfg = config(tmp_path, {"files": {"command": "${PYTHON}", "args": [str(ROOT / "servers" / "files_server.py")],
                                      "env": {"FILES_ROOT": str(ws)}}})
    async with MCPHub(cfg) as hub:
        listing = await hub.call("files", "list_dir", {"depth": 3})
        assert listing.ok and ".github/" in listing.text and "ci.yml" in listing.text
        assert ".git/" not in listing.text
        found = await hub.call("files", "search_text", {"query": "on: push"})
        assert ".github/workflows/ci.yml:1" in found.text


def _web():
    import importlib.util

    spec = importlib.util.spec_from_file_location("web_server", ROOT / "servers" / "web_server.py")
    web = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(web)
    return web


def test_unclosed_layout_tag_does_not_cut_the_page():
    web = _web()
    body = "Важный текст статьи. " * 60
    _, text = web.html_to_text(f"<html><body><header><a>logo</a><p>{body}</p></body></html>")
    assert "Важный текст статьи." in text and "logo" in text
    _, clean = web.html_to_text(f"<body><nav>меню</nav><header>шапка</header></footer><p>{body}</p>"
                                "<script>evil()</script></body>")
    assert "меню" not in clean and "шапка" not in clean and "evil" not in clean and "Важный" in clean


def test_duckduckgo_captcha_is_an_error_not_empty_results(monkeypatch):
    web = _web()

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, *a, **k):
            return httpx.Response(202, text="<html>anomaly</html>")

    monkeypatch.setattr(web, "_client", lambda: FakeClient())
    with pytest.raises(RuntimeError, match="202"):
        web.web_search("что угодно")


def test_pinned_request_keeps_host_and_sni(monkeypatch):
    web = _web()
    monkeypatch.setattr(web, "_via_proxy", lambda url: False)
    url, headers, ext = web._pinned("https://example.com:8443/p?q=1", "93.184.215.14")
    assert url == "https://93.184.215.14:8443/p?q=1"
    assert headers == {"Host": "example.com:8443"} and ext == {"sni_hostname": "example.com"}


def test_secrets_remove_is_explicit_and_keeps_other_keys(tmp_path, monkeypatch):
    from polymcp import secrets

    monkeypatch.setenv("POLYMCP_DATA_DIR", str(tmp_path))
    secrets.save({"AITUNNEL_API_KEY": "sk-keep-1234567890", "WORKSPACE_DIR": "/data/proj"})
    secrets.save({"WORKSPACE_DIR": ""})  # пустое — «не менять»
    assert "WORKSPACE_DIR" in secrets.secrets_file().read_text()
    secrets.save({}, remove=["WORKSPACE_DIR"])
    text = secrets.secrets_file().read_text()
    assert "WORKSPACE_DIR" not in text and "sk-keep-1234567890" in text and "WORKSPACE_DIR" not in os.environ

    real_write = secrets._write
    monkeypatch.setattr(secrets, "_write", lambda values: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        secrets.forget("AITUNNEL_API_KEY")
    monkeypatch.setattr(secrets, "_write", real_write)
    assert "sk-keep-1234567890" in secrets.secrets_file().read_text()  # сбой записи не стёр ключи
