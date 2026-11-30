"""Tests for the live GitHub paths of the E2E harness, run against an in-memory fake (no network)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import TYPE_CHECKING

import e2e
import pytest
from scenario import load_all

from tests.fakes import BASE_SHA, HEAD_SHA, TOKENS, FakeGh, install
from tests.test_harness import SCENARIOS, build_fixture

if TYPE_CHECKING:
    from result import JsonObject
    from scenario import FixtureState

SCENARIO_IDS = [s["id"] for s in load_all()]
VALID_RESULT: JsonObject = {
    "status": "success",
    "mode": "review",
    "prs": [
        {
            "pr": "OWNER/REPO#1",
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
    ],
    "outstanding": [],
}


def agent_output(payload: JsonObject) -> str:
    """Return agent stdout that ends with a pr-loop-result block."""
    return f"done\n```json pr-loop-result\n{json.dumps(payload)}\n```\n"


def run_args(tmp_path: Path, **overrides: object) -> argparse.Namespace:
    """Return parsed ``run`` arguments targeting a disposable repository."""
    values: dict[str, object] = {
        "out": str(tmp_path),
        "repo": None,
        "owner": "acme",
        "keep": False,
        "agent_cmd": "agent-stub --flag",
        "agent_timeout": 5,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def no_failures(expect: JsonObject, context: JsonObject) -> list[str]:
    """Stand in for evaluate() when every expectation holds."""
    del expect, context
    return []


def broken_local_check(scenario: JsonObject, workdir: Path, state: FixtureState) -> list[str]:
    """Stand in for run_local_checks() when a check disagrees with the scenario."""
    del scenario, workdir, state
    return ["broken"]


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeGh:
    """Install the fake gh and remove the poll delay."""
    monkeypatch.setattr(e2e, "CHECK_POLL_SECONDS", 0)
    return install(monkeypatch)


class TestLiveGitHub:
    """REST calls go through gh with the right identity and are decoded."""

    def test_env_strips_e2e_variables_and_sets_token(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Only the chosen identity's token reaches the child environment."""
        monkeypatch.setenv("E2E_GH_TOKEN", "secret")
        monkeypatch.setenv("KEEP_ME", "yes")
        env = e2e.LiveGitHub("o/r", TOKENS).env("reviewer")
        assert env.get("GH_TOKEN") == TOKENS["reviewer"]
        assert env["KEEP_ME"] == "yes"
        assert not [k for k in env if k.startswith("E2E_")]

    def test_api_sends_payload_and_decodes_json(self, fake: FakeGh) -> None:
        """A payload is piped to gh and the response decoded."""
        github = e2e.LiveGitHub("o/r", TOKENS)
        assert github.api("POST", "/repos/o/r/pulls", {"title": "t"}) == {"number": 1}
        assert fake.requests[-1] == ("POST", "/repos/o/r/pulls", {"title": "t"}, "tok-author")
        assert "--input" in fake.commands[-1]
        assert github.api("DELETE", "/repos/o/r") == {}

    def test_api_failure_reports_stderr_then_stdout(self, fake: FakeGh) -> None:
        """A non-zero exit becomes a RuntimeError naming the call."""
        fake.fail_path = "/pulls"
        with pytest.raises(RuntimeError, match=r"gh api GET /repos/o/r/pulls failed: boom"):
            e2e.LiveGitHub("o/r", TOKENS).api("GET", "/repos/o/r/pulls")

    def test_api_failure_falls_back_to_stdout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """When stderr is empty the message comes from stdout."""
        monkeypatch.setattr(e2e, "run_process", FakeGh.failing_with_stdout)
        with pytest.raises(RuntimeError, match="from stdout"):
            e2e.LiveGitHub("o/r", TOKENS).api("GET", "/x")

    def test_api_pages_flattens_lists_and_objects(self, fake: FakeGh) -> None:
        """List pages are flattened; an object page counts as a single item."""
        github = e2e.LiveGitHub("o/r", TOKENS)
        assert [r["ref"] for r in github.api_pages("GET", "/repos/o/r/git/matching-refs/heads/p/")] == [
            "refs/heads/e2e/run/one",
            "refs/heads/e2e/run/two",
        ]
        assert (
            github.api_pages("GET", f"/repos/o/r/commits/{HEAD_SHA}/check-runs")[0]["check_runs"][0]["name"] == "test"
        )
        fake.empty_pages = True
        assert github.api_pages("GET", "/repos/o/r/git/matching-refs/heads/p/") == []

    def test_login_and_fixture_calls(self, fake: FakeGh) -> None:
        """Login, PR creation, review submission, and push use the expected requests."""
        github = e2e.LiveGitHub("o/r", TOKENS)
        assert github.login("reviewer") == "reviewer-user"
        assert github.open_pr("feature", "main", "T", "B") == 1
        assert github.review("reviewer", 1, HEAD_SHA, "COMMENT", "body", []) == 101
        assert fake.requests[-1][3] == "tok-reviewer"
        github.push(Path(), ["refs/heads/main"])
        assert fake.pushes[0][-1] == "refs/heads/main"
        assert "https://github.com/o/r.git" in fake.pushes[0]

    def test_wait_checks_polls_until_complete(self, fake: FakeGh) -> None:
        """Pending runs are polled again until one completes with the wanted conclusion."""
        fake.check_run_batches = [
            [],
            [{"name": "t", "status": "in_progress", "conclusion": None}],
            [{"name": "t", "status": "completed", "conclusion": "failure"}],
        ]
        e2e.LiveGitHub("o/r", TOKENS).wait_checks(HEAD_SHA, "failure", 60)
        assert len([r for r in fake.requests if "/check-runs" in r[1]]) == 3

    def test_wait_checks_rejects_wrong_conclusion(self, fake: FakeGh) -> None:
        """Completed runs without the wanted conclusion are an error."""
        fake.check_run_batches = [[{"name": "t", "status": "completed", "conclusion": "success"}]]
        with pytest.raises(RuntimeError, match="completed without a failure run"):
            e2e.LiveGitHub("o/r", TOKENS).wait_checks(HEAD_SHA, "failure", 60)

    def test_wait_checks_times_out(self, fake: FakeGh) -> None:
        """A zero timeout expires before any poll."""
        with pytest.raises(TimeoutError, match="did not complete within 0s"):
            e2e.LiveGitHub("o/r", TOKENS).wait_checks(HEAD_SHA, "failure", 0)
        assert fake.requests == []

    def test_snapshot_collects_pr_reviews_and_checks(self, fake: FakeGh) -> None:
        """Each fixture PR is read into pr, reviews, and checks views."""
        del fake
        live = e2e.LiveGitHub("o/r", TOKENS).snapshot({"feature": 7})
        assert live["pr"]["feature"] == {
            "number": 7,
            "head": HEAD_SHA,
            "base": BASE_SHA,
            "base_ref": "main",
            "state": "open",
            "merged": False,
            "behind_by": 0,
        }
        assert live["reviews"]["feature"][0]["user"] == "reviewer-user"
        assert live["checks"]["feature"] == [{"name": "test", "status": "completed", "conclusion": "failure"}]


