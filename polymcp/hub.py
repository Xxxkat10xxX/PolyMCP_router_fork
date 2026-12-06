"""Подключение к MCP-серверам по stdio и единый реестр их инструментов."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import tempfile
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from .contracts import ToolSpec
from .redact import redact

log = logging.getLogger(__name__)

_VAR = re.compile(r"\$\{([A-Z0-9_]+)(?::-([^}]*))?\}")

# Что MCP-сервер наследует из окружения PolyMCP. Ключи моделей, токены и пароли сюда не входят:
# сервер получает только то, что явно указано в его "env" (или перечислено в "inherit_env").
# Иначе любой сервер — в том числе сторонний — видел бы ключ модели, а shell-сервер мог бы
# показать его модели через `ps eww`.
SAFE_ENV = (
    "HOME", "LOGNAME", "PATH", "SHELL", "TERM", "USER", "LANG", "LANGUAGE", "TZ", "TMPDIR",
    "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA",
    "PROGRAMFILES", "USERPROFILE", "TEMP", "TMP", "HOMEDRIVE", "HOMEPATH", "USERNAME",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
    "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "UV_CACHE_DIR", "PYTHONIOENCODING",
)


def server_environment(environ: dict[str, str], explicit: dict[str, str], inherit: list[str]) -> dict[str, str]:
    env = {k: v for k, v in environ.items() if k in SAFE_ENV or k.startswith("LC_") or k in inherit}
    env.update(explicit)
    return env


class MissingVariable(KeyError):
    pass


def expand(value: str, environ: dict[str, str] | None = None) -> str:
    """${VAR} и ${VAR:-default}; ${PYTHON} — текущий интерпретатор. environ — вместо os.environ."""
    source = os.environ if environ is None else environ

    def repl(match: re.Match[str]) -> str:
        name, default = match.group(1), match.group(2)
        if name == "PYTHON":
            return sys.executable
        env = source.get(name)
        if env:
            return env
        if default is not None:
            return default
        raise MissingVariable(name)

    return _VAR.sub(repl, value)


@dataclass
class ServerConfig:
    name: str
    command: str
    args: list[str]
    env: dict[str, str]
    description: str = ""
    optional: bool = False
    # Инструменты без аннотации readOnlyHint считать read-only (для сторонних серверов, которые
    # не размечают инструменты, но заведомо ничего не меняют). destructiveHint=true это не отменяет.
    assume_read_only: bool = False
    guard: str = ""  # дополнительные правила Policy Guard: "sql", "shell" или пусто
    inherit_env: list[str] = field(default_factory=list)  # какие ещё переменные PolyMCP передать серверу


WRITE_MODES = ("deny", "confirm", "allow")


@dataclass
class Policy:
    """Что делать с инструментами, которые могут что-то изменить.

    write_mode: deny — запрещены; confirm — каждый вызов подтверждает пользователь; allow — без вопросов.
    allow_write_tools — прежний флаг: true означает allow, если write_mode не задан.
    """

    allow_write_tools: bool = False
    deny_tools: list[str] = field(default_factory=list)
    write_mode: str = ""

    def __post_init__(self) -> None:
        mode = (self.write_mode or ("allow" if self.allow_write_tools else "deny")).strip().lower()
        if mode not in WRITE_MODES:
            raise ValueError(f"policy.write_mode: {mode!r}, допустимо: {', '.join(WRITE_MODES)}")
        self.write_mode = mode


@dataclass
class ToolResult:
    ok: bool
    text: str
    latency_ms: int


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _resolve_config(path: str | Path, relative_to: Path | None = None) -> Path:
    path = Path(path)
    if not path.is_absolute():
        for base in (relative_to, Path.cwd(), PROJECT_ROOT):  # имя профиля работает из любой папки
            if base is not None and (base / path).exists():
                return (base / path).resolve()
    return path.resolve()


def read_config(path: str | Path, _depth: int = 0) -> tuple[dict[str, dict], dict[str, Any], Path]:
    """Сырые серверы и политика профиля с учётом "extends": базовый профиль + переопределения.

    Сервер с тем же именем заменяет базовый целиком; запись {"disabled": true} только выключает его.
    Пути серверов (cwd) отсчитываются от папки самого базового профиля.
    """
    path = _resolve_config(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    servers: dict[str, dict] = {}
    policy: dict[str, Any] = {}
    base_dir = path.parent
    if data.get("extends"):
        if _depth > 3:
            raise ValueError(f"{path}: слишком глубокая цепочка extends")
        servers, policy, base_dir = read_config(_resolve_config(data["extends"], path.parent), _depth + 1)
    for name, spec in data.get("servers", {}).items():
        if name in servers and set(spec) <= {"disabled"}:
            servers[name] = {**servers[name], **spec}
        else:
            servers[name] = dict(spec)
    policy.update(data.get("policy", {}))
    return servers, policy, base_dir


def load_config(path: str | Path) -> tuple[list[ServerConfig], Policy, Path]:
    raw, policy_raw, base_dir = read_config(path)
    servers = [
        ServerConfig(
            name=name,
            command=spec["command"],
            args=list(spec.get("args", [])),
            env=dict(spec.get("env", {})),
            description=spec.get("description", ""),
            optional=bool(spec.get("optional", False)),
            assume_read_only=bool(spec.get("assume_read_only", False)),
            guard=spec.get("guard", name if name in ("postgres", "shell") else ""),
            inherit_env=list(spec.get("inherit_env", [])),
        )
        for name, spec in raw.items()
        if not spec.get("disabled", False)
    ]
    policy = Policy(**policy_raw)
    override = os.environ.get("POLYMCP_WRITE_MODE", "").strip()
    if override:
        policy = Policy(deny_tools=policy.deny_tools, write_mode=override)
    return servers, policy, base_dir


class MCPHub:
    """Держит открытые сессии ко всем серверам. Использовать как async context manager."""

    def __init__(self, config_path: str | Path = "mcp_servers.json", call_timeout: float = 30.0,
                 write_mode: str | None = None, env: dict[str, str] | None = None) -> None:
        """env — переменные поверх os.environ для этого хаба (например, своя WORKSPACE_DIR)."""
        self.server_configs, self.policy, self.base_dir = load_config(config_path)
        self.extra_env = dict(env or {})
        if write_mode:
            self.policy = Policy(deny_tools=self.policy.deny_tools, write_mode=write_mode)
        self.call_timeout = call_timeout
        self.sessions: dict[str, ClientSession] = {}
        self.tools: dict[str, ToolSpec] = {}  # qualified_name -> spec
        self.descriptions: dict[str, str] = {}
        self.guards: dict[str, str] = {}  # сервер -> набор правил Policy Guard
        self.unavailable: dict[str, str] = {}  # сервер -> причина
        self._stack = AsyncExitStack()

    async def __aenter__(self) -> "MCPHub":
        await self._stack.__aenter__()
        for cfg in self.server_configs:
            try:
                await asyncio.wait_for(self._connect(cfg), timeout=30)
            except Exception as exc:  # noqa: BLE001 — причина показывается пользователю
                reason = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                if isinstance(exc, MissingVariable):
                    reason = f"не задана переменная окружения {exc.args[0]}"
                reason = redact(reason)
                if not cfg.optional:
                    await self._stack.aclose()
                    raise RuntimeError(f"MCP-сервер {cfg.name!r} не запустился: {reason}") from exc
                self.unavailable[cfg.name] = reason
                log.warning("optional MCP server %s unavailable: %s", cfg.name, reason)
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        await self._stack.__aexit__(*exc_info)

    async def _connect(self, cfg: ServerConfig) -> None:
        environ = {**os.environ, **self.extra_env}
        command = expand(cfg.command, environ)
        env = server_environment(environ, {k: expand(v, environ) for k, v in cfg.env.items()}, cfg.inherit_env)
        params = StdioServerParameters(
            command=command,
            args=[expand(a, environ) for a in cfg.args],
            env=env,
            cwd=str(self.base_dir),
        )
        server_stack = AsyncExitStack()
        errlog = server_stack.enter_context(
            tempfile.TemporaryFile("w+", encoding="utf-8", prefix=f"mcp-{cfg.name}-")
        )
        try:
            read, write = await server_stack.enter_async_context(stdio_client(params, errlog=errlog))
            session = await server_stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
            tools = await self._list_tools(session)
        except BaseException as exc:
            errlog.seek(0)
            stderr_tail = errlog.read()[-800:].strip()
            await server_stack.aclose()
            if stderr_tail and isinstance(exc, Exception):
                raise RuntimeError(f"{exc or type(exc).__name__}; stderr: {stderr_tail}") from exc
            raise
        self._stack.push_async_callback(server_stack.aclose)
        self.sessions[cfg.name] = session
        self.descriptions[cfg.name] = cfg.description
        self.guards[cfg.name] = cfg.guard
        for tool in tools:
            ann = tool.annotations
            read_only = getattr(ann, "readOnlyHint", None) if ann else None
            destructive = getattr(ann, "destructiveHint", None) if ann else None
            if read_only is None and cfg.assume_read_only and not destructive:
                read_only = True
            spec = ToolSpec(
                server=cfg.name,
                name=tool.name,
                description=tool.description or "",
                input_schema=tool.inputSchema or {"type": "object", "properties": {}},
                read_only=read_only,
                destructive=destructive,
            )
            self.tools[spec.qualified_name] = spec

    @staticmethod
    async def _list_tools(session: ClientSession) -> list[Any]:
        tools, cursor = [], None
        while True:
            page = await session.list_tools(cursor=cursor) if cursor else await session.list_tools()
            tools.extend(page.tools)
            cursor = page.nextCursor
            if not cursor:
                return tools

    @property
    def servers(self) -> list[str]:
        return list(self.sessions)

    def tools_of(self, server: str) -> list[ToolSpec]:
        return [t for t in self.tools.values() if t.server == server]

    async def call(self, server: str, tool: str, arguments: dict[str, Any]) -> ToolResult:
        started = time.perf_counter()
        session = self.sessions.get(server)
        if session is None:
            return ToolResult(False, f"Сервер {server!r} недоступен", 0)
        try:
            result = await asyncio.wait_for(session.call_tool(tool, arguments), timeout=self.call_timeout)
        except asyncio.TimeoutError:
            return ToolResult(False, f"Таймаут {self.call_timeout:.0f} с при вызове {tool}", _ms(started))
        except Exception as exc:  # noqa: BLE001 — ошибка протокола тоже идёт в self-healing
            return ToolResult(False, redact(f"{type(exc).__name__}: {exc}"), _ms(started))
        parts = [c.text for c in result.content if getattr(c, "type", "") == "text"]
        if not parts and result.structuredContent is not None:
            parts = [json.dumps(result.structuredContent, ensure_ascii=False)]
        return ToolResult(not result.isError, redact("\n".join(parts)), _ms(started))


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)

