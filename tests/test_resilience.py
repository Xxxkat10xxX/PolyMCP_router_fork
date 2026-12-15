"""Устойчивость к ответам модели: лишний текст после JSON, сбой запасного звена, сорванный дополнительный круг."""

from types import SimpleNamespace

import pytest
from pydantic import BaseModel, ValidationError

from polymcp.agents.condenser import Condenser, Verdict
from polymcp.contracts import PlanStep, StepStatus, StepTrace
from polymcp.llm import LLMError, parse_structured


class Facts(BaseModel):
    facts: str


@pytest.mark.parametrize("text", [
    '{"facts": "7 открытых багов"}',
    '{"facts": "7 открытых багов"}\n{"facts": "повтор"}',             # «trailing characters» из живого прогона
    '{"facts": "7 открытых багов"} Надеюсь, это поможет.',
    '```json\n{"facts": "7 открытых багов"}\n```',
    'Вот ответ: {"facts": "7 открытых багов"}',
])
def test_first_json_object_is_taken(text):
    assert parse_structured(text, Facts).facts == "7 открытых багов"


def test_schema_stays_strict():
    with pytest.raises(ValidationError):
        parse_structured('{"fact": "опечатка в поле"}', Facts)
    with pytest.raises(ValueError):
        parse_structured("ответ без JSON", Facts)


class FailingLLM:
    async def structured(self, *a, **k):
        raise LLMError("[condenser] ValidationError: Invalid JSON: trailing characters")


async def test_condenser_failure_does_not_fail_the_task():
    trace = StepTrace(step=PlanStep(id=1, server="github", goal="коммиты", tool_hint="list commits", depends_on=[]),
                      status=StepStatus.ok)
    raw = "\n".join(f"commit {i:040x} message {i}" for i in range(400))
    await Condenser(FailingLLM()).condense("первый коммит?", trace, raw, closing=None)
    assert trace.facts.startswith("commit 0000") and "сокращено без модели" in trace.facts
    assert 0 < trace.facts_tokens < 700


async def test_failed_extra_round_keeps_the_answer(monkeypatch):
    """Ответ критика уже есть; дополнительный круг сорвался — ответ остаётся, ошибки задачи нет."""
    from polymcp import pipeline
    from polymcp.contracts import Plan

    class Hub:
        tools, policy, guards = {}, SimpleNamespace(write_mode="deny"), {}

    class Planner:
        def __init__(self, *a):
            pass

        async def plan(self, query):
            return Plan(reasoning="", steps=[PlanStep(id=1, server="s", goal="a", tool_hint="x", depends_on=[]),
                                             PlanStep(id=2, server="s", goal="b", tool_hint="x", depends_on=[])])

        async def replan(self, *a):
            raise LLMError("[planner] Invalid JSON: trailing characters")

    class Critic:
        def __init__(self, *a):
            pass

        async def review(self, query, steps):
            return Verdict(complete=False, answer="7 открытых багов, 5 ошибок в логе", missing="первый коммит")

    async def no_execute(self, *a, **k):
        return {}

    llm = SimpleNamespace(label="fake", settings=SimpleNamespace(selector="bm25"),
                          metered=lambda usage: SimpleNamespace())
    monkeypatch.setattr(pipeline, "Planner", Planner)
    monkeypatch.setattr(pipeline, "Critic", Critic)
    monkeypatch.setattr(pipeline.Router, "_execute", no_execute)
    trace = await pipeline.Router(Hub(), llm).run("баги, логи и первый коммит")
    assert trace.error == "" and trace.answer.startswith("7 открытых багов")
    assert not trace.complete and "дополнительный поиск не удался" in trace.critic_note and trace.replans == 1