class TestTargets:
    """Disposable and operator repositories create and clean up what they own."""

    def test_disposable_repo_lifecycle_under_user_account(self, fake: FakeGh) -> None:
        """The repo is created under /user/repos for the admin's own account and deleted on exit."""
        repo = e2e.DisposableRepo("Admin-User", "name", TOKENS, keep=False)
        assert repo.branch_map({"main", "x"}) == {"main": "main", "x": "x"}
        with repo:
            pass
        assert [(m, p) for m, p, _, _ in fake.requests] == [
            ("GET", "/user"),
            ("POST", "/user/repos"),
            ("DELETE", "/repos/Admin-User/name"),
        ]

    def test_disposable_repo_under_organization(self, fake: FakeGh) -> None:
        """Another owner means an organization repository."""
        with e2e.DisposableRepo("acme", "name", TOKENS, keep=False):
            pass
        assert ("POST", "/orgs/acme/repos") in [(m, p) for m, p, _, _ in fake.requests]

    def test_disposable_repo_keep_skips_delete(self, fake: FakeGh) -> None:
        """With keep, the repository is left for inspection."""
        with e2e.DisposableRepo("acme", "name", TOKENS, keep=True):
            pass
        assert "DELETE" not in [m for m, _, _, _ in fake.requests]

    def test_add_reviewer_accepts_invitation(self, fake: FakeGh) -> None:
        """An invitation is accepted as the reviewer; no invitation means nothing to accept."""
        repo = e2e.DisposableRepo("acme", "name", TOKENS, keep=False)
        repo.add_reviewer()
        assert ("PATCH", "/user/repository_invitations/5", None, "tok-reviewer") in fake.requests
        fake.requests.clear()
        fake.invitation = {}
        repo.add_reviewer()
        assert [m for m, _, _, _ in fake.requests] == ["GET", "PUT"]

    def test_operator_repo_cleanup_closes_prs_and_deletes_branches(self, fake: FakeGh) -> None:
        """Only PRs opened by the run are closed and only branches under the prefix are deleted."""
        repo = e2e.OperatorRepo("o/r", "e2e/run/s", TOKENS, keep=False)
        assert repo.branch_map({"main"}) == {"main": "e2e/run/s/main"}
        with repo as entered:
            assert entered is repo
            repo.add_reviewer()
            repo.prs["feature"] = 9
        requests = [(m, p) for m, p, _, _ in fake.requests]
        assert ("PATCH", "/repos/o/r/pulls/9") in requests
        assert requests.count(("DELETE", "/repos/o/r/git/refs/heads/e2e/run/one")) == 1
        assert ("DELETE", "/repos/o/r/git/refs/heads/e2e/run/two") in requests

    def test_operator_repo_keep_skips_cleanup(self, fake: FakeGh) -> None:
        """With keep, nothing is closed or deleted."""
        with e2e.OperatorRepo("o/r", "e2e/run/s", TOKENS, keep=True) as repo:
            repo.prs["feature"] = 9
        assert fake.requests == []


