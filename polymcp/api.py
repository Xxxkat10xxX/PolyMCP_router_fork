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

MODELS = {"polymcp": "polymcp", "polymcp-baseline": "baseline"}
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
        return "\n".join(str(p.get("text", "")) for p in message.content if p.get("type") == "text")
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

    def check_key(request: Request) -> None:
        expected = os.getenv("POLYMCP_API_KEY", "").strip()
        if not expected:
            return
        given = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if not hmac.compare_digest(given.encode(), expected.encode()):
            raise HTTPException(401, "Неверный или отсутствующий ключ API (Authorization: Bearer …)")

    @app.exception_handler(HTTPException)
    async def openai_error(_: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse({"error": {"message": exc.detail, "type": "invalid_request_error", "code": exc.status_code}},
                            status_code=exc.status_code)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "config": Path(state.config).name, "servers": state.hub.servers,
                "unavailable": state.hub.unavailable, "tools": len(state.hub.tools),
                "write_mode": state.hub.policy.write_mode, "model": state.llm.label}

    @app.get("/v1/models", dependencies=[Depends(check_key)])
    async def models() -> dict[str, Any]:
        return {"object": "list", "data": [{"id": m, "object": "model", "created": 0, "owned_by": "polymcp"}
                                           for m in MODELS]}

    async def run(query: str, model: str) -> RunTrace:
        if MODELS[model] == "baseline":
            trace = await run_baseline(state.hub, state.llm, query)
        else:
            trace = await Router(state.hub, state.llm).run(query)
        if save_history:
            history.save(trace, "API")
        return trace

    def completion(trace: RunTrace, model: str, rid: str, created: int) -> dict[str, Any]:
        content = trace.answer or (f"Не удалось выполнить задачу: {trace.error}" if trace.error else "")
        return {
            "id": rid, "object": "chat.completion", "created": created, "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": trace.prompt_tokens, "completion_tokens": trace.completion_tokens,
                      "total_tokens": trace.prompt_tokens + trace.completion_tokens},
            "polymcp": details(trace),
        }

    @app.post("/v1/chat/completions", dependencies=[Depends(check_key)])
    async def chat(body: ChatRequest):
        if body.model not in MODELS:
            raise HTTPException(404, f"Неизвестная модель {body.model!r}; доступны: {', '.join(MODELS)}")
        query = build_query(body.messages)
        rid, created = f"chatcmpl-{uuid.uuid4().hex[:24]}", int(time.time())
        if not body.stream:
            return completion(await run(query, body.model), body.model, rid, created)
        return StreamingResponse(stream(run(query, body.model), body.model, rid, created),
                                 media_type="text/event-stream")

    async def stream(job, model: str, rid: str, created: int) -> AsyncIterator[str]:
        """Ответ появляется целиком в конце; пока идёт работа, шлём комментарии SSE, чтобы клиент не отвалился."""
        def chunk(delta: dict[str, Any], finish: str | None = None, **extra: Any) -> str:
            payload = {"id": rid, "object": "chat.completion.chunk", "created": created, "model": model,
                       "choices": [{"index": 0, "delta": delta, "finish_reason": finish}], **extra}
            return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

        task = asyncio.ensure_future(job)
        yield chunk({"role": "assistant"})
        while True:
            done, _ = await asyncio.wait({task}, timeout=KEEPALIVE_S)
            if done:
                break
            yield ": working\n\n"
        trace = task.result()
        full = completion(trace, model, rid, created)
        yield chunk({"content": full["choices"][0]["message"]["content"]})
        yield chunk({}, "stop", usage=full["usage"], polymcp=full["polymcp"])
        yield "data: [DONE]\n\n"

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
    args = parser.parse_args()

    import uvicorn

    uvicorn.run(create_app(args.config, args.write_mode), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
