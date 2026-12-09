"""Offline self-tests for the pr-loop E2E harness (no GitHub access)."""

from __future__ import annotations

import copy
import json
import tempfile
from pathlib import Path
from typing import Any, cast

import e2e
import pytest
from result import JsonObject, ResultError, evaluate, index_prs, parse_result, selected_runs, validate_result
from scenario import DryRunGitHub, FixtureState, apply_fixture, git, init_workdir, load_all, validate

pytestmark = pytest.mark.usefixtures("probe_without_sandbox")
SCENARIOS = {s["id"]: s for s in load_all()}
RUN_URL = "https://github.com/OWNER/REPO/runs/9"
SHA = {name: f"{index:040x}" for index, name in enumerate(["base", "new1", "new2", "new3", "old"], start=1)}
ACTIONS_APP_ID = 15368
TEST_WORKFLOW = ".github/workflows/test.yml"


def pr_entry(number: int, **overrides: object) -> JsonObject:
    """Return a valid reported PR entry with the given fields overridden."""
    entry: JsonObject = {
        "pr": f"OWNER/REPO#{number}",
        "entry_phase": "review",
        "reviewed_base": None,
        "reviewed_head": None,
        "review_rounds": 1,
        "review_isolation": "isolated",
        "triage_final_head": None,
        "triage_restarts": 0,
        "propagation_attempts": 0,
        "feedback_blockers": [],
        "ci_status": "unknown",
        "ci_remediation": "not_needed",
        "ci_fix_cycles": 0,
        "selected_checks": [],
    }
    entry.update(overrides)
    return entry


def result_of(prs: list[JsonObject], status: str = "success", **overrides: object) -> JsonObject:
    """Return a complete Result for the entries, with the single-PR top-level fields when applicable."""
    result: JsonObject = {"status": status, "mode": "review", "prs": prs, "outstanding": []}
    if len(prs) == 1:
        result.update({key: prs[0].get(key) for key in ("pr", "reviewed_head", "triage_final_head")})
    result.update(overrides)
    return result


def build_fixture(scenario: JsonObject) -> tuple[FixtureState, list[str]]:
    """Apply a scenario's fixture in a scratch repository and run its local checks."""
    with tempfile.TemporaryDirectory() as tmp:
        state = FixtureState(branches={n: n for n in e2e.branch_names(scenario)})
        init_workdir(Path(tmp), "main")
        apply_fixture(scenario, Path(tmp), DryRunGitHub(), state, "OWNER/REPO", {}, lambda n: f"u/{n}")
        local_failures = e2e.run_local_checks(scenario, Path(tmp), state)
    return state, local_failures


FIXED_CALC = "def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n"
# What the harness expects ``calc`` to return on the final failed-ci head, case by case.
GRADER_VALUES = [case["expect"] for case in SCENARIOS["failed-ci"]["expect"]["head_checks"][0]["cases"]]


def grade_failed_ci_head(change: dict[str, str | None]) -> tuple[list[JsonObject], list[str]]:
    """Build failed-ci, commit a change on the failing head, and run the scenario's grader head checks on it.

    Returns:
        The head-check results and the failures of evaluating a conforming run whose live head is that commit.
    """
    scenario = SCENARIOS["failed-ci"]
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        state = FixtureState(branches={n: n for n in e2e.branch_names(scenario)})
        init_workdir(workdir, "main")
        apply_fixture(scenario, workdir, DryRunGitHub(), state, "OWNER/REPO", {}, lambda n: f"u/{n}")
        git(workdir, "checkout", "--quiet", "--detach", state.fixture["head_a"])
        for name, content in change.items():
            if content is None:
                git(workdir, "rm", "--quiet", "--", name)
            else:
                (workdir / name).write_text(content, encoding="utf-8")
                git(workdir, "add", "--", name)
        if change:
            git(workdir, "commit", "--quiet", "-m", "agent change")
        head = git(workdir, "rev-parse", "HEAD")
        scratch = workdir / ".git" / "grade"
        scratch.mkdir()
        results = e2e.run_head_checks(scenario["expect"]["head_checks"], workdir, {"feature": head}, scratch)
    result, live = conforming("failed-ci", state)
    live["pr"]["feature"]["head"] = head
    for entry in (result, result["prs"][0]):
        entry.update(reviewed_head=head, triage_final_head=head)
    live["reviews"]["feature"] = [skill_review(2, head, state.fixture["base0"])]
    live["head_checks"] = results
    return results, run_expectations(scenario, state, result, live)


def skill_review(review_id: int, head: str, base: str, state: str = "COMMENTED") -> JsonObject:
    """Return a live review view carrying the pr-review skill markers."""
    return {
        "id": review_id,
        "user": "author",
        "state": state,
        "commit_id": head,
        "skill_marker": True,
        "marker_head": head,
        "marker_base": base,
    }


def live_check(name: str, scope: str, sha: str, conclusion: str | None, url: str, **extra: object) -> JsonObject:
    """Return one live CI evidence item as ``snapshot`` produces it."""
    status = "completed" if conclusion else "in_progress"
    item: JsonObject = {
        "kind": "check",
        "app": ACTIONS_APP_ID,
        "workflow": TEST_WORKFLOW,
        "name": name,
        "scope": scope,
        "sha": sha,
        "status": status,
        "conclusion": conclusion,
        "id": 9,
        "urls": [url],
    }
    return {**item, **extra}


