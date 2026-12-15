# Как PolyMCP пришёл к четырём агентам

Две итерации архитектуры и конечная версия. Числа — из реальных прогонов бенчмарка демо-стенда
(17 задач, модель `gpt-6-luna` через aitunnel); отчёты лежат в git в коммитах, указанных у каждой версии.

| | Итерация 1 | Итерация 2 | Конечная версия |
|---|---|---|---|
| Коммит | `dc1d836` (20.11.2026) | `bb98090` (20.11.2026) | `main` |
| Агентов-моделей на задаче | **5**: Planner, Synthesizer, Executor, Condenser, Critic | **4**: Planner, Synthesizer, Executor, Critic | **4** + запасной Condenser |
| Отбор инструментов | алгоритм (BM25) | алгоритм (BM25) | алгоритм (BM25); агент-селектор — эксперимент |
| Решено задач (42 / 69 инструментов) | 17/17 · 16/17 | 16/17 · 16/17 | как в итерации 2, перепроверяется |
| Входных токенов на задачу (42) | 4 770 | **3 505** | — |
| Вызовов модели на задачу (42) | 6,1 | **4,4** | — |
| Время на задачу, с (42) | 15,6 | **9,0** | — |
| Стоимость 17 задач, ₽ (42 / 69) | 2,87 · 3,02 | **2,09 · 2,54** | — |

```mermaid
flowchart LR
    subgraph V1 [Итерация 1 — 5 агентов]
        direction LR
        P1[Planner] --> S1[Selector · алгоритм] --> Y1[Synthesizer] --> E1[Executor<br/>заканчивает словом DONE]
        E1 --> C1[Condenser<br/>сжимает вывод в факты] --> R1[Critic<br/>на каждой задаче]
    end
    subgraph V2 [Итерация 2 и конечная — 4 агента]
        direction LR
        P2[Planner] --> S2[Selector · алгоритм] --> Y2[Synthesizer] --> E2[Executor<br/>сразу пишет факты или ответ]
        E2 -. многошаговый план .-> R2[Critic]
    end
```

## Итерация 1 — пять агентов

Каждая роль — отдельный вызов модели со своим промптом:

1. **Planner** раскладывает задачу на шаги, по одному MCP-серверу на шаг.
2. **Synthesizer** выбирает инструмент и аргументы из 5 кандидатов (их отбирает алгоритм BM25).
3. **Executor** вызывает сервер, при ошибке исправляет вызов; когда данных хватает, отвечает «DONE».
4. **Condenser** сжимает сырой вывод сервера (если он длиннее 250 токенов) в короткие факты для следующих шагов.
5. **Critic** по фактам всех шагов пишет ответ пользователю и решает, хватает ли данных.

**Замер** (коммит `dc1d836`, `bench/RESULTS-default.md`): все 17 задач решены, но в среднем
**6,1 вызова модели** и **15,6 с** на задачу — вдвое дольше baseline (7,8 с) и дороже его (2,87 ₽ против 1,64 ₽).
Вызовы по агентам на задачу:

| Planner | Synthesizer | Executor | Condenser | Critic |
|---:|---:|---:|---:|---:|
| 1,12 | 1,41 | 2,06 | 0,41 | 1,12 |

Где терялись вызовы:

- **Executor заканчивал шаг пустым «DONE».** Это полноценный запрос к модели, который не давал ничего,
  кроме сигнала остановки, а смысл из вывода сервера потом отдельно извлекал Condenser.
- **Critic работал на каждой задаче**, хотя у большинства задач план из одного шага и ответ уже был
  в последнем ходе Executor.
- **Condenser** повторно читал тот же вывод сервера, который Executor только что прочитал.

### Пятый агент — Condenser

Роль: превратить длинный вывод MCP-сервера в факты (идентификаторы, числа, даты, пути, статусы) не длиннее
~120 слов, чтобы следующие шаги и Critic не тащили в контекст весь сырой вывод. Код итерации 1
(`polymcp/agents/condenser.py` в коммите `dc1d836`):

