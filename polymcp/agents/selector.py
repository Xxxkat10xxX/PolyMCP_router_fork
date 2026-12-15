"""Шаг 2. Selector + Schema Pruner — отбор инструментов для шага плана и сжатие их схем.

Две версии конвейера:

- 4 агента + алгоритм (основная): Selector — не агент, а алгоритм. BM25 по имени, описанию и
  параметрам инструментов сервера шага; модель не вызывается, токены не тратятся.
- 5 агентов (POLYMCP_SELECTOR=llm): отбор делает отдельный агент-модель (LLMSelector). Он видит
  список инструментов сервера (имя и первая фраза описания) и выбирает до 5. Это лишний вызов модели
  на каждый шаг и токены на список инструментов — версия оставлена для сравнения (bench.run --modes).

Сжатие схем одинаково в обеих версиях: оставляем то, что нужно модели для корректного вызова
(типы, enum, required, короткие описания), и выкидываем остальное.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any

from pydantic import BaseModel, Field

from ..contracts import PlanStep, ToolSpec
from ..tokens import count_tokens

_SPLIT_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_WORD = re.compile(r"[a-zа-яё0-9]+")
_STOP = {"the", "a", "an", "of", "for", "to", "in", "on", "and", "or", "with", "by", "is", "be", "from", "this", "that"}

DROP_KEYS = {"default", "examples", "example", "title", "$schema", "additionalProperties", "$comment", "format"}


def tokenize(text: str) -> list[str]:
    text = _SPLIT_CAMEL.sub(" ", text).replace("_", " ").lower()
    return [w for w in _WORD.findall(text) if w not in _STOP and len(w) > 1]


def tool_document(tool: ToolSpec) -> list[str]:
    params = " ".join(tool.input_schema.get("properties", {}).keys())
    # Имя инструмента весит больше всего, поэтому повторяем его.
    return tokenize(f"{tool.name} {tool.name} {tool.name} {tool.description} {params}")


class BM25:
    def __init__(self, docs: list[list[str]], k1: float = 1.4, b: float = 0.75) -> None:
        self.docs = [Counter(d) for d in docs]
        self.lengths = [len(d) for d in docs]
        self.avg = sum(self.lengths) / max(len(docs), 1)
        df = Counter(term for d in docs for term in set(d))
        n = len(docs)
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}
        self.k1, self.b = k1, b

    def score(self, query: list[str], i: int) -> float:
        doc, length = self.docs[i], self.lengths[i]
        total = 0.0
        for term in query:
            tf = doc.get(term, 0)
            if tf:
                norm = tf + self.k1 * (1 - self.b + self.b * length / max(self.avg, 1))
                total += self.idf.get(term, 0.0) * tf * (self.k1 + 1) / norm
        return total


def _first_sentence(text: str, limit: int) -> str:
    text = " ".join(text.split())
    match = re.search(r"(?<=[.!?])\s", text)
    if match and match.start() <= limit:
        text = text[: match.start()]
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def prune_schema(schema: dict[str, Any], desc_limit: int = 90) -> dict[str, Any]:
    """Рекурсивно сжимает JSON Schema, сохраняя всё, что влияет на валидность вызова."""
    out: dict[str, Any] = {}
    for key, value in schema.items():
        if key in DROP_KEYS:
            continue
        if key == "description" and isinstance(value, str):
            short = _first_sentence(value, desc_limit)
            if short:
                out[key] = short
        elif key == "properties" and isinstance(value, dict):
            out[key] = {name: prune_schema(sub, desc_limit) for name, sub in value.items()}
        elif key in ("items", "additionalItems") and isinstance(value, dict):
            out[key] = prune_schema(value, desc_limit)
        elif key in ("anyOf", "oneOf", "allOf") and isinstance(value, list):
            out[key] = [prune_schema(v, desc_limit) if isinstance(v, dict) else v for v in value]
        else:
            out[key] = value
    return out


def openai_tool(tool: ToolSpec, pruned: bool) -> dict[str, Any]:
    """Определение инструмента в формате function calling OpenAI."""
    description = _first_sentence(tool.description, 200) if pruned else tool.description
    parameters = prune_schema(tool.input_schema) if pruned else tool.input_schema
    parameters = parameters or {"type": "object", "properties": {}}
    parameters.setdefault("type", "object")
    parameters.setdefault("properties", {})
    return {
        "type": "function",
        "function": {"name": tool.qualified_name, "description": description, "parameters": parameters},
    }


class Selection:
    def __init__(self, tools: list[ToolSpec], scores: list[float], method: str = "bm25") -> None:
        self.tools = tools
        self.scores = scores
        self.method = method  # bm25 | llm | llm-skip (выбирать нечего) | llm-fallback (ответ модели непригоден)
        self.openai_tools = [openai_tool(t, pruned=True) for t in tools]
        self.raw_tokens = count_tokens([openai_tool(t, pruned=False) for t in tools])
        self.pruned_tokens = count_tokens(self.openai_tools)

    def by_qualified_name(self, name: str) -> ToolSpec | None:
        return next((t for t in self.tools if t.qualified_name == name), None)


class Selector:
    def __init__(self, tools: list[ToolSpec], top_k: int = 5) -> None:
        self.top_k = top_k
        self.by_server: dict[str, list[ToolSpec]] = {}
        for tool in tools:
            self.by_server.setdefault(tool.server, []).append(tool)
        self.indexes = {
            server: BM25([tool_document(t) for t in server_tools])
            for server, server_tools in self.by_server.items()
        }

    def select(self, step: PlanStep) -> Selection:
        tools = self.by_server.get(step.server, [])
        if not tools:
            return Selection([], [])
        index = self.indexes[step.server]
        query = tokenize(f"{step.tool_hint} {step.tool_hint} {step.goal}")
        ranked = sorted(
            ((index.score(query, i), i) for i in range(len(tools))),
            key=lambda pair: (-pair[0], pair[1]),
        )[: self.top_k]
        return Selection([tools[i] for _, i in ranked], [round(s, 3) for s, _ in ranked])


# --- 5-й агент: отбор и сжатие схем моделью (как SchemaPrunerAgent на КП2) ------------------

LLM_SELECT_SYSTEM = """You are the schema agent of PolyMCP Router. For ONE step of a plan:
1. Choose up to {k} tools of the given MCP server that are most likely needed to do the step, best first.
2. For each chosen tool, list in keep_properties only the parameters needed to call it for this step.
   Required parameters are kept anyway; drop technical and optional parameters the step does not need.
