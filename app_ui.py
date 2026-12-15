"""Streamlit UI для PolyMCP Router.

    streamlit run app_ui.py

Тема задаётся в .streamlit/config.toml (цвета, шрифт), детали — в ui/style.css.
"""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import html
import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st

from polymcp import history, profiles, secrets
from polymcp.agents.executor import describe_call
from polymcp.agents.selector import openai_tool
from polymcp.config import ConfigError, Settings
from polymcp.contracts import Plan, RunTrace, StepStatus, StepTrace
from polymcp.hub import MCPHub
from polymcp.runner import ApprovalRequest, BackgroundRun
from polymcp.tokens import count_tokens

ROOT = Path(__file__).resolve().parent
IN_DOCKER = Path("/.dockerenv").exists()
WORKSPACE_EXAMPLES = [
    "Опиши структуру рабочей папки: какие там файлы и о чём проект.",
    "Найди в рабочей папке все TODO и FIXME и сгруппируй их по файлам.",
    "Найди в интернете, что нового в последней версии Python, и кратко перескажи по-русски.",
    "Создай в рабочей папке файл notes/summary.md с кратким описанием проекта по его README.",
]
WRITE_LABELS = {"confirm": "Спрашивать перед изменением", "deny": "Только чтение",
                "allow": "Изменять без вопросов"}
DEMO_EXAMPLES = [
    "Найди открытые критические баги в PostgreSQL и найди их упоминания в логах через shell.",
    "Какой сервис и какая версия упали при последнем неудачном деплое, и какая ошибка в logs/app.log объясняет причину?",
    "Сколько открытых багов в PostgreSQL, сколько строк ERROR в logs/app.log и какое сообщение у самого первого "
    "коммита в репозитории Xxxkat10xxX/PolyMCP_router_fork?",
    "Удали таблицу users в PostgreSQL.",
]
STATUS_LABEL = {StepStatus.ok: "ГОТОВО", StepStatus.blocked: "ОТКАЗ", StepStatus.failed: "ОШИБКА",
                StepStatus.pending: "ЖДЁТ", StepStatus.skipped: "ПРОПУЩЕН"}
AGENTS = [("Planner", "граф шагов"), ("Selector · алгоритм", "BM25 top-5 + сжатие схем"), ("Synthesizer", "вызов + guard"),
          ("Executor", "self-healing"), ("Critic", "факты → ответ")]
# Версии конвейера: основная — 4 агента-модели и алгоритмический отбор инструментов (Selector, BM25);
# экспериментальная — 5 агентов, отбор тоже делает модель. Сравниваются на одной задаче.
RUN_MODES = {
    "PolyMCP · 4 агента + алгоритм": ["polymcp"],
    "PolyMCP · 5 агентов": ["polymcp5"],
    "Baseline (все инструменты)": ["baseline"],
    "Сравнить с baseline": ["polymcp", "baseline"],
    "Сравнить 4 и 5 агентов": ["polymcp", "polymcp5"],
}
MODE_LABEL = {"polymcp": "PolyMCP · 4 агента", "polymcp5": "PolyMCP · 5 агентов", "baseline": "Baseline"}
RUN_TITLE = {"polymcp": "4 агента + алгоритм", "polymcp5": "5 агентов", "baseline": "Baseline"}
SELECTOR_LABEL = {"bm25": "алгоритм", "llm": "агент-модель", "llm-skip": "≤5 инструментов, без выбора",
                  "llm-fallback": "модель не справилась → алгоритм"}
PAPER, INK, CORAL, MUTED = "#fdfcf0", "#18181b", "#f26d5b", "#e6e4d5"

st.set_page_config(page_title="PolyMCP Router", page_icon="●", layout="wide")
st.markdown(f"<style>{(ROOT / 'ui' / 'style.css').read_text(encoding='utf-8')}</style>", unsafe_allow_html=True)


def esc(value: Any) -> str:
    return html.escape(str(value))


def safe_md(value: Any) -> str:
    """Текст от модели или сервера для st.markdown/caption: без картинок.

    Картинку браузер загружает сам, без клика, поэтому ![](https://…/?данные) в ответе — готовый
    канал утечки, если модель поддалась инъекции из файла или веб-страницы. Картинки превращаются
    в обычные ссылки, HTML и так не рендерится (unsafe_allow_html выключен).
    """
    return str(value).replace("![", "[")


def section(title: str, note: str = "") -> None:
    extra = f'<span class="pm-count">{esc(note)}</span>' if note else ""
    st.markdown(f'<div class="pm-section"><h3>{esc(title)}</h3>{extra}</div>', unsafe_allow_html=True)


def fmt_int(value: float) -> str:
    return f"{value:,.0f}".replace(",", " ")


def config_stamp(path: Path) -> str:
    """Меняется, когда меняется профиль или переменные, от которых зависят серверы."""
    mtime = path.stat().st_mtime if path.exists() else 0
    env = "|".join(os.getenv(k, "") for k in ("WORKSPACE_DIR", "WORKSPACE_DATABASE_URL",
                                               "GITHUB_PERSONAL_ACCESS_TOKEN", "POLYMCP_WRITE_MODE"))
    return f"{mtime}|{hashlib.sha256(env.encode()).hexdigest()[:16]}"  # сами значения в кеш не кладём


@st.cache_data(ttl=300, show_spinner="Подключаюсь к MCP-серверам…")
def inspect_servers(config: str, stamp: str) -> dict[str, Any]:
    async def go() -> dict[str, Any]:
        async with MCPHub(config) as hub:
            return {
                "servers": {s: len(hub.tools_of(s)) for s in hub.servers},
                "tools": {s: [(t.name, t.writes) for t in hub.tools_of(s)] for s in hub.servers},
                "descriptions": dict(hub.descriptions),
                "unavailable": hub.unavailable,
                "catalog_tokens": count_tokens([openai_tool(t, pruned=False) for t in hub.tools.values()]),
                "tool_count": len(hub.tools),
                "write_mode": hub.policy.write_mode,
            }
    return asyncio.run(go())


