"""Офлайн-бенчмарк отбора и guard: регрессия в Selector или Policy Guard ловится без модели."""

import os

from bench import selection


async def test_selection_benchmark_without_model(monkeypatch):
    # GitHub-бинарника в CI может не быть: его шаги пропускаются, остальное считается
    monkeypatch.setenv("GITHUB_MCP_BIN", os.environ.get("GITHUB_MCP_BIN", "/nonexistent/github-mcp-server"))
    report = await selection.evaluate(selection.CONFIG)
    summary = report["summary"]

    assert summary["guard"]["accuracy"] == 1.0, [g for g in report["guard"] if not g["ok"]]
    assert summary["all"]["steps"] >= 20
    assert summary["all"]["recall@3"] >= 0.95  # при подсказке планировщика нужный инструмент в top-3
    assert summary["all"]["schema_reduction_vs_catalog"] > 0.5  # 5 сжатых схем против всего каталога
    assert 0 < summary["all"]["pruning_only"] < 1
    if "github" not in report["servers"]:
        assert report["skipped_steps"] and all(s["server"] != "github" for s in report["steps"])
    markdown = selection.render_markdown(report)
    assert "Recall@3" in markdown and "не официальные наборы" in markdown
