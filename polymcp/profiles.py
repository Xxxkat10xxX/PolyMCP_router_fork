"""Профили MCP-серверов: встроенные (демо, workspace) и «Мой профиль» пользователя.

«Мой профиль» хранится в .polymcp/servers.json (рядом с ключами, права 600, не в git):
он наследует workspace ("extends") и добавляет серверы, подключённые из интерфейса, или
выключает встроенные. Так серверы добавляются без правки JSON руками.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .hub import PROJECT_ROOT, expand, read_config
from .secrets import secrets_file

WORKSPACE_PROFILE = "mcp_servers.workspace.json"
NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,30}$")


@dataclass(frozen=True)
class Profile:
    key: str
    label: str
    path: Path
    note: str


def user_profile_path() -> Path:
    return secrets_file().parent / "servers.json"


def profiles() -> list[Profile]:
    return [
        Profile("my", "Мой профиль", user_profile_path(),
                "рабочая папка, база, GitHub, веб и серверы, добавленные вами"),
        Profile("workspace", "Рабочая папка", PROJECT_ROOT / WORKSPACE_PROFILE,
                "ваши файлы, база, GitHub и веб — без добавленных серверов"),
        Profile("demo", "Демо", PROJECT_ROOT / "mcp_servers.json",
                "синтетическая база, логи в песочнице и GitHub, только чтение"),
        Profile("demo-large", "Демо, большой каталог", PROJECT_ROOT / "mcp_servers.large.json",
                "то же, но GitHub со всеми наборами инструментов (69 инструментов)"),
    ]


def ensure_user_profile() -> Path:
    path = user_profile_path()
    if not path.exists():
        _write(path, {"extends": WORKSPACE_PROFILE, "servers": {}})
    return path


def _read_user() -> dict[str, Any]:
    path = ensure_user_profile()
    data = json.loads(path.read_text(encoding="utf-8"))
    data.setdefault("servers", {})
    return data


def _write(path: Path, data: dict[str, Any]) -> None:
    """Атомарная запись с правами 600: в env серверов могут быть токены."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".servers-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def base_servers() -> dict[str, dict]:
    """Серверы, которые «Мой профиль» получает от workspace."""
    return read_config(PROJECT_ROOT / WORKSPACE_PROFILE)[0]


def user_servers() -> dict[str, dict]:
    """Только то, что пользователь добавил или переопределил."""
    return _read_user()["servers"]


def parse_env(text: str) -> dict[str, str]:
    env: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ValueError(f"Строка окружения без '=': {line!r}")
        key, value = (x.strip() for x in line.split("=", 1))
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ValueError(f"Некорректное имя переменной: {key!r}")
        env[key] = value
    return env


def split_args(text: str, windows: bool | None = None) -> list[str]:
    """Аргументы как в командной строке. В Windows обратные слеши путей сохраняются
    (posix-разбор вырезал бы их из C:\\Users\\...), кавычки вокруг аргумента снимаются."""
    windows = os.name == "nt" if windows is None else windows
    if not windows:
        return shlex.split(text)
    parts = shlex.split(text, posix=False)
    return [p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in "\"'" else p for p in parts]


def add_server(name: str, command: str, args: str = "", env: str = "", description: str = "",
               assume_read_only: bool = False, optional: bool = True) -> dict[str, Any]:
    """Добавляет (или заменяет) сервер в «Моём профиле». Возвращает сохранённую запись."""
    name = name.strip().lower()
    if not NAME_RE.fullmatch(name):
        raise ValueError("Имя сервера: латиница, цифры, '-' и '_', начинается с буквы, до 31 символа")
    if not command.strip():
        raise ValueError("Укажите команду запуска сервера")
    spec: dict[str, Any] = {
        "description": description.strip() or f"MCP server {name}",
        "command": command.strip(),
        "args": split_args(args),
        "env": parse_env(env),
        "optional": optional,
    }
    if assume_read_only:
        spec["assume_read_only"] = True
    data = _read_user()
    data["servers"][name] = spec
    _write(user_profile_path(), data)
    return spec


def remove_server(name: str) -> None:
    """Убирает добавленный сервер или снимает переопределение встроенного."""
    data = _read_user()
    data["servers"].pop(name, None)
    _write(user_profile_path(), data)


def set_enabled(name: str, enabled: bool) -> None:
    data = _read_user()
    spec = data["servers"].get(name)
    if spec is not None and set(spec) - {"disabled"}:  # свой сервер: флаг внутри записи
        if enabled:
            spec.pop("disabled", None)
        else:
            spec["disabled"] = True
    elif enabled:
        data["servers"].pop(name, None)  # встроенный: убираем выключающую запись
    else:
        data["servers"][name] = {"disabled": True}
    _write(user_profile_path(), data)


def workspace_dir() -> Path:
    """Папка, с которой работает сервер files (WORKSPACE_DIR, по умолчанию ./workspace)."""
    path = Path(expand("${WORKSPACE_DIR:-workspace}")).expanduser()
    return path if path.is_absolute() else (PROJECT_ROOT / path)


# Готовые серверы: подставляются в форму добавления, команду и аргументы можно поправить.
PRESETS: dict[str, dict[str, Any]] = {
    "git": {
        "label": "Git — история и изменения локального репозитория",
        "command": "uvx", "args": "mcp-server-git --repository /путь/к/репозиторию",
        "description": "Local git repository: status, diff, log, show commits, branches; can stage and commit "
                       "(each change is confirmed by the user).",
        "needs": "uv",
    },
    "sqlite": {
        "label": "SQLite — база в файле",
        "command": "uvx", "args": "mcp-server-sqlite --db-path /путь/к/базе.db",
        "description": "SQLite database file: list tables, describe them, run queries.",
        "needs": "uv",
    },
    "time": {
        "label": "Время и часовые пояса",
        "command": "uvx", "args": "mcp-server-time",
        "description": "Current time in any time zone and time zone conversion.",
        "needs": "uv", "assume_read_only": True,
    },
    "memory": {
        "label": "Память — граф знаний между задачами",
        "command": "npx", "args": "-y @modelcontextprotocol/server-memory",
        "description": "Persistent knowledge graph: store and recall entities, relations and observations "
                       "between tasks.",
        "needs": "Node.js",
    },
    "custom": {
        "label": "Свой сервер (stdio)",
        "command": "", "args": "", "description": "", "needs": "",
    },
}