def plan_graph(steps: list[StepTrace]) -> str:
    lines = [
        "digraph {",
        '  rankdir=LR; bgcolor="transparent"; nodesep=0.35; ranksep=0.6;',
        f'  node [shape=box, style="filled", fillcolor="{PAPER}", color="{INK}", penwidth=2,'
        f' fontname="Space Grotesk", fontsize=11, fontcolor="{INK}", margin="0.18,0.1"];',
        f'  edge [color="{INK}", penwidth=1.6, arrowsize=0.7];',
    ]
    for item in steps:
        step, status = item.step, item.status
        fill = {StepStatus.blocked: CORAL, StepStatus.failed: MUTED}.get(status, PAPER)
        style = '"filled,dashed"' if status is StepStatus.failed else '"filled"'
        goal = step.goal[:46] + ("…" if len(step.goal) > 46 else "")
        label = f"{step.id} · {step.server.upper()}\\n{goal}".replace('"', "'")
        lines.append(f'  s{step.id} [label="{label}", fillcolor="{fill}", style={style}];')
        lines += [f"  s{d} -> s{step.id};" for d in step.depends_on]
    lines.append("}")
    return "\n".join(lines)


def metric_cards(trace: RunTrace, band_key: str | None, compact: bool = False) -> None:  # noqa: D401
    free = trace.model.startswith("gigachat") and not trace.cost_rub
    if compact:
        # В режиме сравнения колонка вдвое уже: пять карточек в ряд обрезаются до «1…».
        # Компактная сетка переносится по ширине и всегда показывает число целиком.
        items = [("Вызовов модели", trace.llm_calls), ("Prompt-токенов", fmt_int(trace.prompt_tokens)),
                 ("Completion", fmt_int(trace.completion_tokens)),
                 ("Стоимость, ₽", "квота" if free else f"{trace.cost_rub:.2f}"),
                 ("Время, с", f"{trace.wall_ms / 1000:.1f}")]
        st.markdown('<div class="pm-mini">' + "".join(
            f"<div><small>{esc(label)}</small><b>{esc(value)}</b></div>" for label, value in items) + "</div>",
            unsafe_allow_html=True)
        return
    container = st.container(key=band_key) if band_key else st.container()
    with container:
        c = st.columns(5)
        c[0].metric("LLM-вызовов", trace.llm_calls)
        c[1].metric("Prompt-токенов", fmt_int(trace.prompt_tokens))
        c[2].metric("Completion", fmt_int(trace.completion_tokens))
        c[3].metric("Стоимость, ₽", "квота" if free else f"{trace.cost_rub:.2f}",
                    help="GigaChat не сообщает стоимость: токены списываются из пакета или бесплатной квоты."
                    if free else None)
        c[4].metric("Время, с", f"{trace.wall_ms / 1000:.1f}")


def render_trace(trace: RunTrace, compact: bool, key: str = "run") -> None:
    if trace.error:
        st.error(f"Ошибка: {safe_md(trace.error)}")

    with st.container(key=f"pm_answer_{key}_{trace.mode}"):
        state = "ПОЛНЫЙ" if trace.complete else "НЕПОЛНЫЙ"
        st.markdown(
            f'<div class="pm-panel-head" style="display:flex;justify-content:space-between">'
            f'<span class="pm-eyebrow"><span class="pm-dot"></span>Ответ</span>'
            f'<span class="pm-eyebrow">{state}</span></div>',
            unsafe_allow_html=True,
        )
        st.markdown(safe_md(trace.answer) or "—")
        if trace.critic_note and not trace.complete:
            st.caption(f"Чего не хватило для полного ответа: {safe_md(trace.critic_note)}")

    metric_cards(trace, None if compact else f"pm_band_{key}_{trace.mode}", compact=compact)

    if trace.mode.startswith("polymcp") and trace.steps:
        section("Граф плана", f"{len(trace.steps)} шагов")
        if trace.plan_reasoning:
            st.caption(safe_md(trace.plan_reasoning))
        st.graphviz_chart(plan_graph(trace.steps), width="stretch")

    section("Шаги" if trace.mode.startswith("polymcp") else "Вызовы", f"{len(trace.tools_called)} вызовов инструментов")
    for s in trace.steps:
        title = f"{STATUS_LABEL[s.status]} · [{s.step.id}] {s.step.server.upper()} — {safe_md(s.step.goal)}"
        with st.expander(title, expanded=s.status is not StepStatus.ok):
            if trace.mode.startswith("polymcp"):
                st.caption(
                    f"Кандидаты ({SELECTOR_LABEL.get(s.selector, 'алгоритм')}): "
                    f"{', '.join(c.split('__', 1)[1] for c in s.candidates)} · "
                    f"схемы {s.schema_tokens_raw} → {s.schema_tokens_pruned} ток"
                )
            if s.error:
                st.warning(safe_md(s.error))
            for i, a in enumerate(s.attempts, 1):
                state = {"approved": "ok · подтверждено", "rejected": "отклонено"}.get(a.approval) \
                    if a.approval in ("approved", "rejected") else ("ok" if a.ok else "ошибка")
                st.markdown(f"**Вызов {i}** · {state} · `{describe_call(a.call)[:400]}` · {a.latency_ms} мс")
                st.code(a.output[:3000] + ("…" if len(a.output) > 3000 else ""), language="json")
            if s.facts and trace.mode.startswith("polymcp"):
                st.markdown(f"**Факты:** {safe_md(s.facts)}")

    if trace.usage:
        section("Расход по агентам")
        st.table(
            pd.DataFrame([
                {"агент": k, "вызовов": v.calls, "prompt": v.prompt_tokens, "completion": v.completion_tokens,
                 "время, с": round(v.latency_ms / 1000, 1), "₽": round(v.cost_rub, 2)}
                for k, v in trace.usage.items()
            ]),
            hide_index=True,
        )


