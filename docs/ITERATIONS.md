# История архитектуры PolyMCP Router

Как система пришла от пяти LLM-агентов к четырём агентам и алгоритму — и почему пятого агента можно вернуть
одной настройкой. Числа — из реальных прогонов; ссылки на коммиты позволяют воспроизвести каждую версию.

| Этап | Где | Агенты-модели | Отбор и сжатие схем |
|---|---|---|---|
| КП1 · идея (октябрь) | — | 5 этапов конвейера, план на LangGraph | — |
| КП2 · мок-прототип | [`PolyMCP_router`](https://github.com/Xxxkat10xxX/PolyMCP_router), коммит `1002a61` (10.11) | **5**: Planner, SchemaPruner, Synthesizer, Executor, Condenser-Critic | агент 2: ключевые слова + **модель** решает, какие поля схемы оставить |
| КП3 · итерация 1 | этот репозиторий, коммит `dc1d836` (20.11) | **4**: Planner, Synthesizer, Executor, Condenser-Critic | **алгоритм**: BM25 top-5 + `prune_schema`, 0 токенов |
| КП3 · итерация 2 | коммит `bb98090` (20.11) | **4**, с меньшим числом вызовов | алгоритм |
| Конечная версия | `main` | **4** (по умолчанию) | алгоритм |
| Агент 2 возвращён | `main`, `POLYMCP_SELECTOR=llm` | **5** — по выбору | **модель**: отбор и сжатие, как на КП2 |

## КП2 — пять LLM-агентов

Мок-прототип на 20 инструментах-заглушках (`mock_mcp_registry.json`): каждый этап конвейера вызывал модель.

1. **Planner** — раскладывает запрос в граф шагов (DAG) и перепланирует при нехватке данных.
2. **SchemaPruner** — отбирает топ-3 инструмента по ключевым словам и **моделью** выбирает, какие поля их
   JSON-схем оставить (`keep_properties`); ответ кэшируется на сервер, чтобы не спрашивать трижды за шаг.
3. **Synthesizer** — синтезирует аргументы вызова с учётом памяти предыдущих шагов, проверяет безопасность.
4. **Executor** — вызывает инструмент и при ошибке исправляет аргументы (self-healing).
5. **Condenser-Critic** — сжимает ответ сервера в факты для следующих шагов и проверяет финальный ответ.

Ядро агента 2 на КП2 (`agent_2_pruner.py`, коммит `1002a61`):

```python
SYSTEM_PROMPT = (
    "Ты — SchemaPrunerAgent в системе PolyMCP Router. "
    "Проанализируй инструкцию подзадачи (SubTask) и список параметров (properties) JSON-схемы инструмента. "
    "Оставь в списке keep_properties только те параметры, которые нужны для вызова: ..."
    "Исключи избыточные технические поля (timeout_ms, include_metadata, output_format, sort_order)."
)

# Используем кэш ключей по домену сервера, чтобы не делать 3 одинаковых HTTP-запроса на одном шаге
if server_name in self._server_keys_cache:
    selected_keys = set(self._server_keys_cache[server_name])
else:
    properties_brief = {k: v.get("description", "") for k, v in raw_properties.items()}
    user_prompt = (
        f"Подзадача (step_id={subtask.step_id}): {subtask.instruction}\n"
        f"Инструмент: {tool_name} (сервер: {server_name})\n"
        f"Обязательные поля (required): {required_fields}\n"
        f"Поля схемы (properties): {json.dumps(properties_brief, ensure_ascii=False)}\n"
        "Верни список нужных полей в keep_properties."
    )
    llm_result = call_llm_structured(
        system_prompt=self.SYSTEM_PROMPT,
        user_prompt=user_prompt,
        response_schema=_SelectedKeysWrapper,
    )
    selected_keys = set(llm_result.keep_properties)
    self._server_keys_cache[server_name] = set(selected_keys)
```

> Бенчмарк КП2 (таблица «Legroom / AttnCompress / Recall@3 / Pass@1» по категориям AgentBench, GAIA,
> MultiAgentBench, ProtocolBench, SWE-bench) считался на этих 20 моках и синтетических задачах — это проверка
> идеи, а не замер на реальных серверах. Реальные замеры начинаются с КП3.

## После КП2 — агент 2 стал алгоритмом

Система существует ради экономии входных токенов, а агент 2 сам тратил их на каждом шаге: на список
инструментов, их параметры и описания. Поэтому при переходе на реальные MCP-серверы его заменили алгоритмом,
который делает ту же работу без модели:

- **отбор** — BM25 по имени, описанию и параметрам инструментов сервера шага, топ-5; запрос — английская
  подсказка `tool_hint`, которую пишет Planner, и цель шага;
- **сжатие** — `prune_schema`: оставляет то, что нужно для корректного вызова (типы, enum, required,
  первая фраза описаний), и выкидывает остальное (`default`, `examples`, `title`, `format`…).

Цена агента 2 против алгоритма измерена без модели (`python -m bench.selection`: 55 шагов плана,
каталог из 78 реальных инструментов):

| | Алгоритм (BM25 + `prune_schema`) | Агент 2 (модель) |
|---|---|---|
| Запросов к модели на шаг | 0 | 1, на каждом шаге |
| Входных токенов на отбор и сжатие | 0 | **1 275** в среднем, **1 979** на каталоге GitHub (57 инструментов) |
| Схемы, которые уходят исполнителю | ~670 токенов (5 сжатых схем) | меньше: агент оставляет только нужные шагу поля |
| Recall@3 нужного инструмента | 100% с подсказкой планировщика | ждёт прогона с моделью |

Агент тратит на подготовку схем почти вдвое больше токенов, чем стоят сами пять сжатых схем, — то есть
съедает ту экономию, ради которой написан PolyMCP.

## КП3 — две итерации четырёхагентной системы

Конвейер на реальных MCP-серверах (PostgreSQL, shell, GitHub) измерен на демо-стенде: 17 задач,
модель `gpt-6-luna`.

**Итерация 1** (`dc1d836`): Executor заканчивал шаг пустым «DONE», Condenser отдельным вызовом сжимал вывод
сервера в факты, Critic писал ответ на каждой задаче.

**Итерация 2** (`bb98090`): Executor сам пишет факты шага (а для плана из одного шага — сразу ответ),
Condenser остался запасным звеном, Critic вызывается только при нескольких шагах.

| 17 задач, 42 инструмента | Итерация 1 | Итерация 2 |
|---|---:|---:|
| Решено задач (42 / 69 инструментов) | 17/17 · 16/17 | 16/17 · 16/17 |
| Вызовов модели на задачу | 6,1 | **4,4** |
| Время на задачу, с | 15,6 | **9,0** |
| Входных токенов на задачу | 4 770 | **3 505** |
| Стоимость 17 задач, ₽ (42 / 69) | 2,87 · 3,02 | **2,09 · 2,54** |

Вызовов модели на задачу по агентам:

| | Planner | Synthesizer | Executor | Condenser | Critic |
|---|---:|---:|---:|---:|---:|
| Итерация 1 | 1,12 | 1,41 | 2,06 | 0,41 | 1,12 |
| Итерация 2 | 1,18 | 1,35 | 1,59 | 0 | 0,29 |

> **Оговорки.** В коммите `bb98090` одновременно настроены рассуждения модели по агентам, поэтому часть
> экономии — их заслуга. На 42 инструментах точность снизилась на одну задачу — «самый первый коммит»: GitHub
> отдаёт коммиты от новых к старым, а у шага лимит 4 вызова. Сравнение цен с baseline в этих прогонах
> несимметрично (baseline работал без рассуждений) — подробности в README, раздел «Бенчмарки».

## Конечная версия — четыре агента и алгоритм

| # | Звено | Модель? |
|:-:|---|:-:|
| 1 | Planner — граф шагов и подсказка для отбора | да |
| — | Selector — BM25 top-5 + `prune_schema` | нет, алгоритм (на КП2 — агент 2) |
| 2 | Synthesizer + Policy Guard — выбор вызова и проверка кодом | да |
| 3 | Executor — вызов сервера, self-healing, факты или ответ | да |
| 4 | Critic (+ запасной Condenser) — ответ по фактам многошагового плана | да, только при нескольких шагах |

## Агент 2 возвращён — по выбору

Пятого агента можно включить одной настройкой: `POLYMCP_SELECTOR=llm` (в интерфейсе — режим
«PolyMCP · 5 агентов», в консоли `--agents 5`, в API модель `polymcp5`). Он делает то же, что SchemaPruner
на КП2, но одним вызовом на шаг: выбирает до 5 инструментов сервера и для каждого — нужные шагу параметры;
обязательные параметры остаются всегда, после этого схема дочищается алгоритмически. Если ответ модели
непригоден, срабатывают BM25 и `prune_schema` — это видно в трассе. Код — `polymcp/agents/selector.py`:

```python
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
    """5-й агент: отбор инструментов и сжатие их схем моделью — одним вызовом на шаг."""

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
        selection.raw_tokens = count_tokens([openai_tool(t, pruned=False) for t in originals[: self.top_k]])
        return selection
```

Окупается ли агент точностью, покажут прогоны с моделью на одних и тех же задачах:

```bash
python -m bench.selection --llm-selector
```

```bash
python -m bench.run --modes polymcp,polymcp5
```

Первая команда сравнивает отбор модели и алгоритма на тех же 55 шагах, вторая — итог по задачам: точность,
вызовы модели, токены, время и стоимость обеих версий рядом.
