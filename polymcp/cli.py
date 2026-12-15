"""CLI PolyMCP Router.

    python -m polymcp "запрос"                  один запрос (демо-профиль mcp_servers.json)
    python -m polymcp -w "запрос"               профиль workspace: ваши файлы, база, GitHub, веб
    python -m polymcp -w                        интерактивный режим: задача за задачей
    python -m polymcp -w -f task.md             задача из файла ("-" — из stdin)

Изменяющие вызовы (запись файлов, issues и т. п.) в режиме confirm показываются перед
выполнением и ждут ответа y/n. --yes подтверждает всё сам, --write-mode deny запрещает запись.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from .agents.executor import describe_call
from .baseline import run_baseline
from .config import ConfigError, Settings
from .contracts import Approval, RunTrace, ToolCall, ToolSpec
from .hub import WRITE_MODES, MCPHub
from .llm import LLM
from .pipeline import Router

WORKSPACE_CONFIG = "mcp_servers.workspace.json"
PREVIEW_CHARS = 1500


def print_trace(trace: RunTrace, verbose: bool = True) -> None:
    if verbose:
        print(f"\n=== {trace.mode} | model={trace.model} | {trace.wall_ms} ms ===")
        if trace.plan_reasoning:
            print(f"План: {trace.plan_reasoning}")
        for s in trace.steps:
            deps = f" <- {s.step.depends_on}" if s.step.depends_on else ""
            print(f"\n[{s.step.id}] {s.status.value.upper()} ({s.step.server}){deps} {s.step.goal}")
            if s.candidates and trace.mode.startswith("polymcp"):
                print(f"    кандидаты ({s.selector or 'bm25'}): {', '.join(c.split('__', 1)[1] for c in s.candidates)} "
                      f"| схемы {s.schema_tokens_raw} -> {s.schema_tokens_pruned} ток")
            for i, a in enumerate(s.attempts, 1):
                status = "OK" if a.ok else ("ОТКЛОНЕНО" if a.approval == "rejected" else "ERR")
                mark = " [подтверждено]" if a.approval == "approved" else ""
                print(f"    попытка {i}: {describe_call(a.call)[:300]} -> {status}{mark} ({a.latency_ms} ms)")
                if not a.ok:
                    print(f"        {a.output[:200]}")
            if s.facts:
                print(f"    факты: {s.facts[:400]}")
    if trace.error:
        print(f"\nОШИБКА: {trace.error}")
    print(f"\nОтвет ({'полный' if trace.complete else 'неполный'}):\n{trace.answer}")
    usage = ", ".join(f"{k}: {v.calls}x/{v.prompt_tokens}+{v.completion_tokens}" for k, v in trace.usage.items())
    cost = f", {trace.cost_rub:.2f} ₽" if trace.cost_rub else ""
    print(f"\nLLM: {trace.llm_calls} вызовов, prompt {trace.prompt_tokens} + completion {trace.completion_tokens} ток"
          f"{cost}" + (f" [{usage}]" if verbose else ""))


def format_call(call: ToolCall, spec: ToolSpec) -> str:
    """Вызов в читаемом виде: длинные текстовые аргументы (содержимое файлов) — отдельными блоками."""
    short, long = {}, {}
    for key, value in call.arguments.items():
        (long if isinstance(value, str) and ("\n" in value or len(value) > 120) else short)[key] = value
    lines = [f"{call.server}.{call.tool}({json.dumps(short, ensure_ascii=False)})"]
    if spec.destructive:
        lines[0] += "  ⚠ может перезаписать или удалить данные"
    for key, value in long.items():
        body = value if len(value) <= PREVIEW_CHARS else value[:PREVIEW_CHARS] + f"\n… (+{len(value) - PREVIEW_CHARS} симв.)"
        lines.append(f"  {key}:\n" + "\n".join(f"    │ {line}" for line in body.splitlines()))
    return "\n".join(lines)


def terminal_approver(auto_yes: bool):
    lock = asyncio.Lock()  # параллельные шаги спрашивают по очереди

    async def approve(call: ToolCall, spec: ToolSpec) -> Approval:
        async with lock:
            print(f"\n── Изменение ──\n{format_call(call, spec)}", file=sys.stderr)
            if auto_yes:
                print("Подтверждено автоматически (--yes)", file=sys.stderr)
                return Approval(approved=True)
            if not sys.stdin.isatty():
                return Approval(approved=False, note="нет терминала для подтверждения (используйте --yes)")
            answer = (await asyncio.to_thread(input, "Выполнить? [y/N, или причина отказа]: ")).strip()
            if answer.lower() in ("y", "yes", "д", "да"):
                return Approval(approved=True)
            note = "" if answer.lower() in ("", "n", "no", "н", "нет") else answer
            return Approval(approved=False, note=note)

    return approve


async def run_one(hub: MCPHub, llm: LLM, query: str, args: argparse.Namespace) -> RunTrace:
    approver = terminal_approver(args.yes)
    if args.baseline:
        return await run_baseline(hub, llm, query, approver=approver)
    selector = {4: "bm25", 5: "llm"}.get(args.agents) if args.agents else None
    return await Router(hub, llm, approver=approver, selector_mode=selector).run(query)


def show(trace: RunTrace, args: argparse.Namespace) -> None:
    if args.json:
        print(trace.model_dump_json(indent=2))
    else:
        print_trace(trace, verbose=not args.quiet)


async def main_async(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    llm = LLM(settings)
    config = args.config or (WORKSPACE_CONFIG if args.workspace else settings.servers_config)
    query = args.query
    if args.file:
        query = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
    async with MCPHub(config, write_mode=args.write_mode) as hub:
        for name, reason in hub.unavailable.items():
            print(f"[!] сервер {name} недоступен: {reason}", file=sys.stderr)
        print(f"[i] серверы: {', '.join(hub.servers)} | инструментов: {len(hub.tools)} "
              f"| запись: {hub.policy.write_mode}", file=sys.stderr)
        if query:
            trace = await run_one(hub, llm, query.strip(), args)
            show(trace, args)
            return 1 if trace.error else 0

        print("Интерактивный режим. Пустая строка или Ctrl+D — выход.", file=sys.stderr)
        while True:
            try:
                line = (await asyncio.to_thread(input, "\nзадача> ")).strip()
            except (EOFError, KeyboardInterrupt):
                return 0
            if not line:
                return 0
            show(await run_one(hub, llm, line, args), args)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="polymcp", description="PolyMCP Router: задача → решение через MCP")
    parser.add_argument("query", nargs="?", help="задача; без неё — интерактивный режим")
    parser.add_argument("-f", "--file", help="прочитать задачу из файла ('-' — из stdin)")
    parser.add_argument("-w", "--workspace", action="store_true",
                        help=f"профиль {WORKSPACE_CONFIG}: ваши файлы, база, GitHub, веб")
    parser.add_argument("-c", "--config", help="свой файл с MCP-серверами")
    parser.add_argument("--write-mode", choices=WRITE_MODES, help="запись: deny, confirm (спрашивать), allow")
    parser.add_argument("-y", "--yes", action="store_true", help="подтверждать изменения автоматически")
    parser.add_argument("--baseline", action="store_true", help="один агент со всеми инструментами")
    parser.add_argument("--agents", type=int, choices=[4, 5],
                        help="версия конвейера: 4 — агенты + алгоритмический отбор, 5 — отбор тоже делает модель")
    parser.add_argument("-q", "--quiet", action="store_true", help="только ответ и расход")
    parser.add_argument("--json", action="store_true", help="полная трасса в JSON")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    try:
        sys.exit(asyncio.run(main_async(args)))
    except ConfigError as exc:
        print(f"Ошибка настройки: {exc}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