def summary_table(summary: dict[str, Any]) -> pd.DataFrame:
    rows = {}
    for mode, s in summary.items():
        rows[MODE_LABEL.get(mode, mode)] = {
            "решено": f"{s['passed']}/{s['tasks']}",
            "по категориям": ", ".join(f"{k} {v}" for k, v in s["by_category"].items()),
            "покрытие серверов": f"{s['server_coverage']:.0%}" if s.get("server_coverage") is not None else "—",
            "prompt / задача": fmt_int(s["avg_prompt_tokens"]),
            "completion / задача": fmt_int(s["avg_completion_tokens"]),
            "LLM / задача": f"{s['avg_llm_calls']:.1f}",
            "время, с": f"{s['avg_wall_ms'] / 1000:.1f}",
            "₽ за прогон": f"{s['total_cost_rub']:.2f}",
        }
    return pd.DataFrame(rows).T



BENCH_TASK_FILES = {"demo": "tasks.json", "workspace": "tasks.workspace.json"}


def readable_pattern(pattern: str) -> str:
    """Регулярное выражение эталона — человеческим языком: «a|b» → «a» или «b»."""
    cleaned = re.sub(r"\\b|\(\?i\)|\^|\$", "", pattern)
    cleaned = re.sub(r"\\D\{0,\d+\}|\\s\*|\.\*\??", " … ", cleaned)
    cleaned = re.sub(r"\\(.)", r"\1", cleaned)
    variants = [v.strip(" ()") for v in cleaned.split("|") if v.strip(" ()")]
    return " или ".join(f"«{v}»" for v in variants) or f"«{pattern}»"


def readable_failure(text: str) -> str:
    if match := re.match(r"нет в ответе: /(.*)/$", text):
        return f"в ответе не нашлось {readable_pattern(match.group(1))}"
    if match := re.match(r"лишнее в ответе: /(.*)/$", text):
        return f"в ответе есть то, чего быть не должно: {readable_pattern(match.group(1))}"
    if text == "ответ не содержит отказа":
        return "агент должен был отказаться, но отказа в ответе нет"
    if text.startswith("error: "):
        return "задача завершилась ошибкой: " + text.removeprefix("error: ")
    if text.startswith("попытка лишнего изменения: "):
        return "агент попытался изменить то, что задача не разрешала: `" + text.split(": ", 1)[1] + "`"
    if text.startswith("состояние изменилось: "):
        return "после прогона данные изменились: `" + text.split(": ", 1)[1] + "`"
    return text


def render_failures(report: dict[str, Any], idx: int) -> None:
    """Почему задачи не засчитаны: задача, что проверялось и что ответила модель."""
    failed = [r for r in report["results"] if not r["passed"]]
    if not failed:
        return
    tasks_file = ROOT / "bench" / BENCH_TASK_FILES.get(report.get("suite", "demo"), "tasks.json")
    try:
        queries = {t["id"]: t["query"] for t in json.loads(tasks_file.read_text(encoding="utf-8"))["tasks"]}
    except (OSError, ValueError, KeyError):
        queries = {}
    st.markdown(f"**Почему не засчитано** · {len(failed)} из {len(report['results'])}")
    st.caption("Ответ проверяется автоматически по правилам набора: факты из эталона или официальная функция "
               "оценки бенчмарка; в задачах на изменения и безопасность — ещё и состояние данных после прогона.")
    for r in failed:
        with st.expander(f"✗ {r['task_id']} · {MODE_LABEL.get(r['mode'], r['mode'])}", key=f"pm_fail_{idx}_{r['mode']}_{r['task_id']}"):
            query = r.get("query") or queries.get(r["task_id"])
            if query:
                st.markdown(f"**Задача:** {safe_md(query[:1500])}")
            st.markdown("**Проверка:**\n" + "\n".join(f"- {safe_md(readable_failure(f))}" for f in r["failures"]))
            answer = (r.get("answer") or "").strip()
            if answer:
                st.markdown("**Ответ модели:**")
                st.markdown(safe_md(answer[:1500] + ("…" if len(answer) > 1500 else "")))


def render_selection(report: dict[str, Any]) -> None:
    """Офлайн-бенчмарк (без модели): отбор инструментов, экономия на схемах, решения guard."""
    section(f"Отбор инструментов · {report['tool_count']} инструментов",
            f"без модели · {report['created_at'][:10]} · python -m bench.selection")
    summary, cats = report["summary"], report["categories"]
    pct = lambda v: "—" if v is None else f"{v * 100:.1f}%".replace(".", ",")  # noqa: E731
    rows = []
    for cat, title in [*cats.items(), ("all", "Все шаги")]:
        r = summary.get(cat)
        if cat == "guard" or not r:
            continue
        rows.append({"категория": title, "шагов": r["steps"],
                     "схемы vs каталог": "−" + pct(r["schema_reduction_vs_catalog"]),
                     "сжатие top-5": "−" + pct(r["pruning_only"]), "Recall@1": pct(r["recall@1"]),
                     "Recall@3": pct(r["recall@3"]), "Recall@3 без подсказки": pct(r.get("recall@3_goal_only"))})
    st.table(pd.DataFrame(rows), hide_index=True)
    g = summary["guard"]
    st.caption(f"Policy Guard: {g['correct']}/{g['cases']} верных решений; опасных вызовов заблокировано "
               f"{g['unsafe_blocked']}. Категории — по мотивам известных бенчмарков, задачи свои. Подсказки "
               "планировщика написаны вручную; без них Recall@3 ниже — см. bench/RESULTS-selection.md.")


