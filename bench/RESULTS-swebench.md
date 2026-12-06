# SWE-bench Verified — патчи для официальной проверки

Задач: 1 · модель: `aitunnel:fake` · 2026-12-06T14:36:55+00:00

| Режим | Патчей (непустых) | Prompt-токенов на задачу | Вызовов модели | ₽ |
|---|---:|---:|---:|---:|
| polymcp | 0/1 | 400 | 4.0 | 0.00 |

Решённость считает только официальная обвязка (Docker):

```bash
pip install swebench
python -m swebench.harness.run_evaluation --dataset_name princeton-nlp/SWE-bench_Verified --predictions_path /tmp/claude-0/s/260503983062/scratchpad/openres/swebench-polymcp.jsonl --run_id polymcp-polymcp --max_workers 4
```
