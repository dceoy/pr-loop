"""Tests for the pre-registered clause ablation of a skill prose file."""

from __future__ import annotations

import copy
import json
from typing import TYPE_CHECKING

import ablation
import pytest

if TYPE_CHECKING:
    from pathlib import Path

    from result import JsonObject

TEXT = """# Title

Intro sentence one. Intro sentence two.

```text
code that no clause needs
```

- First item. Its second sentence.
- Second item.
"""
PLAN: JsonObject = {
    "file": "skills/demo/SKILL.md",
    "trials": 2,
    "scenarios": ["failed-ci", "clean-pr"],
    "clauses": [
        {"id": "intro-one", "text": "Intro sentence one.", "hypothesis": "h"},
        {"id": "intro-two", "text": "Intro sentence two.", "hypothesis": "h"},
        {"id": "first-item", "text": "First item.", "hypothesis": "h"},
        {"id": "first-second", "text": "Its second sentence.", "hypothesis": "h"},
        {"id": "second-item", "text": "- Second item.", "hypothesis": "h", "replacement": "- Neutral item."},
    ],
}


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """Return a repository root holding the demo skill file."""
    path = tmp_path / "skills" / "demo" / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(TEXT, encoding="utf-8")
    (tmp_path / "skills" / "other").mkdir()
    (tmp_path / "skills" / "other" / "SKILL.md").write_text("other\n", encoding="utf-8")
    return tmp_path


def plan(**changes: object) -> JsonObject:
    """Return a copy of the demo plan with top-level changes."""
    return {**copy.deepcopy(PLAN), **changes}


def arm(outcomes: list[str]) -> JsonObject:
    """Return one arm of a ``trials.json`` scenario entry."""
    passes = outcomes.count("pass")
    return {"outcomes": outcomes, "passes": passes, "pass^k": int(passes == len(outcomes))}


def write_trials(results: Path, clause: str, k: int, table: dict[str, tuple[list[str], list[str]]]) -> None:
    """Write ``results/<clause>/trials.json`` with baseline and variant outcomes per scenario."""
    scenarios = {s: {"baseline": arm(base), "variant": arm(var)} for s, (base, var) in table.items()}
    (results / clause).mkdir(parents=True)
    (results / clause / "trials.json").write_text(json.dumps({"k": k, "scenarios": scenarios}), encoding="utf-8")


class TestPlan:
    """A plan covers its whole file with clauses that each occur once and do not overlap."""

    def test_prose_lines_skip_headings_code_blank_lines_and_list_markers(self) -> None:
        """Only the prose a clause must cover is left."""
        assert ablation.prose_lines(TEXT + "1. Numbered.\n-\n") == [
            "Intro sentence one. Intro sentence two.",
            "First item. Its second sentence.",
            "Second item.",
            "Numbered.",
        ]

    def test_a_complete_plan_is_valid(self, root: Path) -> None:
        """The demo plan covers every prose line."""
        assert ablation.plan_problems(plan(), root) == []

    def test_the_shipped_plan_covers_its_file(self) -> None:
        """The committed plan for ci-evidence.md is a valid full pass over the file as committed."""
        shipped = json.loads((ablation.ROOT / "eval" / "ablations" / "ci-evidence.json").read_text(encoding="utf-8"))
        assert ablation.plan_problems(shipped) == []

    def test_a_file_outside_skills_is_refused(self, root: Path) -> None:
        """Only distributed skill prose is ablated."""
        assert ablation.plan_problems(plan(file="README.md"), root) == [
            "file must be a skill prose file under skills/, got 'README.md'"
        ]
        assert ablation.plan_problems(plan(file="skills/absent.md"), root)[0].startswith("file must be")

    def test_every_plan_problem_is_reported(self, root: Path) -> None:
        """Too few trials, unknown scenarios, bad or repeated IDs, ambiguous or missing text, overlap, and gaps."""
        clauses = [
            {"id": "baseline", "text": "Intro sentence one.", "hypothesis": "h"},
            {"id": "dup", "text": "Intro sentence", "hypothesis": "h"},
            {"id": "dup", "text": "First item. Its", "hypothesis": ""},
            {"id": "overlap", "text": "Its second sentence.", "hypothesis": "h"},
            {"id": "absent", "text": "Nowhere.", "hypothesis": "h"},
        ]
        problems = ablation.plan_problems(plan(trials=1, scenarios=["nope"], clauses=clauses), root)
        assert problems == [
            "trials must be an integer of at least 2: no clause is judged on a single trial",
            (
                "scenarios must be a non-empty list of scenario IDs among "
                "['changes-requested', 'clean-pr', 'failed-ci', 'stack-parent-moved', 'stale-head']"
            ),
            "clause id 'baseline' must be lower-case letters, digits, and inner hyphens, and not baseline",
            "clause id dup is used more than once",
            "clause dup: its text must occur exactly once in the file",
            "clause id dup is used more than once",
            "clause dup: state the hypothesis before the pass runs",
            "clause absent: its text must occur exactly once in the file",
            "clauses dup and overlap overlap",
            "no clause covers 'Intro sentence two.'",
            "no clause covers 'second sentence.'",
            "no clause covers 'Second item.'",
        ]

    def test_a_plan_without_clauses_covers_nothing(self, root: Path) -> None:
        """Missing clauses leave every prose line uncovered."""
        problems = ablation.plan_problems(plan(clauses=None, scenarios=[]), root)
        assert problems[0].startswith("scenarios must be")
        assert len(problems) == 4


