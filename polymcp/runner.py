"""Фоновый запуск задачи для интерфейсов, которые не умеют ждать внутри конвейера (Streamlit).

Конвейер работает в отдельном потоке со своим event loop. Когда Executor хочет выполнить
изменяющий вызов, BackgroundRun выставляет pending — запрос на подтверждение — и ждёт,
пока интерфейс вызовет answer(). События конвейера копятся в events для ленты прогресса.
"""

from __future__ import annotations

import asyncio
import itertools
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .baseline import run_baseline
from .config import Settings
from .contracts import Approval, RunTrace, ToolCall, ToolSpec
from .hub import MCPHub
from .llm import LLM
from .pipeline import Router
from .redact import redact

APPROVAL_TIMEOUT_S = 15 * 60
_ids = itertools.count(1)


@dataclass
class ApprovalRequest:
    id: int
    call: ToolCall
    spec: ToolSpec
    created: float = field(default_factory=time.time)
    decision: Approval | None = None
    event: threading.Event = field(default_factory=threading.Event)


class BackgroundRun:
    def __init__(self, config: str | Path, query: str, mode: str = "polymcp", write_mode: str | None = None,
                 settings: Settings | None = None) -> None:
        self.config, self.query, self.mode, self.write_mode = config, query, mode, write_mode
        self.settings = settings
        self.events: list[tuple[float, str, Any]] = []
        self.pending: ApprovalRequest | None = None
        self.decided: list[ApprovalRequest] = []
        self.trace: RunTrace | None = None
        self.error = ""
        self.started = time.time()
        self.cancelled = False
        self._lock = threading.Lock()
        self._approval_lock = threading.Lock()  # параллельные шаги спрашивают по очереди
        self._thread = threading.Thread(target=self._main, name=f"polymcp-run-{mode}", daemon=True)
        self._thread.start()

    # --- для интерфейса ---------------------------------------------------------------
    @property
    def done(self) -> bool:
        return not self._thread.is_alive()

    def answer(self, request_id: int, approved: bool, note: str = "") -> None:
        with self._lock:
            request = self.pending
            if request is None or request.id != request_id or request.decision is not None:
                return
            request.decision = Approval(approved=approved, note=note.strip())
        request.event.set()

    def cancel(self) -> None:
        """Отклоняет текущий и все следующие изменения; запросы к модели доработают до конца шага."""
        self.cancelled = True
        if self.pending is not None:
            self.answer(self.pending.id, False, "задача отменена пользователем")

    def wait(self, timeout: float | None = None) -> None:
        self._thread.join(timeout)

    # --- поток конвейера ---------------------------------------------------------------
    def _emit(self, kind: str, payload: Any) -> None:
        with self._lock:
            self.events.append((time.time(), kind, payload))

    def _approve_blocking(self, call: ToolCall, spec: ToolSpec) -> Approval:
        with self._approval_lock:
            if self.cancelled:
                return Approval(approved=False, note="задача отменена пользователем")
            request = ApprovalRequest(id=next(_ids), call=call, spec=spec)
            with self._lock:
                self.pending = request
            self._emit("approval", request)
            answered = request.event.wait(APPROVAL_TIMEOUT_S)
            with self._lock:
                self.pending = None
                if not answered or request.decision is None:
                    request.decision = Approval(approved=False, note="нет ответа на запрос подтверждения")
                self.decided.append(request)
            return request.decision

    async def _approver(self, call: ToolCall, spec: ToolSpec) -> Approval:
        return await asyncio.to_thread(self._approve_blocking, call, spec)

    def _main(self) -> None:
        try:
            self.trace = asyncio.run(self._run())
        except Exception as exc:  # noqa: BLE001 — интерфейс покажет причину
            self.error = redact(f"{type(exc).__name__}: {exc}")
            self._emit("error", self.error)

    async def _run(self) -> RunTrace:
        settings = self.settings or Settings.from_env()
        llm = LLM(settings)
        async with MCPHub(self.config, write_mode=self.write_mode) as hub:
            for name, reason in hub.unavailable.items():
                self._emit("unavailable", (name, reason))
            if self.mode == "baseline":
                return await run_baseline(hub, llm, self.query, approver=self._approver)
            return await Router(hub, llm, approver=self._approver).run(self.query, on_event=self._emit)