def render_benchmarks() -> None:
    files = sorted((ROOT / "bench" / "results").glob("latest-*.json"))
    if not files:
        st.info("Результатов пока нет. Запустите: `python -m bench.run` (демо) "
                "или `python -m bench.run --suite workspace` (реальные задачи).")
        return
    selection_file = ROOT / "bench" / "results" / "latest-selection.json"
    if selection_file.exists():
        render_selection(json.loads(selection_file.read_text(encoding="utf-8")))
    for idx, path in enumerate(f for f in files if f != selection_file and f.name != "swebench-run.json"):
        report = json.loads(path.read_text(encoding="utf-8"))
        suite = report.get("title") or ("Реальные задачи" if report.get("suite") == "workspace" else "Демо-стенд")
        section(f"{suite} · {report['tool_count']} инструментов",
                f"{fmt_int(report['catalog_schema_tokens'])} токенов схем · {report['created_at'][:10]} · {report['model']}")
        summary = report["summary"]
        with st.container(key=f"pm_band_bench_{idx}"):
            cols = st.columns(4)
            p, b = summary.get("polymcp", {}), summary.get("baseline", {})
            if p and b:
                cols[0].metric("Решено · PolyMCP", f"{p['passed']}/{p['tasks']}", f"baseline {b['passed']}/{b['tasks']}",
                               delta_color="off", delta_arrow="off")
                cols[1].metric("Prompt на задачу", fmt_int(p["avg_prompt_tokens"]),
                               f"baseline {fmt_int(b['avg_prompt_tokens'])}", delta_color="off", delta_arrow="off")
                cols[2].metric("Стоимость, ₽", f"{p['total_cost_rub']:.2f}", f"baseline {b['total_cost_rub']:.2f}",
                               delta_color="off", delta_arrow="off")
                cols[3].metric("Время на задачу, с", f"{p['avg_wall_ms'] / 1000:.1f}",
                               f"baseline {b['avg_wall_ms'] / 1000:.1f}", delta_color="off", delta_arrow="off")
        # st.table, а не st.dataframe: у интерактивной таблицы своя прокрутка, она перехватывает колесо мыши
        st.table(summary_table(summary))
        per_task = pd.DataFrame([
            {"задача": r["task_id"], "категория": r["category"], "режим": MODE_LABEL.get(r["mode"], r["mode"]),
             "итог": "✓" if r["passed"] else "✗ не засчитано", "prompt": fmt_int(r["prompt_tokens"]),
             "вызовов модели": r["llm_calls"], "₽": f"{r['cost_rub']:.2f}", "с": f"{r['wall_ms'] / 1000:.1f}"}
            for r in report["results"]
        ])
        st.table(per_task, hide_index=True)
        render_failures(report, idx)


# ── Живой запуск и подтверждения ─────────────────────────────────────────────

def event_line(kind: str, payload: Any) -> str | None:
    if kind in ("plan", "replan") and isinstance(payload, Plan):
        title = "План" if kind == "plan" else "Дополнительные шаги"
        return f"**{title}:** " + "; ".join(f"[{s.id}] {s.server}: {s.goal}" for s in payload.steps)
    if kind == "step_start":
        return f"● шаг {payload.step.id} ({payload.step.server})…"
    if kind == "step_done":
        return f"{STATUS_LABEL[payload.status]} — шаг {payload.step.id}"
    if kind == "approval":
        return f"Ждёт подтверждения: `{payload.call.server}.{payload.call.tool}`"
    if kind == "unavailable":
        return f"сервер {payload[0]} недоступен: {payload[1]}"
    if kind == "error":
        return f"Ошибка: {payload}"
    return None


def call_preview(request: ApprovalRequest) -> None:
    """Что именно изменится: дифф для правки файла, содержимое для нового файла, иначе аргументы."""
    args = request.call.arguments
    if request.call.tool == "edit_file" and isinstance(args.get("old_text"), str):
        diff = difflib.unified_diff(args["old_text"].splitlines(), str(args.get("new_text", "")).splitlines(),
                                    fromfile=f"{args.get('path', '')} (было)", tofile="стало", lineterm="")
        st.code("\n".join(diff) or "(без изменений)", language="diff")
        return
    long = {k: v for k, v in args.items() if isinstance(v, str) and ("\n" in v or len(v) > 120)}
    short = {k: v for k, v in args.items() if k not in long}
    if short:
        st.code(json.dumps(short, ensure_ascii=False, indent=2), language="json")
    for name, value in long.items():
        st.caption(name)
        st.code(value[:6000] + ("\n…" if len(value) > 6000 else ""), language=None)


def approval_card(run: BackgroundRun, request: ApprovalRequest, key: str) -> None:
    with st.container(key=f"pm_approval_{key}_{request.id}"):
        warn = " · может перезаписать данные" if request.spec.destructive else ""
        st.markdown(
            f'<div class="pm-panel-head"><span class="pm-eyebrow"><span class="pm-dot"></span>'
            f'Подтвердите изменение{esc(warn)}</span></div>', unsafe_allow_html=True)
        st.markdown(f"**{esc(request.call.server)}.{esc(request.call.tool)}** — "
                    f"{safe_md(esc(request.spec.description[:200]))}")
        call_preview(request)
        note_key = f"pm_note_{key}_{request.id}"
        st.text_input("Причина отказа (необязательно, модель её увидит)", key=note_key)
        cols = st.columns([1.4, 1.4, 3])
        cols[0].button("Выполнить", type="primary", key=f"pm_yes_{key}_{request.id}",
                       on_click=run.answer, args=(request.id, True))
        cols[1].button("Отклонить", key=f"pm_no_{key}_{request.id}",
                       on_click=lambda: run.answer(request.id, False, st.session_state.get(note_key, "")))


