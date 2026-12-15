"""OpenAI-совместимый HTTP API: PolyMCP как «модель» для любого чат-клиента или скрипта.

    polymcp-api                                  # http://127.0.0.1:8000/v1
    polymcp-api --host 0.0.0.0 --port 8000 --config mcp_servers.workspace.json

Клиент шлёт обычный /v1/chat/completions с model=polymcp (или polymcp-baseline для сравнения),
а внутри работает весь конвейер: план, отбор инструментов, MCP-вызовы, ответ по фактам.
Расход токенов модели — в usage, подробности (шаги, инструменты, стоимость) — в поле polymcp.

Подтверждать изменения в HTTP-запросе некому, поэтому запись по умолчанию запрещена
(POLYMCP_API_WRITE_MODE=deny). allow разрешает изменения без вопросов — включайте осознанно.
Если задан POLYMCP_API_KEY, клиент должен прислать его как Bearer-токен.
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import history, profiles
from .baseline import run_baseline
from .config import Settings
from .contracts import RunTrace
from .hub import MCPHub
from .llm import LLM
from .pipeline import Router
from .redact import redact

MODELS = {"polymcp": "polymcp", "polymcp5": "polymcp5", "polymcp-baseline": "baseline"}
log = logging.getLogger(__name__)
CONTEXT_TURNS = 6  # сколько прошлых реплик диалога передавать как контекст
CONTEXT_CHARS = 600  # и сколько символов из каждой
KEEPALIVE_S = 10.0


class ChatMessage(BaseModel):
    role: str
    content: str | list[dict[str, Any]] | None = None


class ChatRequest(BaseModel):
    model: str = "polymcp"
    messages: list[ChatMessage] = Field(min_length=1)
    stream: bool = False
    # прочие поля OpenAI (temperature, max_tokens, …) принимаются и игнорируются
    model_config = {"extra": "allow"}


def text_of(message: ChatMessage) -> str:
    if isinstance(message.content, str):
        return message.content
    if isinstance(message.content, list):
        return "\n".join(str(p.get("text", "")) for p in message.content
                         if isinstance(p, dict) and p.get("type") == "text")
    return ""


def build_query(messages: list[ChatMessage]) -> str:
    """Задача — последняя реплика пользователя; несколько предыдущих реплик идут коротким контекстом."""
    users = [i for i, m in enumerate(messages) if m.role == "user" and text_of(m).strip()]
    if not users:
        raise HTTPException(400, "Нет сообщения пользователя с текстом")
    last = users[-1]
    task = text_of(messages[last]).strip()
    earlier = [m for m in messages[:last] if m.role in ("user", "assistant") and text_of(m).strip()][-CONTEXT_TURNS:]
    if not earlier:
        return task
    lines = []
    for m in earlier:
        text = " ".join(text_of(m).split())
        text = text if len(text) <= CONTEXT_CHARS else text[:CONTEXT_CHARS] + "…"
        lines.append(f"{'Пользователь' if m.role == 'user' else 'Ассистент'}: {text}")
    return "Контекст диалога:\n" + "\n".join(lines) + f"\n\nТекущая задача: {task}"


def default_config() -> str:
    return os.getenv("POLYMCP_API_CONFIG", "").strip() or str(profiles.ensure_user_profile())


class State:
    hub: MCPHub
    llm: LLM
    config: str


def create_app(config: str | None = None, write_mode: str | None = None,
               settings: Settings | None = None, save_history: bool = True) -> FastAPI:
    state = State()
    state.config = config or default_config()
    mode = write_mode or os.getenv("POLYMCP_API_WRITE_MODE", "").strip() or "deny"

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        state.llm = LLM(settings or Settings.from_env())
        async with MCPHub(state.config, write_mode=mode) as hub:
            state.hub = hub
            yield

    app = FastAPI(title="PolyMCP Router API", version="0.2.0", lifespan=lifespan)

    @app.middleware("http")
    async def browser_guard(request: Request, call_next):
        """Защита от сайтов, открытых в браузере пользователя.

        - POST только с Content-Type: application/json: такой запрос браузер не пошлёт на чужой адрес
          без CORS-preflight, а CORS мы не разрешаем (без заголовка FastAPI тоже разобрал бы JSON);
        - запрос с Origin чужого сайта отклоняется (разрешённые — POLYMCP_API_ALLOWED_ORIGINS);
        - без ключа API принимает только Host вида localhost / 127.0.0.1 — от DNS rebinding.
        """
        def deny(status: int, message: str) -> JSONResponse:
            return JSONResponse({"error": {"message": message, "type": "invalid_request_error", "code": status}},
                                status_code=status)

        origin = request.headers.get("origin")
        allowed = {o.strip() for o in os.getenv("POLYMCP_API_ALLOWED_ORIGINS", "").split(",") if o.strip()}
        if origin and origin not in allowed:
            return deny(403, f"Запросы со страниц браузера ({origin}) запрещены")
        if request.method == "POST":
            ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
            if ctype != "application/json":
                return deny(415, "Нужен Content-Type: application/json")
        if not os.getenv("POLYMCP_API_KEY", "").strip():
            host = request.headers.get("host", "").rsplit(":", 1)[0].strip("[]").lower()
            if host not in ("localhost", "127.0.0.1", "::1"):
                return deny(403, "Без POLYMCP_API_KEY API принимает запросы только на localhost")
        return await call_next(request)

    def check_key(request: Request) -> None:
        expected = os.getenv("POLYMCP_API_KEY", "").strip()
        if not expected:
            return
        scheme, _, given = request.headers.get("authorization", "").strip().partition(" ")
        # схема обязательна, регистр не важен (RFC 7235); без «Bearer » ключ не принимается
        if scheme.lower() != "bearer" or not hmac.compare_digest(given.strip().encode(), expected.encode()):
            raise HTTPException(401, "Неверный или отсутствующий ключ API (Authorization: Bearer …)")

    @app.exception_handler(HTTPException)
    async def openai_error(_: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse({"error": {"message": exc.detail, "type": "invalid_request_error", "code": exc.status_code}},
                            status_code=exc.status_code)

    @app.get("/health", dependencies=[Depends(check_key)])
    async def health() -> dict[str, Any]:
        return {"status": "ok", "config": Path(state.config).name, "servers": state.hub.servers,
                "unavailable": state.hub.unavailable, "tools": len(state.hub.tools),
                "write_mode": state.hub.policy.write_mode, "model": state.llm.label}

    @app.get("/v1/models", dependencies=[Depends(check_key)])
    async def models() -> dict[str, Any]:
        return {"object": "list", "data": [{"id": m, "object": "model", "created": 0, "owned_by": "polymcp"}
                                           for m in MODELS]}

    async def run(query: str, model: str) -> RunTrace:
        try:
            if MODELS[model] == "baseline":
                trace = await run_baseline(state.hub, state.llm, query)
            else:
                trace = await Router(state.hub, state.llm,
                                     selector_mode="llm" if model == "polymcp5" else "bm25").run(query)
        except Exception as exc:  # noqa: BLE001 — клиент получает причину, а не обрыв соединения
            trace = RunTrace(query=query, mode=MODELS[model], model=state.llm.label,
                             error=redact(f"{type(exc).__name__}: {exc}"))
        if save_history:
            try:
                history.save(trace, "API")
            except OSError as exc:  # история — не повод терять ответ клиента
                log.warning("не удалось сохранить историю: %s", exc)
        return trace

    def completion(trace: RunTrace, model: str, rid: str, created: int) -> dict[str, Any]:
        content = redact(trace.answer or (f"Не удалось выполнить задачу: {trace.error}" if trace.error else ""))
        return {
            "id": rid, "object": "chat.completion", "created": created, "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": trace.prompt_tokens, "completion_tokens": trace.completion_tokens,
                      "total_tokens": trace.prompt_tokens + trace.completion_tokens},
            "polymcp": details(trace),
        }

    @app.post("/v1/chat/completions", dependencies=[Depends(check_key)])
    async def chat(body: ChatRequest, request: Request):
        if body.model not in MODELS:
            raise HTTPException(404, f"Неизвестная модель {body.model!r}; доступны: {', '.join(MODELS)}")
        query = build_query(body.messages)
        rid, created = f"chatcmpl-{uuid.uuid4().hex[:24]}", int(time.time())
        if not body.stream:
            trace = await until_disconnect(request, run(query, body.model))
            if trace is None:  # клиент ушёл — задача отменена, отвечать некому
                return JSONResponse({"error": {"message": "client disconnected"}}, status_code=499)
            return completion(trace, body.model, rid, created)
        return StreamingResponse(stream(request, run(query, body.model), body.model, rid, created),
                                 media_type="text/event-stream")

    async def until_disconnect(request: Request, job) -> RunTrace | None:
        """Выполняет задачу, но отменяет её, если клиент закрыл соединение: токены не тратятся впустую."""
        task = asyncio.ensure_future(job)
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=1.0)
                if done:
                    return task.result()
                if await request.is_disconnected():
                    return None
        finally:
            if not task.done():
                task.cancel()

    async def stream(request: Request, job, model: str, rid: str, created: int) -> AsyncIterator[str]:
        """Ответ появляется целиком в конце; пока идёт работа, шлём комментарии SSE, чтобы клиент не отвалился."""
        def chunk(delta: dict[str, Any], finish: str | None = None, **extra: Any) -> str:
            payload = {"id": rid, "object": "chat.completion.chunk", "created": created, "model": model,
                       "choices": [{"index": 0, "delta": delta, "finish_reason": finish}], **extra}
            return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

        task = asyncio.ensure_future(job)
        try:
            yield chunk({"role": "assistant"})
            waited = 0.0
            while True:
                done, _ = await asyncio.wait({task}, timeout=1.0)
                if done:
                    break
                if await request.is_disconnected():
                    return  # finally отменит задачу
                waited += 1.0
                if waited >= KEEPALIVE_S:
                    waited = 0.0
                    yield ": working\n\n"
            try:
                trace = task.result()
            except Exception as exc:  # noqa: BLE001 — поток уже открыт с кодом 200: ошибку отдаём текстом
                trace = RunTrace(query="", mode=MODELS[model], error=redact(f"{type(exc).__name__}: {exc}"))
            full = completion(trace, model, rid, created)
            yield chunk({"content": full["choices"][0]["message"]["content"]})
            yield chunk({}, "stop", usage=full["usage"], polymcp=full["polymcp"])
            yield "data: [DONE]\n\n"
        finally:
            if not task.done():
                task.cancel()  # клиент оборвал поток — пайплайн не должен жечь токены в фоне

    return app


def details(trace: RunTrace) -> dict[str, Any]:
    return {
        "mode": trace.mode, "complete": trace.complete, "error": trace.error or None,
        "llm_calls": trace.llm_calls, "cost_rub": trace.cost_rub, "wall_ms": trace.wall_ms,
        "tools_called": trace.tools_called, "blocked": trace.blocked,
        "steps": [{"id": s.step.id, "server": s.step.server, "goal": s.step.goal, "status": s.status.value,
                   "error": s.error or None} for s in trace.steps],
    }


def main() -> None:
    parser = argparse.ArgumentParser(prog="polymcp-api", description="OpenAI-совместимый API PolyMCP Router")
    parser.add_argument("--host", default=os.getenv("POLYMCP_API_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("POLYMCP_API_PORT", "8000")))
    parser.add_argument("--config", help="профиль серверов (по умолчанию «Мой профиль» из .polymcp/servers.json)")
    parser.add_argument("--write-mode", choices=["deny", "allow"],
                        help="изменения: deny (по умолчанию) или allow — без подтверждения")
    parser.add_argument("--allow-no-key", action="store_true",
                        help="разрешить внешний адрес без POLYMCP_API_KEY (только если порт закрыт иначе)")
    args = parser.parse_args()
    loopback = args.host in ("127.0.0.1", "localhost", "::1")
    if not loopback and not os.getenv("POLYMCP_API_KEY", "").strip() and not args.allow_no_key:
        parser.error(f"--host {args.host} открывает API в сеть: задайте POLYMCP_API_KEY "
                     "(или --allow-no-key, если доступ закрыт иначе)")

    import uvicorn

    uvicorn.run(create_app(args.config, args.write_mode), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
