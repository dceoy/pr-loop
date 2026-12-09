"""Tests for the skill prose byte budgets."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import budget

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def tree(root: Path, files: dict[str, str]) -> None:
    """Write skill files under ``root``."""
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


class TestBudget:
    """The report tracks every skill prose file, keeps budgets, and fails on staleness or growth past a budget."""

    def test_measure_lists_only_skill_markdown_in_order(self, tmp_path: Path) -> None:
        """Every ``skills/**/*.md`` file by repository-relative path, in sorted order; nothing else."""
        tree(
            tmp_path,
            {"skills/b/SKILL.md": "bb", "skills/a/references/r.md": "a", "skills/a/x.txt": "x", "README.md": "r"},
        )
        assert budget.measure(tmp_path) == {"skills/a/references/r.md": 1, "skills/b/SKILL.md": 2}

    def test_write_then_check_passes_and_keeps_raised_budgets(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A new file's budget is its size; a budget raised by hand survives a later write."""
        report = tmp_path / "eval" / "skill-bytes.json"
        report.parent.mkdir()
        tree(tmp_path, {"skills/a/SKILL.md": "abcd"})
        assert budget.main(["write"], tmp_path, report) == 0
        assert "1 files, 4 of 4 bytes" in capsys.readouterr().out
        data = json.loads(report.read_text(encoding="utf-8"))
        assert data == {"files": {"skills/a/SKILL.md": {"bytes": 4, "budget": 4}}, "total": {"bytes": 4, "budget": 4}}
        data["files"]["skills/a/SKILL.md"]["budget"] = 10
        data["total"]["budget"] = 12
        report.write_text(json.dumps(data), encoding="utf-8")
        tree(tmp_path, {"skills/a/SKILL.md": "abcdefgh"})
        assert budget.main(["write"], tmp_path, report) == 0
        rewritten = json.loads(report.read_text(encoding="utf-8"))
        assert rewritten["files"]["skills/a/SKILL.md"] == {"bytes": 8, "budget": 10}
        assert rewritten["total"] == {"bytes": 8, "budget": 12}
        assert budget.main(["check"], tmp_path, report) == 0

    def test_check_reports_a_stale_report_and_every_budget_exceeded(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Growth without a regenerated report is stale; growth past a budget names the file and the total."""
        report = tmp_path / "skill-bytes.json"
        tree(tmp_path, {"skills/a/SKILL.md": "abcd", "skills/b/SKILL.md": "ab"})
        budget.main(["write"], tmp_path, report)
        tree(tmp_path, {"skills/a/SKILL.md": "abcdef"})
        assert budget.main(["check"], tmp_path, report) == 1
        err = capsys.readouterr().err.splitlines()
        assert err == [
            "the report is stale; run `python3 eval/harness/budget.py write` and commit eval/skill-bytes.json",
            "skills/a/SKILL.md is 6 bytes, over its budget of 4 (+2)",
            "skills/ prose is 8 bytes in total, over its budget of 6 (+2)",
        ]
        budget.main(["write"], tmp_path, report)
        capsys.readouterr()
        assert budget.main(["check"], tmp_path, report) == 1
        assert "stale" not in capsys.readouterr().err

    def test_check_without_a_report_is_stale(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """No committed report means the sizes are untracked; a new file is within its implicit budget."""
        tree(tmp_path, {"skills/a/SKILL.md": "abcd"})
        assert budget.main(["check"], tmp_path, tmp_path / "absent.json") == 1
        assert capsys.readouterr().err.splitlines() == [
            "the report is stale; run `python3 eval/harness/budget.py write` and commit eval/skill-bytes.json",
            "skills/ prose is 4 bytes in total, over its budget of 0 (+4)",
        ]

    def test_the_committed_report_is_current(self) -> None:
        """``eval/skill-bytes.json`` describes the tree as committed and every file is within its budget."""
        assert budget.problems(budget.load() or {}, budget.measure()) == []