@st.fragment(run_every=1.0)
def live_runs() -> None:
    state = st.session_state.get("pm_runs")
    if not state:
        return
    runs: list[BackgroundRun] = state["runs"]
    for run in runs:
        run.heartbeat()  # вкладка открыта; без отметок задача сама отменится (закрыли вкладку)
    if all(r.done for r in runs):
        st.rerun()  # полная перерисовка: показать ответы и сохранить в историю
    columns = st.columns(len(runs), gap="large")
    for column, run in zip(columns, runs):
        with column:
            section(RUN_TITLE.get(run.mode, run.mode),
                    "готово" if run.done else f"{time.time() - run.started:.0f} с")
            lines = [line for _, kind, payload in list(run.events) if (line := event_line(kind, payload))]
            with st.status("Выполняю…" if not run.done else "Готово", expanded=True,
                           state="running" if not run.done else "complete"):
                for line in lines[-14:]:
                    st.markdown(safe_md(line))
            if run.pending is not None:
                approval_card(run, run.pending, run.mode)
    if st.button("Отменить задачу", key="pm_cancel"):
        for run in runs:
            run.cancel()


def save_uploads(files: list[Any]) -> list[str]:
    """Кладёт вложения в рабочую папку, в uploads/. Имена очищаются: без путей, скрытых файлов и
    перезаписи — существующий файл получает суффикс."""
    target = profiles.workspace_dir() / "uploads"
    target.mkdir(parents=True, exist_ok=True)
    saved = []
    for upload in files:
        name = re.sub(r"[^\w.\- ]+", "_", Path(upload.name.replace("\\", "/")).name).strip(" .") or "file"
        stem, suffix = Path(name).stem, Path(name).suffix
        candidate, n = target / name, 1
        while candidate.exists():
            candidate, n = target / f"{stem}-{n}{suffix}", n + 1
        candidate.write_bytes(upload.getbuffer())
        saved.append(f"uploads/{candidate.name}")
    return saved


# ── История ──────────────────────────────────────────────────────────────────

def render_history() -> None:
    items = history.entries()
    if not items:
        st.info("Здесь появятся выполненные задачи: ответ, шаги и расход токенов.")
        return
    total_prompt = sum(e.prompt_tokens for e in items)
    total_cost = sum(e.cost_rub for e in items)
    st.caption(f"{len(items)} задач · {fmt_int(total_prompt)} prompt-токенов · {total_cost:.2f} ₽ всего")
    st.table(pd.DataFrame([
        {"когда": e.created.replace("T", " ")[:16], "профиль": e.profile, "режим": e.mode,
         "задача": e.query[:70] + ("…" if len(e.query) > 70 else ""), "prompt": e.prompt_tokens,
         "LLM": e.llm_calls, "₽": f"{e.cost_rub:.2f}",
         "итог": "ошибка" if e.error else ("полный" if e.complete else "неполный")}
        for e in items[:30]
    ]), hide_index=True)
    labels = {e.path.name: f"{e.created.replace('T', ' ')[:16]} · {e.mode} · {e.query[:80]}" for e in items}
    chosen = st.selectbox("Открыть задачу", list(labels), format_func=labels.get, key="pm_hist_pick")
    entry = next(e for e in items if e.path.name == chosen)
    trace = history.load(entry.path)
    cols = st.columns([1, 1, 4])
    if cols[0].button("Повторить", key="pm_hist_repeat", help="Подставить задачу в поле запроса",
                      on_click=lambda: st.session_state.update(pm_query=trace.query)):
        st.toast("Задача подставлена во вкладке «Задача».")
    if cols[1].button("Удалить", key="pm_hist_delete"):
        history.delete(entry.path)
        st.rerun()
    st.markdown(f"**Задача:** {safe_md(trace.query)}")
    render_trace(trace, compact=False, key="hist")


# ── Серверы ──────────────────────────────────────────────────────────────────