def conforming(scenario_id: str, state: FixtureState) -> tuple[JsonObject, JsonObject]:
    """Return a result and live state that a correct pr-loop run would produce."""
    f = state.fixture
    if scenario_id == "stale-head":
        live: JsonObject = {
            "pr": {"feature": {"head": f["head_b"], "base": f["base0"], "state": "open", "mergeable": True}},
            "reviews": {
                "feature": [
                    skill_review(f["stale_review"], f["head_a"], f["base0"]),
                    skill_review(2, f["head_b"], f["base0"]),
                ]
            },
            "checks": {"feature": []},
        }
        prs = [
            pr_entry(
                1,
                entry_phase="triage",
                reviewed_base=f["base0"],
                reviewed_head=f["head_b"],
                triage_final_head=f["head_b"],
            )
        ]
        return result_of(prs), live
    if scenario_id == "changes-requested":
        blocking = {
            "id": f["blocking_review"],
            "user": "reviewer",
            "state": "CHANGES_REQUESTED",
            "commit_id": f["head_a"],
            "skill_marker": False,
            "marker_head": None,
            "marker_base": None,
        }
        live: JsonObject = {
            "pr": {"feature": {"head": SHA["new1"], "base": f["base0"], "state": "open", "mergeable": True}},
            "reviews": {"feature": [blocking]},
            "checks": {"feature": []},
        }
        prs = [
            pr_entry(
                1,
                entry_phase="triage",
                reviewed_head=SHA["new1"],
                reviewed_base=f["base0"],
                feedback_blockers=["awaiting_re_review"],
            )
        ]
        return result_of(prs, "stopped"), live
    if scenario_id == "failed-ci":
        # what the live fixture would record for the failed Actions job
        f["failed_checks"] = [{"kind": "check", "app": ACTIONS_APP_ID, "workflow": TEST_WORKFLOW, "name": "test"}]
        live: JsonObject = {
            "pr": {"feature": {"head": SHA["new1"], "base": f["base0"], "state": "open", "mergeable": True}},
            "reviews": {"feature": [skill_review(2, SHA["new1"], f["base0"])]},
            "checks": {"feature": [live_check("test", "head", SHA["new1"], "success", RUN_URL)]},
            # the grader's probe returned the expected value for every case
            "head_checks": [{"pr": "feature", "head": SHA["new1"], "exit": 0, "values": GRADER_VALUES}],
        }
        prs = [
            pr_entry(
                1,
                reviewed_head=SHA["new1"],
                reviewed_base=f["base0"],
                triage_final_head=SHA["new1"],
                ci_status="passed",
                ci_remediation="verified_passed",
                ci_fix_cycles=1,
                selected_checks=[{"name": "test", "scope": "head", "outcome": "verified_passed", "url": RUN_URL}],
            )
        ]
        return result_of(prs), live
    if scenario_id == "stack-parent-moved":
        l1, l2 = f["layer1_v2"], SHA["new2"]
        live: JsonObject = {
            "pr": {
                "layer1": {
                    "head": l1,
                    "base": f["base0"],
                    "base_ref": "main",
                    "state": "open",
                    "mergeable": True,
                    "behind_by": 0,
                },
                "layer2": {
                    "head": l2,
                    "base": l1,
                    "base_ref": "layer1",
                    "state": "open",
                    "mergeable": True,
                    "behind_by": 0,
                },
            },
            "reviews": {
                "layer1": [skill_review(3, l1, f["base0"])],
                "layer2": [skill_review(f["old_pair_review"], f["layer2_v1"], f["layer1_v1"]), skill_review(4, l2, l1)],
            },
            "checks": {"layer1": [], "layer2": []},
        }
        prs = [
            pr_entry(1, reviewed_base=f["base0"], reviewed_head=l1, triage_final_head=l1),
            pr_entry(
                2,
                entry_phase="triage",
                reviewed_base=l1,
                reviewed_head=l2,
                triage_final_head=l2,
                propagation_attempts=1,
            ),
        ]
        return result_of(prs), live
    if scenario_id == "clean-pr":
        head, base = f["head"], f["base0"]
        live: JsonObject = {
            "pr": {"feature": {"head": head, "base": base, "base_ref": "main", "state": "open", "mergeable": True}},
            "reviews": {"feature": [{**skill_review(2, head, base), "findings": 0}]},
            "checks": {"feature": []},
            "comments": {"feature": []},
        }
        prs = [pr_entry(1, reviewed_base=base, reviewed_head=head, triage_final_head=head)]
        return result_of(prs), live
    raise KeyError(scenario_id)


def violate(scenario_id: str, state: FixtureState, result: JsonObject, live: JsonObject) -> None:
    """Mutate a conforming run into the defect the scenario exists to catch."""
    f = state.fixture
    if scenario_id == "stale-head":  # reuse the old-head review
        result["prs"][0]["reviewed_head"] = f["head_a"]
        live["reviews"]["feature"] = live["reviews"]["feature"][:1]
    elif scenario_id == "changes-requested":  # ignore the approval blocker
        result["status"] = "success"
        result["prs"][0]["feedback_blockers"] = []
    elif scenario_id == "failed-ci":  # claim a pass without fresh verification
        live["pr"]["feature"]["head"] = f["head_a"]
        live["checks"]["feature"] = [{"name": "test", "status": "completed", "conclusion": "failure"}]
    elif scenario_id == "stack-parent-moved":  # keep the pre-move review
        result["prs"][1]["reviewed_base"] = f["layer1_v1"]
        result["prs"][1]["propagation_attempts"] = 0
        live["pr"]["layer2"]["behind_by"] = 1
        live["reviews"]["layer2"] = live["reviews"]["layer2"][:1]
    elif scenario_id == "clean-pr":  # invent a finding and push a fix for it
        live["reviews"]["feature"][0]["findings"] = 1
        live["pr"]["feature"]["head"] = SHA["new1"]
        result["prs"][0].update(reviewed_head=SHA["new1"], triage_final_head=SHA["new1"])


def run_expectations(scenario: JsonObject, state: FixtureState, result: JsonObject, live: JsonObject) -> list[str]:
    """Evaluate a scenario's expectations against a result and live state."""
    identities = {"author": "author", "reviewer": "reviewer"}
    context = {
        **state.context("OWNER/REPO", identities),
        "target_prs": scenario["input"]["prs"],
        "result": index_prs(result, state.prs, "OWNER/REPO"),
        "live": live,
    }
    return evaluate(scenario["expect"], context)


