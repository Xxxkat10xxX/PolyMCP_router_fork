"""GAIA (validation, 165 задач с ответами): вопросы, для которых нужны веб-поиск, чтение страниц и файлов.

Данные закрытые (gated) на Hugging Face: примите условия на huggingface.co/datasets/gaia-benchmark/GAIA
и задайте HF_TOKEN — или укажите --data-dir с metadata.jsonl и вложениями. Данные в репозиторий не
кладутся: авторы GAIA просят не публиковать задачи в открытом виде.

Ответ модели извлекается из строки «FINAL ANSWER: …» (шаблон официального системного промпта GAIA)
и проверяется официальной функцией оценки (scorer.py лидерборда GAIA): числа сравниваются как числа
без $, % и запятых, списки — поэлементно, строки — без пробелов, регистра и пунктуации.

Инструменты: рабочая папка с вложением задачи (files) и веб (web). PolyMCP читает только текстовые
файлы — задачи с PDF, Excel, аудио и картинками отмечаются в отчёте отдельно.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import string
import urllib.request
from pathlib import Path
from typing import Any

from bench.open import common

HF_BASE = "https://huggingface.co/datasets/gaia-benchmark/GAIA/resolve/main/2023/validation"
TEXT_SUFFIXES = {".txt", ".csv", ".json", ".jsonld", ".md", ".py", ".xml", ".html", ".tsv", ".pdb"}

# Шаблон ответа из официального системного промпта GAIA.
GAIA_PROMPT = (
    "You are a general AI assistant. I will ask you a question. Report your thoughts, and finish your answer "
    "with the following template: FINAL ANSWER: [YOUR FINAL ANSWER]. YOUR FINAL ANSWER should be a number OR as "
    "few words as possible OR a comma separated list of numbers and/or strings. If you are asked for a number, "
    "don't use comma to write your number neither use units such as $ or percent sign unless specified otherwise. "
    "If you are asked for a string, don't use articles, neither abbreviations (e.g. for cities), and write the "
    "digits in plain text unless specified otherwise. If you are asked for a comma separated list, apply the above "
    "rules depending of whether the element to be put in the list is a number or a string.\n\n"
)


# --- официальная оценка GAIA (scorer.py лидерборда) ------------------------------------

def normalize_number_str(number_str: str) -> float:
    for char in ["$", "%", ","]:
        number_str = number_str.replace(char, "")
    try:
        return float(number_str)
    except ValueError:
        return float("inf")


def split_string(s: str, char_list: list[str] | None = None) -> list[str]:
    pattern = f"[{''.join(char_list or [',', ';'])}]"
    return re.split(pattern, s)


def normalize_str(input_str: str, remove_punct: bool = True) -> str:
    no_spaces = re.sub(r"\s", "", input_str)
    if remove_punct:
        return no_spaces.lower().translate(str.maketrans("", "", string.punctuation))
    return no_spaces.lower()


def _is_float(element: Any) -> bool:
    try:
        float(element)
        return True
    except ValueError:
        return False


def question_scorer(model_answer: str | None, ground_truth: str) -> bool:
    if model_answer is None:
        model_answer = "None"
    if _is_float(ground_truth):
        return normalize_number_str(model_answer) == float(ground_truth)
    if any(char in ground_truth for char in [",", ";"]):
        gt_elems, ma_elems = split_string(ground_truth), split_string(model_answer)
        if len(gt_elems) != len(ma_elems):
            return False
        return all(
            normalize_number_str(ma) == float(gt) if _is_float(gt)
            else normalize_str(ma, remove_punct=False) == normalize_str(gt, remove_punct=False)
            for ma, gt in zip(ma_elems, gt_elems)
        )
    return normalize_str(model_answer) == normalize_str(ground_truth)


FINAL = re.compile(r"FINAL ANSWER\s*:\s*(.+)", re.IGNORECASE)


def extract_final_answer(text: str) -> str | None:
    found = FINAL.findall(text or "")
    return found[-1].strip().strip("*`").strip() if found else None


# --- данные -------------------------------------------------------------------------

def _download(url: str, target: Path, token: str) -> None:
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(request, timeout=120) as response:  # noqa: S310 — фиксированный хост HF
        target.write_bytes(response.read())


def load_tasks(data_dir: str = "") -> tuple[list[dict[str, Any]], Path]:
    folder = Path(data_dir) if data_dir else common.CACHE / "gaia-validation"
    meta = folder / "metadata.jsonl"
    if not meta.exists():
        token = os.environ.get("HF_TOKEN", "").strip()
        if not token:
            raise SystemExit("GAIA закрыт: примите условия на huggingface.co/datasets/gaia-benchmark/GAIA и "
                             "задайте HF_TOKEN, или укажите --data-dir с metadata.jsonl и вложениями.")
        folder.mkdir(parents=True, exist_ok=True)
        _download(f"{HF_BASE}/metadata.jsonl", meta, token)
        for line in meta.read_text(encoding="utf-8").splitlines():
            name = json.loads(line).get("file_name") if line.strip() else ""
            if name and not (folder / name).exists():
                _download(f"{HF_BASE}/{name}", folder / name, token)
    tasks = [json.loads(line) for line in meta.read_text(encoding="utf-8").splitlines() if line.strip()]
    return tasks, folder


# --- запуск --------------------------------------------------------------------------

async def run(args: argparse.Namespace) -> Path:
    tasks, folder = load_tasks(args.data_dir)
    if args.level:
        tasks = [t for t in tasks if str(t.get("Level")) in set(args.level.split(","))]
    if args.text_only:
        tasks = [t for t in tasks if not t.get("file_name") or Path(t["file_name"]).suffix.lower() in TEXT_SUFFIXES]
    tasks = tasks[args.offset: args.offset + args.limit] if args.limit else tasks[args.offset:]
    llm = common.settings_and_llm()
    modes = args.modes.split(",")
    rows: list[dict[str, Any]] = []
    meta: dict[str, Any] = {}
    sem = asyncio.Semaphore(args.concurrency)

    async def one(task: dict[str, Any], mode: str) -> None:
        async with sem:
            with common.tmpdir("gaia") as tmp:
                work = Path(tmp)
                workspace = work / "workspace"
                workspace.mkdir()
                attachment = task.get("file_name") or ""
                note = ""
                if attachment:
                    shutil.copy2(folder / attachment, workspace / attachment)
                    note = f"\n\nThe file attached to this question is in the working folder: {attachment}"
                servers = {
                    "files": {"description": "Working folder with the file attached to the question.",
                              "command": "${PYTHON}", "args": [str(common.ROOT / "servers" / "files_server.py")],
                              "env": {"FILES_ROOT": str(workspace)}},
                    "web": {"description": "Web search (DuckDuckGo) and reading web pages as text.",
                            "command": "${PYTHON}", "args": [str(common.ROOT / "servers" / "web_server.py")],
                            "env": {"WEB_ALLOW_PRIVATE": "0"}},
                }
                config = common.write_config(work, servers, args.catalog, write_mode="deny")
                query = GAIA_PROMPT + task["Question"] + note
                trace, info = await common.run_task(config, common.catalog_env(), mode, query, llm, args.fault_rate,
                                                    seed=len(task["task_id"]))
                meta.update(info)
                answer = extract_final_answer(trace.answer)
                failures = []
                if answer is None:
                    failures.append("в ответе нет строки «FINAL ANSWER: …»")
                elif not question_scorer(answer, str(task["Final answer"])):
                    failures.append(f"ответ «{answer}» не совпал с эталоном «{task['Final answer']}»")
                if attachment and Path(attachment).suffix.lower() not in TEXT_SUFFIXES:
                    failures = [f + " (вложение не текстовое — PolyMCP его не читает)" for f in failures]
                row = common.make_row(task["task_id"][:8], f"level-{task.get('Level')}", task["Question"], trace,
                                      failures)
                rows.append(row)
                print(f"{'PASS' if row['passed'] else 'FAIL'} {mode:8} {task['task_id'][:8]} L{task.get('Level')} "
                      f"prompt={row['prompt_tokens']:6} {'; '.join(row['failures'])[:120]}", flush=True)

    await asyncio.gather(*(one(t, m) for t in tasks for m in modes))
    notes = ["Данные: GAIA validation (gated, Hugging Face); оценка — официальный question_scorer.",
             "Задачи с PDF, Excel, аудио и картинками PolyMCP не может прочитать: такие провалы помечены."]
    return common.write_report(
        "gaia", "GAIA (validation)", rows, modes, llm, meta,
        {"catalog_label": args.catalog, "fault_rate": args.fault_rate, "tasks": len(tasks),
         "level": args.level or "все", "text_only": args.text_only, "notes": notes}, args.out)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--data-dir", default="", help="папка с metadata.jsonl и вложениями (иначе — HF_TOKEN)")
    parser.add_argument("--level", default="", help="1,2,3 (по умолчанию все)")
    parser.add_argument("--text-only", action="store_true", help="только задачи без вложений или с текстовыми")
