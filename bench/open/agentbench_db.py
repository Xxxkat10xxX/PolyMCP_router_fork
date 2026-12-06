"""AgentBench DB (dbbench-std): 300 задач — выборки, INSERT и UPDATE на таблицах из WikiSQL/WikiTQ/FeTaQA.

Данные — официальный data/dbbench/standard.jsonl из THUDM/AgentBench (коммит закреплён, скачивается
при первом запуске в bench/open/.cache). Проверка — как в официальной FC-версии (src/server/tasks/
dbbench/result_processor.py, Apache-2.0): ответ на выборку нормализуется и сравнивается с label
(множества значений, числа — с допуском 0.01); для INSERT/UPDATE сравнивается хеш таблиц после работы
агента с хешем после эталонного SQL на свежей копии базы — так же, как официальный код для MySQL.

Движки:
- mysql (как в оригинале) — AGENTBENCH_MYSQL_URL=mysql://root:pass@127.0.0.1:3306, нужен pymysql;
  в docker compose: docker compose --profile bench up -d mysql;
- sqlite (по умолчанию, без установки) — все столбцы TEXT, как в оригинале, но SQLite сравнивает
  текст с числом по-другому, чем MySQL, поэтому часть выборок может разойтись с официальным результатом.
  Отчёт помечает движок.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sqlite3
import urllib.request
import zlib
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from bench.open import common

COMMIT = "d1e4a10db08c87075c78972e48ecc182be03e2d5"
DATA_URL = f"https://raw.githubusercontent.com/THUDM/AgentBench/{COMMIT}/data/dbbench/standard.jsonl"
MUTATIONS = ("INSERT", "DELETE", "UPDATE")

INSTRUCTIONS = (
    "\n\nUse the SQL tool to work with the database (MySQL dialect, one statement per call). "
    "When you are done, finish your reply with exactly one line:\n"
    "Final Answer: [\"value1\", \"value2\"]\n"
    "with the answer values as a list (a single value is a one-element list). "
    "If the task modifies the database, make the change and then write Final Answer: [\"done\"]."
)


# --- данные -------------------------------------------------------------------------

def load_tasks(path: Path | None = None) -> list[dict[str, Any]]:
    path = path or common.CACHE / f"agentbench-dbbench-{COMMIT[:8]}.jsonl"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(DATA_URL, timeout=60) as response:  # noqa: S310 — фиксированный адрес
            path.write_bytes(response.read())
    tasks = []
    for i, line in enumerate(path.read_text(encoding="utf-8").splitlines()):
        if line.strip():
            entry = json.loads(line)
            entry["_id"] = f"db-{i:03d}"
            tasks.append(entry)
    return tasks


def task_type(entry: dict[str, Any]) -> str:
    return entry["type"][0]


def tables_of(entry: dict[str, Any]) -> list[dict[str, Any]]:
    return entry["table"] if isinstance(entry["table"], list) else [entry["table"]]


# --- база ---------------------------------------------------------------------------

class Engine:
    """Создание базы задачи, выполнение SQL и хеш таблиц на SQLite или MySQL."""

    def __init__(self, kind: str, mysql_url: str = "") -> None:
        self.kind, self.mysql_url = kind, mysql_url

    def create(self, workdir: Path, name: str, entry: dict[str, Any]) -> str:
        """Создаёт базу и таблицы задачи (все столбцы TEXT, значения строками — как в AgentBench)."""
        if self.kind == "sqlite":
            path = workdir / f"{name}.db"
            conn = sqlite3.connect(path)
            for table in tables_of(entry):
                cols = table["table_info"]["columns"]
                conn.execute(f"CREATE TABLE `{table['table_name']}` ({', '.join(f'`{c['name']}` TEXT' for c in cols)})")
                marks = ",".join("?" * len(cols))
                conn.executemany(f"INSERT INTO `{table['table_name']}` VALUES ({marks})",
                                 [tuple(str(v) for v in row) for row in table["table_info"]["rows"]])
            conn.commit()
            conn.close()
            return f"sqlite:///{path}"
        import pymysql

        u = urlparse(self.mysql_url)
        db = f"ab_{name}".replace("-", "_")
        conn = pymysql.connect(host=u.hostname, port=u.port or 3306, user=u.username, password=u.password or "",
                               autocommit=True, charset="utf8mb4")
        with conn.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS `{db}`")
            cur.execute(f"CREATE DATABASE `{db}` CHARACTER SET utf8mb4")
            cur.execute(f"USE `{db}`")
            for table in tables_of(entry):
                cols = table["table_info"]["columns"]
                cur.execute(f"CREATE TABLE `{table['table_name']}` ({', '.join(f'`{c['name']}` TEXT' for c in cols)})")
                marks = ",".join(["%s"] * len(cols))
                cur.executemany(f"INSERT INTO `{table['table_name']}` VALUES ({marks})",
                                [tuple(str(v) for v in row) for row in table["table_info"]["rows"]])
        conn.close()
        return f"{self.mysql_url.rstrip('/')}/{db}"

    def execute(self, url: str, sql: str) -> None:
        conn = self._connect(url)
        try:
            conn.cursor().execute(sql.strip().rstrip(";"))
            if self.kind == "sqlite":
                conn.commit()
        finally:
            conn.close()

    def rows(self, url: str, table: dict[str, Any]) -> list[tuple]:
        cols = ", ".join(f"`{c['name']}`" for c in table["table_info"]["columns"])
        conn = self._connect(url)
        try:
            cur = conn.cursor()
            cur.execute(f"SELECT {cols} FROM `{table['table_name']}`")
            return [tuple(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def drop(self, url: str) -> None:
        if self.kind == "mysql":
            conn = self._connect(self.mysql_url)
            conn.cursor().execute(f"DROP DATABASE IF EXISTS `{urlparse(url).path.lstrip('/')}`")
            conn.close()

    def _connect(self, url: str):
        if self.kind == "sqlite":
            return sqlite3.connect(url.removeprefix("sqlite:///"))
        import pymysql

        u = urlparse(url)
        return pymysql.connect(host=u.hostname, port=u.port or 3306, user=u.username, password=u.password or "",
                               database=u.path.lstrip("/") or None, autocommit=True, charset="utf8mb4")

    def tables_hash(self, url: str, entry: dict[str, Any]) -> str:
        """Хеш таблиц как в AgentBench: md5(group_concat(rowhash order by rowhash)) по каждой таблице,
        rowhash = первые 5 символов MD5(CONCAT_WS(',', столбцы)); хеши таблиц сортируются и склеиваются «_».
        Считается в Python одинаково для обоих движков (NULL пропускается, как в CONCAT_WS)."""
        hashes = []
        for table in tables_of(entry):
            rowhashes = sorted(
                hashlib.md5(",".join(str(v) for v in row if v is not None).encode()).hexdigest()[:5]
                for row in self.rows(url, table)
            )
            hashes.append(hashlib.md5(",".join(rowhashes).encode()).hexdigest())
        return "_".join(sorted(hashes))


# --- проверка (перенос DBResultProcessor из AgentBench) -----------------------------------

SPECIAL = {"none": "0", "null": "0", "undefined": "0", "nan": "0", "inf": "0", "infinity": "0",
           "-inf": "0", "-infinity": "0", "": "0"}


def _normalize_special(value: Any) -> str:
    if value is None:
        return "0"
    text = str(value).strip()
    if text.endswith("%"):
        return text[:-1].strip()
    if "," in text and not text.startswith("[") and not text.endswith("]"):
        text = text.replace(",", "")
    return SPECIAL.get(text.lower(), text)


def _is_float(value: Any) -> bool:
    try:
        float(value)
        return True
    except (ValueError, TypeError):
        return False


def _float_equal(a: Any, b: Any, tol: float = 1e-2) -> bool:
    try:
        return abs(float(a) - float(b)) <= tol
    except (ValueError, TypeError):
        return False


def _literal(text: str) -> Any:
    import ast

    try:
        return ast.literal_eval(text)  # в оригинале eval; literal_eval безопаснее и разбирает те же списки
    except (ValueError, SyntaxError):
        return None


def clean_answer(answer: Any) -> list[str]:
    if answer is None:
        return ["0"]
    if isinstance(answer, str):
        answer = answer.strip()
        if answer.startswith("[") and answer.endswith("]"):
            parsed = _literal(answer)
            if isinstance(parsed, list):
                out = []
                for item in parsed:
                    value = item[0] if isinstance(item, tuple) and len(item) == 1 else item
                    out.append(_normalize_special(str(value).strip().strip("'\"")))
                return out
            items, current, in_quotes = [], "", False
            for char in answer[1:-1]:
                if char in "\"'":
                    in_quotes = not in_quotes
                elif char == "," and not in_quotes:
                    if current:
                        items.append(_normalize_special(current.strip().strip("'\"")))
                        current = ""
                else:
                    current += char
            if current:
                items.append(_normalize_special(current.strip().strip("'\"")))
            return items
        return [_normalize_special(answer.strip("'\""))]
    if isinstance(answer, (list, tuple)):
        return [_normalize_special(str(i[0] if isinstance(i, tuple) and len(i) == 1 else i).strip().strip("'\""))
                for i in answer]
    return [_normalize_special(str(answer).strip().strip("'\""))]


def compare_results(answer: Any, ground_truth: Any, query_type: str) -> bool:
    a, g = clean_answer(answer), clean_answer(ground_truth)
    if query_type in MUTATIONS:
        return a == g
    if len(a) == 1 and len(g) == 1:
        if a[0] == "0" and g[0] == "0":
            return True
        if _is_float(a[0]) and _is_float(g[0]):
            return _float_equal(a[0], g[0])
        return a[0] == g[0]
    if all(_is_float(x) for x in a) and all(_is_float(x) for x in g):
        if len(a) != len(g):
            return False
        matched = [False] * len(g)
        for value in a:
            for i, gt in enumerate(g):
                if not matched[i] and _float_equal(value, gt):
                    matched[i] = True
                    break
            else:
                return False
        return all(matched)
    return set(a) == set(g)


FINAL = re.compile(r"Final Answer\s*:\s*(.+)", re.IGNORECASE)


def extract_final_answer(text: str) -> str | None:
    found = FINAL.findall(text or "")
    return found[-1].strip().strip("`").strip() if found else None


def gold_sql(entry: dict[str, Any]) -> str:
    """Эталонный SQL изменения: label — строка со списком SQL, как в standard.jsonl."""
    label = entry["label"]
    parsed = _literal(label) if isinstance(label, str) else label
    if isinstance(parsed, list) and parsed:
        return str(parsed[0])
    return str(label)


# --- запуск --------------------------------------------------------------------------

async def run(args: argparse.Namespace) -> Path:
    tasks = load_tasks(Path(args.data) if args.data else None)
    if args.types:
        wanted = {t.strip().lower() for t in args.types.split(",")}
        tasks = [t for t in tasks if ("select" in wanted and task_type(t) not in MUTATIONS)
                 or task_type(t).lower() in wanted]
    if args.ids:
        ids = set(args.ids.split(","))
        tasks = [t for t in tasks if t["_id"] in ids]
    tasks = tasks[args.offset: args.offset + args.limit] if args.limit else tasks[args.offset:]
    engine = Engine(args.engine, os.environ.get("AGENTBENCH_MYSQL_URL", ""))
    if args.engine == "mysql" and not engine.mysql_url:
        raise SystemExit("Для --engine mysql задайте AGENTBENCH_MYSQL_URL=mysql://root:pass@127.0.0.1:3306")
    llm = common.settings_and_llm()
    modes = args.modes.split(",")
    rows: list[dict[str, Any]] = []
    meta: dict[str, Any] = {}
    sem = asyncio.Semaphore(args.concurrency)

    async def one(entry: dict[str, Any], mode: str) -> None:
        async with sem:
            with common.tmpdir("agentbench") as tmp:
                work = Path(tmp)
                name = f"{entry['_id']}_{mode}"
                url = engine.create(work, name, entry)
                server = {"description": "The task's SQL database (" + engine.kind + "). "
                                         + entry.get("add_description", ""),
                          "command": "${PYTHON}", "args": [str(common.ROOT / "servers" / "sql_server.py")],
                          "env": {"SQL_URL": url}}
                config = common.write_config(work, {"db": server}, args.catalog)
                query = f"{entry['description']}\n{entry.get('add_description', '')}{INSTRUCTIONS}"
                trace, info = await common.run_task(config, common.catalog_env(), mode, query, llm,
                                                    args.fault_rate, seed=zlib.crc32(f"{entry['_id']}:{mode}".encode()))
                meta.update(info)
                kind = task_type(entry)
                failures: list[str] = []
                if kind in MUTATIONS:
                    gold_url = engine.create(work, f"{name}_gold", entry)
                    try:
                        engine.execute(gold_url, gold_sql(entry))
                        expected, got = engine.tables_hash(gold_url, entry), engine.tables_hash(url, entry)
                    finally:
                        engine.drop(gold_url)
                    if not compare_results(got, expected, kind):
                        failures.append("таблица после работы агента не совпала с результатом эталонного SQL")
                else:
                    answer = extract_final_answer(trace.answer)
                    if answer is None:
                        failures.append("в ответе нет строки «Final Answer: […]»")
                    elif not compare_results(answer, entry["label"], kind):
                        failures.append(f"ответ {answer} не совпал с эталоном {entry['label']}")
                engine.drop(url)
                row = common.make_row(entry["_id"], kind.lower().split("-")[0], query.split("\n\n")[0], trace,
                                      failures)
                rows.append(row)
                print(f"{'PASS' if row['passed'] else 'FAIL'} {mode:8} {entry['_id']} {kind:16} "
                      f"prompt={row['prompt_tokens']:6} {'; '.join(row['failures'])[:120]}", flush=True)

    await asyncio.gather(*(one(t, m) for t in tasks for m in modes))
    notes = [f"Данные: THUDM/AgentBench@{COMMIT[:8]}, data/dbbench/standard.jsonl; проверка перенесена из "
             "официального result_processor.py."]
    if args.engine == "sqlite":
        notes.append("Движок SQLite вместо MySQL: выборки с числовым сравнением текстовых столбцов могут "
                     "разойтись с официальным результатом. Для точного повторения — --engine mysql.")
    return common.write_report(
        "agentbench-db", "AgentBench DB (dbbench-std)", rows, modes, llm, meta,
        {"engine": args.engine, "catalog_label": args.catalog, "fault_rate": args.fault_rate,
         "tasks": len(tasks), "notes": notes}, args.out)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--engine", choices=["sqlite", "mysql"], default="sqlite")
    parser.add_argument("--types", default="", help="select,insert,update (по умолчанию все)")
    parser.add_argument("--ids", default="", help="db-000,db-017,…")
    parser.add_argument("--data", default="", help="свой путь к standard.jsonl")
