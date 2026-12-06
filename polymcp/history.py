"""История задач: каждая трасса сохраняется в .polymcp/history/<время>-<режим>.json."""

from __future__ import annotations

import datetime as dt
import json
import os
from dataclasses import dataclass
from pathlib import Path

from .contracts import RunTrace
from .redact import redact
from .secrets import secrets_file

KEEP = 500  # сколько последних записей хранить


@dataclass(frozen=True)
class Entry:
    path: Path
    created: str
    profile: str
    mode: str
    query: str
    prompt_tokens: int
    completion_tokens: int
    llm_calls: int
    cost_rub: float
    complete: bool
    error: str


def history_dir() -> Path:
    return secrets_file().parent / "history"


def save(trace: RunTrace, profile: str = "") -> Path:
    folder = history_dir()
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(folder, 0o700)  # в трассах — ответы серверов: данные из ваших файлов и базы
    now = dt.datetime.now()
    path = folder / f"{now:%Y%m%d-%H%M%S-%f}-{trace.mode}.json"
    payload = {
        "created": now.isoformat(timespec="seconds"),
        "profile": profile,
        "summary": {
            "prompt_tokens": trace.prompt_tokens, "completion_tokens": trace.completion_tokens,
            "llm_calls": trace.llm_calls, "cost_rub": trace.cost_rub,
        },
        "trace": trace.model_dump(mode="json"),
    }
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(redact(json.dumps(payload, ensure_ascii=False)))
    for old in sorted(folder.glob("*.json"))[:-KEEP]:
        old.unlink(missing_ok=True)
    return path


def entries(limit: int = 100) -> list[Entry]:
    folder = history_dir()
    if not folder.exists():
        return []
    result = []
    for path in sorted(folder.glob("*.json"), reverse=True)[:limit]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            trace, summary = data["trace"], data["summary"]
        except (OSError, ValueError, KeyError):
            continue
        result.append(Entry(
            path=path, created=data.get("created", ""), profile=data.get("profile", ""), mode=trace["mode"],
            query=trace["query"], prompt_tokens=summary["prompt_tokens"],
            completion_tokens=summary["completion_tokens"], llm_calls=summary["llm_calls"],
            cost_rub=summary["cost_rub"], complete=trace.get("complete", False), error=trace.get("error", ""),
        ))
    return result


def load(path: Path) -> RunTrace:
    return RunTrace.model_validate(json.loads(path.read_text(encoding="utf-8"))["trace"])


def delete(path: Path) -> None:
    if path.resolve().parent == history_dir().resolve() and path.suffix == ".json":
        path.unlink(missing_ok=True)