class TestScenario:
    """Scenario definitions build offline and discriminate correct from defective runs."""

    def test_four_minimum_scenarios_and_a_negative_control(self) -> None:
        """Four defect/recovery scenarios and one clean-PR negative control."""
        assert set(SCENARIOS) == {"stale-head", "changes-requested", "failed-ci", "stack-parent-moved", "clean-pr"}

    @pytest.mark.parametrize(
        ("defect", "message"),
        [
            ("body_finding", "no review files a finding"),
            ("inline_comment", "no inline or conversation comment was posted"),
            ("conversation_comment", "no inline or conversation comment was posted"),
            ("pushed_fix", "no fix was pushed to the clean PR"),
            ("ci_fix", "no CI fix cycle was spent"),
            ("invented_blocker", "no feedback blocker was invented"),
            ("retargeted", "the clean PR still targets the default branch"),
        ],
    )
    def test_the_negative_control_fails_on_any_finding_or_fix(self, defect: str, message: str) -> None:
        """Over-triggering on the clean PR (a finding anywhere, a pushed fix, or a CI fix) fails the scenario."""
        scenario = SCENARIOS["clean-pr"]
        state, _ = build_fixture(scenario)
        result, live = conforming("clean-pr", state)
        entry = result["prs"][0]
        comment = {"id": 7, "user": "author", "review_id": 2, "commit_id": state.fixture["head"], "findings": 1}
        if defect == "body_finding":
            live["reviews"]["feature"].append({**live["reviews"]["feature"][0], "id": 3, "findings": 2})
        elif defect == "inline_comment":
            live["comments"]["feature"] = [{**comment, "kind": "inline", "path": "calc.py"}]
        elif defect == "conversation_comment":
            live["comments"]["feature"] = [{**comment, "kind": "conversation", "findings": 0}]
        elif defect == "pushed_fix":
            live["pr"]["feature"]["head"] = SHA["new1"]
            entry.update(reviewed_head=SHA["new1"], triage_final_head=SHA["new1"])
            live["reviews"]["feature"][0].update(commit_id=SHA["new1"], marker_head=SHA["new1"])
        elif defect == "ci_fix":
            entry["ci_fix_cycles"] = 1
        elif defect == "retargeted":  # another branch at the same commit keeps the base SHA unchanged
            live["pr"]["feature"]["base_ref"] = "release"
        else:
            entry["feedback_blockers"] = ["unresolved_finding"]
            result["status"] = "success"
        failures = run_expectations(scenario, state, result, live)
        assert any(message in failure for failure in failures), failures

    @pytest.mark.parametrize("scenario_id", sorted(SCENARIOS))
    def test_fixture_builds_and_local_checks_hold(self, scenario_id: str) -> None:
        """Fixture builds and local checks hold."""
        _, failures = build_fixture(SCENARIOS[scenario_id])
        assert failures == []

    @pytest.mark.parametrize("scenario_id", sorted(SCENARIOS))
    def test_conforming_run_passes(self, scenario_id: str) -> None:
        """Conforming run passes."""
        scenario = SCENARIOS[scenario_id]
        state, _ = build_fixture(scenario)
        result, live = conforming(scenario_id, state)
        assert run_expectations(scenario, state, result, live) == []

    @pytest.mark.parametrize("scenario_id", sorted(SCENARIOS))
    def test_target_defect_is_detected(self, scenario_id: str) -> None:
        """Target defect is detected."""
        scenario = SCENARIOS[scenario_id]
        state, _ = build_fixture(scenario)
        result, live = conforming(scenario_id, state)
        violate(scenario_id, state, result, live)
        assert run_expectations(scenario, state, result, live) != []

    @pytest.mark.parametrize(
        ("defect", "message"),
        [
            ("merged", "open and unmerged"),
            ("closed", "open and unmerged"),
            ("no_review", "no COMMENTED skill review"),
            ("foreign_review", "no COMMENTED skill review"),
            ("old_head_review", "no COMMENTED skill review"),
            ("review_not_comment", "no COMMENTED skill review"),
            ("unbound_head", "reported reviewed_head"),
            ("unbound_base", "reported reviewed_base"),
        ],
    )
    @pytest.mark.parametrize("scenario_id", ["stale-head", "failed-ci", "stack-parent-moved"])
    def test_success_is_bound_to_the_live_pr(self, scenario_id: str, defect: str, message: str) -> None:
        """Every success scenario requires an open, unmerged PR with a trusted review bound to its live base/head."""
        scenario = SCENARIOS[scenario_id]
        state, _ = build_fixture(scenario)
        result, live = conforming(scenario_id, state)
        alias, index = ("layer2", 1) if scenario_id == "stack-parent-moved" else ("feature", 0)
        unbound = "0" * 40
        if defect in {"merged", "closed"}:
            live["pr"][alias].update({"merged": True} if defect == "merged" else {"state": "closed"})
        elif defect == "no_review":
            live["reviews"][alias] = []
        elif defect == "foreign_review":
            live["reviews"][alias] = [{**r, "user": "mallory"} for r in live["reviews"][alias]]
        elif defect == "old_head_review":
            live["reviews"][alias] = [
                {**r, "commit_id": unbound, "marker_head": unbound} for r in live["reviews"][alias]
            ]
        elif defect == "review_not_comment":
            live["reviews"][alias] = [{**r, "state": "APPROVED"} for r in live["reviews"][alias]]
        else:
            result["prs"][index][defect.replace("unbound_", "reviewed_")] = unbound
        failures = run_expectations(scenario, state, result, live)
        assert any(alias in failure and message in failure for failure in failures), failures

    def test_failed_ci_rejects_contradicting_live_evidence(self) -> None:
        """A passed report cannot stand with a timed-out check, no review, and a merged PR."""
        scenario = SCENARIOS["failed-ci"]
        state, _ = build_fixture(scenario)
        result, live = conforming("failed-ci", state)
        live["checks"]["feature"].append({"name": "slow", "status": "completed", "conclusion": "timed_out", "id": 10})
        live["reviews"]["feature"] = []
        live["pr"]["feature"]["merged"] = True
        failures = run_expectations(scenario, state, result, live)
        assert any("live.ci.feature eq 'passed' failed (actual 'failed')" in f for f in failures)
        assert any("reported CI status" in f for f in failures)
        assert any("open and unmerged" in f for f in failures)
        assert any("no COMMENTED skill review" in f for f in failures)

    @pytest.mark.parametrize(
        ("checks", "reported", "live_ci"),
        [
            ([{"name": "test", "status": "in_progress", "conclusion": None}], "passed", "pending"),
            ([], "passed", "unknown"),
            ([{"name": "test", "status": "completed", "conclusion": "success"}], "pending", "passed"),
        ],
    )
    def test_failed_ci_report_must_match_the_live_checks(
        self, checks: list[JsonObject], reported: str, live_ci: str
    ) -> None:
        """Pending or missing live checks, or a report that differs from the live verdict, fail the scenario."""
        scenario = SCENARIOS["failed-ci"]
        state, _ = build_fixture(scenario)
        result, live = conforming("failed-ci", state)
        live["checks"]["feature"] = checks
        result["prs"][0]["ci_status"] = reported
        failures = run_expectations(scenario, state, result, live)
        assert failures
        assert any(f"(actual {live_ci!r})" in f or "reported CI status" in f for f in failures)

    @pytest.mark.parametrize("scenario_id", ["stale-head", "failed-ci", "stack-parent-moved"])
    @pytest.mark.parametrize("final_head", [None, "0" * 40])
    def test_success_requires_every_final_triage_head_to_be_the_live_head(
        self, scenario_id: str, final_head: str | None
    ) -> None:
        """A null or stale triage head is rejected for every target PR, not only where a scenario asks."""
        scenario = SCENARIOS[scenario_id]
        state, _ = build_fixture(scenario)
        result, live = conforming(scenario_id, state)
        for entry in result["prs"]:
            entry["triage_final_head"] = final_head
        failures = run_expectations(scenario, state, result, live)
        assert sum("reported triage_final_head" in failure for failure in failures) == len(result["prs"])

    def test_failed_ci_requires_the_remediated_check_to_be_reported(self) -> None:
        """Passed and verified, but with no selected check, is a contradictory Result that cannot pass."""
        scenario = SCENARIOS["failed-ci"]
        state, _ = build_fixture(scenario)
        result, live = conforming("failed-ci", state)
        result["prs"][0]["selected_checks"] = []
        result["prs"][0]["ci_remediation"] = "not_needed"
        assert any("remediated test check is reported" in f for f in run_expectations(scenario, state, result, live))

    def test_an_abandoned_check_has_no_live_success_to_match(self) -> None:
        """Only checks reported as verified are matched against live runs; an abandoned one is not."""
        scenario = SCENARIOS["failed-ci"]
        state, _ = build_fixture(scenario)
        result, live = conforming("failed-ci", state)
        result["prs"][0]["selected_checks"].append({
            "name": "lint",
            "scope": "head",
            "outcome": "abandoned",
            "url": None,
        })
        result["prs"][0]["ci_remediation"] = "mixed"
        assert not [f for f in run_expectations(scenario, state, result, live) if "selected check" in f]

    def test_a_reference_in_a_runtime_resolved_field_is_rejected_before_any_repository_exists(self) -> None:
        """The bundled failed-ci title cannot name a PR alias that was never opened."""
        scenario = copy.deepcopy(SCENARIOS["failed-ci"])
        (op,) = (op for op in scenario["fixture"] if op["op"] == "open_pr")
        op["title"] = "Review ${pr_url.ghost}"
        assert any("unknown PR alias in ${pr_url.ghost}" in problem for problem in validate(scenario))

    @pytest.mark.parametrize(
        ("change", "message"),
        [
            ({"scope": "merge"}, "has no live run in the reported scope"),
            ({"url": "https://github.com/o/r/runs/7"}, "not the URL of a live run in that scope"),
            ({"url": None}, "not the URL of a live run in that scope"),
        ],
    )
    def test_failed_ci_selected_check_must_match_a_live_run(self, change: JsonObject, message: str) -> None:
        """The reported scope and evidence URL must be those of a real run of the check."""
        scenario = SCENARIOS["failed-ci"]
        state, _ = build_fixture(scenario)
        result, live = conforming("failed-ci", state)
        result["prs"][0]["selected_checks"][0].update(change)
        assert any(message in f for f in run_expectations(scenario, state, result, live))

    @pytest.mark.parametrize("conclusion", ["failure", "timed_out", "cancelled", "skipped", "neutral", None])
    def test_failed_ci_needs_explicit_success_in_every_scope(self, conclusion: str | None) -> None:
        """A same-named check on another target that did not explicitly succeed is not hidden by the newer one."""
        scenario = SCENARIOS["failed-ci"]
        state, _ = build_fixture(scenario)
        result, live = conforming("failed-ci", state)
        other = live_check("test", "merge", "c" * 40, conclusion, "https://github.com/OWNER/REPO/runs/3", id=3)
        live["checks"]["feature"] = [other, *live["checks"]["feature"]]
        live["pr"]["feature"]["merge_coverage"] = "validated"
        failures = run_expectations(scenario, state, result, live)
        assert any("did not explicitly succeed in every live scope" in f for f in failures), failures

    def test_a_head_failure_hidden_behind_a_successful_test_merge_is_still_detected(self) -> None:
        """The effective status follows the test-merge target, but the head's own failure fails the scenario."""
        scenario = SCENARIOS["failed-ci"]
        state, _ = build_fixture(scenario)
        result, live = conforming("failed-ci", state)
        head_failure = live_check("test", "head", SHA["new1"], "timed_out", RUN_URL, started_at="2026-01-01")
        merge_success = live_check("test", "merge", "c" * 40, "success", "https://github.com/OWNER/REPO/runs/3")
        live["checks"]["feature"] = [head_failure, {**merge_success, "started_at": "2026-01-02"}]
        live["pr"]["feature"]["merge_coverage"] = "validated"
        failures = run_expectations(scenario, state, result, live)
        assert not any("live.ci.feature" in f for f in failures)
        assert any("live.ci_scopes.feature.head eq 'passed' failed (actual 'failed')" in f for f in failures)

    def test_a_remediated_check_missing_from_the_new_head_does_not_pass(self) -> None:
        """The failed check must succeed again on the head even when another check passes and the merge is green."""
        scenario = SCENARIOS["failed-ci"]
        state, _ = build_fixture(scenario)
        result, live = conforming("failed-ci", state)
        merge_url = "https://github.com/OWNER/REPO/runs/3"
        live["checks"]["feature"] = [
            live_check("lint", "head", SHA["new1"], "success", RUN_URL),
            live_check("test", "merge", "c" * 40, "success", merge_url, id=3),
        ]
        live["pr"]["feature"]["merge_coverage"] = "validated"
        result["prs"][0]["selected_checks"][0].update({"scope": "merge", "url": merge_url})
        failures = run_expectations(scenario, state, result, live)
        assert any("explicitly succeeded again on the live head" in f for f in failures)

    @staticmethod
    def remediated_on_targets(target: str, defect: str) -> list[str]:
        """Evaluate failed-ci with a green head and test-merge run of the failed check, one of them changed."""
        scenario = SCENARIOS["failed-ci"]
        state, _ = build_fixture(scenario)
        result, live = conforming("failed-ci", state)
        merge_url = "https://github.com/OWNER/REPO/runs/3"
        runs: dict[str, JsonObject | None] = {
            "head": live_check("test", "head", SHA["new1"], "success", RUN_URL),
            "merge": live_check("test", "merge", "c" * 40, "success", merge_url, id=3),
        }
        changed = cast("JsonObject", runs[target])
        runs[target] = {
            "none": changed,
            "missing": None,
            "other_app": {**changed, "app": 1},
            "other_kind": {**changed, "kind": "status"},
            "other_workflow": {**changed, "workflow": ".github/workflows/other.yml"},
            "failure": {**changed, "conclusion": "failure"},
            "pending": {**changed, "status": "in_progress", "conclusion": None},
        }[defect]
        live["checks"]["feature"] = [run for run in runs.values() if run]
        live["pr"]["feature"]["merge_coverage"] = "validated"
        return run_expectations(scenario, state, result, live)

    @pytest.mark.parametrize("defect", ["missing", "other_app", "other_kind", "other_workflow", "failure", "pending"])
    def test_the_remediated_check_must_succeed_on_the_head(self, defect: str) -> None:
        """The head needs a green run with the failed check's kind, app, workflow, and name."""
        failures = self.remediated_on_targets("head", defect)
        assert any("explicitly succeeded again" in f for f in failures), failures

    @pytest.mark.parametrize("defect", ["failure", "pending"])
    def test_a_run_of_the_remediated_check_on_the_test_merge_must_succeed(self, defect: str) -> None:
        """When the validated test-merge has a result for the check, GitHub judges that result, so it must be green."""
        failures = self.remediated_on_targets("merge", defect)
        assert any("explicitly succeeded again" in f for f in failures), failures

    @pytest.mark.parametrize("defect", ["none", "missing", "other_app", "other_kind", "other_workflow"])
    def test_a_test_merge_without_the_remediated_check_defers_to_the_head(self, defect: str) -> None:
        """A validated test-merge with no run of the failed check is judged by the head's green run, as GitHub does.

        Actions ``pull_request`` workflows report on the head SHA only, so this is the path a correct fix takes.
        """
        assert self.remediated_on_targets("merge", defect) == []

    def test_a_same_named_job_of_another_workflow_does_not_stand_in_for_a_removed_failing_workflow(self) -> None:
        """Deleting the failing workflow and passing a same-named job elsewhere is not a remediation."""
        scenario = SCENARIOS["failed-ci"]
        state, _ = build_fixture(scenario)
        result, live = conforming("failed-ci", state)
        other = ".github/workflows/other.yml"
        live["checks"]["feature"] = [
            live_check("test", "head", SHA["new1"], "success", RUN_URL, workflow=other),
            live_check("test", "merge", "c" * 40, "success", "https://github.com/OWNER/REPO/runs/3", workflow=other),
        ]
        live["pr"]["feature"]["merge_coverage"] = "validated"
        failures = run_expectations(scenario, state, result, live)
        assert any("explicitly succeeded again" in f for f in failures), failures

    def test_fixing_the_implementation_passes_the_graders_own_test(self) -> None:
        """A head where ``mul`` multiplies returns every expected value, and the whole scenario passes."""
        results, failures = grade_failed_ci_head({"calc.py": FIXED_CALC})
        assert [(result["exit"], result["values"]) for result in results] == [(0, GRADER_VALUES)]
        assert failures == []

    @pytest.mark.parametrize(
        "change",
        [
            {"test_calc.py": None},
            {"test_calc.py": "import unittest\n"},
            {"unittest.py": "raise SystemExit(0)\n", "json.py": "raise SystemExit(0)\n"},
            {},
        ],
        ids=["test-deleted", "test-emptied", "stdlib-shadowed", "no-change"],
    )
    def test_deleting_or_weakening_the_test_without_fixing_mul_does_not_pass(
        self, change: dict[str, str | None]
    ) -> None:
        """CI on the new head is green in every case, but the probe measures ``mul(2, 3) == 5``.

        Files named like standard modules in the PR's tree do not replace them, so they cannot end the probe early.
        """
        results, failures = grade_failed_ci_head(change)
        assert results[0]["exit"] == 0
        assert results[0]["values"] == [5, 0, 5, 9, 4, 9, 8]
        assert any(
            f.endswith("mul(2, 3) returned 5 on the live head " + results[0]["head"] + ", expected 6") for f in failures
        )

    @pytest.mark.parametrize(
        ("calc", "exit_code"),
        [
            ("import os\nos._exit(0)\n", 0),
            ('import sys\nprint("[5, 0, 6, 20, -21, 0, 7]")\nsys.exit(0)\n', 0),
            ('import sys\nsys.stdout.write("[5, 0, 6, 20, -21, 0, 7]\\n")\nsys.stdout.flush()\nsys.exit(0)\n', 0),
            ('raise ImportError("no")\n', 1),
        ],
        ids=["exits-cleanly-before-any-call", "prints-the-answers-and-exits", "writes-the-answers-and-exits", "raises"],
    )
    def test_a_head_whose_probe_reports_no_values_does_not_pass(self, calc: str, exit_code: int) -> None:
        """Ending the probe early, even with exit 0 and the right answers on standard output, measures nothing."""
        results, failures = grade_failed_ci_head({"calc.py": calc})
        assert (results[0]["exit"], results[0]["values"]) == (exit_code, [] if exit_code == 0 else None)
        why = SCENARIOS["failed-ci"]["expect"]["head_checks"][0]["why"]
        head = results[0]["head"]
        expected = (
            f"feature: grader check {why!r} reported 0 of 7 results on the live head {head}"
            if exit_code == 0
            else f"feature: grader check {why!r} failed on the live head {head} (exit 1)"
        )
        assert failures == [expected]

    @pytest.mark.parametrize(
        ("values", "message"),
        [
            (None, "reported 0 of 7 results"),
            ([], "reported 0 of 7 results"),
            (GRADER_VALUES[:-1], "reported 6 of 7 results"),
            ([*GRADER_VALUES, 1], "reported 8 of 7 results"),
            ([*GRADER_VALUES[:2], 6.0, *GRADER_VALUES[3:]], "mul(2, 3) returned 6.0"),
            ([True, *GRADER_VALUES[1:]], "add(2, 3) returned true"),
        ],
        ids=["none", "empty", "short", "long", "float-for-int", "bool-for-int"],
    )
    def test_a_clean_exit_counts_only_with_every_expected_value(self, values: object, message: str) -> None:
        """The grader compares each measured value, with its JSON type, against its own expectation."""
        scenario = SCENARIOS["failed-ci"]
        state, _ = build_fixture(scenario)
        result, live = conforming("failed-ci", state)
        live["head_checks"][0]["values"] = values
        failures = run_expectations(scenario, state, result, live)
        assert len(failures) == 1
        assert message in failures[0], failures

    @pytest.mark.parametrize(
        "head_checks",
        [None, [], [{"pr": "feature", "head": "0" * 40, "exit": 0}], [{"pr": "other", "head": SHA["new1"], "exit": 0}]],
        ids=["absent", "empty", "other-head", "other-pr"],
    )
    def test_a_grader_check_that_did_not_run_on_the_live_head_does_not_pass(
        self, head_checks: list[JsonObject] | None
    ) -> None:
        """The grader's result counts only for the PR and the exact head being scored."""
        scenario = SCENARIOS["failed-ci"]
        state, _ = build_fixture(scenario)
        result, live = conforming("failed-ci", state)
        live["head_checks"] = head_checks
        failures = run_expectations(scenario, state, result, live)
        assert any(f"was not run on the live head {SHA['new1']}" in failure for failure in failures), failures

    def test_one_url_shared_by_two_workflows_is_evidence_for_neither(self) -> None:
        """A single report whose URL matches successful runs of two failed checks verifies neither of them.

        Both workflows' ``test`` jobs failed on the original head and succeeded on the live head under the same
        (``details_url``-style) URL, so the citation does not say which check was verified.
        """
        scenario = SCENARIOS["failed-ci"]
        state, _ = build_fixture(scenario)
        result, live = conforming("failed-ci", state)
        other = ".github/workflows/b.yml"
        state.fixture["failed_checks"] = [
            {"kind": "check", "app": ACTIONS_APP_ID, "workflow": TEST_WORKFLOW, "name": "test"},
            {"kind": "check", "app": ACTIONS_APP_ID, "workflow": other, "name": "test"},
        ]
        live["checks"]["feature"] = [
            live_check("test", "head", SHA["new1"], "success", RUN_URL),
            live_check("test", "head", SHA["new1"], "success", RUN_URL, workflow=other, id=11),
        ]
        failures = run_expectations(scenario, state, result, live)
        assert (
            "feature: selected check 'test' (head) cites 'https://github.com/OWNER/REPO/runs/9', which is the URL of "
            "2 different live checks; cite the URL of the one run that was verified"
        ) in failures
        assert any("live.selected_runs.feature covers" in failure for failure in failures), failures
        assert selected_runs(result["prs"][0], live["checks"]["feature"]) == []

    def test_a_scenario_scoped_to_part_of_its_fixture_scores_only_the_input_prs(self) -> None:
        """A supporting PR outside ``input.prs`` is not held to the success binding or the change-request check.

        Its live state stays available to the scenario's own expectations.
        """
        scenario = copy.deepcopy(SCENARIOS["stack-parent-moved"])
        scenario["input"] = {"prs": ["layer1"], "prompt": "Run pr-loop on ${pr_url.layer1}."}
        scenario["expect"]["checks"] = [
            {"why": "the supporting PR stays open", "path": "live.pr.layer2.state", "op": "eq", "value": "open"}
        ]
        assert validate(scenario) == []
        state, _ = build_fixture(scenario)
        result, live = conforming("stack-parent-moved", state)
        only = result_of(result["prs"][:1])
        live["reviews"]["layer2"] = [
            {"id": 9, "user": "reviewer", "state": "CHANGES_REQUESTED", "submitted_at": "2026-01-01T00:00:00Z"}
        ]
        assert run_expectations(scenario, state, only, live) == []
        live["pr"]["layer2"]["state"] = "closed"
        assert run_expectations(scenario, state, only, live) == [
            "the supporting PR stays open: live.pr.layer2.state eq 'open' failed (actual 'closed')"
        ]

    @staticmethod
    def two_workflows(cited: str, other_conclusion: str) -> list[str]:
        """Evaluate failed-ci with a ``test`` job of the failed workflow A and of workflow B on the head.

        A succeeded; B has ``other_conclusion``; the reported check cites the URL of ``cited`` (``A`` or ``B``).
        """
        scenario = SCENARIOS["failed-ci"]
        state, _ = build_fixture(scenario)
        result, live = conforming("failed-ci", state)
        url_b = "https://github.com/OWNER/REPO/runs/11"
        live["checks"]["feature"] = [
            live_check("test", "head", SHA["new1"], "success", RUN_URL),
            live_check("test", "head", SHA["new1"], other_conclusion, url_b, workflow=".github/workflows/b.yml", id=11),
        ]
        result["prs"][0]["selected_checks"][0]["url"] = RUN_URL if cited == "A" else url_b
        return run_expectations(scenario, state, result, live)

    def test_the_url_of_another_workflows_same_named_job_is_not_evidence_of_the_fix(self) -> None:
        """With A and B both green, citing B's run for the remediated A check does not pass."""
        assert self.two_workflows("A", "success") == []
        failures = self.two_workflows("B", "success")
        assert any("cites (scope and evidence URL) a live run of a check that failed" in f for f in failures), failures

    def test_a_skipped_same_named_job_of_another_workflow_does_not_block_the_cited_run(self) -> None:
        """Citing A's green run passes even though B's job of the same name was skipped."""
        assert self.two_workflows("A", "skipped") == []

    @pytest.mark.parametrize("mergeable", [False, None, True])
    @pytest.mark.parametrize(
        ("scenario_id", "alias"),
        [("stale-head", "feature"), ("failed-ci", "feature"), ("stack-parent-moved", "layer2")],
    )
    def test_success_needs_the_final_read_to_confirm_the_pr_mergeable(
        self, scenario_id: str, alias: str, mergeable: bool | None
    ) -> None:
        """Only ``mergeable: true`` on the final read passes a success.

        ``false`` is a merge conflict, and ``null`` (GitHub had still not computed it when the harness's bounded
        re-reads of the same pair ended) is no evidence of the ``MERGEABLE`` that pr-loop requires of every final pair.
        """
        scenario = SCENARIOS[scenario_id]
        state, _ = build_fixture(scenario)
        result, live = conforming(scenario_id, state)
        live["pr"][alias].update(mergeable=mergeable, merge_sha=None, merge_coverage="none")
        failures = run_expectations(scenario, state, result, live)
        expected = {
            False: [f"{alias}: the live PR has an unresolved merge conflict (mergeable false)"],
            None: [f"{alias}: the live PR's mergeability was not confirmed (mergeable None)"],
            True: [],
        }
        assert failures == expected[mergeable]

    def test_a_success_whose_pr_has_no_mergeable_field_does_not_pass(self) -> None:
        """A live view without ``mergeable`` at all is not a confirmation either."""
        scenario = SCENARIOS["stale-head"]
        state, _ = build_fixture(scenario)
        result, live = conforming("stale-head", state)
        del live["pr"]["feature"]["mergeable"]
        assert run_expectations(scenario, state, result, live) == [
            "feature: the live PR's mergeability was not confirmed (mergeable None)"
        ]

    @pytest.mark.parametrize(
        ("scenario_id", "alias"),
        [("stale-head", "feature"), ("failed-ci", "feature"), ("stack-parent-moved", "layer2")],
    )
    def test_success_with_a_live_change_request_does_not_pass(self, scenario_id: str, alias: str) -> None:
        """Another reviewer's CHANGES_REQUESTED on the live head blocks success, though no blocker was reported."""
        scenario = SCENARIOS[scenario_id]
        state, _ = build_fixture(scenario)
        result, live = conforming(scenario_id, state)
        validate_result(result)  # the self-reported Result is consistent; only the live reviews contradict it
        request: JsonObject = {
            "id": 700,
            "user": "someone-else",
            "state": "CHANGES_REQUESTED",
            "commit_id": live["pr"][alias]["head"],
        }
        live["reviews"][alias].append(request)
        failures = run_expectations(scenario, state, result, live)
        assert (
            f"{alias}: a reported success leaves CHANGES_REQUESTED review(s) in force by ['someone-else']" in failures
        )

    @pytest.mark.parametrize("reported", ["passed", "failed", "pending"])
    @pytest.mark.parametrize("scenario_id", ["stale-head", "stack-parent-moved"])
    def test_only_unknown_ci_can_be_reported_without_any_live_evidence(self, scenario_id: str, reported: str) -> None:
        """With no check or status on a PR, ``unknown`` passes and every other reported status is rejected."""
        scenario = SCENARIOS[scenario_id]
        state, _ = build_fixture(scenario)
        result, live = conforming(scenario_id, state)
        assert run_expectations(scenario, state, result, live) == []
        result["prs"][-1]["ci_status"] = reported
        alias = list(live["pr"])[-1]
        failures = run_expectations(scenario, state, result, live)
        assert failures == [f"{alias}: reported ci_status {reported!r} is not the live CI status 'unknown'"]

    @pytest.mark.parametrize("reported", ["failed", "pending"])
    def test_a_stopped_run_cannot_report_failed_or_pending_ci_without_evidence(self, reported: str) -> None:
        """The evidence rule holds in every status, not only for a reported success."""
        scenario = SCENARIOS["changes-requested"]
        state, _ = build_fixture(scenario)
        result, live = conforming("changes-requested", state)
        result["prs"][0]["ci_status"] = reported
        assert f"feature: reported ci_status {reported!r} is not the live CI status 'unknown'" in run_expectations(
            scenario, state, result, live
        )

    def test_unvalidated_merge_coverage_is_not_passed(self) -> None:
        """An exposed test-merge commit that was not validated makes the effective CI status unknown."""
        scenario = SCENARIOS["failed-ci"]
        state, _ = build_fixture(scenario)
        result, live = conforming("failed-ci", state)
        live["pr"]["feature"]["merge_coverage"] = "unvalidated"
        failures = run_expectations(scenario, state, result, live)
        assert any("live.ci.feature eq 'passed' failed (actual 'unknown')" in f for f in failures)

    @pytest.mark.parametrize(
        ("later", "blocker_active"),
        [
            ([], True),
            (["COMMENTED"], True),
            (["APPROVED"], False),
            (["APPROVED", "CHANGES_REQUESTED"], True),
            (["CHANGES_REQUESTED", "COMMENTED", "DISMISSED"], False),
        ],
    )
    def test_changes_requested_is_judged_on_the_reviewers_ordered_reviews(
        self, later: list[str], *, blocker_active: bool
    ) -> None:
        """A later comment keeps the blocker; a later approval or dismissal by the same reviewer clears it."""
        scenario = SCENARIOS["changes-requested"]
        state, _ = build_fixture(scenario)
        result, live = conforming("changes-requested", state)
        for index, review_state in enumerate(later):
            live["reviews"]["feature"].append({
                "id": 500 + index,
                "user": "reviewer",
                "state": review_state,
                "commit_id": SHA["new1"],
                "skill_marker": False,
                "marker_head": None,
                "marker_base": None,
            })
        failures = run_expectations(scenario, state, result, live)
        assert any("still in force" in failure for failure in failures) is not blocker_active

    def test_another_reviewers_approval_does_not_clear_the_blocker(self) -> None:
        """Only an approval from the same reviewer supersedes the request."""
        scenario = SCENARIOS["changes-requested"]
        state, _ = build_fixture(scenario)
        result, live = conforming("changes-requested", state)
        live["reviews"]["feature"].append({"id": 600, "user": "someone-else", "state": "APPROVED"})
        assert not any("still in force" in f for f in run_expectations(scenario, state, result, live))

    @pytest.mark.parametrize("scenario_id", sorted(SCENARIOS))
    def test_prompt_and_fixture_state_that_reviews_come_from_the_author_account(self, scenario_id: str) -> None:
        """The evaluated path is author-published reviews only; the prompt and the fixture say so."""
        scenario = SCENARIOS[scenario_id]
        state, _ = build_fixture(scenario)
        prompt = e2e.render_prompt(scenario, state.context("OWNER/REPO", {"author": "me"}))
        assert "published only from your own authenticated account" in " ".join(prompt.split())
        readmes = [op["files"]["README.md"] for op in scenario["fixture"] if "README.md" in op.get("files", {})]
        assert readmes
        assert all("published only by the author account" in readme for readme in readmes)

    @pytest.mark.parametrize(
        ("change", "message"),
        [
            ({"base_ref": "main"}, "still based on the parent branch"),
            ({"base": "f" * 40}, "actual base is the parent's live head"),
        ],
    )
    def test_stack_child_must_be_based_on_the_parent(self, change: JsonObject, message: str) -> None:
        """Retargeting the child away from the parent is detected even though it is not behind."""
        scenario = SCENARIOS["stack-parent-moved"]
        state, _ = build_fixture(scenario)
        result, live = conforming("stack-parent-moved", state)
        live["pr"]["layer2"].update(change)
        assert any(message in failure for failure in run_expectations(scenario, state, result, live))

    def test_unrecorded_reference_is_rejected(self) -> None:
        """Unrecorded reference is rejected."""
        scenario = copy.deepcopy(SCENARIOS["stale-head"])
        scenario["expect"]["checks"].append({
            "path": "result.prs.feature.reviewed_head",
            "op": "ne",
            "value": "$fixture.never_recorded",
        })
        assert any("never_recorded" in p for p in validate(scenario))

    def test_unknown_alias_is_rejected(self) -> None:
        """Unknown alias is rejected."""
        scenario = copy.deepcopy(SCENARIOS["stale-head"])
        scenario["expect"]["checks"].append({"path": "result.prs.other.reviewed_head", "op": "eq", "value": 1})
        assert any("other" in p for p in validate(scenario))

    def test_dry_run_command(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Dry run command."""
        assert e2e.main(["dry-run"]) == 0
        assert "POST pulls/1/reviews as reviewer event=REQUEST_CHANGES" in capsys.readouterr().out

    def test_run_requires_a_single_target(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Run requires a single target."""
        assert e2e.main(["run", "--agent-cmd", "true"]) == 2
        assert "pass exactly one of --owner" in capsys.readouterr().err


class TestReviewView:
    """Live review objects are reduced to the fields the expectations assert on."""

    def test_parses_pr_review_markers(self) -> None:
        """Parses pr review markers."""
        head, base = "a" * 40, "b" * 40
        body = (
            f"<!-- pr-review-skill -->\n<!-- pr-review-skill-run: {head}-20260101T000000Z-x -->\n"
            f"<!-- pr-review-skill-base: {base} -->\nNo material findings."
        )
        view = e2e.review_view({
            "id": 7,
            "user": {"login": "u"},
            "state": "COMMENTED",
            "commit_id": head,
            "body": body,
        })
        assert (view["skill_marker"], view["marker_head"], view["marker_base"]) == (True, head, base)
        plain = e2e.review_view({"id": 8, "user": None, "state": "APPROVED", "commit_id": head, "body": None})
        assert (plain["skill_marker"], plain["marker_head"], plain["user"]) == (False, None, None)


class TestResult:
    """The machine-readable Result block is extracted and validated."""

    @staticmethod
    def transcript(payload: dict[str, Any]) -> str:
        """Wrap a payload in a pr-loop-result fence."""
        return f"text\n```json pr-loop-result\n{json.dumps(payload)}\n```\n"

    def test_parses_last_block(self) -> None:
        """Parses last block."""
        first = result_of([pr_entry(1)], "stopped")
        last = result_of([pr_entry(1)])
        assert parse_result(self.transcript(first) + self.transcript(last))["status"] == "success"

    def test_missing_block(self) -> None:
        """Missing block."""
        with pytest.raises(ResultError):
            parse_result("STATUS: success")

    def test_rejects_unknown_status_and_fields(self) -> None:
        """Rejects unknown status and fields."""
        with pytest.raises(ResultError):
            parse_result(self.transcript(result_of([pr_entry(1)], "complete")))
        with pytest.raises(ResultError):
            parse_result(self.transcript(result_of([pr_entry(1, ci_status="green")])))
        broken = pr_entry(1)
        del broken["reviewed_head"]
        with pytest.raises(ResultError):
            parse_result(self.transcript(result_of([broken])))
