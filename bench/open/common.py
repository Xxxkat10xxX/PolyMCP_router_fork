"""Общее для открытых бенчмарков: запуск задачи, внедрение сбоев, отчёт.

Задача запускается так же, как в bench.run: PolyMCP (Router) или baseline (один агент со всеми
инструментами) на одном и том же наборе MCP-серверов. Каталог можно расширить (--catalog large):
к серверу задачи добавляются все серверы демо-стенда, как у пользователя с десятками инструментов, —
так видно, что происходит с ценой и точностью, когда инструментов много.

--fault-rate — по мотивам Fail-Storm из ProtocolBench: каждый вызов инструмента с этой
вероятностью возвращает сбой сервера. Сравнение с прогоном без сбоев показывает, сколько
решённых задач сохраняется (self-healing против сбоев).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import random
import tempfile
from pathlib import Path
from typing import Any

from bench.run import PIPELINE_MODES, evaluate, render_markdown, summarize
from polymcp.agents.selector import openai_tool
from polymcp.baseline import run_baseline
from polymcp.config import Settings
from polymcp.contracts import RunTrace
from polymcp.hub import MCPHub, ToolResult
from polymcp.llm import LLM
from polymcp.pipeline import Router
from polymcp.tokens import count_tokens

ROOT = Path(__file__).resolve().parent.parent.parent
CACHE = ROOT / "bench" / "open" / ".cache"  # скачанные данные бенчмарков (не в git)
RESULTS = ROOT / "bench" / "results"
CATALOGS = {"none": None, "demo": "mcp_servers.json", "large": "mcp_servers.large.json"}
FAULT_TEXT = "Injected fault: the MCP server is temporarily unavailable. Retry the call."


def write_config(tmp: Path, servers: dict[str, dict], catalog: str = "none", write_mode: str = "allow") -> Path:
    """Профиль задачи: её серверы (с абсолютными путями) и, по желанию, весь каталог демо-стенда."""
    data: dict[str, Any] = {"servers": servers, "policy": {"write_mode": write_mode}}
    base = CATALOGS[catalog]
    if base:
        data["extends"] = str(ROOT / base)
    path = tmp / "servers.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def catalog_env() -> dict[str, str]:
    """Серверы каталога нужны ради схем: без своей базы и токена они просто отвечают ошибкой."""
    return {"DATABASE_URL": os.environ.get("DATABASE_URL") or "postgresql://bench:bench@127.0.0.1:1/bench",
            "SHELL_SANDBOX_ROOT": str(ROOT / "sandbox"),
            # GitHub-серверу для схем токен не нужен; без своего токена его вызовы просто вернут ошибку
            "GITHUB_PERSONAL_ACCESS_TOKEN": os.environ.get("GITHUB_PERSONAL_ACCESS_TOKEN") or "ghp_schema_only"}


def inject_faults(hub: MCPHub, rate: float, seed: int) -> None:
    if rate <= 0:
        return
    rng = random.Random(seed)
    real = hub.call

    async def call(server: str, tool: str, arguments: dict[str, Any]) -> ToolResult:
        if rng.random() < rate:
            return ToolResult(False, FAULT_TEXT, 0)
        return await real(server, tool, arguments)

    hub.call = call  # type: ignore[method-assign]


async def run_task(config: Path, env: dict[str, str], mode: str, query: str, llm: LLM,
                   fault_rate: float = 0.0, seed: int = 0, approver=None) -> tuple[RunTrace, dict[str, Any]]:
    async with MCPHub(config, env=env) as hub:
        inject_faults(hub, fault_rate, seed)
        meta = {"servers": hub.servers, "tool_count": len(hub.tools),
                "catalog": count_tokens([openai_tool(t, pruned=False) for t in hub.tools.values()])}
        if mode in PIPELINE_MODES:
            trace = await Router(hub, llm, approver=approver, selector_mode=PIPELINE_MODES[mode]).run(query)
        else:
            trace = await run_baseline(hub, llm, query, approver=approver)
    return trace, meta


def make_row(task_id: str, category: str, query: str, trace: RunTrace, failures: list[str]) -> dict[str, Any]:
    """Строка отчёта в формате bench.run: те же метрики расхода, свой вердикт бенчмарка."""
    row = evaluate({"id": task_id, "category": category}, trace)
    row["failures"] = row["failures"] + failures
    row["passed"] = not row["failures"]
    row["query"] = query
    return row


def write_report(name: str, title: str, rows: list[dict], modes: list[str], llm: LLM, meta: dict[str, Any],
                 extra: dict[str, Any], out: str = "") -> Path:
    rows.sort(key=lambda r: (r["mode"], r["task_id"]))
    report = {
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "model": llm.label, "reasoning": llm.settings.reasoning, "suite": name, "title": title,
        "config": extra.get("catalog_label", ""), "servers": meta.get("servers", []),
        "tool_count": meta.get("tool_count", 0), "catalog_schema_tokens": meta.get("catalog", 0),
        "summary": {m: summarize(rows, m) for m in modes}, "results": rows, **extra,
    }
    folder = Path(out) if out else RESULTS
    folder.mkdir(parents=True, exist_ok=True)
    label = name + (f"-{extra['catalog_label']}" if extra.get("catalog_label") not in (None, "", "none") else "") \
        + (f"-fault{int(extra['fault_rate'] * 100)}" if extra.get("fault_rate") else "")
    path = folder / f"latest-{label}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    md = f"# {title}\n\n" + "\n".join(f"- {k}: `{v}`" for k, v in extra.items() if k != "notes") + "\n\n"
    md += "".join(f"> {n}\n>\n" for n in extra.get("notes", [])) + "\n"
    md += render_markdown(report).split("\n", 1)[1]
    (Path(out) if out else ROOT / "bench").joinpath(f"RESULTS-{label}.md").write_text(md, encoding="utf-8")
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    return path


def settings_and_llm() -> LLM:
    return LLM(Settings.from_env())


def tmpdir(prefix: str) -> tempfile.TemporaryDirectory:
    return tempfile.TemporaryDirectory(prefix=f"polymcp-{prefix}-")