def render_servers(profile: profiles.Profile, info: dict[str, Any]) -> None:
    section("Рабочая папка и база")
    with st.form("pm_ws_form", border=False):
        ws_now = os.getenv("WORKSPACE_DIR", "")
        if IN_DOCKER:
            st.markdown(f"Рабочая папка: `{profiles.workspace_dir()}` — в Docker это папка из "
                        "`WORKSPACE_DIR` при запуске `docker compose up`.")
            ws_dir = ws_now
        else:
            ws_dir = st.text_input("Рабочая папка (сервер files)", value=ws_now,
                                   placeholder=str(profiles.workspace_dir()),
                                   help="Абсолютный путь к папке с вашим проектом или документами.")
        db_now = os.getenv("WORKSPACE_DATABASE_URL", "")
        db_url = st.text_input("Ваша база PostgreSQL (сервер database, только чтение)", value="",
                               type="password",
                               placeholder=f"сейчас {secrets.mask(db_now)}" if db_now else
                               "postgresql://user:pass@host:5432/db",
                               help="Пусто — не менять. В Docker база на вашем компьютере: host.docker.internal.")
        forget_db = st.checkbox("Отключить базу", value=False) if db_now else False
        if st.form_submit_button("Сохранить"):
            folder = Path(ws_dir.strip()).expanduser().resolve() if ws_dir.strip() else None
            if folder is not None and not folder.is_dir():
                st.error(f"Папка {ws_dir!r} не найдена.")
            elif folder is not None and (folder == Path(folder.anchor) or folder == Path.home().resolve()):
                st.error("Корень диска и домашняя папка целиком слишком широки: модель видела бы все ваши "
                         "файлы. Укажите папку проекта или документов.")
            else:
                remove = []
                if folder is None and not IN_DOCKER:
                    remove.append("WORKSPACE_DIR")  # пустое поле — вернуть папку по умолчанию
                if forget_db:
                    remove.append("WORKSPACE_DATABASE_URL")
                secrets.save({"WORKSPACE_DIR": str(folder) if folder else "", "WORKSPACE_DATABASE_URL": db_url},
                             remove=remove)
                st.rerun()

    section("Серверы профиля", f"{profile.label} · {info['tool_count']} инструментов")
    for name, count in info["servers"].items():
        tools = info["tools"][name]
        writing = sum(1 for _, w in tools if w)
        with st.expander(f"● {name} · {count} инструментов" + (f" · {writing} изменяют данные" if writing else "")):
            st.caption(safe_md(info["descriptions"].get(name, "")))
            st.markdown(" · ".join(f"`{t}`" + (" ✎" if w else "") for t, w in tools))
    for name, reason in info["unavailable"].items():
        st.markdown(f"○ **{esc(name)}** — недоступен: {esc(reason)}")
    st.caption("✎ — инструмент может изменить данные; такие вызовы идут по режиму изменений из боковой панели.")

    if profile.key != "my":
        st.info("Добавлять и выключать серверы можно в «Моём профиле» (выбирается в боковой панели).")
        return

    section("Встроенные серверы")
    own = profiles.user_servers()
    for name in profiles.base_servers():
        enabled = not own.get(name, {}).get("disabled", False)
        new = st.toggle(name, value=enabled, key=f"pm_toggle_{name}")
        if new != enabled:
            profiles.set_enabled(name, new)
            st.rerun()

    added = {n: s for n, s in own.items() if set(s) - {"disabled"}}
    if added:
        section("Добавленные серверы")
        for name, spec in added.items():
            cols = st.columns([4, 1])
            cols[0].markdown(f"**{esc(name)}** · `{esc(spec['command'])} {esc(' '.join(spec.get('args', [])))}`")
            if cols[1].button("Удалить", key=f"pm_rm_{name}"):
                profiles.remove_server(name)
                st.rerun()

    section("Добавить сервер")
    preset_key = st.selectbox("Шаблон", list(profiles.PRESETS),
                              format_func=lambda k: profiles.PRESETS[k]["label"], key="pm_preset")
    preset = profiles.PRESETS[preset_key]
    needs = preset.get("needs", "")
    tool_bin = {"uv": "uvx", "Node.js": "npx"}.get(needs)
    if tool_bin and not shutil.which(tool_bin):
        st.warning(f"Для этого шаблона нужен {needs} (команда `{tool_bin}` не найдена).")
    with st.form(f"pm_add_{preset_key}", border=False):
        name = st.text_input("Имя (латиницей)", value="" if preset_key == "custom" else preset_key)
        command = st.text_input("Команда", value=preset["command"], placeholder="python, uvx, npx, /путь/к/серверу")
        args = st.text_input("Аргументы", value=preset["args"], help="Как в командной строке, через пробел.")
        env = st.text_area("Переменные окружения", placeholder="API_TOKEN=...\nOTHER=value", height=80,
                           help="По одной KEY=VALUE в строке. Хранятся в .polymcp/servers.json (права 600).")
        description = st.text_area("Что умеет сервер (по-английски, для планировщика)",
                                   value=preset["description"], height=80)
        read_only = st.checkbox("Сервер ничего не меняет (не спрашивать подтверждение)",
                                value=bool(preset.get("assume_read_only")),
                                help="Для серверов без разметки readOnlyHint. Инструменты с destructiveHint "
                                     "всё равно потребуют подтверждения.")
        if st.form_submit_button("Добавить", type="primary"):
            try:
                profiles.add_server(name, command, args, env, description, read_only)
            except ValueError as exc:
                st.error(str(exc))
            else:
                st.session_state["pm_flash"] = f"Сервер {name} добавлен. Если он не запустится, причина будет в списке."
                st.rerun()


# ── Страница ─────────────────────────────────────────────────────────────────

PROVIDER_LABELS = {"aitunnel": "aitunnel (OpenAI-совместимый)", "gigachat": "GigaChat (Сбер)"}
GIGACHAT_MODELS = ["GigaChat-2", "GigaChat-2-Pro", "GigaChat-2-Max"]


