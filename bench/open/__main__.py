"""Открытые бенчмарки: python -m bench.open <бенчмарк> [параметры].

    python -m bench.open agentbench-db --limit 20
    python -m bench.open agentbench-db --engine mysql --types select --catalog large
    python -m bench.open gaia --level 1 --text-only --limit 20          (нужен HF_TOKEN или --data-dir)
    python -m bench.open swebench --limit 5 --modes polymcp
    python -m bench.open agentbench-db --limit 20 --fault-rate 0.2       (сбои серверов, как Fail-Storm)

Каждый прогон — реальные вызовы модели; цена зависит от числа задач и режимов.
"""

from __future__ import annotations

import argparse
import asyncio

from bench.open import agentbench_db, gaia, swebench

BENCHMARKS = {"agentbench-db": agentbench_db, "gaia": gaia, "swebench": swebench}


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m bench.open", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="benchmark", required=True)
    for name, module in BENCHMARKS.items():
        p = sub.add_parser(name, help=(module.__doc__ or "").strip().splitlines()[0])
        p.add_argument("--modes", default="polymcp,baseline",
                       help="polymcp (4 агента + алгоритм), polymcp5 (5 агентов), baseline")
        p.add_argument("--limit", type=int, default=0, help="сколько задач (0 — все)")
        p.add_argument("--offset", type=int, default=0)
        p.add_argument("--concurrency", type=int, default=2)
        p.add_argument("--catalog", choices=["none", "demo", "large"], default="none",
                       help="добавить к серверам задачи весь каталог демо-стенда (42 или 69 инструментов)")
        p.add_argument("--fault-rate", type=float, default=0.0,
                       help="доля вызовов инструментов, которые вернут сбой сервера (по мотивам Fail-Storm)")
        p.add_argument("--out", default="", help="куда писать результаты (по умолчанию bench/results)")
        module.add_arguments(p)
    args = parser.parse_args()
    asyncio.run(BENCHMARKS[args.benchmark].run(args))


if __name__ == "__main__":
    main()
