"""Tests for scenario loading, static validation, and fixture application."""

from __future__ import annotations

import copy
import json
import sys
from typing import TYPE_CHECKING, Any, cast

import pytest
import scenario as scenario_module
from result import resolve
from scenario import (
    DryRunGitHub,
    FixtureState,
    apply_fixture,
    eval_wording,
    fixture_file,
    git,
    init_workdir,
    load,
    load_all,
    run_process,
    validate,
)

if TYPE_CHECKING:
    from pathlib import Path

    from result import JsonObject

NO_COMMAND: list[str] = []
NO_ARGS: list[object] = []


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

    def test_text_that_the_runtime_does_not_resolve_is_not_a_reference(self) -> None:
        """Only a whole-string $path and ${path} are references; other dollar signs are literal text."""
        scenario = mutated("fixture.5.body", "costs $5 and $HOME, see ${fixture.head} and ${repo}")
        assert validate(scenario) == []

    @pytest.mark.parametrize(
        ("path", "value"),
        [
            ("input", {"prompt": "$pr_number.pr", "prs": ["pr"]}),
            ("input", {"prompt": "$fixture.rev", "prs": ["pr"]}),
            ("fixture.5.body", "$pr_number.pr"),
            ("fixture.6.body", "$pr_number.pr"),
            ("fixture.7.commit", "$fixture.rev"),
            ("fixture.3.message", "$pr_number.pr"),
            ("fixture.3.files", {"a.txt": "$pr_number.pr"}),
        ],
    )
    def test_a_whole_string_reference_that_expands_to_a_non_string_is_rejected(self, path: str, value: object) -> None:
        """An integer PR number or review ID cannot be a string field's value; ${...} is the text form."""
        assert any("is not text; interpolate it as ${" in problem for problem in validate(mutated(path, value)))

    def test_a_wait_checks_record_is_a_list_and_not_text(self) -> None:
        """A recorded list of failed checks may be compared against, but not used as a whole-string text value."""
        scenario = mutated("fixture.7.record", "failed")
        scenario["input"]["prompt"] = "$fixture.failed"
        scenario["expect"]["checks"].append({
            "path": "live.targets.pr",
            "op": "succeeded_on_targets",
            "value": "$fixture.failed",
        })
        problems = validate(scenario)
        assert problems == ["input: $fixture.failed is not text; interpolate it as ${fixture.failed} in a string field"]

    @pytest.mark.parametrize(
        ("path", "value"),
        [
            ("input", {"prompt": "${pr_number.pr} and ${fixture.rev}", "prs": ["pr"]}),
            ("input", {"prompt": "$fixture.head", "prs": ["pr"]}),
            ("input", {"prompt": "$repo", "prs": ["pr"]}),
            ("fixture.6.body", "${pr_number.pr}"),
            ("fixture.6.comments", [{"path": "a.txt", "line": "$pr_number.pr", "body": "c"}]),
        ],
    )
    def test_text_references_and_interpolations_are_accepted(self, path: str, value: object) -> None:
        """Interpolation, text-valued records, and comment objects (resolved structurally) are valid."""
        assert validate(mutated(path, value)) == []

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
            ("fixture.3.message", "uses ${fixture.later}", "fixture[3]: unknown fixture value fixture.later"),
            ("fixture.3.message", "${fixture.head}", "fixture[3]: unknown fixture value fixture.head"),
            ("fixture.3.files", {"a.txt": "${identity.stranger}"}, "fixture[3]: unknown identity"),
            ("fixture.5.title", "Review ${pr_url.ghost}", "fixture[5]: unknown PR alias in ${pr_url.ghost}"),
            ("fixture.5.title", "Review ${pr_url.pr}", "fixture[5]: unknown PR alias in ${pr_url.pr}"),
            ("fixture.5.body", "${branch.ghost}", "fixture[5]: unknown branch in branch.ghost"),
            ("fixture.5.title", "$mystery", "fixture[5]: unknown reference root in mystery"),
            ("fixture.6.body", "${mystery.value}", "fixture[6]: unknown reference root in mystery.value"),
            ("fixture.6.comments", [{"body": "${fixture.nope}"}], "fixture[6]: unknown fixture value fixture.nope"),
            ("fixture.6.commit", "$fixture.nope", "fixture[6]: unknown fixture value fixture.nope"),
            ("fixture.7.commit", "$fixture.nope", "fixture[7]: unknown fixture value fixture.nope"),
            (
                "fixture.7",
                {"op": "open_pr", "alias": "pr", "head": "feature", "base": "main", "title": "again"},
                "fixture[7]: PR alias 'pr' is already defined",
            ),
            ("input", {"prompt": "x ${pr_url.ghost}", "prs": ["pr"]}, "unknown PR alias in ${pr_url.ghost}"),
            ("input", {"prompt": "x", "prs": []}, "input.prs must list created PR aliases"),
            ("input", {"prompt": "x", "prs": ["ghost"]}, "input.prs must list created PR aliases"),
            (
                "expect.checks.0",
                {"path": "live.pr.pr.head", "op": "in", "value": ["${fixture.nope}"]},
                "expect.checks[0]: unknown fixture value fixture.nope",
            ),
            ("expect.status", [], "expect.status must be a non-empty subset"),
            ("expect.status", ["success", "weird"], "expect.status must be a non-empty subset"),
            ("expect.status", [{"status": "success"}], "expect.status must be a non-empty subset"),
            ("expect.status", [["success"]], "expect.status must be a non-empty subset"),
            ("expect.status", "success", "expect.status must be a non-empty subset"),
            ("expect.checks.0.op", "approx", "needs path, op in"),
            ("expect.checks.0", {"path": "x", "op": "eq"}, "needs path, op in"),
        ],
    )
    def test_problem_is_reported(self, path: str, value: object, message: str) -> None:
        """Each broken definition yields a message naming the defect."""
        assert any(message in problem for problem in validate(mutated(path, value)))

    @pytest.mark.parametrize("branch", ["main", "feature"])
    def test_a_pr_from_a_branch_into_itself_is_rejected_although_it_is_pushed(self, branch: str) -> None:
        """GitHub refuses a PR whose head is its base, so the definition fails before any fixture is created."""
        scenario = mutated("fixture.5.head", branch)
        scenario["fixture"][5]["base"] = branch
        assert validate(scenario) == [
            f"fixture[5]: open_pr head and base are both {branch!r}; a PR needs two different branches"
        ]

    @pytest.mark.parametrize(
        ("path", "value"),
        [
            ("fixture.0.branch", ""),
            ("fixture.0.files", {}),
            ("fixture.0.files", ["a.txt"]),
            ("fixture.0.files", {"a.txt": 1}),
            ("fixture.0.files", {"": "x"}),
            ("fixture.0.files", {"/srv/pr-loop-outside.txt": "x"}),
            ("fixture.0.files", {"../outside.txt": "x"}),
            ("fixture.0.files", {"d/../../outside.txt": "x"}),
            ("fixture.0.files", {"d/../a.txt": "x"}),
            ("fixture.0.files", {"./a.txt": "x"}),
            ("fixture.0.files", {"d//a.txt": "x"}),
            ("fixture.0.files", {".": "x"}),
            ("fixture.0.files", {".git/hooks/post-commit": "x"}),
            ("fixture.0.files", {"d/.GIT/config": "x"}),
            ("fixture.0.message", 3),
            ("fixture.0.record", "bad name"),
            ("fixture.0.record", ""),
            ("fixture.1.branches", []),
            ("fixture.1.branches", "main"),
            ("fixture.1.branches", [3]),
            ("fixture.2.name", 5),
            ("fixture.2.from", ""),
            ("fixture.5.alias", ""),
            ("fixture.5.head", None),
            ("fixture.5.base", 1),
            ("fixture.5.title", None),
            ("fixture.5.body", 1),
            ("fixture.6.pr", ["pr"]),
            ("fixture.6.identity", ""),
            ("fixture.6.event", 3),
            ("fixture.6.commit", ""),
            ("fixture.6.body", None),
            ("fixture.6.comments", "x"),
            ("fixture.6.comments", [1]),
            ("fixture.7.conclusion", ""),
            ("fixture.7.timeout_seconds", 0),
            ("fixture.7.timeout_seconds", True),
            ("fixture.7.timeout_seconds", "9"),
        ],
    )
    def test_each_invalid_field_value_is_rejected_on_its_own(self, path: str, value: object) -> None:
        """Every field the live run reads is type-checked, so no definition fails after the repository exists."""
        assert any("has an invalid value" in problem for problem in validate(mutated(path, value)))

    @pytest.mark.parametrize(
        ("path", "value", "message"),
        [
            ("fixture.1.branches", ["main", "ghost"], "unknown branch 'ghost' in push"),
            ("fixture.2.name", "main", "branch 'main' is already defined"),
            ("fixture.0", "commit", "fixture[0]: must be an object"),
            ("fixture.0.op", ["commit"], "unknown op"),
            ("fixture", {}, "fixture must be a list"),
            ("input", [], "input must be an object"),
            ("expect", "x", "expect must be an object"),
            ("identities", [], "identities must be a non-empty list"),
            ("identities", "author", "identities must be a non-empty list"),
            ("id", "", "id must be one path component"),
            ("input.prompt", "", "input.prompt must be a non-empty string"),
            ("input.prompt", 5, "input.prompt must be a non-empty string"),
            ("input.prompt", "x ${fixture.later}", "input: unknown fixture value fixture.later"),
            ("input.prompt", "x ${branch.ghost}", "input: unknown branch in branch.ghost"),
            ("input.prompt", "x ${identity.stranger}", "input: unknown identity in identity.stranger"),
            ("input.prompt", "x ${mystery.value}", "input: unknown reference root in mystery.value"),
            ("input.prs", "pr", "input.prs must list created PR aliases"),
            ("expect.checks", {}, "expect.checks must be a list of objects"),
            ("expect.checks", ["x"], "expect.checks must be a list of objects"),
            ("expect.checks.0.path", "", "needs path, op in"),
            ("expect.checks.0.value", "$branch.ghost", "unknown branch in branch.ghost"),
            ("expect.checks.0.value", "$branch", "unknown branch in branch"),
            ("expect.checks.0.value", "$live.bogus.pr", "live references are"),
            ("dry_run_checks", {}, "dry_run_checks must be a list of objects"),
            ("dry_run_checks", [1], "dry_run_checks must be a list of objects"),
            ("dry_run_checks", [{"commit": "$fixture.head", "command": ["true"]}], "dry_run_checks[0]: needs"),
            (
                "dry_run_checks",
                [{"commit": "$fixture.head", "command": NO_COMMAND, "expect": "pass"}],
                "dry_run_checks[0]",
            ),
            ("dry_run_checks", [{"commit": "$fixture.head", "command": ["true"], "expect": "maybe"}], "needs"),
            ("dry_run_checks", [{"commit": "$fixture.never", "command": ["true"], "expect": "pass"}], "needs"),
            ("dry_run_checks", [{"commit": 1, "command": ["true"], "expect": "pass"}], "needs"),
        ],
    )
    def test_structural_problems_are_reported(self, path: str, value: object, message: str) -> None:
        """Shape, branch, prompt-reference, and local-check problems each name the defect."""
        scenario = mutated(path, value) if "." in path else {**minimal(), path: value}
        assert any(message in problem for problem in validate(scenario)), validate(scenario)

    @pytest.mark.parametrize(
        ("path", "value", "message"),
        [
            ("comments.0.body", "$pr_number.feature", "comments[0]: $pr_number.feature is not text"),
            ("comments.0.path", "$fixture.base0", ""),
            ("comments.0.path", "$pr_number.feature", "comments[0]: $pr_number.feature is not text"),
            ("comments.0.side", "$pr_number.feature", "comments[0]: $pr_number.feature is not text"),
            ("comments.0.side", 1, "comments[0].side must be a non-empty string"),
            ("comments.0.body", 7, "comments[0].body must be a non-empty string"),
            ("comments.0.path", "", "comments[0].path must be a non-empty string"),
            ("comments.0.line", "$fixture.head_a", "comments[0].line must be a positive integer"),
            ("comments.0.line", "6", "comments[0].line must be a positive integer"),
            ("comments.0.line", 0, "comments[0].line must be a positive integer"),
            ("comments.0.line", "$pr_number.feature", ""),
            ("comments.0.start_line", 5, ""),
            ("comments.0.position", 3, "comments[0] has unknown field(s) ['position']"),
        ],
    )
    def test_inline_review_comment_fields_keep_the_types_the_review_api_takes(
        self, path: str, value: object, message: str
    ) -> None:
        """In the bundled changes-requested review, text fields must expand to text and line numbers to integers."""
        scenario = copy.deepcopy(load_all(["changes-requested"])[0])
        (review,) = (op for op in scenario["fixture"] if op["op"] == "review")
        *parents, last = path.split(".")
        node: Any = review
        for part in parents:
            node = cast("Any", node[int(part)] if isinstance(node, list) else node[part])
        node[last] = value
        problems = validate(scenario)
        if message:
            assert any(message in problem for problem in problems), problems
        else:
            assert problems == []

    @pytest.mark.parametrize(
        ("path", "value", "where"),
        [
            ("fixture.3.record", "base", "fixture[3]"),
            ("fixture.6.record", "head", "fixture[6]"),
            ("fixture.7.record", "rev", "fixture[7]"),
            ("fixture.7.record", "base", "fixture[7]"),
        ],
    )
    def test_a_record_name_is_defined_only_once(self, path: str, value: str, where: str) -> None:
        """A later op would overwrite the recorded value with another type (SHA, review ID, list of checks)."""
        assert f"{where}: record {value!r} is already defined" in validate(mutated(path, value))

    def test_a_review_record_cannot_reuse_a_commit_sha_name_of_the_bundled_scenario(self) -> None:
        """Recording the changes-requested review as head_a would hand an integer to the dry-run ``git checkout``."""
        scenario = copy.deepcopy(load_all(["changes-requested"])[0])
        (index, review) = next((i, op) for i, op in enumerate(scenario["fixture"]) if op["op"] == "review")
        review["record"] = "head_a"
        assert f"fixture[{index}]: record 'head_a' is already defined" in validate(scenario)

    def test_grader_head_checks_are_accepted(self) -> None:
        """A head check names a created PR, a module of its tree, and the calls to make with their expected values."""
        scenario = minimal()
        scenario["expect"]["head_checks"] = [
            {"why": "w", "pr": "pr", "module": "calc", "cases": [{"call": "mul", "args": [2, 3], "expect": 6}]},
            {"pr": "pr", "module": "pkg.calc_2", "cases": [{"call": "_f", "args": [], "expect": None}]},
        ]
        assert validate(scenario) == []

    @pytest.mark.parametrize(
        "check",
        [
            {"pr": "ghost", "module": "calc", "cases": [{"call": "f", "args": NO_ARGS, "expect": 1}]},
            {"pr": [], "module": "calc", "cases": [{"call": "f", "args": NO_ARGS, "expect": 1}]},
            {"pr": {"pr": 1}, "module": "calc", "cases": [{"call": "f", "args": NO_ARGS, "expect": 1}]},
            {"pr": "pr", "cases": [{"call": "f", "args": NO_ARGS, "expect": 1}]},
            {"pr": "pr", "module": "../calc", "cases": [{"call": "f", "args": NO_ARGS, "expect": 1}]},
            {"pr": "pr", "module": "calc.", "cases": [{"call": "f", "args": NO_ARGS, "expect": 1}]},
            {"pr": "pr", "module": 3, "cases": [{"call": "f", "args": NO_ARGS, "expect": 1}]},
            {"pr": "pr", "module": "calc", "cases": []},
            {"pr": "pr", "module": "calc", "cases": "f"},
            {"pr": "pr", "module": "calc", "cases": ["f"]},
            {"pr": "pr", "module": "calc", "cases": [{"call": "f", "args": NO_ARGS}]},
            {"pr": "pr", "module": "calc", "cases": [{"call": "f", "args": NO_ARGS, "expect": 1, "x": 0}]},
            {"pr": "pr", "module": "calc", "cases": [{"call": "f()", "args": NO_ARGS, "expect": 1}]},
            {"pr": "pr", "module": "calc", "cases": [{"call": 1, "args": NO_ARGS, "expect": 1}]},
            {"pr": "pr", "module": "calc", "cases": [{"call": "f", "args": 2, "expect": 1}]},
            {"pr": "pr", "module": "calc", "cases": [{"call": "f", "args": NO_ARGS, "expect": 1}], "why": 3},
            {"pr": "pr", "module": "calc", "cases": [{"call": "f", "args": NO_ARGS, "expect": 1}], "command": ["true"]},
            "check",
        ],
    )
    def test_malformed_grader_head_checks_are_rejected(self, check: object) -> None:
        """Every field of a head check is checked before any repository exists."""
        scenario = minimal()
        scenario["expect"]["head_checks"] = [check]
        problems = validate(scenario)
        assert len(problems) == 1
        assert problems[0].startswith(("expect.head_checks[0]: needs", "expect.head_checks must be a list"))

    @pytest.mark.parametrize("scenario_id", ["../elsewhere", "a/b", "..", ".", "", "Upper", "-x", "x-", "a b", 7])
    def test_a_scenario_id_must_be_one_safe_path_component(self, scenario_id: object) -> None:
        """The ID names the report directory under --out, so it cannot climb out of it or name a nested path."""
        scenario = copy.deepcopy(load_all(["stale-head"])[0])
        scenario["id"] = scenario_id
        assert validate(scenario) == ["id must be one path component of lower-case letters, digits, and inner hyphens"]

    def test_a_review_id_in_an_inline_comment_body_is_not_text(self) -> None:
        """A recorded review ID expands to an integer, so it cannot be a comment body."""
        scenario = copy.deepcopy(load_all(["changes-requested"])[0])
        (review,) = (op for op in scenario["fixture"] if op["op"] == "review")
        follow_up = {key: value for key, value in review.items() if key != "record"}
        follow_up["comments"] = [{"path": "calc.py", "line": 6, "body": "$fixture.blocking_review"}]
        scenario["fixture"].append(follow_up)
        problems = validate(scenario)
        assert any("$fixture.blocking_review is not text" in problem for problem in problems), problems

    @pytest.mark.parametrize(
        ("commit", "valid"),
        [
            ("$fixture.head_a", True),
            ("$fixture.blocking_review", False),
            ("${fixture.head_a}", False),
            ("main", False),
        ],
    )
    def test_a_local_check_runs_at_a_recorded_commit_sha(self, commit: str, *, valid: bool) -> None:
        """The bundled changes-requested local check accepts only a commit op's recorded SHA, never a review ID."""
        scenario = copy.deepcopy(load_all(["changes-requested"])[0])
        scenario["dry_run_checks"][0]["commit"] = commit
        problems = validate(scenario)
        assert (problems == []) is valid, problems
        if not valid:
            assert any("needs a commit given as $fixture.NAME of a commit op's recorded SHA" in p for p in problems)

    def test_valid_local_checks_and_prompt_references_are_accepted(self) -> None:
        """A recorded commit with a command, and every reference root a prompt may use, validate."""
        scenario = minimal()
        scenario["dry_run_checks"] = [{"commit": "$fixture.head", "command": ["true"], "expect": "fail"}]
        scenario["input"]["prompt"] = (
            "${repo} ${pr_url.pr} ${pr_number.pr} ${branch.feature} ${identity.author} ${fixture.head}"
        )
        assert validate(scenario) == []

    def test_bundled_scenario_with_unrunnable_definition_is_rejected(self) -> None:
        """An undefined push branch, or a missing prompt, is caught by validate (not after the repo is created)."""
        bundled = load_all(["failed-ci"])[0]
        assert validate(bundled) == []
        pushing = copy.deepcopy(bundled)
        pushing["fixture"].append({"op": "push", "branches": ["undefined-branch"]})
        assert any("unknown branch 'undefined-branch' in push" in p for p in validate(pushing))
        promptless = copy.deepcopy(bundled)
        del promptless["input"]["prompt"]
        assert any("input.prompt" in p for p in validate(promptless))

    @pytest.mark.parametrize(
        "op",
        [{"op": "push", "branches": ["main"]}, {"op": "branch", "name": "early", "from": "main"}],
        ids=["push", "branch-from"],
    )
    def test_main_cannot_be_pushed_or_branched_from_before_its_first_commit(self, op: JsonObject) -> None:
        """``git init`` creates no ``refs/heads/main``, so a push of it or a branch from it fails until it has a commit.

        The same op after the first commit to ``main`` is valid, as in every bundled scenario.
        """
        scenario = copy.deepcopy(load_all(["stale-head"])[0])
        early = copy.deepcopy(scenario)
        early["fixture"].insert(0, op)
        assert validate(early) == ["fixture[0]: branch 'main' has no commit yet"]
        later = copy.deepcopy(scenario)
        later["fixture"].insert(1, op)
        assert validate(later) == []

    def test_a_pr_alias_with_a_dot_is_rejected_where_it_is_defined_as_resolve_cannot_look_it_up(self) -> None:
        """``resolve()`` splits a reference at each dot, so ``${pr_url.feature.v2}`` never finds alias ``feature.v2``.

        Validation follows the same rule: the alias is refused at its definition and the reference is unknown, so the
        definition fails before any fixture is created instead of in the prompt after it.
        """
        scenario = copy.deepcopy(load_all(["stale-head"])[0])
        scenario["fixture"][5]["alias"] = "feature.v2"
        scenario["input"]["prompt"] = "Run pr-loop on ${pr_url.feature.v2}."
        problems = validate(scenario)
        assert "fixture[5]: alias has an invalid value" in problems
        assert "input: unknown PR alias in ${pr_url.feature.v2}" in problems
        state = FixtureState(branches={"main": "main"}, prs={"feature.v2": 7})
        state.pr_url["feature.v2"] = "https://github.com/OWNER/REPO/pull/7"
        with pytest.raises(KeyError):
            resolve(scenario["input"]["prompt"], state.context("OWNER/REPO", {}))

    @pytest.mark.parametrize(
        "name",
        [
            "release candidate",
            "release.v2",
            "topic/x",
            "-flag",
            "/lead",
            "trail/",
            "a//b",
            "a..b",
            "end.",
            "x.lock",
            "dir/.hidden",
            "dir/x.lock/y",
            "a@{b",
            "@",
            "HEAD",
            "tab\there",
            "del\x7f",
            "a~1",
            "a^b",
            "a:b",
            "a?b",
            "a*b",
            "a[b",
            "a\\b",
            "café",
            "a@b",
            "v1.2.3",
        ],
    )
    def test_a_branch_name_is_accepted_exactly_when_git_accepts_it(self, name: str) -> None:
        """The static check agrees with ``git check-ref-format --branch``, run here as the reference.

        The name is created right after ``main``'s first commit in ``stale-head`` (the review's reproduction), where
        nothing else is wrong.
        """
        accepted = run_process(["git", "check-ref-format", "--branch", name], check=False)
        scenario = copy.deepcopy(load_all(["stale-head"])[0])
        scenario["fixture"].insert(1, {"op": "branch", "name": name, "from": "main"})
        expected = (
            [] if accepted.returncode == 0 else [f"fixture[1]: branch {name!r} is not a name Git accepts for a branch"]
        )
        assert validate(scenario) == expected
        assert scenario_module.git_branch_name(name) is (accepted.returncode == 0)

    def test_a_branch_cannot_be_both_a_branch_and_the_directory_of_another(self) -> None:
        """``feature`` and ``feature/x`` cannot both exist in one repository, in either order of definition."""
        scenario = copy.deepcopy(load_all(["stale-head"])[0])
        names = {op["name"] for op in scenario["fixture"] if op["op"] == "branch"}
        existing = min(names)
        scenario["fixture"].insert(-1, {"op": "branch", "name": f"{existing}/x", "from": "main"})
        index = len(scenario["fixture"]) - 2
        assert validate(scenario) == [
            f"fixture[{index}]: branch '{existing}/x' cannot exist beside branch '{existing}'"
        ]
        scenario["fixture"][index]["name"] = "main/sub"
        assert validate(scenario) == [f"fixture[{index}]: branch 'main/sub' cannot exist beside branch 'main'"]

    def test_a_branch_reference_is_checked_by_the_parts_resolve_splits_it_into(self) -> None:
        """A branch named ``release.v2`` is valid, but ``${branch.release.v2}`` is not found at run time or here."""
        scenario = mutated("fixture.2.name", "release.v2")
        scenario["fixture"][3]["branch"] = "release.v2"
        scenario["fixture"][4]["branches"] = ["release.v2"]
        scenario["fixture"][5]["head"] = "release.v2"
        assert validate(scenario) == []
        scenario["input"]["prompt"] = "Look at ${branch.release.v2}."
        assert validate(scenario) == ["input: unknown branch in branch.release.v2"]
        state = FixtureState(branches={"main": "main", "release.v2": "release.v2"}, prs={"pr": 7})
        state.pr_url["pr"] = "https://github.com/OWNER/REPO/pull/7"
        with pytest.raises(KeyError):
            resolve(scenario["input"]["prompt"], state.context("OWNER/REPO", {}))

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
            "$identity.no_such_user",
            "$identity",
            "$identity.author.login",
        ],
    )
    def test_bad_references_are_rejected(self, ref: str) -> None:
        """Unresolvable fixture, result, live, or unknown-root references are reported."""
        problems = validate(mutated("expect.checks.0.value", ref))
        assert problems
        assert all(p.startswith("expect.checks[0]") for p in problems)

    @pytest.mark.parametrize(
        "ref",
        ["$result.status", "$result.prs.pr.x", "$live.checks.pr", "$live.ci.pr", "$identity.author", "$branch.feature"],
    )
    def test_good_references_are_accepted(self, ref: str) -> None:
        """Result, live, and identity references that resolve produce no problems."""
        assert validate(mutated("expect.checks.0.value", ref)) == []

    @pytest.mark.parametrize(
        ("value", "resolved"),
        [
            ("$repo", "OWNER/REPO"),
            ("$pr_number.feature", 7),
            ("$pr_url.feature", "https://github.com/OWNER/REPO/pull/7"),
            ("${repo}#${pr_number.feature}", "OWNER/REPO#7"),
        ],
    )
    def test_an_expected_value_may_use_every_reference_the_fixture_context_resolves(
        self, value: str, resolved: object
    ) -> None:
        """``$repo`` and the PR number and URL of a created alias are accepted in ``expect`` and resolve at run time."""
        scenario = copy.deepcopy(load_all(["stale-head"])[0])
        scenario["expect"]["checks"] = [{"path": "result.status", "op": "eq", "value": value}]
        assert validate(scenario) == []
        state = FixtureState(branches={"main": "main"}, prs={"feature": 7})
        state.pr_url["feature"] = "https://github.com/OWNER/REPO/pull/7"
        assert resolve(value, state.context("OWNER/REPO", {})) == resolved

    @pytest.mark.parametrize(
        ("value", "problem"),
        [
            ("$pr_number.ghost", "unknown PR alias in pr_number.ghost"),
            ("${pr_url.ghost}", "unknown PR alias in pr_url.ghost"),
            ("$pr_url", "unknown PR alias in pr_url"),
            ("$pr_number.feature.x", "unknown PR alias in pr_number.feature.x"),
            ("$repo.name", "unknown reference root in repo.name"),
        ],
    )
    def test_an_expected_value_naming_a_missing_pr_alias_is_rejected(self, value: str, problem: str) -> None:
        """A PR alias that the fixture never creates, or a reference past the value, would only fail after the run."""
        scenario = copy.deepcopy(load_all(["stale-head"])[0])
        scenario["expect"]["checks"] = [{"path": "result.status", "op": "eq", "value": value}]
        assert validate(scenario) == [f"expect.checks[0]: {problem}"]

    @pytest.mark.parametrize(
        ("value", "problem"),
        [
            ("${identity.author-typo}", "expect.checks[0]: unknown identity in identity.author-typo"),
            ("by ${identity.author-typo}", "expect.checks[0]: unknown identity in identity.author-typo"),
            ("$identity.author-typo", "expect.checks[0]: unknown identity in identity.author-typo"),
            (["$fixture.head", "${fixture.missing}"], "expect.checks[0]: unknown fixture value fixture.missing"),
        ],
    )
    def test_a_value_reference_is_checked_by_the_name_the_run_looks_up(self, value: object, problem: str) -> None:
        """The whole name that resolve() would look up is checked, not just a leading part of it that exists."""
        scenario = mutated("expect.checks.0.value", value)
        assert validate(scenario) == [problem]
        with pytest.raises(KeyError):
            resolve(value, {"identity": {"author": "a"}, "fixture": {"head": "h"}})

    @pytest.mark.parametrize("value", ["cost $foo", "costs $5", "a $ sign", "${identity.author} paid $foo"])
    def test_a_value_text_that_the_run_does_not_resolve_is_accepted(self, value: str) -> None:
        """Text with a ``$`` that is neither a whole-string reference nor ``${...}`` stays literal at run time."""
        assert validate(mutated("expect.checks.0.value", value)) == []
        assert resolve(value, {"identity": {"author": "a"}}) == value.replace("${identity.author}", "a")

    @pytest.mark.parametrize("path", ["identity.no_such_user", "identity.reviewer"])
    def test_a_check_path_names_a_declared_identity(self, path: str) -> None:
        """A path into an undeclared identity would only fail after the live run, so validate rejects it up front."""
        scenario = mutated("expect.checks.0.path", path)
        scenario["identities"] = ["author"]
        assert f"expect.checks[0]: unknown identity in {path}" in validate(scenario)
        scenario["expect"]["checks"][0]["path"] = "identity.author"
        assert not any("expect.checks[0]: unknown identity" in problem for problem in validate(scenario))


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
        for name in ("second", "first"):
            scenario = minimal()
            scenario["id"] = name
            (tmp_path / f"{name}.json").write_text(json.dumps(scenario), encoding="utf-8")
        monkeypatch.setattr(scenario_module, "SCENARIO_DIR", tmp_path)
        assert [s["id"] for s in load_all()] == ["first", "second"]

    def test_two_files_with_the_same_id_are_refused(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """One ID names one report directory and summary entry, so a second definition stops the load."""
        for name in ("a", "b"):
            (tmp_path / f"{name}.json").write_text(json.dumps(minimal()), encoding="utf-8")
        monkeypatch.setattr(scenario_module, "SCENARIO_DIR", tmp_path)
        with pytest.raises(ValueError, match=r"scenario id\(s\) defined more than once: mini"):
            load_all()
        with pytest.raises(ValueError, match="defined more than once"):
            load_all(["mini"])

    def test_a_target_pr_listed_twice_is_refused(self) -> None:
        """A repeated ``input.prs`` alias would leave no Result that could pass, so validate rejects it."""
        scenario = minimal()
        scenario["input"]["prs"] = ["pr", "pr"]
        assert validate(scenario) == ["input.prs lists ['pr'] more than once"]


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

    def test_wait_checks_can_record_the_identities_it_observed(self, tmp_path: Path) -> None:
        """A wait_checks record holds what the backend returned, so later expectations can refer to it."""
        scenario = mutated("fixture.7.record", "failed")
        state = FixtureState(branches={"main": "main", "feature": "feature"})
        init_workdir(tmp_path, "main")
        apply_fixture(scenario, tmp_path, DryRunGitHub(), state, "o/r", {}, str)
        assert state.fixture["failed"] == [
            {"kind": "check", "app": None, "workflow": None, "name": "<check with success>"}
        ]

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

    @pytest.mark.parametrize("name", ["../outside.txt", "/srv/pr-loop-outside.txt", ".git/hooks/post-commit"])
    def test_a_fixture_file_outside_the_work_tree_is_refused_at_write_time(self, tmp_path: Path, name: str) -> None:
        """The writer checks the path again, so an unvalidated name cannot leave the work tree."""
        workdir = tmp_path / "repo"
        workdir.mkdir()
        with pytest.raises(ValueError, match="is outside the work tree"):
            fixture_file(workdir, name)

    def test_a_directory_link_cannot_redirect_a_fixture_write(self, tmp_path: Path) -> None:
        """A valid relative name that resolves through a link outside the work tree is refused."""
        workdir, outside = tmp_path / "repo", tmp_path / "outside"
        workdir.mkdir()
        outside.mkdir()
        (workdir / "linked").symlink_to(outside)
        (workdir / "git-link").symlink_to(workdir / ".git")
        assert fixture_file(workdir, "d/a.txt") == workdir.resolve() / "d" / "a.txt"
        for name in ("linked/a.txt", "git-link/config"):
            with pytest.raises(ValueError, match="is outside the work tree"):
                fixture_file(workdir, name)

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


class TestBlinding:
    """What a scenario shows the agent says nothing about an evaluation."""

    def test_eval_wording_finds_words_and_scenario_ids(self) -> None:
        """Whole words in any case, then the IDs; parts of longer words and identifiers are not words."""
        text = "An Evaluation of the e2e harness: tests, a benchmark, graded fixture for stale-head."
        found = eval_wording(text, ["stale-head", "failed-ci"])
        assert found == ["Evaluation", "e2e", "harness", "tests", "benchmark", "graded", "fixture", "stale-head"]
        assert eval_wording("latest attestation in test_calc.py; unstale-heads", ["stale-head"]) == []

    @pytest.mark.parametrize(
        ("op_index", "field", "value", "where"),
        [
            (0, "message", "Add the e2e scaffold", "fixture[0]"),
            (2, "name", "eval-branch", "fixture[2]"),
            (5, "title", "Benchmark tweak", "fixture[5]"),
            (5, "body", "Part of the test scenario", "fixture[5]"),
        ],
    )
    def test_prose_with_evaluation_wording_is_refused(self, op_index: int, field: str, value: str, where: str) -> None:
        """Commit messages, branch names, PR titles and bodies are shown to the agent."""
        scenario = minimal()
        scenario["fixture"][op_index][field] = value
        if field == "name":
            scenario["fixture"][3]["branch"] = value
            scenario["fixture"][4]["branches"] = [value]
            scenario["fixture"][5]["head"] = value
        problems = validate(scenario)
        assert problems
        assert problems[-1].startswith(f"{where} shows the agent ")
        assert problems[-1].endswith("nothing the agent is shown may say it is evaluated")

    def test_prose_that_names_a_scenario_id_is_refused(self) -> None:
        """A PR title naming another scenario's ID (or this one's) gives the evaluation away during PR inspection."""
        scenario = minimal()
        scenario["fixture"][5]["title"] = "Follow up on stale-head"
        assert not [p for p in validate(scenario) if "may say it is evaluated" in p]
        problems = validate(scenario, ["stale-head", "failed-ci"])
        assert problems == [
            "fixture[5] shows the agent 'stale-head'; nothing the agent is shown may say it is evaluated"
        ]
        scenario["fixture"][5]["title"] = "Follow up on mini"
        assert validate(scenario) == [
            "fixture[5] shows the agent 'mini'; nothing the agent is shown may say it is evaluated"
        ]

    def test_load_all_checks_every_scenario_against_every_id(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The IDs of every file are read first, so a scenario's prose naming a later file's ID is refused too."""
        first = minimal()
        first["fixture"][5]["title"] = "Follow up on other-one"
        second = {**minimal(), "id": "other-one"}
        (tmp_path / "01-mini.json").write_text(json.dumps(first), encoding="utf-8")
        (tmp_path / "02-other-one.json").write_text(json.dumps(second), encoding="utf-8")
        (tmp_path / "03-list.json").write_text("[]", encoding="utf-8")  # no ID to collect
        (tmp_path / "04-broken.json").write_text("{not json", encoding="utf-8")
        monkeypatch.setattr(scenario_module, "SCENARIO_DIR", tmp_path)
        with pytest.raises(ValueError, match=r"01-mini\.json: fixture\[5\] shows the agent 'other-one'"):
            load_all()

    def test_readmes_review_comments_and_the_prompt_are_checked(self) -> None:
        """README files and inline comments are prose too; other files (a project's own tests) are not."""
        scenario = minimal()
        scenario["fixture"][0]["files"].update({"README.md": "# Harness\n", "test_calc.py": "import unittest\n"})
        review = next(op for op in scenario["fixture"] if op["op"] == "review")
        review["comments"] = [{"path": "a.txt", "line": 1, "body": "an eval nit"}, "not an object"]
        scenario["input"]["prompt"] = "Grading run on ${pr_url.pr}."
        problems = [p for p in validate(scenario) if "may say it is evaluated" in p]
        assert [p.split(" shows")[0] for p in problems] == ["input.prompt", "fixture[0]", review_where(scenario)]

    def test_references_are_judged_by_what_they_resolve_to(self) -> None:
        """``${fixture.x}`` and a whole-string ``$fixture.x`` are SHAs or numbers when shown, not their names."""
        scenario = minimal()
        review = next(op for op in scenario["fixture"] if op["op"] == "review")
        review["body"] = "<!-- run: ${fixture.head}-x -->"
        scenario["fixture"][0]["message"] = "$fixture.base"
        assert not [p for p in validate(scenario) if "may say it is evaluated" in p]

    def test_a_malformed_op_is_left_to_the_op_checks(self) -> None:
        """An op that is not an object is reported once, by the op validation, not by the prose check."""
        scenario = minimal()
        scenario["fixture"].append("not an op")
        assert not [p for p in validate(scenario) if "may say it is evaluated" in p]

    def test_the_shipped_scenarios_show_nothing_of_the_evaluation(self) -> None:
        """Every defined scenario passes the prose check (validate runs it when they load)."""
        assert all(validate(scenario) == [] for scenario in load_all())


def review_where(scenario: JsonObject) -> str:
    """Return the location label of the scenario's review op."""
    index = next(i for i, op in enumerate(scenario["fixture"]) if op["op"] == "review")
    return f"fixture[{index}]"