Copy tool and parameter names exactly from the list. Use only names from the list."""


class ToolPick(BaseModel):
    name: str = Field(description="Tool name from the list")
    keep_properties: list[str] = Field(default_factory=list,
                                       description="Parameters of this tool needed for the step")


class ToolChoice(BaseModel):
    tools: list[ToolPick] = Field(description="Up to 5 tools from the list, best first")


def catalog_listing(tools: list[ToolSpec]) -> str:
    """Что видит агент: имя, первая фраза описания и параметры каждого инструмента сервера
    (обязательные помечены *)."""
    lines = []
    for t in tools:
        props = t.input_schema.get("properties", {}) or {}
        required = set(t.input_schema.get("required", []) or [])
        params = ", ".join(f"{name}{'*' if name in required else ''}" for name in props)
        lines.append(f"- {t.name}: {_first_sentence(t.description, 120)}" + (f"\n  params: {params}" if params else ""))
    return "\n".join(lines)


def selector_prompt(step: PlanStep, tools: list[ToolSpec]) -> str:
    return (f"Step ({step.server}): {step.goal}\nKeywords: {step.tool_hint}\n\n"
            f"Tools of server {step.server} (* = required parameter):\n{catalog_listing(tools)}")


def keep_only(tool: ToolSpec, keep: list[str]) -> ToolSpec:
    """Схема инструмента только с выбранными агентом и обязательными параметрами.
    Если агент не назвал ни одного существующего параметра, схема остаётся целой."""
    schema = tool.input_schema or {}
    props = schema.get("properties", {}) or {}
    required = [r for r in schema.get("required", []) or [] if r in props]
    wanted = {k for k in keep if k in props}
    if not wanted:
        return tool
    kept = {name: value for name, value in props.items() if name in wanted or name in required}
    return tool.model_copy(update={"input_schema": {**schema, "properties": kept, "required": required}})


class LLMSelector:
    """5-й агент: отбор инструментов и сжатие их схем моделью — одним вызовом на шаг.

    Модель выбирает до top_k инструментов сервера и для каждого — нужные параметры (keep_properties),
    как SchemaPrunerAgent на КП2. Обязательные параметры остаются всегда; затем схема дочищается
    алгоритмически (prune_schema), как в версии с 4 агентами. Если ответ модели непригоден,
    срабатывают BM25 и алгоритмическое сжатие — это видно в трассе (llm-fallback)."""

    def __init__(self, tools: list[ToolSpec], llm, top_k: int = 5) -> None:
        self.llm = llm
        self.top_k = top_k
        self.fallback = Selector(tools, top_k=top_k)

    async def select(self, step: PlanStep) -> Selection:
        from ..llm import LLMError

        tools = self.fallback.by_server.get(step.server, [])
        if not tools:
            return Selection([], [], method="llm")
        chosen: list[ToolSpec] = []
        originals: list[ToolSpec] = []
        try:
            choice = await self.llm.structured(
                "selector", LLM_SELECT_SYSTEM.format(k=self.top_k), selector_prompt(step, tools), ToolChoice)
            by_name = {t.name: t for t in tools}
            for pick in choice.tools:
                tool = by_name.get(pick.name.split("__")[-1].strip())
                if tool is not None and tool not in originals:
                    originals.append(tool)
                    chosen.append(keep_only(tool, pick.keep_properties))
        except LLMError:
            chosen = []
        if not chosen:
            selection = self.fallback.select(step)
            selection.method = "llm-fallback"
            return selection
        selection = Selection(chosen[: self.top_k], [], method="llm")
        # «до сжатия» — полные схемы выбранных инструментов, а не уже урезанные агентом
        selection.raw_tokens = count_tokens([openai_tool(t, pruned=False) for t in originals[: self.top_k]])
        return selection