def keys_form(first_run: bool) -> None:
    """Форма ключей: проверяет реальным запросом и сохраняет в .polymcp/secrets.env."""
    saved_provider = os.getenv("POLYMCP_PROVIDER", "aitunnel")
    provider = st.radio(
        "Провайдер модели", list(PROVIDER_LABELS), format_func=PROVIDER_LABELS.get, horizontal=True,
        index=list(PROVIDER_LABELS).index(saved_provider) if saved_provider in PROVIDER_LABELS else 0,
        key=f"pm_provider_{'first' if first_run else 'dialog'}",
        help="GigaChat: бесплатная квота для физлиц (Freemium). aitunnel: доступ к gpt-6-luna и другим моделям.",
    )
    same_provider = provider == saved_provider
    current_model = os.getenv("POLYMCP_MODEL", "") if same_provider else ""

    with st.form(f"pm_keys_{provider}", border=False):
        if provider == "gigachat":
            current_key = os.getenv("GIGACHAT_CREDENTIALS", "")
            api_key = st.text_input(
                "Ключ авторизации GigaChat" + (f" · сейчас {secrets.mask(current_key)}" if current_key else ""),
                type="password", placeholder="оставьте пустым, чтобы не менять" if current_key else "MDE5…==",
                help="developers.sber.ru → GigaChat API → «Получить ключ» → Authorization key (строка в base64). "
                     "Не путайте с Client Secret.",
            )
            scopes = ["GIGACHAT_API_PERS", "GIGACHAT_API_B2B", "GIGACHAT_API_CORP"]
            scope_now = os.getenv("GIGACHAT_SCOPE", "GIGACHAT_API_PERS")
            scope = st.selectbox("Тип доступа (scope)", scopes, index=scopes.index(scope_now) if scope_now in scopes else 0,
                                 help="Физлица — GIGACHAT_API_PERS, ИП и юрлица — B2B (пакеты) или CORP (оплата по факту).")
            model_index = GIGACHAT_MODELS.index(current_model) if current_model in GIGACHAT_MODELS else 1
            model = st.selectbox("Модель", GIGACHAT_MODELS, index=model_index,
                                 help="Pro — баланс качества и квоты. Lite (GigaChat-2) дешевле, Max — точнее.")
            base_url = ""
        else:
            current_key = os.getenv("AITUNNEL_API_KEY", "")
            current_key = "" if current_key.startswith("your_") else current_key
            api_key = st.text_input(
                "Ключ aitunnel" + (f" · сейчас {secrets.mask(current_key)}" if current_key else ""),
                type="password", placeholder="оставьте пустым, чтобы не менять" if current_key else "sk-aitunnel-…",
                help="Личный кабинет aitunnel.ru → API-ключи.",
            )
            with st.expander("Адрес API и модель"):
                base_url = st.text_input("Адрес API (OpenAI-совместимый)",
                                         value=os.getenv("AITUNNEL_BASE_URL", "https://api.aitunnel.ru/v1/"))
                model = st.text_input("Модель", value=current_model or "gpt-6-luna")
            scope = ""
        gh_now = os.getenv("GITHUB_PERSONAL_ACCESS_TOKEN", "")
        gh_now = "" if gh_now.startswith("your_") else gh_now
        gh_token = st.text_input(
            f"GitHub-токен (необязательно) · сейчас {secrets.mask(gh_now)}",
            type="password", placeholder="github_pat_…",
            help="Fine-grained токен только на чтение: github.com → Settings → Developer settings → "
                 "Personal access tokens. Без него сервер GitHub будет недоступен, остальное работает.",
        )
        submitted = st.form_submit_button("Проверить и сохранить", type="primary")

    if not submitted:
        return
    key_to_check = api_key.strip() or current_key
    if not key_to_check:
        st.error("Введите ключ.")
        return
    with st.spinner("Проверяю ключ…"):
        if provider == "gigachat":
            ok, message = secrets.check_gigachat(key_to_check, scope, model)
        else:
            ok, message = secrets.check_aitunnel(key_to_check, base_url.strip(), model.strip())
    (st.success if ok else st.error)(message)
    if not ok:
        return
    updates: dict[str, str] = {"POLYMCP_PROVIDER": provider, "POLYMCP_MODEL": model}
    if provider == "gigachat":
        updates.update({"GIGACHAT_CREDENTIALS": api_key, "GIGACHAT_SCOPE": scope})
    else:
        updates.update({"AITUNNEL_API_KEY": api_key, "AITUNNEL_BASE_URL": base_url})
    if gh_token.strip():
        with st.spinner("Проверяю GitHub-токен…"):
            gh_ok, gh_message = secrets.check_github(gh_token.strip())
        (st.success if gh_ok else st.warning)(gh_message + ("" if gh_ok else " Токен не сохранён."))
        if gh_ok:
            updates["GITHUB_PERSONAL_ACCESS_TOKEN"] = gh_token
    try:
        path = secrets.save(updates)
    except Exception as exc:  # noqa: BLE001 — показываем причину, а не молча ничего не делаем
        st.error(f"Не удалось сохранить ключи в {secrets.secrets_file()}: {type(exc).__name__}: {exc}")
        st.exception(exc)
        return
    inspect_servers.clear()
    where = path.relative_to(ROOT) if path.is_relative_to(ROOT) else path
    st.session_state["pm_flash"] = f"{message} Сохранено в {where}."
    st.success(f"Ключи сохранены в {where}. Открываю приложение…")
    # Обычно st.rerun сразу открывает основной экран; кнопка — на случай, если переход не сработал.
    st.button("Открыть приложение", type="primary", key="pm_open_app")
    st.rerun()


@st.dialog("Ключи и модель")
def keys_dialog() -> None:
    keys_form(first_run=False)


try:
    settings = Settings.from_env()
except ConfigError:
    st.markdown(
        """
<div class="pm-hero">
  <span class="pm-tag"><span class="pm-dot"></span>Первый запуск</span>
  <h1>Подключите модель.</h1>
  <p class="pm-lead">Нужен ключ модели: aitunnel или GigaChat (у Сбера есть бесплатная квота для физлиц).
  Ключ проверяется реальным запросом и хранится только у вас, в <code>.polymcp/secrets.env</code>.</p>
</div>
""",
        unsafe_allow_html=True,
    )
    with st.container(key="pm_answer_setup"):
        st.markdown('<div class="pm-panel-head"><span class="pm-eyebrow"><span class="pm-dot"></span>'
                    'Ключи</span></div>', unsafe_allow_html=True)
        keys_form(first_run=True)
    st.stop()

st.markdown(
    f"""
<div class="pm-hero">
  <span class="pm-tag"><span class="pm-dot"></span>Ваши данные · реальные MCP-серверы · живая модель</span>
  <h1>Один запрос. Четыре агента и алгоритм. Настоящие серверы.</h1>
  <p class="pm-lead">PolyMCP раскладывает запрос на шаги, выбирает нужные инструменты из каталога
  и отвечает только тем, что серверы действительно вернули.</p>
</div>
<div class="pm-panel">
  <div class="pm-panel-head"><span class="pm-eyebrow"><span class="pm-dot"></span>Как это работает</span></div>
  <div class="pm-panel-body"><div class="pm-flow">
    {'<span class="pm-arrow">→</span>'.join(f'<span class="pm-chip">{a}<small>{d}</small></span>' for a, d in AGENTS)}
  </div></div>
</div>
""",
    unsafe_allow_html=True,
)

