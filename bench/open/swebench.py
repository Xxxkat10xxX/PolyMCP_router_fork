"""SWE-bench Verified (500 задач): исправить настоящий issue в настоящем репозитории.

Данные — открытый princeton-nlp/SWE-bench_Verified с Hugging Face (скачивается в bench/open/.cache).
Для каждой задачи репозиторий клонируется на base_commit в рабочую папку, PolyMCP (или baseline)
правит файлы по тексту issue, и изменения сохраняются патчем в официальном формате predictions.jsonl:
{"instance_id", "model_name_or_path", "model_patch"}.

Решена ли задача, проверяет только официальная обвязка: она в Docker применяет патч и прогоняет
тесты репозитория (FAIL_TO_PASS и PASS_TO_PASS). Здесь её не запустить — команда печатается в конце:

    pip install swebench
    python -m swebench.harness.run_evaluation --dataset_name princeton-nlp/SWE-bench_Verified \\
        --predictions_path bench/results/swebench-polymcp.jsonl --run_id polymcp --max_workers 4

Оговорка: шаг плана PolyMCP — до 4 вызовов инструментов; это рассчитано на «найти, связать и точечно
поправить», а не на долгие сессии отладки, поэтому от PolyMCP здесь не стоит ждать уровня
специализированных агентов для кода.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import subprocess
import urllib.request
from pathlib import Path
from typing import Any

from bench.open import common

DATASET = "princeton-nlp/SWE-bench_Verified"
PARQUET_API = f"https://huggingface.co/api/datasets/{DATASET}/parquet/default/test"

INSTRUCTIONS = (
    "\n\nYou are working in a checkout of the repository at the commit where this issue was reported. "
    "Find the relevant source code and edit the files to resolve the issue. Make minimal changes, "
    "do not modify or add tests, and do not create unrelated files. When done, briefly describe the fix."
)


def load_tasks() -> list[dict[str, Any]]:
    import pandas as pd

    path = common.CACHE / "swebench-verified-test.parquet"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(PARQUET_API, timeout=60) as response:  # noqa: S310 — фиксированный хост HF
            url = json.loads(response.read())[0]
        with urllib.request.urlopen(url, timeout=300) as response:  # noqa: S310
            path.write_bytes(response.read())
    return pd.read_parquet(path).to_dict("records")


def git(*args: str, cwd: Path | None = None) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def checkout(repo: str, commit: str, target: Path) -> None:
    """Зеркало репозитория кешируется; рабочая копия — дешёвый клон из зеркала на нужном коммите."""
    mirror = common.CACHE / "repos" / (repo.replace("/", "__") + ".git")
    if not mirror.exists():
        mirror.parent.mkdir(parents=True, exist_ok=True)
        git("clone", "--mirror", "--quiet", f"https://github.com/{repo}.git", str(mirror))
    git("clone", "--quiet", "--shared", "--no-checkout", str(mirror), str(target))
    git("checkout", "--quiet", commit, cwd=target)


def make_patch(workdir: Path) -> str:
    git("add", "-A", cwd=workdir)
    return git("diff", "--cached", "--no-color", cwd=workdir)


async def run(args: argparse.Namespace) -> Path:
    tasks = load_tasks()
    if args.ids:
        ids = set(args.ids.split(","))
        tasks = [t for t in tasks if t["instance_id"] in ids]
    if args.repo:
        tasks = [t for t in tasks if t["repo"] == args.repo]
    tasks = tasks[args.offset: args.offset + args.limit] if args.limit else tasks[args.offset:]
    llm = common.settings_and_llm()
    modes = args.modes.split(",")
    out = Path(args.out) if args.out else common.RESULTS
    out.mkdir(parents=True, exist_ok=True)
    predictions: dict[str, list[dict[str, Any]]] = {m: [] for m in modes}
    stats: list[dict[str, Any]] = []
    sem = asyncio.Semaphore(args.concurrency)

    async def one(task: dict[str, Any], mode: str) -> None:
        async with sem:
            with common.tmpdir("swebench") as tmp:
                work = Path(tmp)
                repo_dir = work / "repo"
                await asyncio.to_thread(checkout, task["repo"], task["base_commit"], repo_dir)
                servers = {"files": {"description": f"Checkout of {task['repo']}: source code to read and edit.",
                                     "command": "${PYTHON}", "args": [str(common.ROOT / "servers" / "files_server.py")],
                                     "env": {"FILES_ROOT": str(repo_dir)}}}
                config = common.write_config(work, servers, args.catalog, write_mode="allow")
                query = f"Repository: {task['repo']}\n\nIssue:\n{task['problem_statement']}{INSTRUCTIONS}"
                trace, _ = await common.run_task(config, common.catalog_env(), mode, query, llm, args.fault_rate,
                                                 seed=len(task["instance_id"]))
                patch = await asyncio.to_thread(make_patch, repo_dir)
                predictions[mode].append({"instance_id": task["instance_id"], "model_name_or_path": f"polymcp-{mode}",
                                          "model_patch": patch})
                stats.append({"instance_id": task["instance_id"], "mode": mode, "patch_lines": patch.count("\n"),
                              "prompt_tokens": trace.prompt_tokens, "completion_tokens": trace.completion_tokens,
                              "llm_calls": trace.llm_calls, "cost_rub": trace.cost_rub, "wall_ms": trace.wall_ms,
                              "error": trace.error})
                print(f"{mode:8} {task['instance_id']:40} patch={patch.count(chr(10)):4} lines "
                      f"prompt={trace.prompt_tokens:7} {trace.error[:80]}", flush=True)

    await asyncio.gather(*(one(t, m) for t in tasks for m in modes))
    for mode, items in predictions.items():
        (out / f"swebench-{mode}.jsonl").write_text("\n".join(json.dumps(i) for i in items) + "\n", encoding="utf-8")
    report = {"created_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "model": llm.label,
              "suite": "swebench-verified", "tasks": len(tasks), "stats": stats}
    (out / "swebench-run.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    lines = ["# SWE-bench Verified — патчи для официальной проверки", "",
             f"Задач: {len(tasks)} · модель: `{llm.label}` · {report['created_at']}", "",
             "| Режим | Патчей (непустых) | Prompt-токенов на задачу | Вызовов модели | ₽ |", "|---|---:|---:|---:|---:|"]
    for mode in modes:
        rs = [s for s in stats if s["mode"] == mode]
        if rs:
            lines.append(f"| {mode} | {sum(1 for s in rs if s['patch_lines'])}/{len(rs)} | "
                         f"{sum(s['prompt_tokens'] for s in rs) // len(rs)} | "
                         f"{sum(s['llm_calls'] for s in rs) / len(rs):.1f} | {sum(s['cost_rub'] for s in rs):.2f} |")
    lines += ["", "Решённость считает только официальная обвязка (Docker):", "", "```bash", "pip install swebench"]
    lines += [f"python -m swebench.harness.run_evaluation --dataset_name {DATASET} "
              f"--predictions_path {out / f'swebench-{m}.jsonl'} --run_id polymcp-{m} --max_workers 4" for m in modes]
    lines.append("```")
    md = "\n".join(lines) + "\n"
    (out if args.out else common.ROOT / "bench").joinpath("RESULTS-swebench.md").write_text(md, encoding="utf-8")
    print(md)
    return out / "swebench-run.json"


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--ids", default="", help="instance_id через запятую")
    parser.add_argument("--repo", default="", help="только задачи одного репозитория, например psf/requests")