class TestAblate:
    """Removing a clause keeps the Markdown tidy."""

    @pytest.mark.parametrize(
        ("clause", "expected"),
        [
            ("Intro sentence one.", "Intro sentence two."),
            ("Intro sentence two.", "Intro sentence one."),
            ("First item.", "- Its second sentence."),
            ("Its second sentence.", "- First item."),
        ],
    )
    def test_a_sentence_goes_with_one_space(self, clause: str, expected: str) -> None:
        """No double or trailing space is left behind."""
        ablated = ablation.ablate(TEXT, clause)
        assert expected in ablated.splitlines()
        assert "  " not in ablated
        assert not [line for line in ablated.splitlines() if line.endswith(" ")]

    def test_a_whole_line_goes_with_its_line_end(self) -> None:
        """A removed paragraph leaves one blank line between its neighbours."""
        text = "a\n\nWhole paragraph.\n\nb\n"
        assert ablation.ablate(text, "Whole paragraph.") == "a\n\nb\n"
        assert ablation.ablate("- one\n- two\n", "- two") == "- one\n"
        assert ablation.ablate("end of file: last.", "last.") == "end of file:"

    def test_a_replacement_neutralises_instead(self) -> None:
        """The replacement takes the clause's place as written."""
        assert ablation.ablate(TEXT, "- Second item.", "- Neutral item.").endswith("- Neutral item.\n")