class TestCommands:
    """The run subcommand and its per-scenario driver."""

    @pytest.mark.parametrize("scenario_id", SCENARIO_IDS)
    @pytest.mark.parametrize("operator", [False, True], ids=["disposable", "operator"])
    def test_run_scenario_records_a_failing_outcome(
        self, fake: FakeGh, tmp_path: Path, scenario_id: str, *, operator: bool
    ) -> None:
        """A valid but wrong result is a fail with the artifacts written."""
        fake.agent_stdout = agent_output(VALID_RESULT)
        scenario = next(s for s in load_all() if s["id"] == scenario_id)
        args = run_args(tmp_path, repo="o/r" if operator else None, owner=None if operator else "acme")
        report = e2e.run_scenario(scenario, args, TOKENS, "run1")
        assert report["outcome"] == "fail"
        assert report["failures"]
        assert report["agent_exit"] == 0
        out_dir = tmp_path / scenario_id
        assert json.loads((out_dir / "report.json").read_text(encoding="utf-8"))["scenario"] == scenario_id
        assert (out_dir / "prompt.txt").read_text(encoding="utf-8").endswith(e2e.REPORT_INSTRUCTIONS)
        assert (out_dir / "agent-output.txt").read_text(encoding="utf-8") == fake.agent_stdout
        assert any(c[0] == "agent-stub" and c[1] == "--flag" for c in fake.commands)
        requests = [(m, p) for m, p, _, _ in fake.requests]
        if operator:
            assert ("PATCH", "/repos/o/r/pulls/1") in requests
        else:
            assert ("DELETE", f"/repos/acme/pr-loop-e2e-{scenario_id}-run1") in requests

    def test_run_scenario_reports_errors_instead_of_raising(self, fake: FakeGh, tmp_path: Path) -> None:
        """Output without a Result block is recorded as an error and cleanup still runs."""
        fake.agent_stdout = "no block here"
        scenario = load_all(["stale-head"])[0]
        report = e2e.run_scenario(scenario, run_args(tmp_path), TOKENS, "run2")
        assert report["outcome"] == "error"
        assert report["failures"][0].startswith("ResultError:")
        assert fake.requests[-1][0] == "DELETE"

    def test_cmd_run_summarizes_and_exits_nonzero_on_failure(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Failures are printed per scenario and reflected in the exit code and summary."""
        for env, token in (("E2E_GH_TOKEN", "tok-author"), ("E2E_REVIEWER_TOKEN", "tok-reviewer")):
            monkeypatch.setenv(env, token)
        monkeypatch.setenv("E2E_ADMIN_TOKEN", "tok-admin")
        fake.agent_stdout = agent_output(VALID_RESULT)
        argv = ["run", "--owner", "acme", "--agent-cmd", "agent-stub", "--out", str(tmp_path), "--scenario"]
        assert e2e.main([*argv, "stale-head", "--keep"]) == 1
        out = capsys.readouterr().out
        assert out.startswith("fail  stale-head")
        summary = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
        assert summary["stale-head"]["outcome"] == "fail"

    def test_cmd_run_exits_zero_when_every_scenario_passes(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """With expectations satisfied, the exit code is 0 and no failure lines are printed."""
        monkeypatch.setenv("E2E_GH_TOKEN", "tok-author")
        monkeypatch.setattr(e2e, "evaluate", no_failures)
        fake.agent_stdout = agent_output(VALID_RESULT)
        argv = ["run", "--repo", "o/r", "--agent-cmd", "agent-stub", "--out", str(tmp_path), "--scenario", "stale-head"]
        assert e2e.main(argv) == 0
        assert capsys.readouterr().out == "pass  stale-head\n"

    @pytest.mark.parametrize(
        ("argv", "env", "message"),
        [
            (["--owner", "a", "--repo", "o/r"], {}, "pass exactly one of"),
            (["--repo", "o/hosting"], {"GITHUB_REPOSITORY": "o/hosting"}, "refusing to run fixtures"),
            (["--owner", "a"], {}, "missing token environment variable(s): E2E_GH_TOKEN"),
            (
                ["--owner", "a", "--scenario", "changes-requested"],
                {"E2E_GH_TOKEN": "x"},
                "missing token environment variable(s): E2E_REVIEWER_TOKEN",
            ),
        ],
    )
    def test_cmd_run_rejects_bad_usage(
        self,
        fake: FakeGh,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        argv: list[str],
        env: dict[str, str],
        message: str,
    ) -> None:
        """Usage and credential problems exit 2 before anything touches GitHub."""
        for name in ("E2E_GH_TOKEN", "E2E_REVIEWER_TOKEN", "E2E_ADMIN_TOKEN", "GITHUB_REPOSITORY"):
            monkeypatch.delenv(name, raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        assert e2e.main(["run", "--agent-cmd", "agent-stub", *argv]) == 2
        assert message in capsys.readouterr().err
        assert fake.requests == []

    def test_validate_command_lists_scenarios(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Validate prints one ok line per scenario."""
        assert e2e.main(["validate"]) == 0
        lines = capsys.readouterr().out.splitlines()
        assert [line.split(":")[0] for line in lines] == [f"ok  {i}" for i in SCENARIO_IDS]

    def test_dry_run_reports_failed_local_checks(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A local check that disagrees with the scenario makes dry-run exit 1."""
        monkeypatch.setattr(e2e, "run_local_checks", broken_local_check)
        assert e2e.main(["dry-run", "--scenario", "stale-head"]) == 1
        assert "FAIL local check: broken" in capsys.readouterr().out

    def test_run_local_checks_flags_unexpected_outcomes(self) -> None:
        """An expectation that contradicts the real exit status is reported."""
        scenario = json.loads(json.dumps(SCENARIOS["stale-head"]))
        scenario["dry_run_checks"][0]["expect"] = "fail"
        _, failures = build_fixture(scenario)
        assert len(failures) == 1
        assert "expected fail, exit 0" in failures[0]