```python
CONDENSE_SYSTEM = """You compress raw MCP tool output into facts for the next agents of PolyMCP Router.
Keep every identifier, number, name, date, SHA, path and status exactly as in the output.
Keep only what is relevant to the step goal and the original request. Max ~120 words.
If the output is empty or has no relevant data, say so explicitly. Write in the user's language.
Report only what the output actually shows. Do not stretch it to fit the goal: if the output does not
establish what the goal asks (e.g. it shows the latest item while the goal asks for the earliest),
say what it shows and what remains unknown."""

PASS_THROUGH_TOKENS = 250


class _Facts(BaseModel):
    facts: str


class Condenser:
    def __init__(self, llm: MeteredLLM) -> None:
        self.llm = llm

    async def condense(self, query: str, trace: StepTrace, raw_output: str) -> None:
        if trace.status is not StepStatus.ok:
            trace.facts = f"{trace.status.value.upper()}: {trace.error}"
        elif count_tokens(raw_output) <= PASS_THROUGH_TOKENS:
            trace.facts = raw_output.strip() or "(empty result)"
        else:
            result = await self.llm.structured(
                "condenser",
                CONDENSE_SYSTEM,
                f"Original request: {query}\nStep goal: {trace.step.goal}\nRaw tool output:\n{raw_output}",
                _Facts,
            )
            trace.facts = result.facts
        trace.facts_tokens = count_tokens(trace.facts)
```

Завершающий ход Executor в итерации 1 (`polymcp/agents/executor.py`, коммит `dc1d836`):

```python
CONTINUE = ("If the results above already contain what the step needs, reply DONE. "
            "Otherwise make the next tool call.")
```

Чтобы запустить итерацию 1 целиком: `git checkout dc1d836`, затем `python -m bench.run`.

## Итерация 2 — четыре агента

Коммит `bb98090` убрал лишние вызовы, не убирая ни одной функции:

- **Работа Condenser перешла в завершающий ход Executor.** Вместо «DONE» Executor сразу пишет факты шага
  (до ~120 слов, с теми же правилами), а если план из одного шага — сразу финальный ответ пользователю.
  Он и так только что прочитал вывод сервера, поэтому отдельный проход не нужен.
- **Critic — только для многошаговых планов**, неполных ответов и сбоев.
- **Рассуждения модели настроены по агентам:** планировщику — `minimal`, механическим агентам — `none`.

Condenser остался в коде как **запасное звено**: он вызывается, только если Executor закончил шаг без
текста, а в конечной версии ещё и не роняет задачу, если сам не справился.

**Замер** (коммит `bb98090`): вызовов модели на задачу **6,1 → 4,4**, время **15,6 → 9,0 с**,
стоимость **2,87 → 2,09 ₽** на 42 инструментах (на 69 — **3,02 → 2,54 ₽**), входных токенов **4 770 → 3 505**.
Вызовы по агентам на задачу:

| Planner | Synthesizer | Executor | Condenser | Critic |
|---:|---:|---:|---:|---:|
| 1,18 | 1,35 | 1,59 | 0 | 0,29 |

Код, который заменил пятого агента (`polymcp/agents/executor.py`):

```python
CONTINUE_FACTS = (
    "If the results above already contain what the step needs, reply WITHOUT a tool call with the facts "
    "for the next agents: every relevant ID, number, name, date, path and status exactly as in the results, "
    "at most ~120 words, in the user's language. If the results do not establish what the step asks, say "
    "what they show and what remains unknown. Otherwise make the next tool call."
)
CONTINUE_ANSWER = (
    "If the results above answer the original request, reply WITHOUT a tool call with the final answer for "
    "the user, in the user's language, using only these results and never inventing data. If the needed "
    f"data cannot be obtained with these tools, start the reply with {INCOMPLETE} and say what is missing. "
    "Otherwise make the next tool call."
)
```

> **Оговорки.** В том же коммите поменялись две вещи сразу — состав агентов и настройки рассуждений, —
> поэтому выигрыш нельзя целиком приписать уходу пятого агента: часть экономии дала настройка `reasoning_effort`.
> Точность на 42 инструментах снизилась с 17/17 до 16/17: не решена задача «самый первый коммит» (модель
> взяла первый элемент списка, а GitHub отдаёт коммиты от новых к старым). Сравнение с baseline в этом
> прогоне несимметрично: baseline работал без рассуждений — подробности в README, раздел «Бенчмарки».

## Конечная версия — четыре агента и алгоритм

Архитектура итерации 2 плюс всё, что нужно для реальной работы:

