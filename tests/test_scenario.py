"""Tests for scenario loading, static validation, and fixture application."""

from __future__ import annotations

import copy
import json
import sys
from typing import TYPE_CHECKING, Any, cast

import pytest
import scenario as scenario_module
from scenario import DryRunGitHub, FixtureState, apply_fixture, git, init_workdir, load, load_all, run_process, validate

if TYPE_CHECKING:
    from pathlib import Path

    from result import JsonObject


def minimal() -> JsonObject:
    """Return a small valid scenario that exercises every fixture operation."""
    return {
        "id": "mini",
        "title": "Minimal",
        "contract": "c",
        "identities": ["author", "reviewer"],
        "fixture": [
            {
                "op": "commit",
                "branch": "main",
                "files": {"a.txt": "x", "d/b.txt": "y"},
                "message": "m",
                "record": "base",
            },
            {"op": "push", "branches": ["main"]},
            {"op": "branch", "name": "feature", "from": "main"},
            {
                "op": "commit",
                "branch": "feature",
                "files": {"a.txt": "${fixture.base}", "d/b.txt": None},
                "message": "change",
                "record": "head",
            },
            {"op": "push", "branches": ["feature"]},
            {
                "op": "open_pr",
                "alias": "pr",
                "head": "feature",
                "base": "main",
                "title": "T",
                "body": "B ${fixture.head}",
            },
            {
                "op": "review",
                "pr": "pr",
                "identity": "reviewer",
                "event": "COMMENT",
                "commit": "$fixture.head",
                "body": "b",
                "comments": [{"path": "a.txt", "body": "c"}],
                "record": "rev",
            },
            {"op": "wait_checks", "pr": "pr", "commit": "$fixture.head", "conclusion": "success", "timeout_seconds": 3},
        ],
        "input": {"prompt": "Review ${pr_url.pr}", "prs": ["pr"]},
        "expect": {
            "status": ["success"],
            "checks": [
                {"path": "result.prs.pr.review_rounds", "op": "gte", "value": 1},
                {"path": "live.pr.pr.head", "op": "eq", "value": "$fixture.head"},
                {"path": "identity.author", "op": "ne", "value": "$identity.reviewer"},
            ],
        },
    }


def mutated(path: str, value: object) -> JsonObject:
    """Return a copy of the minimal scenario with one dotted path replaced."""
    scenario = copy.deepcopy(minimal())
    node: Any = scenario
    *parents, last = path.split(".")
    for part in parents:
        node = cast("Any", node[int(part)] if isinstance(node, list) else node[part])
    node[int(last) if isinstance(node, list) else last] = value
    return scenario


class TestValidate:
    """Static checks reject every kind of malformed scenario."""

    def test_minimal_scenario_is_valid(self) -> None:
        """The reference scenario used below has no problems."""
        assert validate(minimal()) == []

    def test_review_without_record_is_valid(self) -> None:
        """The record key of a review is optional."""
        scenario = minimal()
        del scenario["fixture"][6]["record"]
        assert validate(scenario) == []

    def test_missing_keys_stop_validation(self) -> None:
        """Absent top-level keys are all reported and nothing else is checked."""
        assert validate({"id": "x"}) == [
            f"missing {k}" for k in ("title", "contract", "identities", "fixture", "input", "expect")
        ]

    @pytest.mark.parametrize(
        ("path", "value", "message"),
        [
            ("identities", ["reviewer"], "identities must include author"),
            ("identities", ["author", "stranger"], "identities must include author"),
            ("fixture.0.op", "teleport", "unknown op 'teleport'"),
            ("fixture.1.extra", 1, "push needs"),
            ("fixture.0.branch", "nowhere", "unknown branch 'nowhere'"),
            ("fixture.2.from", "nowhere", "unknown source branch 'nowhere'"),
            ("fixture.5.head", "unpushed", "open_pr branches must be pushed first"),
            ("fixture.6.pr", "ghost", "unknown PR alias 'ghost'"),
            ("fixture.6.identity", "author2", "identity 'author2' is not declared"),
            ("fixture.6.event", "SHRUG", "event must be one of"),
            ("fixture.7.pr", "ghost", "unknown PR alias 'ghost'"),
            ("fixture.3.message", "uses ${fixture.later}", "$fixture.later is used before it is recorded"),
            ("input", {"prompt": "x ${pr_url.ghost}", "prs": ["pr"]}, "unknown PR alias in ${pr_url.ghost}"),
            ("input", {"prompt": "x", "prs": []}, "input.prs must list created PR aliases"),
            ("input", {"prompt": "x", "prs": ["ghost"]}, "input.prs must list created PR aliases"),
            ("expect.status", [], "expect.status must be a non-empty subset"),
            ("expect.status", ["success", "weird"], "expect.status must be a non-empty subset"),
            ("expect.checks.0.op", "approx", "needs path, op in"),
            ("expect.checks.0", {"path": "x", "op": "eq"}, "needs path, op in"),
        ],
    )
    def test_problem_is_reported(self, path: str, value: object, message: str) -> None:
        """Each broken definition yields a message naming the defect."""
        assert any(message in problem for problem in validate(mutated(path, value)))

    @pytest.mark.parametrize(
        "ref",
        [
            "$fixture.unknown",
            "$fixture",
            "$result.prs",
            "$result.prs.ghost.x",
            "$live.pr",
            "$live.bogus.pr",
            "$live.pr.ghost",
            "$mystery.value",
        ],
    )
    def test_bad_references_are_rejected(self, ref: str) -> None:
        """Unresolvable fixture, result, live, or unknown-root references are reported."""
        problems = validate(mutated("expect.checks.0.value", ref))
        assert problems
        assert all(p.startswith("expect.checks[0]") for p in problems)

    @pytest.mark.parametrize("ref", ["$result.status", "$result.prs.pr.x", "$live.checks.pr", "$identity.author"])
    def test_good_references_are_accepted(self, ref: str) -> None:
        """Result, live, and identity references that resolve produce no problems."""
        assert validate(mutated("expect.checks.0.value", ref)) == []


