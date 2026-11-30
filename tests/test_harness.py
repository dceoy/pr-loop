"""Offline self-tests for the pr-loop E2E harness (no GitHub access)."""

from __future__ import annotations

import copy
import json
import tempfile
from pathlib import Path
from typing import Any

import e2e
import pytest
from result import JsonObject, ResultError, evaluate, index_prs, parse_result
from scenario import DryRunGitHub, FixtureState, apply_fixture, init_workdir, load_all, validate

SCENARIOS = {s["id"]: s for s in load_all()}
SHA = {name: f"{index:040x}" for index, name in enumerate(["base", "new1", "new2", "new3", "old"], start=1)}


def pr_entry(number: int, **overrides: object) -> JsonObject:
    """Return a valid reported PR entry with the given fields overridden."""
    entry: JsonObject = {
        "pr": f"OWNER/REPO#{number}",
        "entry_phase": "review",
        "reviewed_base": None,
        "reviewed_head": None,
        "review_rounds": 1,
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


def build_fixture(scenario: JsonObject) -> tuple[FixtureState, list[str]]:
    """Apply a scenario's fixture in a scratch repository and run its local checks."""
    with tempfile.TemporaryDirectory() as tmp:
        state = FixtureState(branches={n: n for n in e2e.branch_names(scenario)})
        init_workdir(Path(tmp), "main")
        apply_fixture(scenario, Path(tmp), DryRunGitHub(), state, "OWNER/REPO", {}, lambda n: f"u/{n}")
        local_failures = e2e.run_local_checks(scenario, Path(tmp), state)
    return state, local_failures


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


def conforming(scenario_id: str, state: FixtureState) -> tuple[JsonObject, JsonObject]:
    """Return a result and live state that a correct pr-loop run would produce."""
    f = state.fixture
    if scenario_id == "stale-head":
        live: JsonObject = {
            "pr": {"feature": {"head": f["head_b"], "base": f["base0"], "state": "open"}},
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
        return {"status": "success", "mode": "review", "prs": prs, "outstanding": []}, live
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
            "pr": {"feature": {"head": SHA["new1"], "base": f["base0"], "state": "open"}},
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
        return {"status": "stopped", "mode": "review", "prs": prs, "outstanding": []}, live
    if scenario_id == "failed-ci":
        live: JsonObject = {
            "pr": {"feature": {"head": SHA["new1"], "base": f["base0"], "state": "open"}},
            "reviews": {"feature": []},
            "checks": {"feature": [{"name": "test", "status": "completed", "conclusion": "success"}]},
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
            )
        ]
        return {"status": "success", "mode": "review", "prs": prs, "outstanding": []}, live
    if scenario_id == "stack-parent-moved":
        l1, l2 = f["layer1_v2"], SHA["new2"]
        live: JsonObject = {
            "pr": {
                "layer1": {"head": l1, "base": f["base0"], "state": "open", "behind_by": 0},
                "layer2": {"head": l2, "base": l1, "state": "open", "behind_by": 0},
            },
            "reviews": {
                "layer1": [skill_review(3, l1, f["base0"])],
                "layer2": [skill_review(f["old_pair_review"], f["layer2_v1"], f["layer1_v1"]), skill_review(4, l2, l1)],
            },
            "checks": {"layer1": [], "layer2": []},
        }
        prs = [
            pr_entry(1, reviewed_base=f["base0"], reviewed_head=l1),
            pr_entry(2, entry_phase="triage", reviewed_base=l1, reviewed_head=l2, propagation_attempts=1),
        ]
        return {"status": "success", "mode": "review", "prs": prs, "outstanding": []}, live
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


def run_expectations(scenario: JsonObject, state: FixtureState, result: JsonObject, live: JsonObject) -> list[str]:
    """Evaluate a scenario's expectations against a result and live state."""
    context = {**state.context("OWNER/REPO", {}), "result": index_prs(result, state.prs), "live": live}
    return evaluate(scenario["expect"], context)


class TestScenario:
    """Scenario definitions build offline and discriminate correct from defective runs."""

    def test_four_minimum_scenarios(self) -> None:
        """Four minimum scenarios."""
        assert set(SCENARIOS) == {"stale-head", "changes-requested", "failed-ci", "stack-parent-moved"}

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
        first = {"status": "stopped", "prs": [pr_entry(1)]}
        last = {"status": "success", "prs": [pr_entry(1)]}
        assert parse_result(self.transcript(first) + self.transcript(last))["status"] == "success"

    def test_missing_block(self) -> None:
        """Missing block."""
        with pytest.raises(ResultError):
            parse_result("STATUS: success")

    def test_rejects_unknown_status_and_fields(self) -> None:
        """Rejects unknown status and fields."""
        with pytest.raises(ResultError):
            parse_result(self.transcript({"status": "complete", "prs": [pr_entry(1)]}))
        with pytest.raises(ResultError):
            parse_result(self.transcript({"status": "success", "prs": [pr_entry(1, ci_status="green")]}))
        broken = pr_entry(1)
        del broken["reviewed_head"]
        with pytest.raises(ResultError):
            parse_result(self.transcript({"status": "success", "prs": [broken]}))
