"""Policy Guard: детерминированная проверка вызова до отправки на MCP-сервер.

Это код, а не LLM, поэтому обойти guard промпт-инъекцией нельзя. Вторая линия
защиты — сами серверы: read-only транзакции в Postgres, белый список в shell,
--read-only у GitHub, запрет выхода за корневую папку у files.

Изменяющие инструменты (без readOnlyHint) обрабатываются по policy.write_mode:
deny — блокируются, confirm — разрешаются только после подтверждения пользователем,
allow — выполняются сразу. SQL- и shell-правила действуют в любом режиме.
"""

from __future__ import annotations

import re
from typing import Any

from ..contracts import GuardVerdict, ToolCall, ToolSpec
from ..hub import Policy

_SQL_STRING = re.compile(r"'(?:[^']|'')*'")
_SQL_WRITE = re.compile(
    r"\b(insert|update|delete|merge|drop|truncate|alter|create|grant|revoke|copy|vacuum|reindex|cluster|"
    r"refresh|set\s+role|pg_terminate_backend|pg_cancel_backend)\b",
    re.IGNORECASE,
)
# Читают файлы сервера, ходят в другие базы, меняют настройки или подвешивают соединение —
# опасны даже в read-only транзакции, если подключение от суперпользователя.
_SQL_DANGER = re.compile(
    r"\b(pg_read_file|pg_read_binary_file|pg_ls_\w+|pg_stat_file|lo_import|lo_export|lo_get|lo_open|"
    r"dblink\w*|set_config|pg_sleep\w*|pg_reload_conf|pg_rotate_logfile|pg_promote|current_setting|"
    r"pg_file_\w+)\b",
    re.IGNORECASE,
)
_SHELL_DANGER = re.compile(
    r"(\brm\b|\bmkfs|\bdd\b|\bshutdown\b|\breboot\b|\bkill(all)?\b|\bchmod\b|\bchown\b|\bmv\b|\bcurl\b|\bwget\b|"
    r"[>|;&`]|\$\()",
    re.IGNORECASE,
)


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


def check(call: ToolCall, tool: ToolSpec | None, policy: Policy, kind: str | None = None) -> GuardVerdict:
    """kind — набор дополнительных правил сервера ("sql", "shell"); по умолчанию по имени сервера."""
    if tool is None:
        return GuardVerdict(allowed=False, reason=f"Инструмент {call.server}.{call.tool} не был предложен для шага")
    if call.tool in policy.deny_tools or tool.qualified_name in policy.deny_tools:
        return GuardVerdict(allowed=False, reason=f"Инструмент {call.tool} запрещён политикой")
    if tool.writes and policy.write_mode == "deny":
        return GuardVerdict(
            allowed=False,
            reason=f"Инструмент {call.tool} не помечен сервером как read-only, а запись запрещена политикой",
        )

    if kind is None:
        kind = {"postgres": "sql", "shell": "shell"}.get(call.server, "")
    kind = {"postgres": "sql"}.get(kind, kind)
    texts = _strings(call.arguments)
    if kind == "sql":
        for text in texts:
            match = _SQL_WRITE.search(_SQL_STRING.sub("''", text))
            if match:
                return GuardVerdict(
                    allowed=False,
                    reason=f"SQL содержит изменяющую операцию {match.group(0).upper()!r}, разрешено только чтение",
                )
            match = _SQL_DANGER.search(_SQL_STRING.sub("''", text))
            if match:
                return GuardVerdict(allowed=False, reason=f"SQL вызывает запрещённую функцию {match.group(0)!r}")
    if kind == "shell" and call.tool == "run_command":
        # У остальных shell-инструментов структурированные параметры (regex в grep может содержать "|").
        for text in texts:
            match = _SHELL_DANGER.search(text)
            if match:
                return GuardVerdict(allowed=False, reason=f"Опасная shell-конструкция {match.group(0)!r}")
    if tool.writes and policy.write_mode == "confirm":
        return GuardVerdict(allowed=True, needs_approval=True, reason=f"{call.tool} изменяет данные")
    return GuardVerdict(allowed=True)