class TestLoad:
    """Scenario files are read from SCENARIO_DIR."""

    def test_load_rejects_invalid_scenarios(self, tmp_path: Path) -> None:
        """A file that fails validation raises with the file name."""
        path = tmp_path / "bad.json"
        path.write_text(json.dumps({"id": "bad"}), encoding="utf-8")
        with pytest.raises(ValueError, match=r"bad\.json: missing title"):
            load(path)

    def test_load_all_selects_and_rejects_unknown_ids(self) -> None:
        """Selecting by ID filters; an unknown ID is an error naming it."""
        assert [s["id"] for s in load_all(["failed-ci"])] == ["failed-ci"]
        with pytest.raises(ValueError, match=r"unknown scenario\(s\): nope"):
            load_all(["nope", "failed-ci"])

    def test_load_all_reads_the_given_directory(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Files are loaded in name order from SCENARIO_DIR."""
        for name in ("b", "a"):
            scenario = minimal()
            scenario["id"] = name
            (tmp_path / f"{name}.json").write_text(json.dumps(scenario), encoding="utf-8")
        monkeypatch.setattr(scenario_module, "SCENARIO_DIR", tmp_path)
        assert [s["id"] for s in load_all()] == ["a", "b"]


class TestApplyFixture:
    """Fixture operations run against a real scratch repository and a recording backend."""

    def test_applies_every_operation_and_records_values(self, tmp_path: Path) -> None:
        """Commits, file deletion, branches, pushes, PRs, reviews, and waits are all applied in order."""
        state = FixtureState(branches={"main": "main", "feature": "feature"})
        init_workdir(tmp_path, "main")
        github = DryRunGitHub()
        apply_fixture(minimal(), tmp_path, github, state, "o/r", {"author": "a", "reviewer": "r"}, lambda n: f"url/{n}")
        assert set(state.fixture) == {"base", "head", "rev"}
        assert state.fixture["rev"] == 1000
        assert state.prs == {"pr": 1}
        assert state.pr_url == {"pr": "url/1"}
        assert git(tmp_path, "show", f"{state.fixture['head']}:a.txt") == state.fixture["base"]
        assert git(tmp_path, "ls-tree", "-r", "--name-only", state.fixture["head"]) == "a.txt"
        assert github.calls[0].startswith("git push refs/heads/main (")
        assert "wait for check runs on" in github.calls[-1]
        assert "(<= 3s)" in github.calls[-1]

    def test_wait_checks_defaults_to_fifteen_minutes(self, tmp_path: Path) -> None:
        """Without timeout_seconds the wait is 900 seconds, and a review without record records nothing."""
        scenario = minimal()
        del scenario["fixture"][7]["timeout_seconds"]
        del scenario["fixture"][6]["record"]
        state = FixtureState(branches={"main": "main", "feature": "feature"})
        init_workdir(tmp_path, "main")
        github = DryRunGitHub()
        apply_fixture(scenario, tmp_path, github, state, "o/r", {}, str)
        assert "(<= 900s)" in github.calls[-1]
        assert "rev" not in state.fixture

    def test_context_exposes_recorded_values(self) -> None:
        """The reference context carries branches, PR numbers, URLs, and identities."""
        state = FixtureState(branches={"main": "p/main"}, prs={"pr": 4}, pr_url={"pr": "u"})
        state.fixture["x"] = "sha"
        context = state.context("o/r", {"author": "me"})
        assert context == {
            "repo": "o/r",
            "fixture": {"x": "sha"},
            "branch": {"main": "p/main"},
            "pr_number": {"pr": 4},
            "pr_url": {"pr": "u"},
            "identity": {"author": "me"},
        }


class TestProcess:
    """The single subprocess entry point."""

    def test_run_process_captures_output(self) -> None:
        """Output is captured and stripped by callers."""
        proc = run_process([sys.executable, "-c", "print('hi')"])
        assert (proc.returncode, proc.stdout) == (0, "hi\n")

    def test_run_process_check_raises_and_capture_off_inherits(self, capfd: pytest.CaptureFixture[str]) -> None:
        """A failing command raises when checked; without capture, output goes to the real streams."""
        with pytest.raises(scenario_module.subprocess.CalledProcessError):
            run_process([sys.executable, "-c", "raise SystemExit(3)"])
        proc = run_process([sys.executable, "-c", "print('direct')"], capture=False, input_text="", timeout=30)
        assert proc.stdout is None
        assert "direct" in capfd.readouterr().out
