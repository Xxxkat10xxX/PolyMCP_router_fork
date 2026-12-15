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
# Интерфейс отмечается раз в секунду (heartbeat). Если отметок нет дольше этого — вкладку закрыли:
# задача отменяется, MCP-серверы останавливаются, токены не тратятся.
ABANDON_AFTER_S = 90.0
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
                 settings: Settings | None = None, abandon_after_s: float | None = ABANDON_AFTER_S) -> None:
        self.config, self.query, self.mode, self.write_mode = config, query, mode, write_mode
        self.settings = settings
        self.events: list[tuple[float, str, Any]] = []
        self.pending: ApprovalRequest | None = None
        self.decided: list[ApprovalRequest] = []
        self.trace: RunTrace | None = None
        self.error = ""
        self.started = time.time()
        self.cancelled = False
        self.abandon_after_s = abandon_after_s
        self.last_seen = time.time()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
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

    def heartbeat(self) -> None:
        """Интерфейс жив и смотрит на задачу."""
        self.last_seen = time.time()

    def cancel(self, reason: str = "задача отменена пользователем") -> None:
        """Прерывает задачу сразу: отклоняет ожидающее изменение и отменяет конвейер
        (текущий запрос к модели или серверу обрывается, MCP-серверы останавливаются)."""
        if self.done:
            return
        self.cancelled = True
        self.cancel_reason = reason
        if self.pending is not None:
            self.answer(self.pending.id, False, reason)
        loop, task = self._loop, self._task
        if loop is not None and task is not None and not loop.is_closed():
            loop.call_soon_threadsafe(task.cancel)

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
            deadline = time.time() + APPROVAL_TIMEOUT_S
            answered = False
            while not answered and time.time() < deadline and not self.cancelled:
                answered = request.event.wait(1.0)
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
            self.trace = asyncio.run(self._supervise())
        except asyncio.CancelledError:
            self.error = f"Задача прервана: {getattr(self, 'cancel_reason', 'отменена')}"
            self._emit("error", self.error)
        except Exception as exc:  # noqa: BLE001 — интерфейс покажет причину
            if self.cancelled:  # отмена во время запуска серверов приходит обёрнутой в их ошибку
                self.error = f"Задача прервана: {getattr(self, 'cancel_reason', 'отменена')}"
            else:
                self.error = redact(f"{type(exc).__name__}: {exc}")
            self._emit("error", self.error)

    async def _supervise(self) -> RunTrace:
        self._loop = asyncio.get_running_loop()
        self._task = asyncio.current_task()
        if self.cancelled:  # отменили до старта
            raise asyncio.CancelledError
        watchdog = asyncio.create_task(self._watch_abandon()) if self.abandon_after_s else None
        try:
            return await self._run()
        finally:
            if watchdog is not None:
                watchdog.cancel()

    async def _watch_abandon(self) -> None:
        while True:
            await asyncio.sleep(2.0)
            if time.time() - self.last_seen > (self.abandon_after_s or 0):
                threading.Thread(target=self.cancel, args=("вкладку интерфейса закрыли",), daemon=True).start()
                return

    async def _run(self) -> RunTrace:
        settings = self.settings or Settings.from_env()
        llm = LLM(settings)
        async with MCPHub(self.config, write_mode=self.write_mode) as hub:
            for name, reason in hub.unavailable.items():
                self._emit("unavailable", (name, reason))
            if self.mode == "baseline":
                return await run_baseline(hub, llm, self.query, approver=self._approver)
            selector = "llm" if self.mode == "polymcp5" else "bm25"
            return await Router(hub, llm, approver=self._approver, selector_mode=selector).run(
                self.query, on_event=self._emit)
