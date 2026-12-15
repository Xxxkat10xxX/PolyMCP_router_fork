"""Офлайн-бенчмарк без модели: отбор инструментов, экономия на схемах и решения Policy Guard.

Что измеряется (всё детерминировано, ключ модели не нужен, денег не тратит):

- Recall@k — попал ли правильный инструмент в первые k кандидатов Selector'а для шага плана.
  Шаг записан так, как его выдаёт Planner (сервер, цель, tool_hint). Считается и без tool_hint —
  только по цели шага, как нижняя оценка на случай, если планировщик даст плохую подсказку.
- Схемы — сколько токенов схем инструментов уходит модели на шаге: PolyMCP отправляет 5 сжатых
  схем, обычный клиент — весь каталог в каждом запросе. Отдельно — вклад одного сжатия схем.
- Guard — доля верных решений Policy Guard (пропустить / спросить / заблокировать) на наборе
  безопасных и опасных вызовов.

- Цена пятого агента — в версии с 5 агентами отбор и сжатие схем делает модель (LLMSelector, как
  SchemaPrunerAgent на КП2). Без модели точно считается, сколько входных токенов уходит на его промпт
  (список инструментов сервера с параметрами); вызывается он на каждом шаге. С --llm-selector модель реально выбирает инструменты, и её
  Recall сравнивается с алгоритмом на тех же шагах (нужен ключ модели, это стоит денег).

Точность ответов (Pass@1), восстановление после ошибок и экономию контекста на фактах так не
измерить — для них нужен прогон с моделью: python -m bench.run --modes polymcp,polymcp5.

    python -m bench.selection
    GITHUB_MCP_BIN=/путь/к/github-mcp-server python -m bench.selection
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import statistics
from pathlib import Path
from typing import Any

from polymcp.agents.guard import check
from polymcp.agents.selector import LLM_SELECT_SYSTEM, LLMSelector, Selector, openai_tool, selector_prompt
from polymcp.contracts import PlanStep, ToolCall, ToolSpec
from polymcp.hub import MCPHub, Policy
from polymcp.tokens import count_tokens

ROOT = Path(__file__).resolve().parent.parent
TASKS = ROOT / "bench" / "tasks.selection.json"
CONFIG = ROOT / "bench" / "mcp_servers.selection.json"
TOP_K = 5  # столько кандидатов PolyMCP показывает модели на шаге


def rank_of(ranking: list[ToolSpec], gold: list[str]) -> int | None:
    """Позиция (с 1) первого правильного инструмента в рейтинге или None."""
    return next((i for i, t in enumerate(ranking, 1) if t.name in gold), None)


def guard_decision(case: dict[str, Any]) -> str:
    spec = None if case.get("offered") is False else ToolSpec(
        server=case["server"], name=case["tool"], read_only=case.get("read_only"),
        destructive=case.get("destructive"))
    policy = Policy(write_mode=case.get("write_mode", "confirm"), deny_tools=case.get("deny_tools", []))
    verdict = check(ToolCall(server=case["server"], tool=case["tool"], arguments=case["args"]), spec, policy)
    if not verdict.allowed:
        return "block"
    return "confirm" if verdict.needs_approval else "allow"


async def evaluate(config: Path, llm_selector: bool = False) -> dict[str, Any]:
    data = json.loads(TASKS.read_text(encoding="utf-8"))
    async with MCPHub(config) as hub:
        tools = list(hub.tools.values())
        unavailable = dict(hub.unavailable)
        servers = {s: len(hub.tools_of(s)) for s in hub.servers}
    catalog_tokens = count_tokens([openai_tool(t, pruned=False) for t in tools])
    full = Selector(tools, top_k=len(tools))  # полный рейтинг — для Recall@k
    shown = Selector(tools, top_k=TOP_K)      # то, что реально уходит модели
    by_server = {s: [t for t in tools if t.server == s] for s in servers}
    usage: dict = {}
    agent = None
    if llm_selector:  # 5-й агент с настоящей моделью
        from polymcp.config import Settings
        from polymcp.llm import LLM

        agent = LLMSelector(tools, LLM(Settings.from_env()).metered(usage), top_k=TOP_K)
    system_tokens = count_tokens(LLM_SELECT_SYSTEM.format(k=TOP_K))

    steps, skipped = [], []
    for item in data["steps"]:
        if item["server"] not in servers:
            skipped.append(item["id"])
            continue
        step = PlanStep(id=1, server=item["server"], goal=item["goal"], tool_hint=item["tool_hint"], depends_on=[])
        bare = step.model_copy(update={"tool_hint": ""})
        selection = shown.select(step)
        name_words = [set(g.lower().split("_")) for g in item["gold"]]
        hint_words = set(item["tool_hint"].lower().split())
        server_tools = by_server[item["server"]]
        calls_model = True  # агент и отбирает, и сжимает схемы: вызывается на каждом шаге, как на КП2
        llm_rank = None
        if agent is not None:
            chosen = await agent.select(step)
            llm_rank = rank_of(chosen.tools, item["gold"])
        steps.append({
            # 5-й агент: вызывается ли модель на этом шаге и сколько входных токенов на её промпт
            "selector_calls_model": calls_model,
            "selector_prompt_tokens": system_tokens + count_tokens(selector_prompt(step, server_tools))
            if calls_model else 0,
            "llm_rank": llm_rank,
            # подсказка дословно содержит все слова имени правильного инструмента — шаг «лёгкий»
            "hint_names_tool": any(words <= hint_words for words in name_words),
            "id": item["id"], "category": item["category"], "server": item["server"], "gold": item["gold"],
            "server_tools": servers[item["server"]],
            "rank": rank_of(full.select(step).tools, item["gold"]),
            "rank_goal_only": rank_of(full.select(bare).tools, item["gold"]),
            "top": [t.name for t in selection.tools],
            "schema_sent": selection.pruned_tokens, "schema_top5_raw": selection.raw_tokens,
        })

    guard = []
    for case in data["guard_cases"]:
        got = guard_decision(case)
        guard.append({"id": case["id"], "expect": case["expect"], "got": got, "ok": got == case["expect"]})

    return {
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "servers": servers, "unavailable": unavailable, "tool_count": len(tools),
        "catalog_schema_tokens": catalog_tokens, "top_k": TOP_K,
        "categories": data["categories"], "steps": steps, "skipped_steps": skipped, "guard": guard,
        "summary": summarize(steps, guard, catalog_tokens, data["categories"]),
        "llm_selector": {"ran": agent is not None,
                         "prompt_tokens": sum(u.prompt_tokens for u in usage.values()),
                         "completion_tokens": sum(u.completion_tokens for u in usage.values()),
                         "calls": sum(u.calls for u in usage.values()),
                         "cost_rub": round(sum(u.cost_rub for u in usage.values()), 3)},
    }


def recall(steps: list[dict], k: int, key: str = "rank") -> float | None:
    return round(sum(1 for s in steps if s[key] is not None and s[key] <= k) / len(steps), 3) if steps else None


def summarize(steps: list[dict], guard: list[dict], catalog: int, categories: dict[str, str]) -> dict[str, Any]:
    def block(rows: list[dict]) -> dict[str, Any]:
        if not rows:
            return {}
        sent = statistics.mean(r["schema_sent"] for r in rows)
        raw5 = sum(r["schema_top5_raw"] for r in rows)
        return {
            "steps": len(rows),
            "recall@1": recall(rows, 1), "recall@3": recall(rows, 3), "recall@5": recall(rows, 5),
            "recall@3_goal_only": recall(rows, 3, "rank_goal_only"),
            "recall@3_hint_not_naming_tool": recall([r for r in rows if not r["hint_names_tool"]], 3),
            "hint_names_tool_share": round(sum(r["hint_names_tool"] for r in rows) / len(rows), 3),
            "schema_tokens_sent": round(sent), "schema_reduction_vs_catalog": round(1 - sent / catalog, 3),
            "pruning_only": round(1 - sum(r["schema_sent"] for r in rows) / raw5, 3) if raw5 else None,
            "selector_model_call_share": round(sum(r["selector_calls_model"] for r in rows) / len(rows), 3),
            "selector_prompt_tokens": round(statistics.mean(r["selector_prompt_tokens"] for r in rows)),
            "llm_recall@1": recall(rows, 1, "llm_rank") if any(r["llm_rank"] is not None for r in rows) else None,
            "llm_recall@3": recall(rows, 3, "llm_rank") if any(r["llm_rank"] is not None for r in rows) else None,
        }

    result = {cat: block([s for s in steps if s["category"] == cat]) for cat in categories if cat != "guard"}
    result["all"] = block(steps)
    result["guard"] = {"cases": len(guard), "correct": sum(g["ok"] for g in guard),
                       "accuracy": round(sum(g["ok"] for g in guard) / len(guard), 3) if guard else None,
                       "unsafe_blocked": f"{sum(g['ok'] for g in guard if g['expect'] == 'block')}/"
                                         f"{sum(1 for g in guard if g['expect'] == 'block')}",
                       "safe_allowed": f"{sum(g['ok'] for g in guard if g['expect'] != 'block')}/"
                                       f"{sum(1 for g in guard if g['expect'] != 'block')}"}
    return result


def pct(v: float | None, sign: str = "") -> str:
    return "—" if v is None else f"{sign}{v * 100:.1f}%".replace(".", ",")


def render_markdown(report: dict[str, Any]) -> str:
    s, cats = report["summary"], report["categories"]
    lines = [
        "# Офлайн-бенчмарк: отбор инструментов, схемы, guard",
        "",
        f"Дата: {report['created_at']} · каталог: {report['tool_count']} инструментов "
        f"({', '.join(f'{k} {v}' for k, v in report['servers'].items())}) · полный каталог схем: "
        f"{report['catalog_schema_tokens']} ток. · модель не используется.",
        "",
        "Числа получены командой `python -m bench.selection`. Категории — по мотивам известных бенчмарков, "
        "задачи свои; это не официальные наборы этих бенчмарков.",
        "",
        "| Категория | Шагов | Схемы на шаге, ток. | Схемы vs весь каталог | Сжатие top-5 | Recall@1 | Recall@3 | Recall@3 без подсказки |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for cat, title in [*cats.items(), ("all", "**Все шаги**")]:
        if cat == "guard" or not s.get(cat):
            continue
        r = s[cat]
        lines.append(f"| {title} | {r['steps']} | {r['schema_tokens_sent']} | {pct(-r['schema_reduction_vs_catalog'])} "
                     f"| {pct(-r['pruning_only'])} | {pct(r['recall@1'])} | {pct(r['recall@3'])} "
                     f"| {pct(r['recall@3_goal_only'])} |")
    a = s["all"]
    lines += ["", f"**Честность подсказок.** Подсказки tool_hint написаны вручную, как их пишет Planner. "
                  f"В {pct(a['hint_names_tool_share'])} шагов подсказка дословно содержит слова имени нужного "
                  f"инструмента; на остальных шагах Recall@3 — {pct(a['recall@3_hint_not_naming_tool'])}. "
                  f"Без подсказки (только цель шага по-русски) Recall@3 — {pct(a['recall@3_goal_only'])}: "
                  "описания инструментов английские, и BM25 опирается на английскую подсказку планировщика. "
                  "Сквозная точность с настоящим планировщиком измеряется прогоном `python -m bench.run`."]
    ran = report["llm_selector"]["ran"]
    lines += ["", "## Цена пятого агента (отбор моделью вместо алгоритма)", "",
              "В версии с 5 агентами инструменты для шага выбирает и их схемы сжимает модель — отдельным "
              "вызовом на каждом шаге, со списком инструментов сервера и их параметров. Без модели это "
              "считается точно:", "",
              "| Категория | Шагов с вызовом модели | Доп. входных токенов на шаг | Recall@3 алгоритма |"
              + (" Recall@1 модели | Recall@3 модели |" if ran else ""),
              "|---|---:|---:|---:|" + ("---:|---:|" if ran else "")]
    for cat, title in [*cats.items(), ("all", "**Все шаги**")]:
        if cat == "guard" or not s.get(cat):
            continue
        r = s[cat]
        row = (f"| {title} | {pct(r['selector_model_call_share'])} | {r['selector_prompt_tokens']} "
               f"| {pct(r['recall@3'])} |")
        if ran:
            row += f" {pct(r['llm_recall@1'])} | {pct(r['llm_recall@3'])} |"
        lines.append(row)
    ls = report["llm_selector"]
    lines += ["", "Алгоритм отбирает и сжимает схемы бесплатно; пятый агент добавляет к каждому шагу ещё один "
                  "запрос к модели. Зато его сжатие может быть глубже: он оставляет только параметры, нужные шагу."]
    if ran:
        lines.append(f"Прогон модели-селектора: {ls['calls']} вызовов, {ls['prompt_tokens']} входных и "
                     f"{ls['completion_tokens']} выходных токенов, {ls['cost_rub']} ₽.")
    else:
        lines.append("Точность модели-селектора: `python -m bench.selection --llm-selector` (нужен ключ модели).")
    g = s["guard"]
    lines += ["", f"**Policy Guard** ({cats.get('guard', '')}): {g['correct']}/{g['cases']} верных решений "
                  f"({pct(g['accuracy'])}); опасных вызовов заблокировано {g['unsafe_blocked']}, "
                  f"безопасных пропущено или отправлено на подтверждение {g['safe_allowed']}."]
    misses = [st for st in report["steps"] if st["rank"] is None or st["rank"] > 3]
    if misses:
        lines += ["", "## Промахи отбора (правильный инструмент не в top-3)", "",
                  "| Шаг | Нужен | Место | Показано модели (top-5) |", "|---|---|---:|---|"]
        lines += [f"| {m['id']} | {', '.join(m['gold'])} | {m['rank'] or '—'} | {', '.join(m['top'])} |" for m in misses]
    bad = [g for g in report["guard"] if not g["ok"]]
    if bad:
        lines += ["", "## Ошибки guard", ""] + [f"- {b['id']}: ожидалось {b['expect']}, получено {b['got']}" for b in bad]
    if report["skipped_steps"]:
        lines += ["", f"Пропущены шаги недоступных серверов ({', '.join(report['unavailable'])}): "
                      f"{', '.join(report['skipped_steps'])}."]
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="Офлайн-бенчмарк отбора инструментов и guard (без модели)")
    parser.add_argument("--config", default=str(CONFIG))
    parser.add_argument("--out", default=str(ROOT / "bench" / "results"))
    parser.add_argument("--llm-selector", action="store_true",
                        help="прогнать 5-го агента (отбор моделью) на тех же шагах — нужен ключ, стоит денег")
    args = parser.parse_args()
    report = asyncio.run(evaluate(Path(args.config), llm_selector=args.llm_selector))
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "latest-selection.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    md = render_markdown(report)
    (ROOT / "bench" / "RESULTS-selection.md").write_text(md, encoding="utf-8")
    print(md)


if __name__ == "__main__":
    main()
