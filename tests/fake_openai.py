"""Имитация OpenAI-совместимого API со сценарием — для сквозных тестов без настоящей модели.

Сценарий по тексту исходного запроса:
- «создай» → один шаг на сервере files: write_file notes/hello.md;
- «исправь» → один шаг files: edit_file README.md (опечатка «Ипорт» → «Импорт»);
- иначе → один шаг files: list_dir.
Structured output (Plan, Verdict, _Facts) отдаётся по имени схемы из response_format.

    python tests/fake_openai.py 8765      # отдельным процессом
"""

from __future__ import annotations

import itertools
import json
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

_ids = itertools.count(1)
USAGE = {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}


def original_request(messages: list[dict]) -> str:
    for message in messages:
        content = message.get("content") or ""
        if isinstance(content, str) and "Original request:" in content:
            return content.split("Original request:", 1)[1].split("\n", 1)[0].strip()
        if isinstance(content, str) and content.startswith("User request:"):
            return content.removeprefix("User request:").strip()
    users = [m.get("content") or "" for m in messages if m.get("role") == "user"]
    return users[0] if users else ""


def wants_edit(text: str) -> bool:
    return "исправь" in text.lower()


def wants_write(text: str) -> bool:
    return "создай" in text.lower() or "create" in text.lower()


def available_servers(messages: list[dict]) -> list[str]:
    system = next((m.get("content") or "" for m in messages if m.get("role") == "system"), "")
    return re.findall(r"^- ([a-z][\w-]*):", system, flags=re.M)


def structured(name: str, messages: list[dict]) -> dict[str, Any]:
    query = original_request(messages)
    if name == "Plan" and "files" not in (servers := available_servers(messages)) and servers:
        return {"reasoning": "Один шаг.", "steps": [
            {"id": 1, "server": servers[0], "goal": "Выполнить задачу", "tool_hint": "execute query", "depends_on": []}]}
    if name == "Plan":
        if wants_edit(query):
            goal, hint = "Исправить опечатку в README.md", "edit file replace text"
        elif wants_write(query):
            goal, hint = "Создать файл notes/hello.md", "write create file"
        else:
            goal, hint = "Показать содержимое рабочей папки", "list dir folder"
        return {"reasoning": "Один шаг.", "steps": [
            {"id": 1, "server": "files", "goal": goal, "tool_hint": hint, "depends_on": []}]}
    if name == "ToolChoice":  # 5-й агент: выбрать инструменты, слова которых есть в подсказке шага
        user = next((m.get("content") or "" for m in messages if m.get("role") == "user"), "")
        keywords = set(re.findall(r"Keywords:\s*(.*)", user)[0].lower().split()) if "Keywords:" in user else set()
        names = re.findall(r"^- ([\w-]+):", user, flags=re.M)
        ranked = sorted(names, key=lambda n: -len(set(n.lower().split("_")) & keywords))
        # сжатие схемы: оставить только обязательные параметры (помечены *)
        params = {m[0]: [p.rstrip("*") for p in m[1].split(", ") if p.endswith("*")]
                  for m in re.findall(r"^- ([\w-]+):.*\n  params: (.*)$", user, flags=re.M)}
        return {"tools": [{"name": n, "keep_properties": params.get(n, [])} for n in ranked[:5]]}
    if name == "Verdict":
        return {"complete": True, "answer": "Готово (имитация модели).", "missing": ""}
    return {"facts": "Факты (имитация модели)."}


def chat(body: dict[str, Any]) -> dict[str, Any]:
    messages = body["messages"]
    names = [t["function"]["name"] for t in body.get("tools", [])]
    if messages[-1].get("role") == "tool":
        result = str(messages[-1].get("content", ""))
        return {"role": "assistant", "content": "Готово: " + result.split("\n\n")[0][:200]}
    query = original_request(messages)
    if wants_edit(query) and "files__edit_file" in names:
        name, args = "files__edit_file", {"path": "README.md",
                                          "old_text": "## Ипорт данных\nЗагрузите CSV через форму.",
                                          "new_text": "## Импорт данных\nЗагрузите CSV или XLSX через форму."}
    elif wants_write(query) and "files__write_file" in names:
        name, args = "files__write_file", {"path": "notes/hello.md", "content": "# Hello\n"}
    elif "files__list_dir" in names:
        name, args = "files__list_dir", {}
    elif "db__execute_sql" in names:
        name, args = "db__execute_sql", {"sql": "SELECT COUNT(*) FROM sqlite_master"}
    elif names:
        name, args = names[0], {}
    else:
        return {"role": "assistant", "content": "Ответ без инструментов (имитация модели)."}
    return {"role": "assistant", "content": None, "tool_calls": [
        {"id": f"call_{next(_ids)}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}


def complete(body: dict[str, Any]) -> dict[str, Any]:
    response_format = body.get("response_format") or {}
    if response_format.get("type") == "json_schema":
        name = response_format["json_schema"]["name"]
        message = {"role": "assistant", "content": json.dumps(structured(name, body["messages"]), ensure_ascii=False)}
    else:
        message = chat(body)
    return {
        "id": f"chatcmpl-{next(_ids)}", "object": "chat.completion", "created": 0, "model": body.get("model", "fake"),
        "choices": [{"index": 0, "message": message,
                     "finish_reason": "tool_calls" if message.get("tool_calls") else "stop"}],
        "usage": USAGE,
    }


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))))
        payload = json.dumps(complete(body)).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):  # тихо
        pass


def serve(port: int = 0) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


if __name__ == "__main__":
    srv = serve(int(sys.argv[1]) if len(sys.argv) > 1 else 8765)
    print(f"fake OpenAI on http://127.0.0.1:{srv.server_address[1]}/v1/", flush=True)
    threading.Event().wait()