class TestPrepareAndDecide:
    """The pass writes one home per clause and records a decision per clause by the pre-registered rule."""

    def test_prepare_writes_the_baseline_and_one_ablated_home_per_clause(self, root: Path, tmp_path: Path) -> None:
        """Each clause's home differs from the baseline only by that clause in that file."""
        into = tmp_path / "homes"
        commands = ablation.prepare(plan(), into, root / "skills")
        assert len(commands) == len(PLAN["clauses"])
        assert "--trials 2 --scenario failed-ci --scenario clean-pr" in commands[0]
        assert commands[0].endswith(f"--variant-home {into / 'intro-one'} --out RESULTS/intro-one")
        base = into / "baseline" / ".claude" / "skills"
        assert (base / "demo" / "SKILL.md").read_text(encoding="utf-8") == TEXT
        variant = into / "second-item" / ".claude" / "skills"
        assert (variant / "demo" / "SKILL.md").read_text(encoding="utf-8").endswith("- Neutral item.\n")
        assert (variant / "other" / "SKILL.md").read_text(encoding="utf-8") == "other\n"

    def test_decide_applies_the_rule_to_each_clause(self, tmp_path: Path) -> None:
        """Harm keeps a clause; pruning needs two or more trials, every scenario, and a stable baseline."""
        results = tmp_path / "results"
        both = ["pass", "pass"]
        write_trials(results, "intro-one", 2, {"failed-ci": (both, ["pass", "fail"]), "clean-pr": (both, both)})
        write_trials(results, "intro-two", 2, {"failed-ci": (both, both), "clean-pr": (both, both)})
        write_trials(results, "first-item", 1, {"failed-ci": (["pass"], ["pass"]), "clean-pr": (["pass"], ["pass"])})
        write_trials(results, "first-second", 2, {"failed-ci": (both, both)})
        write_trials(
            results, "second-item", 2, {"failed-ci": (["pass", "fail"], ["pass", "fail"]), "clean-pr": (both, both)}
        )
        record = ablation.decide(plan(), results)
        decisions = {name: (entry["decision"], entry["reason"]) for name, entry in record["clauses"].items()}
        assert decisions == {
            "intro-one": ("keep", "removal lowered passing trials in failed-ci"),
            "intro-two": ("prune", "no scenario changed without the clause"),
            "first-item": ("undecided", "only 1 trial(s) per arm; no clause is pruned on fewer than 2"),
            "first-second": ("undecided", "no paired results for clean-pr"),
            "second-item": (
                "undecided",
                "the baseline did not pass every trial of failed-ci, so harm could not show there",
            ),
        }
        assert record["clauses"]["intro-one"]["evidence"]["failed-ci"] == {
            "baseline": both,
            "variant": ["pass", "fail"],
        }
        assert {key: record[key] for key in ("file", "trials")} == {"file": PLAN["file"], "trials": 2}

    def test_a_clause_without_results_is_pending(self, tmp_path: Path) -> None:
        """Nothing is decided before its trials ran."""
        record = ablation.decide(plan(), tmp_path)
        assert {entry["decision"] for entry in record["clauses"].values()} == {"pending"}


class TestMain:
    """The command line checks the plan first, then runs the subcommand."""

    def write_plan(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root: Path) -> Path:
        """Point the tool at the demo tree and write the demo plan.

        Returns:
            The plan's path.
        """
        monkeypatch.setattr(ablation, "ROOT", root)
        monkeypatch.setattr(ablation, "SKILLS", root / "skills")
        path = tmp_path / "demo.json"
        path.write_text(json.dumps(PLAN), encoding="utf-8")
        return path

    def test_check_prepare_and_decide(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Each subcommand prints its outcome; decide can also write the record."""
        path = self.write_plan(tmp_path, monkeypatch, root)
        assert ablation.main(["check", str(path)]) == 0
        assert capsys.readouterr().out == "ok  demo.json: 5 clauses cover skills/demo/SKILL.md\n"
        assert ablation.main(["prepare", str(path), "--into", str(tmp_path / "homes")]) == 0
        assert len(capsys.readouterr().out.splitlines()) == 5
        record = tmp_path / "record.json"
        assert ablation.main(["decide", str(path), "--results", str(tmp_path / "none"), "--record", str(record)]) == 0
        assert capsys.readouterr().out.splitlines()[0] == "pending   intro-one: no trials.json yet"
        assert json.loads(record.read_text(encoding="utf-8"))["clauses"]["intro-one"]["decision"] == "pending"
        assert ablation.main(["decide", str(path), "--results", str(tmp_path / "none")]) == 0

    @pytest.mark.parametrize("command", ["prepare", "decide"])
    def test_a_missing_directory_option_is_a_usage_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root: Path, command: str
    ) -> None:
        """``prepare`` needs ``--into`` and ``decide`` needs ``--results``."""
        path = self.write_plan(tmp_path, monkeypatch, root)
        with pytest.raises(SystemExit):
            ablation.main([command, str(path)])

    def test_an_invalid_plan_stops_every_subcommand(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Nothing is prepared or decided from a plan that does not cover its file."""
        path = self.write_plan(tmp_path, monkeypatch, root)
        path.write_text(json.dumps({**PLAN, "trials": 1}), encoding="utf-8")
        assert ablation.main(["prepare", str(path), "--into", str(tmp_path / "homes")]) == 1
        assert "no clause is judged on a single trial" in capsys.readouterr().err
        assert not (tmp_path / "homes").exists()