- работа с вашими данными (файлы, база, GitHub, веб) и подтверждение каждого изменения;
- веб-интерфейс, консоль и OpenAI-совместимый API;
- защита ключей и данных: серверы не видят ключей, секретные файлы не читаются, утёкший ключ маскируется;
- устойчивость к ответам модели: лишний текст после JSON не роняет шаг, сбой Condenser или дополнительного
  круга плана не превращает готовый ответ в ошибку;
- правило для исполнителя: «первый» и «последний» определять по датам, а не по позиции в списке.

| # | Звено | Модель? |
|:-:|---|:-:|
| 1 | Planner — план из шагов | да |
| — | Selector — BM25 top-5 + сжатие схем | нет, алгоритм |
| 2 | Synthesizer + Policy Guard — выбор вызова и проверка кодом | да |
| 3 | Executor — вызов сервера, self-healing, факты или ответ | да |
| 4 | Critic — ответ по фактам многошагового плана | да, только при нескольких шагах |
| — | Condenser — запасное сжатие вывода | да, только если Executor не дал фактов |

## Эксперимент: отбор инструментов агентом-моделью

Отдельный вопрос — можно ли поручить модели и отбор инструментов, сделав Selector агентом. Эта версия
сделана для сравнения (15.12.2026) и включается настройкой `POLYMCP_SELECTOR=llm` (в интерфейсе — режим
«PolyMCP · 5 агентов», в консоли `--agents 5`, в API модель `polymcp5`). Код — `polymcp/agents/selector.py`:

```python
LLM_SELECT_SYSTEM = """You are the tool-selection agent of PolyMCP Router. For ONE step of a plan, choose the
tools of the given MCP server that are most likely needed to do the step.
Return up to {k} tool names, best first, copied exactly from the list. Use only names from the list."""


class ToolChoice(BaseModel):
    tools: list[str] = Field(description="Up to 5 tool names from the list, best first")


def catalog_listing(tools: list[ToolSpec]) -> str:
    """Что видит агент-селектор: имя и первая фраза описания каждого инструмента сервера."""
    return "\n".join(f"- {t.name}: {_first_sentence(t.description, 120)}" for t in tools)


def selector_prompt(step: PlanStep, tools: list[ToolSpec]) -> str:
    return (f"Step ({step.server}): {step.goal}\nKeywords: {step.tool_hint}\n\n"
            f"Tools of server {step.server}:\n{catalog_listing(tools)}")


class LLMSelector:
    """5-й агент: отбор инструментов моделью. Если инструментов не больше top_k, выбирать нечего —
    модель не вызывается. Если ответ модели непригоден, срабатывает BM25 (это видно в трассе)."""

    def __init__(self, tools: list[ToolSpec], llm, top_k: int = 5) -> None:
        self.llm = llm
        self.top_k = top_k
        self.fallback = Selector(tools, top_k=top_k)

    async def select(self, step: PlanStep) -> Selection:
        from ..llm import LLMError

        tools = self.fallback.by_server.get(step.server, [])
        if len(tools) <= self.top_k:
            return Selection(tools, [], method="llm-skip")
        try:
            choice = await self.llm.structured(
                "selector", LLM_SELECT_SYSTEM.format(k=self.top_k), selector_prompt(step, tools), ToolChoice)
            by_name = {t.name: t for t in tools}
            chosen: list[ToolSpec] = []
            for name in choice.tools:
                tool = by_name.get(name.split("__")[-1].strip())
                if tool is not None and tool not in chosen:
                    chosen.append(tool)
        except LLMError:
            chosen = []
        if not chosen:
            selection = self.fallback.select(step)
            selection.method = "llm-fallback"
            return selection
        return Selection(chosen[: self.top_k], [], method="llm")
```

Цена такого агента измерена без модели (`python -m bench.selection`, 55 шагов, каталог из 78 инструментов):

| | BM25 (конечная версия) | Агент-селектор |
|---|---|---|
| Лишних запросов к модели | 0 | на 96% шагов |
| Лишних входных токенов на шаг | 0 | 714 в среднем, 1 084 на GitHub (57 инструментов) |
| Recall@3 нужного инструмента | 100% с подсказкой планировщика | ждёт прогона с моделью |

Агент-селектор тратит на выбор больше токенов, чем стоят сами 5 сжатых схем (~670 токенов), и добавляет
к шагу ещё одно ожидание ответа модели — та же проблема, что у Condenser в итерации 1. Окупится ли это
точностью, покажут прогоны:

```bash
python -m bench.selection --llm-selector
```

```bash
python -m bench.run --modes polymcp,polymcp5
```
