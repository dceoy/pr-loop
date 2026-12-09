"""Tests for the pre-registered clause ablation of a skill prose file."""

from __future__ import annotations

import copy
import json
import shutil
from functools import partial
from types import SimpleNamespace
from typing import TYPE_CHECKING

import ablation
import pytest
from fingerprint import home_fingerprint, tree_fingerprint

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


def write_trials(
    results: Path,
    clause: str,
    k: int,
    table: dict[str, tuple[list[str], list[str]]],
    skills: Path | None = None,
    prepared: JsonObject | None = None,
) -> None:
    """Write ``results/<clause>/trials.json`` with baseline and variant outcomes per scenario.

    The trials record the skill-tree fingerprints that ``prepared`` (the demo plan by default) gives the clause over
    ``skills``; without ``skills`` they record none, like trials run without agent homes.
    """
    scenarios = {s: {"baseline": arm(base), "variant": arm(var)} for s, (base, var) in table.items()}
    fingerprints = ablation.fingerprints(prepared or plan(), skills)[clause] if skills else {}
    (results / clause).mkdir(parents=True)
    (results / clause / "trials.json").write_text(
        json.dumps({"k": k, "skills": fingerprints, "scenarios": scenarios}), encoding="utf-8"
    )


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

    @pytest.mark.parametrize(
        "file",
        [
            "skills/../skills/demo/SKILL.md",
            "skills/demo/../demo/SKILL.md",
            "skills/./demo/SKILL.md",
            "skills//demo/SKILL.md",
            "/skills/demo/SKILL.md",
            "skills\\demo\\SKILL.md",
            "skills/demo",
            "skills/other/notes.txt",
            None,
        ],
    )
    def test_a_file_that_is_not_a_normalized_markdown_path_is_refused(self, root: Path, file: object) -> None:
        """Parent, current, and empty components, absolute paths, and non-Markdown files never pass ``check``."""
        (root / "skills" / "other" / "notes.txt").write_text("notes\n", encoding="utf-8")
        assert ablation.plan_problems(plan(file=file), root) == [
            f"file must be a skill prose file under skills/, got {file!r}"
        ]

    def test_a_file_linked_outside_the_skills_tree_is_refused(self, root: Path) -> None:
        """A link below ``skills/`` that resolves outside it is neither checked nor prepared."""
        outside = root / "outside.md"
        outside.write_text(TEXT, encoding="utf-8")
        (root / "skills" / "demo" / "LINK.md").symlink_to(outside)
        linked = plan(file="skills/demo/LINK.md")
        assert ablation.plan_problems(linked, root)[0].startswith("file must be")
        with pytest.raises(ValueError, match="file must be"):
            ablation.prepare(linked, root / "homes", root / "skills")
        assert not (root / "homes").exists()

    def test_prepare_refuses_a_path_that_escapes_the_skills_tree(self, root: Path) -> None:
        """A plan that names a parent component writes nothing outside the variant home."""
        victim = root / "victim.md"
        victim.write_text(TEXT, encoding="utf-8")
        escaping = plan(file="skills/../victim.md", clauses=[{"id": "a", "text": "Intro sentence one."}])
        with pytest.raises(ValueError, match="file must be"):
            ablation.prepare(escaping, root / "homes", root / "skills")
        assert victim.read_text(encoding="utf-8") == TEXT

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

    def test_prepare_refuses_a_destination_outside_the_variant_home(
        self, root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A copied link that leads out of a home's skills tree stops the pass before the ablated text is written."""
        real = root / "skills" / "real-demo"
        (root / "skills" / "demo").rename(real)
        (root / "skills" / "demo").symlink_to(real, target_is_directory=True)
        monkeypatch.setattr(ablation, "shutil", SimpleNamespace(copytree=partial(shutil.copytree, symlinks=True)))
        with pytest.raises(ValueError, match="would be written outside"):
            ablation.prepare(plan(), tmp_path / "homes", root / "skills")
        assert (real / "SKILL.md").read_text(encoding="utf-8") == TEXT

    def test_decide_applies_the_rule_to_each_clause(self, tmp_path: Path, root: Path) -> None:
        """Harm keeps a clause; pruning needs the registered trials, every scenario, and a stable baseline."""
        results, skills = tmp_path / "results", root / "skills"
        both = ["pass", "pass"]
        write_trials(results, "intro-one", 2, {"failed-ci": (both, ["pass", "fail"]), "clean-pr": (both, both)}, skills)
        write_trials(results, "intro-two", 2, {"failed-ci": (both, both), "clean-pr": (both, both)}, skills)
        write_trials(
            results, "first-item", 1, {"failed-ci": (["pass"], ["pass"]), "clean-pr": (["pass"], ["pass"])}, skills
        )
        write_trials(results, "first-second", 2, {"failed-ci": (both, both)}, skills)
        write_trials(
            results,
            "second-item",
            2,
            {"failed-ci": (["pass", "fail"], ["pass", "fail"]), "clean-pr": (both, both)},
            skills,
        )
        record = ablation.decide(plan(), results, skills)
        decisions = {name: (entry["decision"], entry["reason"]) for name, entry in record["clauses"].items()}
        assert decisions == {
            "intro-one": ("keep", "removal lowered passing trials in failed-ci"),
            "intro-two": ("prune", "no scenario changed without the clause"),
            "first-item": ("undecided", "1 trial(s) per arm ran, not the 2 registered"),
            "first-second": ("undecided", "no results for clean-pr"),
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

    def test_evidence_must_match_the_registered_trials_and_scenarios(self, tmp_path: Path, root: Path) -> None:
        """Fewer trials than registered never prune, and an unregistered scenario never keeps."""
        results, skills = tmp_path / "results", root / "skills"
        two, three = ["pass"] * 2, ["pass"] * 3
        write_trials(results, "intro-one", 2, {"failed-ci": (two, two), "clean-pr": (two, two)}, skills)
        write_trials(
            results,
            "intro-two",
            3,
            {"failed-ci": (three, three), "clean-pr": (three, three), "stale-head": (three, ["fail"] * 3)},
            skills,
        )
        write_trials(results, "first-item", 3, {"failed-ci": (three, three), "clean-pr": (three, ["pass"] * 2)}, skills)
        (results / "first-second").mkdir()
        (results / "first-second" / "trials.json").write_text(
            json.dumps({
                "k": 3,
                "skills": ablation.fingerprints(plan(), skills)["first-second"],
                "scenarios": {"failed-ci": {"baseline": arm(three)}, "clean-pr": {}},
            }),
            encoding="utf-8",
        )
        record = ablation.decide(plan(trials=3), results, skills)
        decisions = {name: (entry["decision"], entry["reason"]) for name, entry in record["clauses"].items()}
        assert decisions == {
            "intro-one": ("undecided", "2 trial(s) per arm ran, not the 3 registered"),
            "intro-two": ("undecided", "results for unregistered scenario(s) stale-head"),
            "first-item": ("undecided", "an arm of clean-pr does not hold the 3 registered trials"),
            "first-second": ("undecided", "no paired results for clean-pr, failed-ci"),
            "second-item": ("pending", "no trials.json yet"),
        }
        assert record["trials"] == 3

    def test_a_harness_error_is_inconclusive(self, tmp_path: Path, root: Path) -> None:
        """A trial that errored in either arm leaves the clause undecided instead of kept or pruned."""
        results, skills = tmp_path / "results", root / "skills"
        three = ["pass"] * 3
        write_trials(
            results,
            "intro-one",
            3,
            {"failed-ci": (three, ["pass", "pass", "error"]), "clean-pr": (three, three)},
            skills,
        )
        write_trials(
            results,
            "intro-two",
            3,
            {"failed-ci": (["pass", "error", "pass"], three), "clean-pr": (three, three)},
            skills,
        )
        record = ablation.decide(plan(trials=3), results, skills)
        reason = "a trial of failed-ci did not complete (error); rerun it before deciding"
        assert record["clauses"]["intro-one"]["decision"] == "undecided"
        assert record["clauses"]["intro-one"]["reason"] == reason
        assert record["clauses"]["intro-two"]["reason"] == reason

    def test_a_clause_without_results_is_pending(self, tmp_path: Path, root: Path) -> None:
        """Nothing is decided before its trials ran."""
        record = ablation.decide(plan(), tmp_path, root / "skills")
        assert {entry["decision"] for entry in record["clauses"].values()} == {"pending"}


class TestUnexercisedClauses:
    """A clause that no registered scenario exercises is never pruned on passing trials (review 6259429001)."""

    def test_an_unexercised_clause_stays_undecided_but_can_still_be_kept(self, tmp_path: Path, root: Path) -> None:
        """All-pass trials leave it undecided; a measured harm still keeps it."""
        results, skills = tmp_path / "results", root / "skills"
        clauses = copy.deepcopy(PLAN["clauses"])
        clauses[0]["unexercised"] = "no scenario sets it up"
        clauses[1]["unexercised"] = "no scenario scores it"
        marked = plan(clauses=clauses)
        both = ["pass", "pass"]
        write_trials(results, "intro-one", 2, {"failed-ci": (both, both), "clean-pr": (both, both)}, skills, marked)
        write_trials(
            results, "intro-two", 2, {"failed-ci": (both, ["fail", "pass"]), "clean-pr": (both, both)}, skills, marked
        )
        record = ablation.decide(marked, results, skills)
        assert record["clauses"]["intro-one"]["decision"] == "undecided"
        assert record["clauses"]["intro-one"]["reason"] == (
            "no registered scenario exercises the clause (no scenario sets it up), so passing trials cannot prune it"
        )
        assert record["clauses"]["intro-two"]["decision"] == "keep"

    @pytest.mark.parametrize("value", ["", None, 1])
    def test_unexercised_must_state_a_reason(self, root: Path, value: object) -> None:
        """An empty or non-text ``unexercised`` is a plan problem."""
        clauses = copy.deepcopy(PLAN["clauses"])
        clauses[0]["unexercised"] = value
        assert ablation.plan_problems(plan(clauses=clauses), root) == [
            "clause intro-one: unexercised must state why no registered scenario exercises the clause"
        ]

    def test_the_shipped_plan_never_prunes_clauses_its_scenarios_do_not_exercise(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Reproduces the review: three passes per arm in every scenario once pruned new-base-invalidates."""
        shipped = json.loads((ablation.ROOT / "eval" / "ablations" / "ci-evidence.json").read_text(encoding="utf-8"))
        results = tmp_path / "results"
        three = ["pass"] * 3
        table = dict.fromkeys(shipped["scenarios"], (three, three))
        for clause in shipped["clauses"]:
            write_trials(results, clause["id"], 3, table, ablation.SKILLS, shipped)
        plan_path = ablation.ROOT / "eval" / "ablations" / "ci-evidence.json"
        assert ablation.main(["decide", str(plan_path), "--results", str(results)]) == 0
        lines = [line.split(None, 1) for line in capsys.readouterr().out.splitlines()]
        decisions = {rest.split(":", 1)[0]: decision for decision, rest in lines}
        unexercised = {
            "validate-merge-parents",
            "required-check-guidance",
            "new-base-invalidates",
            "status-change-no-restart",
            "skipped-workflow-not-success",
            "not-merge-readiness",
        }
        assert {c["id"] for c in shipped["clauses"] if "unexercised" in c} == unexercised
        assert {name for name, decision in decisions.items() if decision == "undecided"} == unexercised
        assert {name for name, decision in decisions.items() if decision == "prune"} == {
            c["id"] for c in shipped["clauses"]
        } - unexercised


class TestTrialsBoundToTrees:
    """Trial evidence counts only for the skill trees that produced it (review 6259429001)."""

    def test_a_revised_replacement_does_not_reuse_the_old_trials(self, tmp_path: Path, root: Path) -> None:
        """Reproduces the review: revising a clause's replacement under the same ID leaves the clause undecided."""
        results, skills = tmp_path / "results", root / "skills"
        both = ["pass", "pass"]
        write_trials(results, "second-item", 2, {"failed-ci": (both, both), "clean-pr": (both, both)}, skills)
        assert ablation.decide(plan(), results, skills)["clauses"]["second-item"]["decision"] == "prune"
        revised = copy.deepcopy(PLAN["clauses"])
        revised[4]["replacement"] = "- Another item."
        entry = ablation.decide(plan(clauses=revised), results, skills)["clauses"]["second-item"]
        assert (entry["decision"], entry["reason"]) == (
            "undecided",
            (
                "the variant skill tree of these trials differs from what the plan prepares now; "
                "prepare and run the clause again"
            ),
        )

    def test_an_edited_skill_tree_or_unrecorded_trees_do_not_count(self, tmp_path: Path, root: Path) -> None:
        """Any edit to the tree invalidates both arms, and trials without fingerprints never decide."""
        results, skills = tmp_path / "results", root / "skills"
        both = ["pass", "pass"]
        write_trials(results, "intro-one", 2, {"failed-ci": (both, both), "clean-pr": (both, both)}, skills)
        write_trials(results, "intro-two", 2, {"failed-ci": (both, ["fail", "fail"]), "clean-pr": (both, both)})
        (skills / "other" / "SKILL.md").write_text("edited\n", encoding="utf-8")
        record = ablation.decide(plan(), results, skills)
        for name in ("intro-one", "intro-two"):
            assert record["clauses"][name]["decision"] == "undecided"
            assert record["clauses"][name]["reason"].startswith("the baseline and variant skill tree of these trials")

    def test_the_fingerprints_match_the_homes_prepare_writes(self, tmp_path: Path, root: Path) -> None:
        """``fingerprints`` predicts the trees ``prepare`` writes, which ``e2e.py`` records per arm."""
        into = tmp_path / "homes"
        ablation.prepare(plan(), into, root / "skills")
        expected = ablation.fingerprints(plan(), root / "skills")
        for clause in PLAN["clauses"]:
            assert home_fingerprint(into / clause["id"]) == expected[clause["id"]]["variant"]
            assert home_fingerprint(into / "baseline") == expected[clause["id"]]["baseline"]
        assert len({entry["variant"] for entry in expected.values()}) == len(PLAN["clauses"])

    def test_the_fingerprints_match_prepared_homes_of_a_tree_with_links(self, tmp_path: Path, root: Path) -> None:
        """Links that ``prepare`` copies as what they lead to are fingerprinted the same way, so fresh trials match."""
        skills = root / "skills"
        (skills / "demo" / "LINK.md").symlink_to("../other/SKILL.md")
        (skills / "linked-other").symlink_to("other", target_is_directory=True)
        into = tmp_path / "homes"
        ablation.prepare(plan(), into, skills)
        assert not (into / "baseline" / ".claude" / "skills" / "demo" / "LINK.md").is_symlink()
        expected = ablation.fingerprints(plan(), skills)
        for clause in PLAN["clauses"]:
            assert home_fingerprint(into / clause["id"]) == expected[clause["id"]]["variant"]
            assert home_fingerprint(into / "baseline") == expected[clause["id"]]["baseline"]
        results = tmp_path / "results"
        both = ["pass", "pass"]
        for clause in PLAN["clauses"]:
            trials = {"failed-ci": (both, both), "clean-pr": (both, both)}
            write_trials(results, clause["id"], 2, trials, None)
            recorded = json.loads((results / clause["id"] / "trials.json").read_text(encoding="utf-8"))
            recorded["skills"] = {
                "baseline": home_fingerprint(into / "baseline"),
                "variant": home_fingerprint(into / clause["id"]),
            }
            (results / clause["id"] / "trials.json").write_text(json.dumps(recorded), encoding="utf-8")
        record = ablation.decide(plan(), results, skills)
        for clause in PLAN["clauses"]:
            assert "skill tree" not in record["clauses"][clause["id"]].get("reason", "")


class TestFingerprint:
    """A tree's fingerprint covers every file and link by path and content."""

    def test_paths_contents_and_links_count(self, tmp_path: Path) -> None:
        """Renaming, editing, or relinking changes the fingerprint; an override equals the written change."""
        tree = tmp_path / "tree"
        (tree / "a").mkdir(parents=True)
        (tree / "a" / "one.md").write_text("one", encoding="utf-8")
        (tree / "link.md").symlink_to("a/one.md")
        (tree / "empty").mkdir()
        first = tree_fingerprint(tree)
        assert first.startswith("sha256:")
        assert tree_fingerprint(tree, {"a/one.md": "two"}) != first
        (tree / "a" / "one.md").write_text("two", encoding="utf-8")
        assert tree_fingerprint(tree) == tree_fingerprint(tmp_path / "tree", {"a/one.md": "two"}) != first
        (tree / "link.md").unlink()
        (tree / "link.md").symlink_to("a/other.md")
        assert tree_fingerprint(tree) != tree_fingerprint(tree, {"link.md": "x"})

    def test_a_home_without_a_skill_tree_has_none(self, tmp_path: Path) -> None:
        """Without a home, or without ``.claude/skills`` in it, there is nothing to fingerprint."""
        assert home_fingerprint(None) is None
        assert home_fingerprint(tmp_path) is None
        (tmp_path / ".claude" / "skills").mkdir(parents=True)
        assert home_fingerprint(tmp_path) == tree_fingerprint(tmp_path / ".claude" / "skills")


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