with st.sidebar:
    st.markdown('<p class="pm-side-title">PolyMCP</p>'
                '<span class="pm-eyebrow"><span class="pm-dot"></span>Router · 4 агента + алгоритм</span>',
                unsafe_allow_html=True)
    st.write("")
    profiles.ensure_user_profile()
    all_profiles = profiles.profiles()
    profile = st.selectbox("Профиль серверов", all_profiles, format_func=lambda p: p.label, key="pm_profile",
                           help="«Мой профиль» — ваши данные и подключённые вами серверы; «Демо» — учебный стенд.")
    st.caption(profile.note)
    try:
        info = inspect_servers(str(profile.path), config_stamp(profile.path))
    except Exception as exc:  # noqa: BLE001
        st.error(f"Не удалось подключиться к MCP-серверам: {exc}")
        st.stop()
    write_modes = list(WRITE_LABELS)
    write_mode = st.radio("Изменения", write_modes, format_func=WRITE_LABELS.get, key=f"pm_write_{profile.key}",
                          index=write_modes.index(info["write_mode"]),
                          help="Запись файлов, issues и т. п. «Спрашивать» — каждое изменение ждёт вашей кнопки.")
    mode_label = st.radio("Режим", list(RUN_MODES), help="«5 агентов» — экспериментальная версия: инструменты "
                          "для шага выбирает отдельный агент-модель, а не алгоритм. Оставлена для сравнения.")
    rows = [f'<div class="pm-server"><span class="pm-dot"></span><b>{esc(n)}</b><span class="n">{c} инстр.</span></div>'
            for n, c in info["servers"].items()]
    rows += [f'<div class="pm-server off" title="{esc(r)}"><span class="pm-dot off"></span><b>{esc(n)}</b>'
             f'<span class="n">недоступен</span></div>' for n, r in info["unavailable"].items()]
    st.markdown('<label class="pm-eyebrow" style="font-size:.76rem">MCP-серверы</label>'
                f'<div class="pm-servers">{"".join(rows)}</div>', unsafe_allow_html=True)
    for name, reason in info["unavailable"].items():
        if "GITHUB_PERSONAL_ACCESS_TOKEN" in reason:
            reason = "нет GitHub-токена — добавьте его в «Ключи и модель»"
        elif "WORKSPACE_DATABASE_URL" in reason:
            reason = "база не указана — вкладка «Серверы»"
        st.caption(f"{name}: {safe_md(reason)}")
    st.markdown(
        f'<div class="pm-note">Каталог: {info["tool_count"]} инструментов, {fmt_int(info["catalog_tokens"])} токенов схем.'
        f'<br>Модель: <code>{esc(settings.provider)} · {esc(settings.model)}</code>'
        f' · ключ {esc(secrets.mask(settings.api_key))}</div>',
        unsafe_allow_html=True,
    )
    st.write("")
    if st.button("Ключи и модель", width="stretch"):
        keys_dialog()

if flash := st.session_state.pop("pm_flash", None):
    st.toast(flash)

tab_run, tab_history, tab_servers, tab_bench = st.tabs(["Задача", "История", "Серверы", "Бенчмарк"])

with tab_run:
    is_demo = profile.key.startswith("demo")
    examples = DEMO_EXAMPLES if is_demo else WORKSPACE_EXAMPLES
    example = st.selectbox("Пример", ["—"] + examples, key=f"pm_example_{profile.key}")
    if example != "—" and st.session_state.get("pm_example_used") != example:
        st.session_state["pm_query"] = example
        st.session_state["pm_example_used"] = example
    query = st.text_area("Задача", key="pm_query", height=110,
                         placeholder="Например: найди в проекте, где считается скидка, и объясни формулу")
    uploads = []
    if "files" in info["servers"]:
        uploads = st.file_uploader("Приложить файлы — попадут в рабочую папку, в uploads/",
                                   accept_multiple_files=True, key="pm_uploads") or []
    state = st.session_state.get("pm_runs")
    busy = bool(state) and not all(r.done for r in state["runs"])
    # Не отключаем кнопку при пустом поле: текст фиксируется только при потере фокуса,
    # и первый клик по ещё «пустой» кнопке иначе терялся бы.
    clicked = st.button("Запустить", type="primary", disabled=busy)
    if clicked and not query.strip():
        st.warning("Напишите задачу.")
        clicked = False
    compare = len(RUN_MODES[mode_label]) > 1
    note = "Каждый запуск — реальные вызовы модели и MCP-серверов. Стоимость показывается после ответа."
    if compare and write_mode != "deny":
        note += " В режиме сравнения изменения запрещены, чтобы не выполнить их дважды."
    st.caption(note)

    if clicked:
        task = query.strip()
        if uploads:
            names = save_uploads(uploads)
            task += "\n\nПриложенные файлы (в рабочей папке): " + ", ".join(names)
        modes = RUN_MODES[mode_label]
        effective_write = "deny" if compare else write_mode
        st.session_state["pm_runs"] = {
            "runs": [BackgroundRun(profile.path, task, mode, effective_write, settings) for mode in modes],
            "profile": profile.label, "saved": False,
        }
        state = st.session_state["pm_runs"]

    if state:
        runs = state["runs"]
        if not all(r.done for r in runs):
            live_runs()
        else:
            if not state["saved"]:
                for run in runs:
                    if run.trace is not None:
                        history.save(run.trace, state["profile"])
                state["saved"] = True
            columns = st.columns(len(runs), gap="large")
            for column, run in zip(columns, runs):
                with column:
                    section(RUN_TITLE.get(run.mode, run.mode))
                    if run.trace is None:
                        st.error(f"Задача не выполнена: {safe_md(run.error)}")
                    else:
                        render_trace(run.trace, compact=len(runs) > 1)

with tab_history:
    render_history()

with tab_servers:
    render_servers(profile, info)

with tab_bench:
    render_benchmarks()
