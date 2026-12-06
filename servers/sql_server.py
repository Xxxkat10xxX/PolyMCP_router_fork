"""MCP-сервер SQL для открытых бенчмарков (AgentBench DB): одна база задачи, инструмент execute_sql.

Повторяет инструмент официальной FC-версии AgentBench: агент выполняет по одному SQL-выражению и
получает «сырой» ответ базы — список кортежей для выборки, число затронутых строк для изменения.
Изменения разрешены: в задачах INSERT/UPDATE их и проверяют.

    SQL_URL=sqlite:////tmp/task.db python servers/sql_server.py
    SQL_URL=mysql://root:pass@127.0.0.1:3306/task python servers/sql_server.py   (нужен pymysql)
"""

from __future__ import annotations

import os
import sqlite3
from typing import Any
from urllib.parse import unquote, urlparse

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False)
MAX_ROWS = 500
MAX_CHARS = 20_000

mcp = FastMCP("sql", log_level="WARNING")


def connect() -> Any:
    url = os.environ.get("SQL_URL", "")
    parsed = urlparse(url)
    if parsed.scheme == "sqlite":
        path = url.removeprefix("sqlite:///")
        return sqlite3.connect(path, isolation_level=None)  # автокоммит, как у MySQL по умолчанию
    if parsed.scheme == "mysql":
        import pymysql

        return pymysql.connect(host=parsed.hostname or "127.0.0.1", port=parsed.port or 3306,
                               user=unquote(parsed.username or "root"), password=unquote(parsed.password or ""),
                               database=parsed.path.lstrip("/"), autocommit=True, charset="utf8mb4")
    raise RuntimeError("SQL_URL must start with sqlite:/// or mysql://")


def run(sql: str) -> str:
    statement = sql.strip().rstrip(";").strip()
    if not statement:
        raise ValueError("SQL is empty")
    conn = connect()
    try:
        cur = conn.cursor()
        cur.execute(statement)
        if cur.description is None:
            return f"Query OK, {cur.rowcount} rows affected"
        rows = cur.fetchmany(MAX_ROWS + 1)
        text = repr([tuple(r) for r in rows[:MAX_ROWS]])
        if len(rows) > MAX_ROWS:
            text += f"\n... (truncated at {MAX_ROWS} rows)"
        return text if len(text) <= MAX_CHARS else text[:MAX_CHARS] + "\n... (truncated)"
    finally:
        conn.close()


@mcp.tool(annotations=WRITE)
def execute_sql(sql: str) -> str:
    """Execute ONE SQL statement on the task database (MySQL dialect; backticks for names with spaces).
    SELECT returns rows as a list of tuples; INSERT/UPDATE/DELETE return the number of affected rows."""
    return run(sql)


if __name__ == "__main__":
    mcp.run()
