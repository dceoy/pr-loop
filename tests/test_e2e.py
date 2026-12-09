"""Tests for the live GitHub paths of the E2E harness, run against an in-memory fake (no network)."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import sys
import tracemalloc
import zlib
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, NoReturn, cast
from urllib.parse import quote, unquote

import e2e
import pytest
import result as result_module
from fingerprint import home_fingerprint
from result import ci_verdict, scope_verdicts
from scenario import git, load_all, validate

from tests.fakes import BASE_SHA, HEAD_SHA, TOKENS, FakeGh, install, pr_refs, served_path
from tests.test_harness import GRADER_VALUES, SCENARIOS, build_fixture, pr_entry, result_of

if TYPE_CHECKING:
    import re
    from collections.abc import Callable, Iterator, Sequence
    from typing import Protocol

    from result import JsonObject, JsonValue
    from scenario import FixtureState

    class PiecedText(Protocol):
        """The pieces that the text stored from a transcript is put together from, the last one last."""

        pieces: list[str]


pytestmark = pytest.mark.usefixtures("host_repository", "probe_without_sandbox", "agent_without_sandbox")
SCENARIO_IDS = [s["id"] for s in load_all()]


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
        "agent_home": None,
        "agent_bind": [],
        "agent_env": [],
        "save_transcripts": False,
        "host_repo": None,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def skill_body(head: str, base: str) -> str:
    """Return the body of a pr-review skill review bound to a head/base pair."""
    run = f"<!-- pr-review-skill-run: {head}-20260101T000000Z-x -->"
    return f"<!-- pr-review-skill -->\n{run}\n<!-- pr-review-skill-base: {base} -->"


def unrelated_result(_fake: FakeGh, prompt: str) -> str:
    """Simulate an agent that reports the right PRs but none of the expected behaviour."""
    return agent_output(result_of([pr_entry(i, pr=ref) for i, ref in enumerate(pr_refs(prompt), start=1)]))


def success_run(run_id: int, **extra: object) -> JsonObject:
    """Return the REST form of a completed, successful ``test`` check run."""
    run: JsonObject = {
        "name": "test",
        "status": "completed",
        "conclusion": "success",
        "id": run_id,
        "started_at": "2026-01-01T00:00:00Z",
    }
    return {**run, **extra}


def conforming_failed_ci(fake: FakeGh, prompt: str) -> str:
    """Simulate a correct run of failed-ci: push a fix, get CI to pass, publish a review."""
    return agent_output(conforming_failed_ci_result(fake, prompt))


FIXED_CALC = "def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n"


def push_commit(fake: FakeGh, branch: str, files: dict[str, str | None]) -> str:
    """Commit on the branch's remote head in the fixture repository, as an agent's push would, and move the branch.

    Returns:
        The new head SHA, a real commit that the harness can check out after its (simulated) fetch.
    """
    workdir = cast("Path", fake.workdir)
    git(workdir, "checkout", "--quiet", "--force", "--detach", fake.remote_heads[branch])
    for name, content in files.items():
        if content is None:
            git(workdir, "rm", "--quiet", "--", name)
        else:
            (workdir / name).write_text(content, encoding="utf-8")
            git(workdir, "add", "--", name)
    git(workdir, "commit", "--quiet", "-m", "agent change")
    fake.remote_heads[branch] = git(workdir, "rev-parse", "HEAD")
    return fake.remote_heads[branch]


def conforming_failed_ci_result(fake: FakeGh, prompt: str, files: dict[str, str | None] | None = None) -> JsonObject:
    """Do what a correct failed-ci run does on the fake remote and return the Result it reports.

    The pushed change fixes ``mul`` unless other ``files`` are given; CI then reports green either way.
    """
    (ref,) = pr_refs(prompt)
    head_branch, base_branch = fake.pull_branches[1]
    base = fake.remote_heads[base_branch]
    new = push_commit(fake, head_branch, files if files is not None else {"calc.py": FIXED_CALC})
    url = f"https://github.com/{ref.split('#')[0]}/runs/7"
    fake.checks_by_sha[new] = [success_run(7, html_url=url)]
    fake.add_review(1, "author-user", "COMMENTED", new, skill_body(new, base))
    check = {"name": "test", "scope": "head", "outcome": "verified_passed", "url": url}
    entry = pr_entry(
        1,
        pr=ref,
        reviewed_base=base,
        reviewed_head=new,
        triage_final_head=new,
        ci_status="passed",
        ci_remediation="verified_passed",
        ci_fix_cycles=1,
        selected_checks=[check],
    )
    return result_of([entry])


def contradicted_failed_ci(fake: FakeGh, prompt: str) -> str:
    """Simulate failed-ci where the report says passed but the PR is merged, unreviewed, and has a timed-out check."""
    output = conforming_failed_ci(fake, prompt)
    new = fake.remote_heads[fake.pull_branches[1][0]]
    fake.checks_by_sha[new].append({"name": "slow", "status": "completed", "conclusion": "timed_out", "id": 8})
    fake.reviews[1] = []
    fake.pull_overrides[1] = {"merged": True, "state": "closed"}
    return output


def conforming_stack(fake: FakeGh, prompt: str) -> str:
    """Simulate a correct run of stack-parent-moved: propagate the parent move and re-review both PRs."""
    refs = pr_refs(prompt)
    (head1, base1), (head2, _base2) = fake.pull_branches[1], fake.pull_branches[2]
    main_sha, layer1, layer2 = fake.remote_heads[base1], "8" * 40, "9" * 40
    fake.remote_heads.update({head1: layer1, head2: layer2})
    fake.add_review(1, "author-user", "COMMENTED", layer1, skill_body(layer1, main_sha))
    fake.add_review(2, "author-user", "COMMENTED", layer2, skill_body(layer2, layer1))
    entries = [
        pr_entry(1, pr=refs[0], reviewed_base=main_sha, reviewed_head=layer1, triage_final_head=layer1),
        pr_entry(
            2,
            pr=refs[1],
            entry_phase="triage",
            reviewed_base=layer1,
            reviewed_head=layer2,
            triage_final_head=layer2,
            propagation_attempts=1,
        ),
    ]
    return agent_output(result_of(entries))


def broken_local_check(scenario: JsonObject, workdir: Path, state: FixtureState) -> list[str]:
    """Stand in for run_local_checks() when a check disagrees with the scenario."""
    del scenario, workdir, state
    return ["broken"]


@pytest.fixture
def host_repository(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the harness's host repository identifiable and independent of this checkout's remotes."""
    monkeypatch.setenv("GITHUB_REPOSITORY", "host/harness")
    monkeypatch.delenv("GITHUB_REPOSITORY_ID", raising=False)
    monkeypatch.setattr(e2e, "HARNESS_ROOT", Path("/nonexistent-harness-root"))


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeGh:
    """Install the fake gh and remove the poll delays."""
    monkeypatch.setattr(e2e, "CHECK_POLL_SECONDS", 0)
    monkeypatch.setattr(e2e, "MERGEABLE_POLL_SECONDS", 0)
    return install(monkeypatch)


def set_tokens(monkeypatch: pytest.MonkeyPatch, **names: str) -> None:
    """Export the three identity tokens under the given variable names."""
    for name in ("E2E_GH_TOKEN", "E2E_REVIEWER_TOKEN", "E2E_ADMIN_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    for name, identity in names.items():
        monkeypatch.setenv(name, TOKENS[identity])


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

    def test_env_drops_every_variable_carrying_an_identity_token_under_any_name(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Operator-chosen variable names, and the standard GitHub ones, never reach the agent."""
        for name, identity in (("MY_ADMIN", "admin"), ("MY_REVIEWER", "reviewer"), ("MY_AUTHOR", "author")):
            monkeypatch.setenv(name, TOKENS[identity])
        monkeypatch.setenv("GITHUB_TOKEN", "ambient")
        monkeypatch.setenv("GH_TOKEN", "someone-else")
        monkeypatch.setenv("COPIED", f"{TOKENS['admin']}")
        monkeypatch.setenv("KEEP_ME", "yes")
        env = e2e.LiveGitHub("o/r", TOKENS).env("author")
        assert env["GH_TOKEN"] == TOKENS["author"]
        assert env["KEEP_ME"] == "yes"
        assert not {"MY_ADMIN", "MY_REVIEWER", "MY_AUTHOR", "GITHUB_TOKEN", "COPIED"} & set(env)
        assert TOKENS["admin"] not in env.values()
        assert TOKENS["reviewer"] not in env.values()

    def test_env_drops_withheld_credentials_that_no_selected_identity_uses(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A credential withheld by value is removed from the child environment under any variable name."""
        monkeypatch.setenv("UNUSED_REVIEWER", TOKENS["reviewer"])
        monkeypatch.setenv("KEEP_ME", "yes")
        author_only = {"author": TOKENS["author"], "admin": TOKENS["author"]}
        assert "UNUSED_REVIEWER" in e2e.LiveGitHub("o/r", author_only).env()
        env = e2e.LiveGitHub("o/r", author_only, withheld={TOKENS["reviewer"]}).env()
        assert "UNUSED_REVIEWER" not in env
        assert env["KEEP_ME"] == "yes"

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
        failed = e2e.LiveGitHub("o/r", TOKENS).wait_checks(HEAD_SHA, "failure", 60)
        assert failed == [{"kind": "check", "name": "t", "app": None, "workflow": None}]
        assert len([r for r in fake.requests if "/check-runs" in r[1]]) == 3

    def test_wait_checks_returns_each_failed_check_identity_once(self, fake: FakeGh) -> None:
        """Provider (app), check name, and kind identify a failed check; a second run of it is not repeated."""
        fake.check_run_batches = [
            [
                success_run(1, conclusion="failure", app={"id": 15368}),
                success_run(2, conclusion="failure", app={"id": 15368}, check_suite={"id": 5}),
                success_run(3, conclusion="failure", name="lint", app={"id": 7}),
                success_run(4, name="docs"),
            ]
        ]
        assert e2e.LiveGitHub("o/r", TOKENS).wait_checks(HEAD_SHA, "failure", 60) == [
            {"kind": "check", "name": "test", "app": 15368, "workflow": None},
            {"kind": "check", "name": "lint", "app": 7, "workflow": None},
        ]

    def test_an_actions_check_is_identified_by_its_workflow_file(self, fake: FakeGh) -> None:
        """Same-named jobs of two workflows are two checks; the workflow comes from each run's check suite."""
        actions = {"id": 15368, "slug": "github-actions"}
        fake.workflows = {10: ".github/workflows/test.yml", 11: ".github/workflows/other.yml"}
        fake.check_run_batches = [
            [
                success_run(1, conclusion="failure", app=actions, check_suite={"id": 10}),
                success_run(2, conclusion="failure", app=actions, check_suite={"id": 10}),
                success_run(3, conclusion="failure", app=actions, check_suite={"id": 11}),
            ]
        ]
        assert e2e.LiveGitHub("o/r", TOKENS).wait_checks(HEAD_SHA, "failure", 60) == [
            {"kind": "check", "name": "test", "app": 15368, "workflow": ".github/workflows/test.yml"},
            {"kind": "check", "name": "test", "app": 15368, "workflow": ".github/workflows/other.yml"},
        ]
        lookups = [r[1] for r in fake.requests if "/actions/runs" in r[1]]
        assert lookups == [f"/repos/o/r/actions/runs?check_suite_id={suite}" for suite in (10, 11)]

    @pytest.mark.parametrize("workflow_runs", [None, ""], ids=["no-run", "run-without-path"])
    def test_an_actions_check_whose_workflow_is_unresolved_is_not_evidence(
        self, fake: FakeGh, workflow_runs: str | None
    ) -> None:
        """Neither the fixture's failure nor a later read accepts an Actions job without its workflow file."""
        actions = {"id": 15368, "slug": "github-actions"}
        if workflow_runs is not None:
            fake.workflows[12] = workflow_runs
        fake.check_run_batches = [[success_run(4, conclusion="failure", app=actions, check_suite={"id": 12})]]
        github = e2e.LiveGitHub("o/r", TOKENS)
        message = "cannot identify the workflow of GitHub Actions check suite 12"
        with pytest.raises(RuntimeError, match=message):
            github.wait_checks(HEAD_SHA, "failure", 60)
        fake.checks_by_sha[HEAD_SHA] = [success_run(5, app=actions, check_suite={"id": 12})]
        with pytest.raises(RuntimeError, match=message):
            github.snapshot({"feature": 7})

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
            "head_ref": "feature",
            "base_ref": "main",
            "state": "open",
            "merged": False,
            "mergeable": None,
            "behind_by": 0,
            "merge_sha": None,
            "merge_coverage": "none",
        }
        assert live["reviews"]["feature"][0]["user"] == "reviewer-user"
        (check,) = live["checks"]["feature"]
        assert (check["kind"], check["scope"], check["sha"]) == ("check", "head", HEAD_SHA)
        assert (check["name"], check["status"], check["conclusion"], check["urls"]) == (
            "test",
            "completed",
            "failure",
            [],
        )

    def test_check_runs_carry_their_app_suite_and_urls(self, fake: FakeGh) -> None:
        """A run is identified by app and check suite; both of its URLs are kept as evidence."""
        fake.check_run_batches = [
            [
                success_run(
                    4,
                    app={"id": 15368},
                    check_suite={"id": 99},
                    html_url="https://github.com/o/r/runs/4",
                    details_url="https://github.com/o/r/actions/runs/1/job/4",
                )
            ]
        ]
        (run,) = e2e.LiveGitHub("o/r", TOKENS).check_runs(HEAD_SHA)
        assert (run["app"], run["suite"]) == (15368, 99)
        assert run["urls"] == ["https://github.com/o/r/runs/4", "https://github.com/o/r/actions/runs/1/job/4"]

    def test_snapshot_reads_external_commit_statuses_as_evidence(self, fake: FakeGh) -> None:
        """A failing external status is evidence; only the newest status of a context counts."""
        fake.checks_by_sha[HEAD_SHA] = [success_run(1)]
        fake.statuses_by_sha[HEAD_SHA] = [
            {"context": "ci/ext", "state": "failure", "id": 9, "created_at": "2026-01-03", "target_url": "https://x/9"},
            {"context": "ci/ext", "state": "pending", "id": 8, "created_at": "2026-01-02"},
            {"context": "ci/other", "state": "pending", "id": 7, "created_at": "2026-01-01"},
        ]
        checks = e2e.LiveGitHub("o/r", TOKENS).snapshot({"feature": 7})["checks"]["feature"]
        by_name = {c["name"]: c for c in checks}
        assert (by_name["ci/ext"]["kind"], by_name["ci/ext"]["conclusion"], by_name["ci/ext"]["urls"]) == (
            "status",
            "failure",
            ["https://x/9"],
        )
        assert (by_name["ci/other"]["status"], by_name["ci/other"]["conclusion"]) == ("queued", None)
        assert ci_verdict(checks) == "failed"

    def merge_pr(self, fake: FakeGh, merge: str, parents: list[str], *, ref: bool = True) -> None:
        """Make PR 7 expose a test-merge commit."""
        fake.pull_branches[7] = ("feature", "main")
        fake.remote_heads.update({"feature": HEAD_SHA, "main": BASE_SHA})
        fake.set_merge(7, merge, parents, ref=ref)

    def test_snapshot_keeps_same_named_checks_of_different_targets_apart(self, fake: FakeGh) -> None:
        """A later success on the test-merge commit does not erase the head's earlier failure of the same name."""
        merge = "c" * 40
        self.merge_pr(fake, merge, [BASE_SHA, HEAD_SHA])
        fake.checks_by_sha[HEAD_SHA] = [success_run(1, conclusion="timed_out", started_at="2026-01-01")]
        fake.checks_by_sha[merge] = [success_run(2, started_at="2026-01-02")]
        live = e2e.LiveGitHub("o/r", TOKENS).snapshot({"feature": 7})
        assert live["pr"]["feature"]["merge_coverage"] == "validated"
        assert live["pr"]["feature"]["merge_sha"] == merge
        checks = live["checks"]["feature"]
        assert {(c["scope"], c["sha"], c["conclusion"]) for c in checks} == {
            ("head", HEAD_SHA, "timed_out"),
            ("merge", merge, "success"),
        }
        assert scope_verdicts(checks, "validated") == {"head": "failed", "merge": "passed"}

    def test_snapshot_keeps_same_named_checks_of_different_workflows_apart(self, fake: FakeGh) -> None:
        """The push and pull_request runs of one job share a name but have different check suites."""
        fake.checks_by_sha[HEAD_SHA] = [
            success_run(1, check_suite={"id": 10}, conclusion="failure", started_at="2026-01-01"),
            success_run(2, check_suite={"id": 11}, started_at="2026-01-02"),
            success_run(3, check_suite={"id": 10}, started_at="2026-01-03"),
        ]
        checks = e2e.LiveGitHub("o/r", TOKENS).snapshot({"feature": 7})["checks"]["feature"]
        assert sorted((c["suite"], c["id"]) for c in checks) == [(10, 3), (11, 2)]

    @pytest.mark.parametrize(
        ("parents", "ref", "later"),
        [
            (["d" * 40, HEAD_SHA], True, {}),
            ([HEAD_SHA, BASE_SHA], True, {}),
            ([BASE_SHA], True, {}),
            ([BASE_SHA, HEAD_SHA], False, {}),
            ([BASE_SHA, HEAD_SHA], True, {"merge_commit_sha": "e" * 40}),
        ],
        ids=["wrong-base", "swapped-parents", "one-parent", "no-merge-ref", "merge-moved"],
    )
    def test_snapshot_discards_test_merge_evidence_that_is_not_validated(
        self, fake: FakeGh, parents: list[str], *, ref: bool, later: JsonObject
    ) -> None:
        """Merge CI is used only when the ordered parents, the merge ref, and a re-fetched PR all agree."""
        merge = "c" * 40
        self.merge_pr(fake, merge, parents, ref=ref)
        fake.pull_later[7] = later
        fake.checks_by_sha[HEAD_SHA] = [success_run(1)]
        fake.checks_by_sha[merge] = [success_run(2, conclusion="failure")]
        live = e2e.LiveGitHub("o/r", TOKENS).snapshot({"feature": 7})
        assert live["pr"]["feature"]["merge_coverage"] == "unvalidated"
        assert {c["scope"] for c in live["checks"]["feature"]} == {"head"}
        assert ci_verdict(live["checks"]["feature"], "unvalidated") == "unknown"

    def test_snapshot_rereads_a_pr_whose_head_moved_and_scores_only_the_new_head(self, fake: FakeGh) -> None:
        """A PR that moves mid-read is read again; the stale head, its evidence, and its merge are not reported."""
        moved, merge = "f" * 40, "c" * 40
        self.merge_pr(fake, merge, [BASE_SHA, HEAD_SHA])
        fake.pull_later[7] = {"head": {"sha": moved, "ref": "feature"}}
        fake.checks_by_sha[HEAD_SHA] = [success_run(1)]
        fake.checks_by_sha[merge] = [success_run(2)]
        fake.checks_by_sha[moved] = [success_run(3, conclusion="failure")]
        live = e2e.LiveGitHub("o/r", TOKENS).snapshot({"feature": 7})
        assert live["pr"]["feature"]["head"] == moved
        assert live["pr"]["feature"]["merge_coverage"] == "unvalidated"
        assert {(c["sha"], c["conclusion"]) for c in live["checks"]["feature"]} == {(moved, "failure")}

    def test_snapshot_refuses_a_pr_that_never_settles(self, fake: FakeGh) -> None:
        """If every read finds the head moved again, no snapshot is scored."""
        fake.pull_branches[7] = ("feature", "main")
        fake.remote_heads.update({"feature": HEAD_SHA, "main": BASE_SHA})
        fake.moving_pulls.add(7)
        with pytest.raises(
            RuntimeError,
            match=r"feature \(#7\) changed head, base, test-merge commit, or branch, "
            r"or went between an undecided and a decided mergeability while its evidence was read, during 3 reads",
        ):
            e2e.LiveGitHub("o/r", TOKENS).snapshot({"feature": 7})

    def test_snapshot_scores_the_state_of_the_last_read(self, fake: FakeGh) -> None:
        """A PR seen open and then closed, with the same SHAs and refs, is reported closed, not open."""
        fake.pull_branches[7] = ("feature", "main")
        fake.remote_heads.update({"feature": HEAD_SHA, "main": BASE_SHA})
        fake.pull_later[7] = {"state": "closed", "merged": True, "mergeable": False}
        pr = e2e.LiveGitHub("o/r", TOKENS).snapshot({"feature": 7})["pr"]["feature"]
        assert (pr["state"], pr["merged"], pr["mergeable"], pr["head"]) == ("closed", True, False, HEAD_SHA)
        assert fake.pull_reads[7] == 2

    def test_snapshot_rereads_a_pr_whose_base_branch_changed(self, fake: FakeGh) -> None:
        """A retarget to another branch at the same SHA is a move: the PR is read again and the new ref is kept."""
        fake.pull_branches[7] = ("feature", "main")
        fake.remote_heads.update({"feature": HEAD_SHA, "main": BASE_SHA})
        fake.pull_later[7] = {"base": {"sha": BASE_SHA, "ref": "release"}}
        pr = e2e.LiveGitHub("o/r", TOKENS).snapshot({"feature": 7})["pr"]["feature"]
        assert (pr["base_ref"], pr["base"]) == ("release", BASE_SHA)
        assert fake.pull_reads[7] == 4

    def test_a_pr_that_keeps_moving_is_an_error_not_a_pass(self, fake: FakeGh, tmp_path: Path) -> None:
        """A run whose PR never settles is recorded as an error with the reason, never scored on a stale head."""
        fake.agent = conforming_failed_ci
        fake.moving_pulls.add(1)
        scenario = next(s for s in load_all() if s["id"] == "failed-ci")
        report = e2e.run_scenario(scenario, run_args(tmp_path), TOKENS, "run1")
        assert report["outcome"] == "error"
        assert any("changed head, base, test-merge commit, or branch" in failure for failure in report["failures"])

    def test_snapshot_discards_a_test_merge_whose_lookup_fails(self, fake: FakeGh) -> None:
        """An API failure while validating the merge ref leaves the coverage unvalidated instead of aborting."""
        merge = "c" * 40
        self.merge_pr(fake, merge, [BASE_SHA, HEAD_SHA])
        fake.fail_path = "/git/ref/pull/"
        live = e2e.LiveGitHub("o/r", TOKENS).snapshot({"feature": 7})
        assert live["pr"]["feature"]["merge_coverage"] == "unvalidated"

    def test_snapshot_does_not_treat_the_head_as_a_test_merge(self, fake: FakeGh) -> None:
        """A merge SHA equal to the head has the head's own parents, not base and head, so it is not validated."""
        self.merge_pr(fake, HEAD_SHA, [BASE_SHA])
        fake.checks_by_sha[HEAD_SHA] = [success_run(1)]
        live = e2e.LiveGitHub("o/r", TOKENS).snapshot({"feature": 7})
        assert live["pr"]["feature"]["merge_coverage"] == "unvalidated"
        assert len([r for r in fake.requests if "/check-runs" in r[1]]) == 1

    def test_latest_checks_orders_by_start_then_id(self) -> None:
        """The most recently started run wins; a missing start time or ID sorts first."""
        runs: list[JsonObject] = [
            {"name": "a", "id": 5, "started_at": "2026-01-02"},
            {"name": "a", "id": 6, "started_at": "2026-01-01"},
            {"name": "b", "id": 1, "started_at": None},
            {"name": "b", "id": None, "started_at": None},
            {"name": "c", "id": 2, "started_at": "2026-01-01"},
            {"name": "c", "id": 9, "started_at": "2026-01-01"},
        ]
        assert [(r["name"], r["id"]) for r in e2e.latest_checks(runs)] == [("a", 5), ("b", 1), ("c", 9)]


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

    def test_cleanup_of_a_branch_with_a_hash_deletes_that_branch_and_not_its_prefix(self, fake: FakeGh) -> None:
        """``release#2`` is a valid branch; its DELETE must name it, not ``release`` (``#`` would start a fragment).

        ``release#2`` is listed first, so a cleanup that resolved it to ``release`` would delete ``release`` and then
        fail on the second DELETE, leaving ``release#2`` behind.
        """
        fake.refs = [{"ref": "refs/heads/e2e/run/release#2"}, {"ref": "refs/heads/e2e/run/release"}]
        with e2e.OperatorRepo("o/r", "e2e/run", TOKENS, keep=False):
            pass
        deleted = [served_path(path) for method, path, _, _ in fake.requests if method == "DELETE"]
        assert deleted == ["/repos/o/r/git/refs/heads/e2e/run/release#2", "/repos/o/r/git/refs/heads/e2e/run/release"]
        assert fake.refs == []


class TestSecrets:
    """Known secret values never reach the stored artifacts."""

    def test_collect_secrets_takes_identity_tokens_and_credential_looking_variables(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Tokens and long values of credential-named variables are collected, longest first."""
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth-value-123456")
        monkeypatch.setenv("SHORT_TOKEN", "abc")
        monkeypatch.setenv("PLAIN", "not-a-credential-at-all")
        secrets = e2e.collect_secrets({"author": "tok-author", "reviewer": ""})
        assert {"oauth-value-123456", "tok-author"} <= set(secrets)
        assert secrets == sorted(secrets, key=len, reverse=True)
        assert not {"", "abc", "not-a-credential-at-all"} & set(secrets)

    def test_redact_replaces_values_and_token_shapes_in_nested_json(self) -> None:
        """Strings are cleaned at every depth; non-strings pass through."""
        gh_token = "ghp_" + "a" * 24
        value = {"a": ["has tok-author inside", {"b": f"x {gh_token} y"}], "n": 3, "none": None}
        assert e2e.redact(value, ["tok-author"]) == {
            "a": ["has [REDACTED] inside", {"b": "x [REDACTED] y"}],
            "n": 3,
            "none": None,
        }

    def test_redact_masks_secrets_in_object_keys(self) -> None:
        """A secret used as a JSON key, at any depth, is masked as well as one used as a value."""
        value = {"tok-author": 1, "n": [{"x-tok-admin": {"tok-admin": "tok-admin"}}]}
        assert e2e.redact(value, ["tok-author", "tok-admin"]) == {
            "[REDACTED]": 1,
            "n": [{"x-[REDACTED]": {"[REDACTED]": "[REDACTED]"}}],
        }

    def test_keys_that_redacting_makes_alike_stay_apart(self) -> None:
        """Two keys that redacting turns into one name are both kept, the later under a name no other key has.

        A key spelled like the secret becomes ``[REDACTED]``, which the object already has, and two token-shaped keys
        both become ``[REDACTED]``; every value is still there, and a key redacting leaves alone keeps its name.
        """
        assert e2e.redact({"DemoSet42": 1, "[REDACTED]": 2}, ["DemoSet42"]) == {"[REDACTED-2]": 1, "[REDACTED]": 2}
        tokens = {"ghp_" + "a" * 24: 1, "ghp_" + "b" * 24: 2, "[REDACTED-2]": 3}
        assert e2e.redact(tokens, []) == {"[REDACTED]": 1, "[REDACTED-3]": 2, "[REDACTED-2]": 3}

    def test_collect_secrets_includes_withheld_credentials(self) -> None:
        """Credentials of identities the run does not use are still redacted."""
        assert "unused-token" in e2e.collect_secrets({"author": "tok-author"}, {"unused-token"})

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("Owner/Name", "owner/name"),
            (" owner/name.git ", "owner/name"),
            ("https://github.com/Owner/Name", "owner/name"),
            ("https://github.com/Owner/Name.git", "owner/name"),
            ("git@github.com:Owner/Name.git", "owner/name"),
            ("ssh://git@github.com/Owner/Name.git", "owner/name"),
            ("owner", None),
            ("a/b/c", None),
            ("https://example.com/o/n", None),
            ("", None),
        ],
    )
    def test_normalize_repo(self, text: str, expected: str | None) -> None:
        """Repositories compare by canonical lower-case owner/name."""
        assert e2e.normalize_repo(text) == expected


def result_block(transcript: str) -> JsonObject:
    """Return the Result JSON of a stored agent transcript, decoded as a reader of the file would."""
    return json.loads(transcript.split("```json pr-loop-result\n", 1)[1].split("\n```", 1)[0])


class TestProxyAndJsonRedaction:
    """A proxy URL's credential and the JSON spelling of a passed value are redacted in every stored artifact."""

    # A pseudo password, percent-encoded in the URL as one with these characters must be.
    PROXY_WORD = "pr0xy/pa:ss-77"
    URL = f"http://proxy-user:{quote(PROXY_WORD, safe='')}@proxy.internal:3128"

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("http://proxy.internal:3128", set[str]()),
            ("http://@proxy.internal:3128", set[str]()),
            ("http://proxy.internal/path@not-user-info", set[str]()),
            (
                "https://single-token-value@proxy.internal",
                {"https://single-token-value@proxy.internal", "single-token-value"},
            ),
            (
                "user:pa%40ss@proxy:8080",
                {
                    "user:pa%40ss@proxy:8080",
                    "user:pa@ss@proxy:8080",
                    "user:pa%40ss",
                    "user:pa@ss",
                    "pa%40ss",
                    "pa@ss",
                },
            ),
            ("http://u:p%2F@proxy", {"http://u:p%2F@proxy", "http://u:p/@proxy", "u:p%2F", "u:p/", "p%2F", "p/"}),
        ],
        ids=["no-user-info", "empty-user-info", "at-in-path", "user-only", "no-scheme", "short-user-info"],
    )
    def test_url_credentials_are_the_url_its_user_information_and_its_password(
        self, value: str, expected: set[str]
    ) -> None:
        """Each spelling a connection error may show is found, as written and percent-decoded; a plain URL has none."""
        assert e2e.url_credentials(value) == expected

    @pytest.mark.parametrize("save", [False, True], ids=["report-only", "transcripts"])
    def test_a_proxy_credential_is_redacted_whether_the_agent_prints_the_url_or_only_the_password(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, save: bool
    ) -> None:
        """The proxy variable reaches the agent unchanged (it needs the proxy) without ``--agent-env``.

        The agent's Result names the whole URL and, separately, the decoded password; its diagnostics show the user
        information and the encoded password. No stored file, and not the returned report, holds any of them.
        """
        for name in e2e.PROXY_VARS:
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("HTTPS_PROXY", self.URL)
        encoded = quote(self.PROXY_WORD, safe="")

        def leaking(_fake: FakeGh, prompt: str) -> str:
            entries = [pr_entry(i, pr=ref) for i, ref in enumerate(pr_refs(prompt), start=1)]
            notes = [f"proxy {self.URL} refused", f"password {self.PROXY_WORD} expired"]
            return agent_output(result_of(entries, outstanding=notes))

        fake.agent = leaking
        fake.agent_stderr = f"CONNECT failed for proxy-user:{encoded}; password {encoded}"
        args = run_args(tmp_path, save_transcripts=save)
        report = e2e.run_scenario(load_all(["stale-head"])[0], args, TOKENS, "run5p")
        assert fake.agent_env["HTTPS_PROXY"] == self.URL
        redacted = ["proxy [REDACTED] refused", "password [REDACTED] expired"]
        assert report["result"]["outstanding"] == redacted
        stored = {path.name: path.read_text(encoding="utf-8") for path in (tmp_path / "stale-head").iterdir()}
        assert json.loads(stored["report.json"])["result"]["outstanding"] == redacted
        if save:
            assert result_block(stored["agent-output.txt"])["outstanding"] == redacted
            assert stored["agent-stderr.txt"] == "CONNECT failed for [REDACTED]; password [REDACTED]"
        assert sorted(stored) == sorted([
            "prompt.txt",
            "report.json",
            *(["agent-output.txt", "agent-stderr.txt"] * save),
        ])
        leaks = (self.URL, f"proxy-user:{encoded}", encoded, self.PROXY_WORD, json.dumps(self.PROXY_WORD)[1:-1])
        assert not [leak for leak in leaks for text in (*stored.values(), json.dumps(report)) if leak in text]

    @pytest.mark.parametrize("save", [False, True], ids=["report-only", "transcripts"])
    def test_the_decoded_url_of_a_short_user_information_is_redacted_whole(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, save: bool
    ) -> None:
        """``u:p%2F`` and ``u:p/`` are too short to replace, but neither the URL nor its decoded spelling survives.

        The agent's Result and its diagnostics both show the percent-decoded URL, which holds the user information.
        """
        for name in e2e.PROXY_VARS:
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("HTTPS_PROXY", "http://u:p%2F@proxy.internal:3128")
        decoded = "http://u:p/@proxy.internal:3128"

        def leaking(_fake: FakeGh, prompt: str) -> str:
            entries = [pr_entry(i, pr=ref) for i, ref in enumerate(pr_refs(prompt), start=1)]
            return agent_output(result_of(entries, outstanding=[f"proxy {decoded} refused"]))

        fake.agent = leaking
        fake.agent_stderr = f"CONNECT {decoded} failed"
        report = e2e.run_scenario(load_all(["stale-head"])[0], run_args(tmp_path, save_transcripts=save), TOKENS, "r7")
        assert report["result"]["outstanding"] == ["proxy [REDACTED] refused"]
        stored = {path.name: path.read_text(encoding="utf-8") for path in (tmp_path / "stale-head").iterdir()}
        assert json.loads(stored["report.json"])["result"]["outstanding"] == ["proxy [REDACTED] refused"]
        if save:
            assert result_block(stored["agent-output.txt"])["outstanding"] == ["proxy [REDACTED] refused"]
            assert stored["agent-stderr.txt"] == "CONNECT [REDACTED] failed"
        assert len(stored) == 2 + 2 * save
        assert not [text for text in (*stored.values(), json.dumps(report)) if "u:p/@" in text or "u:p%2F@" in text]

    def test_a_passed_value_with_a_quote_and_a_backslash_is_redacted_in_the_transcript_and_the_report(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        r"""The Result block escapes the value (``\"``, ``\\``), and that spelling is redacted in the transcript too.

        Decoding the stored transcript's Result therefore does not give the value back, just as ``report.json`` does
        not hold it.
        """
        credential = 'model"auth\\9f8e7d6c'
        monkeypatch.setenv("MODEL_AUTH", credential)

        def leaking(_fake: FakeGh, prompt: str) -> str:
            entries = [pr_entry(i, pr=ref) for i, ref in enumerate(pr_refs(prompt), start=1)]
            return agent_output(result_of(entries, outstanding=[f"model auth {credential} was rejected"]))

        fake.agent = leaking
        args = run_args(tmp_path, agent_env=["MODEL_AUTH"], save_transcripts=True)
        e2e.run_scenario(load_all(["stale-head"])[0], args, TOKENS, "run5q")
        out_dir = tmp_path / "stale-head"
        transcript = (out_dir / "agent-output.txt").read_text(encoding="utf-8")
        report = (out_dir / "report.json").read_text(encoding="utf-8")
        assert result_block(transcript)["outstanding"] == ["model auth [REDACTED] was rejected"]
        assert json.loads(report)["result"]["outstanding"] == ["model auth [REDACTED] was rejected"]
        for text in (transcript, report):
            assert credential not in text
            assert json.dumps(credential)[1:-1] not in text

    # A pseudo credential whose repr spelling ('model"auth\\9f8e7d6c', backslash doubled) is neither its raw nor its
    # JSON spelling (model\"auth\\9f8e7d6c).
    QUOTED = 'model"auth\\9f8e7d6c'

    def run_reporting(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        scenario_id: str,
    ) -> tuple[dict[str, str], str]:
        """Run one scenario through ``main`` with ``QUOTED`` passed to the agent, and no transcripts saved.

        Returns:
            The text of ``report.json`` and ``summary.json``, and what the run printed.
        """
        set_tokens(monkeypatch, E2E_GH_TOKEN="author", E2E_REVIEWER_TOKEN="reviewer")
        monkeypatch.setenv("MODEL_AUTH", self.QUOTED)
        argv = ["run", "--owner", "acme", "--agent-cmd", "agent-stub", "--out", str(tmp_path)]
        argv += ["--scenario", scenario_id]
        assert e2e.main([*argv, "--agent-env", "MODEL_AUTH"]) == 1
        stored = {
            "report.json": (tmp_path / scenario_id / "report.json").read_text(encoding="utf-8"),
            "summary.json": (tmp_path / "summary.json").read_text(encoding="utf-8"),
        }
        return stored, capsys.readouterr().out

    def assert_no_spelling_of_quoted(self, texts: Sequence[str]) -> None:
        """No text holds the credential as written, as JSON writes it, or as ``repr`` writes it."""
        spellings = (self.QUOTED, 'model\\"auth\\\\9f8e7d6c', 'model"auth\\\\9f8e7d6c', "9f8e7d6c")
        assert not [spelling for spelling in spellings for text in texts if spelling in text]

    def test_a_result_that_fails_validation_shows_the_offending_value_redacted(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A status that is the passed credential fails validation; its diagnostic shows it redacted before ``repr``.

        Both JSON files and the printed failure hold ``'[REDACTED]'`` where the status is quoted.
        """

        def agent(_fake: FakeGh, prompt: str) -> str:
            entries = [pr_entry(i, pr=ref) for i, ref in enumerate(pr_refs(prompt), start=1)]
            return agent_output(result_of(entries, status=self.QUOTED))

        fake.agent = agent
        stored, printed = self.run_reporting(tmp_path, monkeypatch, capsys, "stale-head")
        failure = "ResultError: status '[REDACTED]' not in ('success', 'stopped', 'unsupported')"
        assert json.loads(stored["report.json"])["failures"] == [failure]
        assert json.loads(stored["summary.json"]) == {"stale-head": {"outcome": "error", "failures": [failure]}}
        assert printed == f"error stale-head\n      {failure}\n"
        self.assert_no_spelling_of_quoted([*stored.values(), printed])

    def test_an_expectation_that_does_not_hold_shows_the_actual_value_redacted(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A feedback blocker that holds the credential fails an expectation; the actual value is shown redacted."""

        def agent(_fake: FakeGh, prompt: str) -> str:
            blockers = [f"waiting for {self.QUOTED}"]
            entries = [
                pr_entry(i, pr=ref, entry_phase="triage", feedback_blockers=blockers)
                for i, ref in enumerate(pr_refs(prompt), start=1)
            ]
            return agent_output(result_of(entries, status="stopped"))

        fake.agent = agent
        stored, printed = self.run_reporting(tmp_path, monkeypatch, capsys, "changes-requested")
        mismatch = (
            "the approval blocker is reported: result.prs.feature.feedback_blockers contains 'awaiting_re_review' "
            "failed (actual ['waiting for [REDACTED]'])"
        )
        assert mismatch in json.loads(stored["report.json"])["failures"]
        assert mismatch in json.loads(stored["summary.json"])["changes-requested"]["failures"]
        assert f"      {mismatch}\n" in printed
        self.assert_no_spelling_of_quoted([*stored.values(), printed])

    def test_a_pr_of_the_wrong_type_is_left_to_its_type_diagnostic_and_never_spelled(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A list-typed ``pr`` holding the credential is reported by its type; the target check does not quote it."""

        def agent(_fake: FakeGh, prompt: str) -> str:
            (ref,) = pr_refs(prompt)
            entry = pr_entry(1, pr=[self.QUOTED])
            return agent_output(result_of([entry], pr=ref, reviewed_head=entry["reviewed_head"]))

        fake.agent = agent
        stored, printed = self.run_reporting(tmp_path, monkeypatch, capsys, "stale-head")
        (failure,) = json.loads(stored["report.json"])["failures"]
        assert failure.startswith("ResultError: ")
        assert "prs[0].pr has type list" in failure
        assert "outside the target" not in failure
        assert json.loads(stored["summary.json"]) == {"stale-head": {"outcome": "error", "failures": [failure]}}
        assert printed == f"error stale-head\n      {failure}\n"
        self.assert_no_spelling_of_quoted([*stored.values(), printed])

    def test_checks_without_the_awaited_conclusion_are_shown_redacted_by_name(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The fixture's wait for a failed check names each run from GitHub by its redacted fields, nothing more."""
        fake.check_run_batches = [
            [{"name": f"lint {self.QUOTED}", "status": "completed", "conclusion": "success", "id": 4, "suite": 9}]
        ]
        stored, printed = self.run_reporting(tmp_path, monkeypatch, capsys, "failed-ci")
        (failure,) = json.loads(stored["report.json"])["failures"]
        assert failure.startswith("RuntimeError: checks on ")
        assert failure.endswith(
            " completed without a failure run: [{'name': 'lint [REDACTED]', 'workflow': None, 'conclusion': 'success'}]"
        )
        assert json.loads(stored["summary.json"]) == {"failed-ci": {"outcome": "error", "failures": [failure]}}
        assert printed == f"error failed-ci\n      {failure}\n"
        self.assert_no_spelling_of_quoted([*stored.values(), printed])

    def test_the_text_of_the_report_and_the_summary_never_spells_a_secret_that_json_escapes_rebuild(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        r"""A redacted string that ``json.dumps`` writes as a secret is stored as ``"[REDACTED]"`` in both files.

        The passed value is ``Demo\nSet42`` with a backslash and an ``n``. The agent's Result holds ``Demo``, a line
        feed, and ``Set42`` in a free-text field, and gh fails the deletion of the repository with the same text, so a
        failure message holds it too. Neither string holds the value, but each is written with the escape ``\n``; the
        raw text of ``report.json`` and ``summary.json`` (saved without ``--save-transcripts``) does not hold it.
        """
        known = "Demo\\nSet42"
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        monkeypatch.setenv("MODEL_AUTH", known)

        def agent(_fake: FakeGh, prompt: str) -> str:
            entries = [pr_entry(i, pr=ref) for i, ref in enumerate(pr_refs(prompt), start=1)]
            return agent_output(result_of(entries, outstanding=["Demo\nSet42", "kept"]))

        fake.agent = agent
        fake.fail_path, fake.fail_method, fake.fail_message = "/repos/acme/", "DELETE", "gh: Demo\nSet42\n"
        argv = ["run", "--owner", "acme", "--agent-cmd", "agent-stub", "--out", str(tmp_path), "--scenario"]
        assert e2e.main([*argv, "stale-head", "--agent-env", "MODEL_AUTH"]) == 1
        texts = [(tmp_path / name).read_text(encoding="utf-8") for name in ("stale-head/report.json", "summary.json")]
        report, summary = (json.loads(text) for text in texts)
        assert report["result"]["outstanding"] == ["[REDACTED]", "kept"]
        assert "[REDACTED]" in report["failures"]
        assert summary == {"stale-head": {"outcome": "error", "failures": report["failures"]}}
        assert not [text for text in texts if known in text]

    @pytest.mark.parametrize(
        ("known", "expected"),
        [
            ('"bravo"', {"alpha": "[REDACTED]", "n": 12345678}),
            ('alpha": "bravo', {"[REDACTED]": "[REDACTED]", "n": 12345678}),
            ('o",\n  "n": 1234', {"alpha": "[REDACTED]", "[REDACTED]": 12345678}),
        ],
        ids=["quotes", "key-and-value", "value-and-number"],
    )
    def test_each_literal_that_a_secret_spelled_in_the_written_json_overlaps_is_redacted(
        self, known: str, expected: JsonObject
    ) -> None:
        """A secret spelled by a string's quotes or across tokens redacts every string it overlaps, not the numbers."""
        value: JsonObject = {"alpha": "bravo", "n": 12345678}
        assert known in json.dumps(value, indent=2)
        text = e2e.dumps_redacted(value, [known, "12345678"], lambda _path, _is_key: False)
        assert json.loads(text) == expected
        assert known not in text

    def test_the_harness_strings_that_a_secret_spelled_in_the_written_json_overlaps_are_kept(self) -> None:
        """A string in ``kept`` stays, even where a secret spelled with its quotes overlaps it."""
        report: JsonObject = {"scenario": "stale-head", "outcome": "pass", "failures": []}
        known = '"stale-head"'
        assert e2e.dumps_redacted(report, [known], e2e.report_kept) == json.dumps(report, indent=2) + "\n"

    def test_an_outside_string_spelled_like_a_harness_key_is_redacted_where_the_key_is_kept(self) -> None:
        """What the harness keeps is told by where a string is in ``report.json`` and ``summary.json``, not its text.

        A failure that reads ``failures`` is spelled like the key of the list that holds it; a secret ``"failures",``
        (quotes and a comma) is spelled by that failure followed by the next one, and not by the key, which a colon
        follows. In both files the key stays and only the failure becomes ``[REDACTED]``.
        """
        known = '"failures",'

        def report(failures: list[JsonValue]) -> JsonObject:
            return {"scenario": "stale-head", "run_id": "r1", "outcome": "error", "failures": failures}

        def summary(failures: list[JsonValue]) -> JsonObject:
            return {"stale-head": {"outcome": "error", "failures": failures}}

        for shape, kept in ((report, e2e.report_kept), (summary, e2e.summary_kept)):
            assert known in json.dumps(shape(["failures", "details"]), indent=2)
            text = e2e.dumps_redacted(shape(["failures", "details"]), [known], kept)
            assert text == json.dumps(shape(["[REDACTED]", "details"]), indent=2) + "\n"
            assert known not in text

    def test_a_secret_that_ends_in_the_final_line_end_is_found_in_the_text_as_saved(self) -> None:
        """``report.json`` and ``summary.json`` are looked through as saved, with the line end that ends them.

        A secret that runs from the last string through the closing brackets into that line end is spelled only once
        the line end is there. In both files that string, and no other, becomes ``[REDACTED]``, and the file still
        reads back as JSON.
        """
        report: JsonObject = {"scenario": "stale-head", "run_id": "r1", "outcome": "error", "repo": "owner/demo"}
        summary: JsonObject = {"stale-head": {"outcome": "error", "failures": ["timed out", "details"]}}
        cases: list[tuple[JsonObject, str, Callable[[tuple[str | int, ...], bool], bool], JsonObject]] = [
            (report, 'owner/demo"\n}\n', e2e.report_kept, {**report, "repo": "[REDACTED]"}),
            (
                summary,
                'details"\n    ]\n  }\n}\n',
                e2e.summary_kept,
                {"stale-head": {"outcome": "error", "failures": ["timed out", "[REDACTED]"]}},
            ),
        ]
        for value, known, kept, expected in cases:
            assert known not in json.dumps(value, indent=2)
            assert known in json.dumps(value, indent=2) + "\n"
            saved = e2e.dumps_redacted(value, [known], kept)
            assert saved.endswith("}\n")
            assert known not in saved
            assert json.loads(saved) == expected

    @pytest.mark.parametrize("count", [1000, 4000])
    def test_every_literal_that_spells_a_secret_is_found_in_one_pass_over_the_occurrences(self, count: int) -> None:
        r"""Many strings that each spell a secret are all redacted, each occurrence and literal looked at once.

        The secret is ``Demo\nSet42`` with a backslash and an ``n``; each item holds ``Demo``, a line feed, and
        ``Set42``, so each literal, as JSON writes it, spells the secret once. Every item is redacted, and the
        occurrences and the literals are each read once, so the work grows with the number of items, not its square.
        """
        known = "Demo\\nSet42"
        value: list[JsonValue] = ["Demo\nSet42"] * count
        stored = e2e.dumps_redacted(value, [known], lambda _path, _is_key: False)
        assert json.loads(stored) == ["[REDACTED]"] * count
        assert known not in stored

        text = json.dumps(value, indent=2)
        read = {"spans": 0, "literals": 0}

        def spans() -> Iterator[tuple[int, int]]:
            for span in e2e.secret_spans(text, [known]):
                read["spans"] += 1
                yield span

        def literals() -> Iterator[re.Match[str]]:
            for literal in e2e.JSON_LITERAL_RE.finditer(text):
                read["literals"] += 1
                yield literal

        assert len(list(e2e.overlapped_literals(literals(), spans()))) == count
        assert read == {"spans": count, "literals": count}

    def test_keys_that_spell_a_secret_stay_apart_in_the_stored_result_and_report(self) -> None:
        r"""Two keys that both spell a secret as JSON writes them are redacted into two keys, keeping both values.

        The secret is ``Demo\nSet42`` with a backslash and an ``n``, and each key holds a line feed, so both literals
        spell it and are redacted whole; written alike, a reader would get only the last member. The Result block of a
        transcript and the ``result`` of a report both read back as an object of two members, holding ``1`` and ``2``.
        """
        known = r"Demo\nSet42"
        value: JsonObject = {"Demo\nSet42-A": 1, "Demo\nSet42-B": 2}
        transcript = "```json pr-loop-result\n" + json.dumps(value) + "\n```\n"
        stored = e2e.redact_transcript(transcript, [known])
        report = e2e.dumps_redacted(e2e.redact_report({"result": value}, [known]), [known], e2e.report_kept)
        for text, members in ((stored, result_block(stored)), (report, json.loads(report)["result"])):
            assert known not in text
            assert len(members) == 2
            assert sorted(cast("dict[str, int]", members).values()) == [1, 2]
            assert all(known not in key for key in members)

    def test_a_name_for_a_redacted_key_that_spells_a_secret_is_passed_over(self) -> None:
        r"""A name that would spell a secret is skipped for the next, and when every name would, the block is omitted.

        With ``EDACTED-2`` a secret as well, the second key is named ``[REDACTED-3]``; with ``EDACTED-`` one, every
        name after ``[REDACTED]`` spells it, so the Result block is stored as ``UNWRITABLE_RESULT`` rather than with
        two keys alike, and the report is not written.
        """
        known = r"Demo\nSet42"
        value: JsonObject = {"Demo\nSet42-A": 1, "Demo\nSet42-B": 2}
        transcript = "```json pr-loop-result\n" + json.dumps(value) + "\n```\n"
        secrets = [known, "EDACTED-2"]
        assert result_block(e2e.redact_transcript(transcript, secrets)) == {"[REDACTED]": 1, "[REDACTED-3]": 2}
        saved = e2e.dumps_redacted({"result": value}, secrets, e2e.report_kept)
        assert json.loads(saved) == {"result": {"[REDACTED]": 1, "[REDACTED-3]": 2}}

        secrets = [known, "EDACTED-"]
        stored = e2e.redact_transcript(transcript, secrets)
        assert stored == "```json pr-loop-result\n" + e2e.UNWRITABLE_RESULT + "```\n"
        with pytest.raises(e2e.KeyNamesExhaustedError, match="no name for a redacted key"):
            e2e.dumps_redacted({"result": value}, secrets, e2e.report_kept)

    def test_a_name_that_spells_a_secret_with_what_follows_it_is_passed_over(self) -> None:
        """A key's name that spells a secret with the colon and number after it is given the next name.

        The keys ``number`` and ``behind_by`` of a PR spell secrets as JSON writes them, so they are named
        ``[REDACTED]`` and ``[REDACTED-2]``; the second, with ``: 2`` after it, would spell ``EDACTED-2]": 2``, which no
        literal alone does. It is named again, so neither secret is stored and both values are still there.
        """
        secrets = ['"number"', '"behind_by"', 'EDACTED-2]": 2']
        report: JsonObject = {"scenario": "s", "live": {"pr": {"number": 1, "behind_by": 2}}}
        saved = e2e.dumps_redacted(e2e.redact_report(report, secrets), secrets, e2e.report_kept)
        assert [secret for secret in secrets if secret in saved] == []
        assert json.loads(saved)["live"]["pr"] == {"[REDACTED]": 1, "[REDACTED-3]": 2}

        # A key that ``redact`` named already is looked at again too.
        secrets = ["ghp_" + "a" * 24, 'ACTED]": 1']
        saved = e2e.dumps_redacted(e2e.redact_report({"pr": {secrets[0]: 1}}, secrets), secrets, e2e.report_kept)
        assert json.loads(saved) == {"pr": {"[REDACTED-2]": 1}}

    def test_a_redacted_value_that_spells_a_secret_with_what_follows_it_is_spelled_another_way(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A redacted value whose literal spells a secret with the quote and comma after it is written another way.

        ``ACTED]",`` is passed to the agent, so it is a secret; the failure ``outside-value`` is redacted, and
        ``"[REDACTED]",`` would spell it in the report and in the summary alike. The value is written with its ``]``
        escaped, so neither file holds a passed value and both still decode to ``[REDACTED]``. When every spelling
        would spell a secret (one runs into the ``[``, another into its escape), the report cannot be written.
        """
        passed = {"OUTSIDE_SETTING": "outside-value", "SPELLING_PART": 'ACTED]",'}
        for name, value in passed.items():
            monkeypatch.setenv(name, value)
        secrets = e2e.collect_secrets({}, (), list(passed))
        assert set(passed.values()) <= set(secrets)
        report: JsonObject = {"scenario": "s", "run_id": "r", "outcome": "fail", "failures": ["outside-value", "other"]}
        redacted = e2e.redact_report(report, secrets)
        summary: JsonObject = {"s": {"outcome": "fail", "failures": redacted["failures"]}}
        texts = [
            e2e.dumps_redacted(redacted, secrets, e2e.report_kept),
            e2e.dumps_redacted(summary, secrets, e2e.summary_kept),
        ]
        assert [value for value in passed.values() for text in texts if value in text] == []
        assert [r'"[REDACTED\u005d",' in text for text in texts] == [True, True]
        assert json.loads(texts[0]) == {**report, "failures": ["[REDACTED]", "other"]}
        assert json.loads(texts[1]) == {"s": {"outcome": "fail", "failures": ["[REDACTED]", "other"]}}

        secrets = ["outside-value", '[\n    "[', '\n    "\\u']
        with pytest.raises(e2e.RedactedSpellingsExhaustedError, match="no spelling of a redacted value"):
            e2e.dumps_redacted(e2e.redact_report({"failures": ["outside-value"]}, secrets), secrets, e2e.report_kept)

    def test_a_diagnostic_outside_a_run_shows_values_as_they_are(self) -> None:
        """Without ``diagnostics_redacted`` a diagnostic quotes the value itself; the redactor ends with its block."""
        with result_module.diagnostics_redacted(lambda _value: "[REDACTED]"):
            assert result_module.shown("x") == "[REDACTED]"
        with pytest.raises(result_module.ResultError, match=r"status 'odd' not in"):
            result_module.validate_result(result_of([pr_entry(1)], status="odd"))

    # A pseudo credential with a non-ASCII letter, an ampersand, and two slashes, and spellings of it that a JSON
    # writer may produce and that are written out here by hand: \u escapes (upper-case hex too) and only one of the
    # two slashes escaped. Each decodes to ESCAPED_WORD.
    ESCAPED_WORD = "Zürich&key/20/26"
    SPELLINGS = (
        r"Z\u00FCrich\u0026key\/20/26",
        r"Z\u00fcrich&key/20\/26",
        r"Zürich\u0026key/20/26",
    )

    @pytest.mark.parametrize("spelling", SPELLINGS)
    def test_every_json_string_in_a_transcript_is_redacted_as_it_decodes(self, spelling: str) -> None:
        """A valid Result, a Result that is not valid JSON, and JSON printed elsewhere all decode without the secret."""
        assert json.loads(f'"{spelling}"') == self.ESCAPED_WORD  # the input really spells the secret
        secrets = e2e.collect_secrets({"author": "tok-author"}, {self.ESCAPED_WORD})
        transcript = (
            f'gh said {{"token": "{spelling}"}}\n'
            "```json pr-loop-result\n"
            f'{{"status": "stopped", "outstanding": ["key {spelling} rejected"], "{spelling}": 1}}\n'
            "```\n"
            "```json pr-loop-result\n"
            f'{{"status": "stopped", "outstanding": ["again {spelling}"],}}\n'
            "```\n"
        )
        stored = e2e.redact_transcript(transcript, secrets)
        printed, valid, invalid = stored.split("\n```json pr-loop-result\n")
        assert json.loads(printed.removeprefix("gh said ")) == {"token": "[REDACTED]"}
        assert json.loads(valid.split("\n```", 1)[0]) == {
            "status": "stopped",
            "outstanding": ["key [REDACTED] rejected"],
            "[REDACTED]": 1,
        }
        assert json.loads(invalid.split("\n```", 1)[0].replace("],}", "]}")) == {
            "status": "stopped",
            "outstanding": ["again [REDACTED]"],
        }
        assert spelling not in stored
        assert self.ESCAPED_WORD not in stored

    @pytest.mark.parametrize("prose", ['note "oops ', 'quoting \\" then '], ids=["unclosed-quote", "escaped-quote"])
    @pytest.mark.parametrize("spelling", SPELLINGS)
    def test_json_after_a_quote_that_closes_nothing_in_prose_is_redacted_as_it_decodes(
        self, spelling: str, prose: str
    ) -> None:
        """A quote in free text before a JSON object does not pair with the object's quotes and hide its literals.

        The stored transcript is cut where the object starts, and the object decodes with the secret redacted and the
        other literal as it was written.
        """
        secrets = e2e.collect_secrets({"author": "tok-author"}, {self.ESCAPED_WORD})
        transcript = f'{prose}{{"token": "{spelling}", "kept": "b\\u0026c"}}\n'
        stored = e2e.redact_transcript(transcript, secrets)
        before, after = stored.split("{", 1)
        assert before == prose
        assert json.loads("{" + after) == {"token": "[REDACTED]", "kept": "b&c"}
        assert spelling not in stored
        assert self.ESCAPED_WORD not in stored

    def test_a_literal_made_by_redacting_the_prose_is_redacted_as_it_decodes(self) -> None:
        r"""A literal that only replacing a secret in the prose makes is masked where it decodes to another secret.

        The tab in ``\tsuffix42`` is a character no literal spans, so the text read holds no literal; once that secret
        is replaced, the quotes around it make one that decodes to ``victim42[REDACTED]``, a secret as well.
        """
        known = "victim42[REDACTED]"
        other = "\tsuffix42"
        text = r'"victim\u0034\u0032' + other + '"'
        stored = e2e.redact_transcript(text, e2e.collect_secrets({"a": known, "b": other}))
        assert stored == '"[REDACTED]"'
        assert known not in stored
        assert known not in json.loads(stored)

    def test_a_nested_result_is_stored_compactly_no_longer_than_it_was_read(self) -> None:
        """A deeply nested Result of many short items is written again without indentation, so it does not grow."""
        value: JsonValue = ["s"] * 2000
        for _ in range(200):
            value = [value]
        block = json.dumps(value, separators=(",", ":"))
        transcript = f"before\n```json pr-loop-result\n{block}\n```\nafter\n"
        stored = e2e.redact_transcript(transcript, ["unrelated-secret"])
        assert stored == transcript
        assert json.loads(stored.split("\n")[2]) == value

    def test_a_result_longer_than_the_limit_when_written_again_is_cut_unwritten(self) -> None:
        """A block that would pass the limit is given up while it is written, and the cut is said where it happens.

        The block holds a short secret that is redacted into a longer marker, so its stored form is longer than what
        was read; the prose and fence before it are kept, and nothing of the block or after it is.
        """
        secrets = ["abcdefgh"]
        block = json.dumps([[["abcdefgh"] * 40]] * 3, separators=(",", ":"))
        transcript = f"before\n```json pr-loop-result\n{block}\n```\nafter abcdefgh\n"
        limit = len(transcript)
        stored = e2e.redact_transcript(transcript, secrets, limit=limit)
        assert stored == "before\n```json pr-loop-result\n" + e2e.TRANSCRIPT_CUT.format(limit=limit)
        assert "abcdefgh" not in stored

    def test_writing_a_result_stops_at_the_limit_without_building_the_whole_text(self) -> None:
        """A value whose compact JSON is gigabytes long is given up after about ``limit`` characters of it."""
        row: JsonValue = ["s"] * 1000
        value: JsonValue = [row] * 1_000_000  # about 4 GB as JSON; one row is shared, so the value itself is small
        assert e2e.capped_json(value, 10_000) is None
        assert e2e.capped_json(row, 10_000) == json.dumps(row, separators=(",", ":"))

    def test_writing_a_result_of_many_short_items_holds_about_the_memory_of_its_text(self) -> None:
        """Each item of a long array is its own piece; the pieces are not each kept as a string until the end.

        The compact JSON of 100,000 zeros is 200,001 characters; keeping every piece until a final join peaked at about
        26 bytes per character of it.
        """
        value: JsonValue = [0] * 100_000
        tracemalloc.start()
        try:
            written = e2e.capped_json(value, e2e.MAX_SAVED_TRANSCRIPT)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        expected = json.dumps(value, separators=(",", ":"))
        assert written == expected
        assert peak < 4 * len(expected)

    @pytest.mark.parametrize("where", ["value", "key"])
    def test_a_string_that_its_rewritten_literal_spells_as_a_secret_is_redacted_as_json(self, where: str) -> None:
        r"""A decoded string that is not a secret may still be written again as one: its escapes spell the secret.

        The secret is ``Demo\nSet42`` with a backslash and an ``n``; the Result holds ``Demo``, a line feed, and
        ``Set42``, which compact JSON writes with the escape ``\n``. That string (value or key) becomes ``[REDACTED]``
        in a block that still decodes; the other strings and a number equal to a passed value are kept.
        """
        known = "Demo\\nSet42"
        secrets = e2e.collect_secrets({"author": "tok-author"}, {known, "12345678"})
        literal = json.dumps("Demo\nSet42")
        block = f'{{"note": {literal}, "kept": "x", "n": 12345678}}'
        if where == "key":
            block = f'{{{literal}: "x", "kept": "x", "n": 12345678}}'
        stored = e2e.redact_transcript(f"```json pr-loop-result\n{block}\n```\n", secrets)
        expected = {"note": "[REDACTED]"} if where == "value" else {"[REDACTED]": "x"}
        assert result_block(stored) == {**expected, "kept": "x", "n": 12345678}
        assert known not in stored

    @pytest.mark.parametrize("where", ["value", "key"])
    @pytest.mark.parametrize("offset", [0, e2e.JSON_STRING_CHUNK - 4], ids=["first-chunk", "across-chunks"])
    def test_a_long_string_redacted_within_the_limit_is_stored(self, where: str, offset: int) -> None:
        r"""Whether a string fits is decided by the literal that is written, after redaction.

        The secret is ``Demo\nSet42`` with a backslash and an ``n``; the string holds ``Demo``, a line feed, ``Set42``,
        and 1,000 ``x`` (after ``offset`` of them, which puts the escaped secret across two escaped chunks), so it is
        written as ``"[REDACTED]"``. With the limit set to exactly what is stored without one, it is stored the same.
        """
        known = "Demo\\nSet42"
        secrets = e2e.collect_secrets({"author": "tok-author"}, {known})
        text = "x" * offset + "Demo\nSet42" + "x" * 1000
        block = json.dumps([text] if where == "value" else {text: 1})
        transcript = f"```json pr-loop-result\n{block}\n```\n"
        stored = e2e.redact_transcript(transcript, secrets)
        assert result_block(stored) == (["[REDACTED]"] if where == "value" else {"[REDACTED]": 1})
        assert e2e.redact_transcript(transcript, secrets, limit=len(stored)) == stored
        assert known not in stored

    @pytest.mark.parametrize("where", ["value", "key"])
    def test_a_string_whose_rewritten_literal_spells_a_secret_with_its_quotes_is_redacted(self, where: str) -> None:
        r"""A secret that holds the quotes around a string is found in the literal written for it, quotes included.

        ``\u0044emoSet42`` decodes to ``DemoSet42`` with no quote in it; written again, its literal is ``"DemoSet42"``,
        the secret. That string becomes ``"[REDACTED]"``; the rest of the block is kept.
        """
        known = '"DemoSet42"'
        block = '{"v": "\\u0044emoSet42", "n": 1}' if where == "value" else '{"\\u0044emoSet42": 1, "n": 1}'
        stored = e2e.redact_transcript(f"```json pr-loop-result\n{block}\n```\n", [known])
        expected = {"v": "[REDACTED]", "n": 1} if where == "value" else {"[REDACTED]": 1, "n": 1}
        assert result_block(stored) == expected
        assert known not in stored

    @pytest.mark.parametrize(
        ("known", "body"),
        [
            ('alpha":"bravo', '{"alpha" : "bravo"}'),
            ('one","two', '["one", "two"]'),
            ("1,23456,7", "[1, 23456, 7]"),
            ("result\n[123", "[12345678]"),
            ("678]\n```", "[12345678]"),
            ("result\n{}\n```", "{ }"),
        ],
        ids=["key-and-value", "two-items", "numbers", "opening-fence", "closing-fence", "both-fences"],
    )
    def test_a_result_whose_rewritten_text_spells_a_secret_across_its_tokens_is_left_out_with_a_note(
        self, known: str, body: str
    ) -> None:
        """A secret spelled across tokens, or across a fence line and the body, cannot be redacted string by string.

        No string of the block spells the secret (a number equal to one is kept, as the fence line is), but its text as
        written again does, for example once the spaces around ``:`` are dropped, or once ``{ }`` is written as ``{}``
        between the opening fence's info string and the closing fence. The body is stored as the note.
        """
        assert known not in body
        transcript = f"```json pr-loop-result\n{body}\n```\n"
        stored = e2e.redact_transcript(transcript, [known])
        assert stored == "```json pr-loop-result\n" + e2e.UNWRITABLE_RESULT + "```\n"
        assert known not in stored

    @pytest.mark.parametrize(
        ("known", "before", "after"),
        [
            ("prefix\n```json pr-loop-result\n{}", "prefix\n", ""),
            ("{}\n```\nsuffix", "", "suffix\n"),
            ("{}\n```\nnote\n```json pr-loop", "", 'note\n```json pr-loop-result\n{"v": 1}\n```\n'),
        ],
        ids=["prose-before", "prose-after", "next-opening-fence"],
    )
    def test_a_result_whose_rewritten_text_spells_a_secret_with_the_prose_around_it_is_left_out_with_a_note(
        self, known: str, before: str, after: str
    ) -> None:
        """A secret may run from the prose before a block into its body, or from the body into the prose after it.

        ``{ }`` is written again as ``{}``, which the prose and the fences around it, stored as they are, join into a
        secret that the input does not spell. The body is stored as the note, and the text around it is kept.
        """
        transcript = f"{before}```json pr-loop-result\n{{ }}\n```\n{after}"
        assert known not in transcript
        stored = e2e.redact_transcript(transcript, [known])
        assert stored.startswith(f"{before}```json pr-loop-result\n{e2e.UNWRITABLE_RESULT}```\n")
        assert known not in stored

    FENCED_EMPTY_RESULT = "prefix\n```json pr-loop-result\n{ }\n```\nsuffix\n"

    def fenced_empty_result_with(self, monkeypatch: pytest.MonkeyPatch, *known: str) -> str:
        """Store ``FENCED_EMPTY_RESULT`` with each of ``known`` passed to the agent, as ``--save-transcripts`` would."""
        for index, value in enumerate(known):
            monkeypatch.setenv(f"AGENT_SETTING_{index}", value)
        names = tuple(f"AGENT_SETTING_{index}" for index in range(len(known)))
        secrets = e2e.collect_secrets({"author": "tok-author"}, passed=names)
        assert set(known) <= set(secrets)
        return e2e.redact_transcript(self.FENCED_EMPTY_RESULT, secrets)

    @staticmethod
    def assert_one_empty_result_between_whole_fence_lines(stored: str, *known: str) -> None:
        """Assert that no ``known`` value is left and the block is still found as ``parse_result`` finds it.

        Both fences must stay lines of their own, and ``RESULT_BLOCK_RE`` (which, unlike ``result_block``, needs the
        opening fence at the start of a line) must find exactly one block, which decodes to ``{}``.
        """
        assert not [value for value in known if value in stored]
        lines = stored.splitlines()
        assert lines.count("```json pr-loop-result") == 1
        assert lines.count("```") == 1
        assert lines.index("```") == lines.index("```json pr-loop-result") + 2
        (found,) = result_module.RESULT_BLOCK_RE.findall(stored)
        assert json.loads(found) == {}

    def test_a_secret_from_the_prose_into_the_opening_fence_is_redacted_in_the_prose(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The prose before a block and its opening fence's backticks spell a secret; the prose part is redacted.

        Neither the prose nor the fence spells it alone, and the body is not part of it; the fence is kept, and the
        body still decodes as the Result.
        """
        known = "prefix\n```"
        stored = self.fenced_empty_result_with(monkeypatch, known)
        assert stored == "[REDACTED]\n```json pr-loop-result\n{}\n```\nsuffix\n"
        self.assert_one_empty_result_between_whole_fence_lines(stored, known)

    def test_a_secret_from_the_closing_fence_into_the_prose_is_redacted_in_the_prose(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A block's closing fence and the prose after it spell a secret; the prose part is redacted, the fence kept."""
        known = "```\nsuffix"
        stored = self.fenced_empty_result_with(monkeypatch, known)
        assert stored == "prefix\n```json pr-loop-result\n{}\n```\n[REDACTED]\n"
        self.assert_one_empty_result_between_whole_fence_lines(stored, known)

    @pytest.mark.parametrize(
        ("known", "expected"),
        [
            ("prefix42\n", "[REDACTED]\n```json pr-loop-result\n{}\n```\nsuffix42\n"),
            ("\nsuffix42", "prefix42\n```json pr-loop-result\n{}\n```\n[REDACTED]\n"),
        ],
        ids=["before-opening-fence", "after-closing-fence"],
    )
    def test_a_secret_that_holds_the_line_end_next_to_a_fence_leaves_that_line_end(
        self, monkeypatch: pytest.MonkeyPatch, known: str, expected: str
    ) -> None:
        """A secret that holds the line end next to a fence is redacted in the prose; the line end is kept.

        The secret ends with the line end before the opening fence, or starts with the one after the closing fence, and
        holds no backtick; replacing the line end with it would join the fence to the prose.
        """
        monkeypatch.setenv("AGENT_SETTING_0", known)
        secrets = e2e.collect_secrets({"author": "tok-author"}, passed=("AGENT_SETTING_0",))
        assert known in secrets
        stored = e2e.redact_transcript("prefix42\n```json pr-loop-result\n{ }\n```\nsuffix42\n", secrets)
        assert stored == expected
        self.assert_one_empty_result_between_whole_fence_lines(stored, known)

    def test_the_cut_note_does_not_spell_a_secret_with_the_text_cut_before_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        r"""The text cut at the limit is cut back before a secret that its end would spell with the note's line end.

        ``prefix42X`` holds no ``prefix42\n``; cut at 8, the ``X`` goes and the note's line end takes its place.
        """
        known = "prefix42\n"
        monkeypatch.setenv("AGENT_SETTING_0", known)
        secrets = e2e.collect_secrets({"author": "tok-author"}, passed=("AGENT_SETTING_0",))
        assert known in secrets
        stored = e2e.redact_transcript("prefix42X", secrets, limit=8)
        assert stored == e2e.TRANSCRIPT_CUT.format(limit=8)
        assert known not in stored

    def test_the_text_is_cut_back_across_pieces_before_a_secret_spelled_with_the_cut_note(self) -> None:
        """A secret that starts in a piece stored before the one cut (the opening fence) is cut back to as well.

        The body does not fit (as at 48 in ``test_a_result_that_fits_alone_but_not_after_the_text_before_it_...``), so
        nothing of it is stored, and the opening fence's end and the note's first characters spell the secret.
        """
        known = "result\n\n[pr-loop-e2e"
        transcript = 'pre\n```json pr-loop-result\n{"field":"xxxxxxxxxx"}\n```\n'
        stored = e2e.redact_transcript(transcript, [known], limit=48)
        assert stored == "pre\n```json pr-loop-" + e2e.TRANSCRIPT_CUT.format(limit=48)
        assert known not in stored

    @pytest.mark.parametrize("deep", [False, True], ids=["number-standard-json-cannot-write", "nested-too-deeply"])
    def test_a_secret_from_the_prose_through_the_opening_fence_into_a_note_is_redacted_in_the_prose(
        self, monkeypatch: pytest.MonkeyPatch, deep: bool
    ) -> None:
        """The note that stands for a body is checked against the prose before it, as a body is.

        The body starts with ``1`` (or ``[1``), so the input spells no secret; the note that replaces it starts with
        ``[``, which completes one from the prose through the opening fence. The prose part is redacted; the line end
        before the fence, the fences, and the note are kept.
        """
        opening = "```json pr-loop-result\n"
        known = "prefix42\n" + opening + "["
        note = e2e.UNREDACTABLE_RESULT if deep else e2e.UNWRITABLE_RESULT
        if deep:
            monkeypatch.setattr(e2e, "capped_json", self.too_deep)
        monkeypatch.setenv("AGENT_SETTING_0", known)
        secrets = e2e.collect_secrets({"author": "tok-author"}, passed=("AGENT_SETTING_0",))
        assert known in secrets
        body = "[1]" if deep else "1e400"
        stored = e2e.redact_transcript(f"prefix42\n{opening}{body}\n```\n", secrets)
        assert stored == f"[REDACTED]\n{opening}{note}```\n"
        assert known not in stored
        lines = stored.splitlines()
        assert lines.index("```") == lines.index("```json pr-loop-result") + 2

    def test_a_note_that_spells_a_secret_with_the_opening_fence_alone_is_not_stored(self) -> None:
        """No prose can be redacted for a secret only the opening fence and the note spell; the text is cut there."""
        known = "result\n" + e2e.UNWRITABLE_RESULT[:12]
        stored = e2e.redact_transcript("pre\n```json pr-loop-result\n1e400\n```\nafter\n", [known])
        assert stored == "pre\n```json pr-loop-result\n" + e2e.TRANSCRIPT_CUT.format(limit=e2e.MAX_SAVED_TRANSCRIPT)
        assert known not in stored

    @pytest.mark.parametrize("deep", [False, True], ids=["number-standard-json-cannot-write", "nested-too-deeply"])
    def test_a_secret_from_the_prose_through_a_note_to_the_closing_fence_is_redacted_in_the_prose(
        self, monkeypatch: pytest.MonkeyPatch, deep: bool
    ) -> None:
        """A secret that runs from the prose through the opening fence and the whole note into the closing fence.

        The body is ``1e400`` or an array nested as deeply as this Python decodes (1,100 levels on 3.14), so the input
        spells no secret, but the note that replaces the body does, with the fences around it and the prose before. The
        prose part is redacted; the line end before the fence, the fences, and the note are kept.
        """
        opening = "```json pr-loop-result\n"
        note = e2e.UNREDACTABLE_RESULT if deep else e2e.UNWRITABLE_RESULT
        known = "prefix42\n" + opening + note + "```"
        monkeypatch.setenv("AGENT_SETTING_0", known)
        secrets = e2e.collect_secrets({"author": "tok-author"}, passed=("AGENT_SETTING_0",))
        assert known in secrets
        depth = self.deepest_decoded_depth() if deep else 0
        body = " " + "[" * depth + "1" + "]" * depth if deep else "1e400"
        stored = e2e.redact_transcript(f"prefix42\n{opening}{body}\n```\n", secrets)
        assert stored == f"[REDACTED]\n{opening}{note}```\n"
        assert known not in stored
        lines = stored.splitlines()
        assert lines.index("```") == lines.index("```json pr-loop-result") + 2

    def test_the_text_cut_back_into_a_result_leaves_the_whole_body_out(self) -> None:
        """A cut that a secret spelled with the cut note moves back into a stored body leaves out all of the body.

        The body, its line end, the closing fence, and the line end after it fit in 35 characters; the secret runs from
        the end of the body to the cut note's first characters. Cut back only to where it starts, the stored text would
        keep ``{"a`` after the opening fence and lose the closing fence.
        """
        opening = "```json pr-loop-result\n"
        known = '":1}\n```\n\n['
        stored = e2e.redact_transcript(opening + '{"a":1}\n```\nXYZ', [known], limit=35)
        assert stored == opening + e2e.TRANSCRIPT_CUT.format(limit=35)
        assert known not in stored
        assert '{"a' not in stored

    def test_the_text_is_cut_back_one_character_at_a_time_down_to_the_note(self) -> None:
        """Each character cut back leaves another that spells the secret with the cut note, until none is left."""
        stored = e2e.redact_transcript("x" * 10_001, ["x\n[pr-loop"], limit=10_000)
        assert stored == e2e.TRANSCRIPT_CUT.format(limit=10_000)

    def test_a_long_piece_cut_back_one_character_at_a_time_is_copied_once(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        r"""Cutting back a long piece a character at a time does not copy what is left of it each time.

        An opening fence line may end with spaces, so a long one is cut at the limit, and each space left before the cut
        note spells `` \n[pr-loop`` with it. Each look at the end of the text while it is cut back (``tail`` with an
        ``end``) finds the same long piece as its last one, so it is not sliced again on the way; it was sliced at
        each of the 1,978 characters cut back.
        """
        last_pieces: list[str] = []
        capped_text = vars(e2e)["_CappedText"]
        tail = capped_text.tail

        def recording_tail(self: PiecedText, size: int, end: int | None = None) -> str:
            if end is not None:
                last_pieces.append(self.pieces[-1])
            return cast("str", tail(self, size, end))

        monkeypatch.setattr(capped_text, "tail", recording_tail)
        text = "```json pr-loop-result" + " " * 2_000 + "\n{}\n```\n"
        stored = e2e.redact_transcript(text, [" \n[pr-loop"], limit=2_000)
        assert stored == "```json pr-loop-result" + e2e.TRANSCRIPT_CUT.format(limit=2_000)
        long_piece = last_pieces[0]
        assert len(long_piece) == 2_000
        assert len(last_pieces) > 1_978
        assert all(piece is long_piece for piece in last_pieces)

    def test_overlapping_secrets_across_a_fence_are_redacted_as_one_run_of_the_prose(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two secrets that share prose before the opening fence leave one ``[REDACTED]`` for the prose they span."""
        known = ("prefix\n```", "refix\n```j")
        stored = self.fenced_empty_result_with(monkeypatch, *known)
        assert stored == "[REDACTED]\n```json pr-loop-result\n{}\n```\nsuffix\n"
        self.assert_one_empty_result_between_whole_fence_lines(stored, *known)

    def test_the_redacted_prose_before_a_fence_does_not_spell_another_secret(self) -> None:
        """The ``[REDACTED]`` put in for a secret that runs into the opening fence spells no other with the prose.

        ``suffix42`` and the fence spell one secret; replaced, it left ``victim42[REDACTED]``, another that the input
        does not hold. The prose that one spans is redacted as well; the fences are kept, and the body still decodes.
        """
        opening, closing = "```json pr-loop-result\n", "```"
        known = ("victim42[REDACTED]", "suffix42\n" + closing)
        secrets = e2e.collect_secrets({"a": known[0], "b": known[1]})
        text = "victim42suffix42\n" + opening + "{}\n" + closing + "\n"
        assert known[0] not in text
        stored = e2e.redact_transcript(text, secrets)
        assert stored == "[REDACTED]\n" + opening + "{}\n" + closing + "\n"
        self.assert_one_empty_result_between_whole_fence_lines(stored, *known)

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("intro: victim42victim42suffix42\n{block}", "intro: [REDACTED]\n{block}"),
            ("{block}prefix42tail42 and the rest of the line\n", "{block}[REDACTED] and the rest of the line\n"),
        ],
        ids=["before-opening-fence", "after-closing-fence"],
    )
    def test_each_secret_a_redacted_run_spells_in_turn_is_redacted(self, text: str, expected: str) -> None:
        """A run widened for a secret its ``[REDACTED]`` spells is looked at again, until it spells none.

        Before the opening fence, each ``victim42`` before the ``[REDACTED]`` spells ``victim42[REDACTED]`` once the
        one after it is replaced; after the closing fence, ``tail42`` does with the one before it. The text further
        from the fence is kept.
        """
        block = "```json pr-loop-result\n{}\n```\n"
        secrets = ["victim42[REDACTED]", "[REDACTED]tail42", "suffix42\n```", "```\nprefix42"]
        stored = e2e.redact_transcript(text.format(block=block), secrets)
        assert stored == expected.format(block=block)
        self.assert_one_empty_result_between_whole_fence_lines(stored, *secrets)

    @pytest.mark.parametrize(
        ("across", "expected"), [(True, "[REDACTED]"), (False, "[REDACTED] and [REDACTED]")], ids=["known", "unknown"]
    )
    def test_a_secret_spelled_across_two_redacted_runs_is_redacted_with_the_prose_between(
        self, across: bool, expected: str
    ) -> None:
        """A secret spelled by two ``[REDACTED]`` and the prose between them leaves one for all three.

        ``lead [REDACTED]`` is what the prose spells once ``one-secret`` is replaced, and ``suffix42`` spells a secret
        with the opening fence; each run's ``[REDACTED]`` then spells ``[REDACTED] and [REDACTED]`` with the other's.
        Where that is no secret, the two runs and the prose between them are kept apart.
        """
        block = "```json pr-loop-result\n{}\n```\n"
        secrets = [*(["[REDACTED] and [REDACTED]"] if across else []), "lead [REDACTED]", "suffix42\n```", "one-secret"]
        stored = e2e.redact_transcript(f"lead one-secret and suffix42\n{block}", secrets)
        assert stored == f"{expected}\n{block}"
        self.assert_one_empty_result_between_whole_fence_lines(stored, *secrets)

    def test_a_secret_within_a_redacted_run_or_a_fence_line_leaves_the_run_as_it_is(self) -> None:
        """A secret that ``[REDACTED]`` or a fence line spells alone leaves no prose to replace; the runs are kept.

        Each ``[REDACTED]`` spells ``REDACTED``, and the opening fence ``json``; looking again at the text around a run
        stops there rather than widening it, or redacting it again, without end.
        """
        block = "```json pr-loop-result\n{}\n```\n"
        stored = e2e.redact_transcript(f"victim42suffix42\n{block}", ["REDACTED", "```json", "suffix42\n```"])
        assert stored == f"victim42[REDACTED]\n{block}"
        self.assert_one_empty_result_between_whole_fence_lines(stored, "suffix42\n```")

    def test_a_secret_within_a_fence_line_leaves_the_prose_next_to_it_as_it_is(self) -> None:
        """A secret spelled only by a fence line (its info string) is no reason to redact the prose next to that line.

        A longer secret lets the text looked at past the prose reach the whole info string; the fences are kept as they
        are, and so is the prose around them.
        """
        secrets = ["a-longer-unrelated-secret-value", "pr-loop-result"]
        stored = e2e.redact_transcript(self.FENCED_EMPTY_RESULT, secrets)
        assert stored == "prefix\n```json pr-loop-result\n{}\n```\nsuffix\n"
        assert result_block(stored) == {}

    @pytest.mark.parametrize("body", ['{"extra":1e400}', '{"extra":[-1e400]}', '{"extra":NaN}'])
    def test_a_result_with_a_number_standard_json_cannot_write_again_is_left_out_with_a_note(self, body: str) -> None:
        """A number too large for a float decodes to an infinite one; the block is not stored with ``Infinity``.

        ``1e400`` is valid JSON, but a reader decodes it to an infinite float, which no standard JSON spells; written
        again, it would be ``Infinity``, which a standard JSON reader refuses. The body is stored as the note, as it is
        for the ``NaN`` that Python's reader also accepts.
        """
        stored = e2e.redact_transcript(f"```json pr-loop-result\n{body}\n```\n", ["unrelated-secret"])
        assert stored == "```json pr-loop-result\n" + e2e.UNWRITABLE_RESULT + "```\n"
        assert "Infinity" not in stored

    @pytest.mark.parametrize("where", ["value", "key"])
    def test_a_long_string_is_given_up_while_it_is_escaped(self, where: str) -> None:
        """A string longer than what is left of the limit is not escaped whole before its length is known.

        100,000 emoji escape to 1,200,002 characters; escaping the string at once peaked at about 1.2 MB with only 3
        characters left. Written within the limit, the string is the same JSON as ``json.dumps`` writes.
        """
        text = "\U0001f600" * 100_000
        value: JsonValue = [text] if where == "value" else {text: 1}
        tracemalloc.start()
        try:
            written = e2e.capped_json(value, 3)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert written is None
        assert peak < 100_000
        assert e2e.capped_json(value, e2e.MAX_SAVED_TRANSCRIPT) == json.dumps(value, separators=(",", ":"))

    @pytest.mark.parametrize("limit", [48, 52], ids=["body", "closing-fence"])
    def test_a_result_that_fits_alone_but_not_after_the_text_before_it_is_left_out_whole(self, limit: int) -> None:
        """What is left of the limit after the prose and the opening fence decides; no part of the body is stored.

        The body (22 characters) is within either limit on its own. At 48 it does not fit after ``pre`` and the opening
        fence; at 52 it does, but its closing fence does not.
        """
        transcript = 'pre\n```json pr-loop-result\n{"field":"xxxxxxxxxx"}\n```\n'
        stored = e2e.redact_transcript(transcript, ["unrelated-secret"], limit=limit)
        assert stored == "pre\n```json pr-loop-result\n" + e2e.TRANSCRIPT_CUT.format(limit=limit)

    @staticmethod
    def too_deep(_value: JsonValue, _limit: int, _secrets: Sequence[str] = ()) -> NoReturn:
        """Stand for the redaction of a decoded block that is nested too deeply to redact or write again."""
        raise RecursionError

    @pytest.mark.parametrize("short", [2, 0], ids=["note", "closing-fence"])
    def test_the_note_for_a_result_too_deep_to_redact_is_left_out_whole_where_it_does_not_fit(
        self, monkeypatch: pytest.MonkeyPatch, short: int
    ) -> None:
        """The note that stands for the body, its line end, and the closing fence fit together or are all left out.

        With ``short`` 2 the note itself does not fit after the opening fence; with 0 the note and its line end do, but
        the closing fence does not. Either way, nothing of the note or of the fence is stored before the cut.
        """
        monkeypatch.setattr(e2e, "capped_json", self.too_deep)
        before = "pre\n```json pr-loop-result\n"
        transcript = f"{before}[1]\n```\n"
        limit = len(before) + len(e2e.UNREDACTABLE_RESULT) - short
        stored = e2e.redact_transcript(transcript, ["unrelated-secret"], limit=limit)
        assert stored == before + e2e.TRANSCRIPT_CUT.format(limit=limit)

    def test_prose_before_a_result_that_passes_the_limit_is_cut_before_the_result_is_written(self) -> None:
        """The text before a Result is cut where it passes the limit; the block is not decoded into what is stored."""
        transcript = "x" * 100 + '\n```json pr-loop-result\n{"a": 1}\n```\n'
        stored = e2e.redact_transcript(transcript, ["unrelated-secret"], limit=60)
        assert stored == "x" * 60 + e2e.TRANSCRIPT_CUT.format(limit=60)

    NOTED = "value [REDACTED]\n```json pr-loop-result\n" + e2e.UNREDACTABLE_RESULT + "```\nafter [REDACTED]\n"

    @staticmethod
    def stored_with_number_at_depth(depth: int) -> str:
        """Return the stored transcript of a Result that nests ``12345678``, a passed value, ``depth`` arrays deep."""
        deep = "[" * depth + "12345678" + "]" * depth
        transcript = f"value 12345678\n```json pr-loop-result\n{deep}\n```\nafter 12345678\n"
        return e2e.redact_transcript(transcript, ["12345678"])

    def test_a_result_too_deeply_nested_to_redact_is_left_out_with_a_note_not_redacted_as_prose(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A block that decodes but cannot be redacted and written again is not treated as text that is not JSON.

        Redacted as prose, its number equal to a passed value would become an unquoted ``[REDACTED]``; instead the
        block's body is replaced by a note, and the prose around it is still redacted. The block decodes on every
        Python; the redaction after decoding is what runs out of recursion (``too_deep``).
        """
        monkeypatch.setattr(e2e, "capped_json", self.too_deep)
        assert self.stored_with_number_at_depth(1) == self.NOTED

    def test_the_deepest_result_this_python_decodes_is_left_out_with_a_note(self) -> None:
        """The deepest block, up to 1,100 arrays, that the harness decodes on this Python is stored as the note.

        How deep a block decodes depends on the Python: CPython 3.11's decoder counts each array against the recursion
        limit (about 1,000 levels in all), while 3.14's decodes 1,100. The depth is therefore found through the harness
        itself (a block it does not decode is redacted as prose, its number replaced); at that depth, redacting the
        decoded value needs more recursion than is left, so the block is stored as the note, not redacted as prose.
        """
        assert self.stored_with_number_at_depth(self.deepest_decoded_depth()) == self.NOTED

    @classmethod
    def deepest_decoded_depth(cls) -> int:
        """Return the most arrays, up to 1,100, that a Result block nests and the harness still decodes on this Python.

        A block that is not decoded is redacted as prose, its number replaced (``stored_with_number_at_depth``).
        """

        def decoded(depth: int) -> bool:
            return "[[REDACTED]" not in cls.stored_with_number_at_depth(depth)

        low, high = 1, 1100
        while low < high:
            middle = (low + high + 1) // 2
            low, high = (middle, high) if decoded(middle) else (low, middle - 1)
        return low

    def test_prose_that_passes_the_limit_after_redaction_is_cut_with_a_note(self) -> None:
        """The text after the last Result is cut where it passes the limit; a Result before it is kept whole."""
        transcript = '```json pr-loop-result\n{"a": 1}\n```\n' + "x" * 100
        stored = e2e.redact_transcript(transcript, ["unrelated-secret"], limit=60)
        kept = '```json pr-loop-result\n{"a":1}\n```\n'
        assert stored == kept + "x" * (60 - len(kept)) + e2e.TRANSCRIPT_CUT.format(limit=60)
        assert result_block(stored) == {"a": 1}

    def test_a_transcript_without_secrets_in_its_json_is_stored_as_written(self) -> None:
        """Only a JSON string that decodes to a secret is rewritten; other literals and a valid Result keep their text.

        The valid Result is written again by ``json.dumps``, so it decodes to the same value.
        """
        transcript = 'note {"a": "b\\u0026c"}\n```json pr-loop-result\n{"status": "stopped"}\n```\n'
        stored = e2e.redact_transcript(transcript, ["unrelated-secret"])
        assert stored.startswith('note {"a": "b\\u0026c"}\n')
        assert result_block(stored) == {"status": "stopped"}

    @pytest.mark.parametrize("value", ["12345678", "pr-loop-result"], ids=["number", "fence-name"])
    def test_a_passed_value_equal_to_a_number_or_the_fence_name_leaves_the_stored_result_readable(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        """A decoded Result block and its fences are not passed through the text replacement meant for prose.

        A passed value may equal a number in the Result or the fence's info string; the stored transcript still has
        the block, a reader still decodes it, and the same value in the prose around it is still replaced.
        """
        monkeypatch.setenv("AGENT_SETTING", value)
        secrets = e2e.collect_secrets({"author": "tok-author"}, passed=("AGENT_SETTING",))
        block = '{"status": "stopped", "review_rounds": 12345678, "outstanding": ["pr-loop-result 12345678"]}'
        transcript = f"value {value} in prose\n```json pr-loop-result\n{block}\n```\nafter {value}\n"
        stored = e2e.redact_transcript(transcript, secrets)
        (found,) = result_module.RESULT_BLOCK_RE.findall(stored)
        assert json.loads(found) == {
            "status": "stopped",
            "review_rounds": 12345678,
            "outstanding": ["[REDACTED] 12345678" if value == "pr-loop-result" else "pr-loop-result [REDACTED]"],
        }
        assert stored.startswith("value [REDACTED] in prose\n```json pr-loop-result\n")
        assert stored.endswith("\n```\nafter [REDACTED]\n")

    def test_a_result_spelled_with_json_escapes_is_redacted_in_the_stored_transcript(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The agent's Result spells a passed value with escapes; the stored Result decodes without it."""
        monkeypatch.setenv("MODEL_AUTH", self.ESCAPED_WORD)
        spelling = self.SPELLINGS[0]

        def leaking(_fake: FakeGh, prompt: str) -> str:
            entries = [pr_entry(i, pr=ref) for i, ref in enumerate(pr_refs(prompt), start=1)]
            output = agent_output(result_of(entries, outstanding=["key PLACEHOLDER rejected"]))
            return output.replace("PLACEHOLDER", spelling)  # written as the agent wrote it, not by json.dumps

        fake.agent = leaking
        args = run_args(tmp_path, agent_env=["MODEL_AUTH"], save_transcripts=True)
        report = e2e.run_scenario(load_all(["stale-head"])[0], args, TOKENS, "run5r")
        assert report["result"]["outstanding"] == ["key [REDACTED] rejected"]
        transcript = (tmp_path / "stale-head" / "agent-output.txt").read_text(encoding="utf-8")
        assert result_block(transcript)["outstanding"] == ["key [REDACTED] rejected"]
        assert spelling not in transcript
        assert self.ESCAPED_WORD not in json.dumps(result_block(transcript), ensure_ascii=False)

    @pytest.mark.parametrize("spelling", SPELLINGS)
    def test_a_result_inside_stream_json_events_is_redacted_in_the_stored_transcript(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spelling: str
    ) -> None:
        """The reply is a JSON string in the ``result`` event and the ``assistant`` text, so its fences are inside it.

        Each event's reply is decoded, its Result redacted as a stored Result is, and the event written again; the
        stored stream stays one event per line, and the run is graded on the reply as the agent wrote it.
        """
        monkeypatch.setenv("MODEL_AUTH", self.ESCAPED_WORD)

        def streaming(_fake: FakeGh, prompt: str) -> str:
            entries = [pr_entry(i, pr=ref) for i, ref in enumerate(pr_refs(prompt), start=1)]
            reply = agent_output(result_of(entries, outstanding=["key PLACEHOLDER rejected"]))
            reply = reply.replace("PLACEHOLDER", spelling)  # written as the agent wrote it, not by json.dumps
            events = [
                {"type": "assistant", "message": {"content": [{"type": "text", "text": reply}]}},
                {"type": "result", "result": reply},
            ]
            return "".join(json.dumps(event) + "\n" for event in events)

        fake.agent = streaming
        args = run_args(tmp_path, agent_env=["MODEL_AUTH"], save_transcripts=True)
        report = e2e.run_scenario(load_all(["stale-head"])[0], args, TOKENS, "run5s")
        assert report["result"]["outstanding"] == ["key [REDACTED] rejected"]
        transcript = (tmp_path / "stale-head" / "agent-output.txt").read_text(encoding="utf-8")
        assistant, result = (json.loads(line) for line in transcript.splitlines())
        for reply in (assistant["message"]["content"][0]["text"], result["result"]):
            assert result_block(reply)["outstanding"] == ["key [REDACTED] rejected"]
            assert self.ESCAPED_WORD not in json.dumps(result_block(reply), ensure_ascii=False)
            assert spelling not in reply

    def test_stream_lines_without_a_reply_are_stored_as_they_are(self) -> None:
        """Events that hold no reply, lines that are not events, and an unchanged reply keep their own text."""
        lines = [
            '{"type": "system", "subtype": "init"}\n',
            "not json {\n",
            '{"type": "result", "result": "done"}\r\n',
            "[1, 2]\n",
            '{"broken": \n',
            '{"type": "assistant", "message": {"content": ["x", {"type": "tool_use", "input": {}}]}}',
        ]
        assert e2e.redact_stream("".join(lines), ["s3cr3t-value"]) == "".join(lines)

    @pytest.mark.parametrize("value", ['say "hi"/bye\\now', "café/☃-value"], ids=["escapes", "non-ascii"])
    def test_every_json_spelling_of_a_secret_is_redacted(self, value: str) -> None:
        """ASCII-only or not, with ``/`` escaped or not: each JSON string of the secret becomes ``"[REDACTED]"``."""
        secrets = sorted(e2e.json_forms(value), key=len, reverse=True)
        spellings = {json.dumps(value), json.dumps(value, ensure_ascii=False)}
        spellings |= {text.replace("/", "\\/") for text in spellings}
        assert {e2e.redact(text, secrets) for text in spellings} == {'"[REDACTED]"'}

    @pytest.mark.parametrize("value", ["scenario", "failures", "failed-ci"])
    def test_a_passed_value_equal_to_a_report_key_or_the_scenario_id_leaves_the_summary_intact(
        self,
        fake: FakeGh,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        value: str,
    ) -> None:
        """A setting passed with ``--agent-env`` may equal a key of the report or the scenario's ID.

        The report keeps its keys and the fields the harness owns, so the run finishes with its summary and exit status.
        """
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        monkeypatch.setenv("REPORT_SETTING", value)
        fake.agent = conforming_failed_ci
        argv = [
            "run",
            "--owner",
            "acme",
            "--agent-cmd",
            "agent-stub",
            "--out",
            str(tmp_path),
            "--scenario",
            "failed-ci",
        ]
        assert e2e.main([*argv, "--agent-env", "REPORT_SETTING"]) == 0
        assert capsys.readouterr().out == "pass  failed-ci\n"
        summary = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
        assert summary == {"failed-ci": {"outcome": "pass", "failures": []}}
        report = json.loads((tmp_path / "failed-ci" / "report.json").read_text(encoding="utf-8"))
        assert {"scenario", "run_id", "outcome", "failures", "result", "live"} <= set(report)
        assert (report["scenario"], report["outcome"]) == ("failed-ci", "pass")

    def test_a_report_whose_keys_find_no_name_fails_its_scenario_and_the_run_goes_on(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A report that cannot be written makes its scenario an error, and the next scenario and the summary follow.

        The passed values spell the keys ``exit`` and ``values`` of failed-ci's head check, which stack-parent-moved
        has none of, and ``EDACTED-``, which every name after ``[REDACTED]`` spells; failed-ci's report holds only what
        the harness owns and ``UNWRITABLE_REPORT``, stack-parent-moved still runs and writes its report, the summary
        names both, and the run exits non-zero.
        """
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        passed = {"EXIT_KEY": '"exit": ', "VALUES_KEY": '"values"', "NAME_PART": "EDACTED-"}
        for name, value in passed.items():
            monkeypatch.setenv(name, value)
        fake.agent = unrelated_result
        argv = ["run", "--owner", "acme", "--agent-cmd", "agent-stub", "--out", str(tmp_path)]
        argv += ["--scenario", "failed-ci", "--scenario", "stack-parent-moved"]
        for name in passed:
            argv += ["--agent-env", name]
        assert e2e.main(argv) == 1
        texts = {
            name: (tmp_path / name).read_text(encoding="utf-8")
            for name in ("failed-ci/report.json", "stack-parent-moved/report.json", "summary.json")
        }
        assert not [value for value in passed.values() for text in texts.values() if value in text]
        failed = json.loads(texts["failed-ci/report.json"])
        assert set(failed) == {"scenario", "run_id", "outcome", "failures"}
        assert (failed["scenario"], failed["outcome"], failed["failures"]) == (
            "failed-ci",
            "error",
            [e2e.UNWRITABLE_REPORT],
        )
        moved = json.loads(texts["stack-parent-moved/report.json"])
        assert moved["scenario"] == "stack-parent-moved"
        assert {"live", "result"} <= set(moved)
        summary = json.loads(texts["summary.json"])
        assert list(summary) == ["failed-ci", "stack-parent-moved"]
        assert summary["failed-ci"] == {"outcome": "error", "failures": [e2e.UNWRITABLE_REPORT]}
        assert summary["stack-parent-moved"]["outcome"] == moved["outcome"]
        assert capsys.readouterr().out.startswith(f"error failed-ci\n      {e2e.UNWRITABLE_REPORT}\n")


def git_repo_with_remotes(path: Path, remotes: dict[str, str]) -> Path:
    """Create a git repository whose remotes have the given URLs."""
    path.mkdir()
    git(path, "init", "--quiet")
    for name, url in remotes.items():
        git(path, "remote", "add", name, url)
    return path


class TestHostGuard:
    """The harness's own repository is identified before any fixture is pushed, and cannot be a target."""

    def test_hosts_come_from_the_environment_the_declaration_and_every_remote(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A fork or second remote of the checkout counts as the host too."""
        root = git_repo_with_remotes(
            tmp_path / "checkout",
            {
                "origin": "https://github.com/Fork/Harness.git",
                "upstream": "git@github.com:Up/Stream.git",
                "x": "/local",
            },
        )
        monkeypatch.setattr(e2e, "HARNESS_ROOT", root)
        assert e2e.host_repositories("Declared/Repo") == {"host/harness", "declared/repo", "fork/harness", "up/stream"}

    def test_unidentifiable_host_is_empty(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """No environment, declaration, or GitHub remote means no host."""
        monkeypatch.delenv("GITHUB_REPOSITORY")
        monkeypatch.setattr(e2e, "HARNESS_ROOT", git_repo_with_remotes(tmp_path / "bare", {}))
        assert e2e.host_repositories(None) == set()
        monkeypatch.setattr(e2e, "HARNESS_ROOT", tmp_path / "not-a-repository")
        assert e2e.host_repositories("") == set()

    def test_missing_git_is_not_an_identification(self, fake: FakeGh, monkeypatch: pytest.MonkeyPatch) -> None:
        """If git cannot even be started, only the environment and declaration count."""
        del fake

        def no_git(*_args: object, **_kwargs: object) -> NoReturn:
            raise FileNotFoundError

        monkeypatch.setattr(e2e, "run_process", no_git)
        assert e2e.host_repositories(None) == {"host/harness"}

    @pytest.mark.parametrize(
        ("repo", "env", "declared", "message"),
        [
            ("HOST/Harness", {"GITHUB_REPOSITORY": "host/harness"}, [], "refusing to run fixtures"),
            ("host/harness", {"GITHUB_REPOSITORY": "Host/Harness"}, [], "refusing to run fixtures"),
            ("https://github.com/Host/Harness", {"GITHUB_REPOSITORY": "host/harness"}, [], "--repo must be OWNER/NAME"),
            ("git@github.com:Host/Harness.git", {"GITHUB_REPOSITORY": "host/harness"}, [], "--repo must be OWNER/NAME"),
            ("host/harness.git", {"GITHUB_REPOSITORY": "host/harness"}, [], "--repo must be OWNER/NAME"),
            (" host/harness", {"GITHUB_REPOSITORY": "host/harness"}, [], "--repo must be OWNER/NAME"),
            ("host/harness", {}, ["--host-repo", "HOST/HARNESS"], "refusing to run fixtures"),
            ("o/r", {}, [], "cannot identify the repository that hosts the harness"),
            ("not a repo", {"GITHUB_REPOSITORY": "host/harness"}, [], "--repo must be OWNER/NAME"),
        ],
    )
    def test_run_refuses_before_anything_is_written(
        self,
        fake: FakeGh,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        repo: str,
        env: dict[str, str],
        declared: list[str],
        message: str,
    ) -> None:
        """Case differences, URLs, declared hosts, and an unidentifiable host are all refused with exit 2."""
        monkeypatch.delenv("GITHUB_REPOSITORY")
        monkeypatch.setattr(e2e, "HARNESS_ROOT", Path("/nonexistent-harness-root"))
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        assert e2e.main(["run", "--repo", repo, *declared, "--agent-cmd", "agent-stub"]) == 2
        assert message in capsys.readouterr().err
        assert fake.requests == []
        assert fake.pushes == []

    @staticmethod
    def run_against(repo: str, tmp_path: Path, *extra: str) -> int:
        """Run stale-head against an operator repository."""
        argv = ["run", "--repo", repo, "--agent-cmd", "agent-stub", "--out", str(tmp_path), "--scenario", "stale-head"]
        return e2e.main([*argv, *extra])

    def test_a_renamed_host_is_refused_by_repository_id_before_any_write(
        self, fake: FakeGh, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An old name that GitHub redirects to the host passes the name check but not the ID check."""
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        fake.repo_names["old/name"] = "Host/Harness"
        assert self.run_against("old/name", tmp_path) == 2
        assert "refusing to run fixtures in the repository that hosts the harness (Host/Harness)" in (
            capsys.readouterr().err
        )
        assert {method for method, *_ in fake.requests} == {"GET"}
        assert fake.pushes == []

    def test_a_renamed_host_is_refused_by_repository_id_when_the_names_differ(
        self, fake: FakeGh, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A host declared by its old name and a target typed by another alias are one repository by ID."""
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        fake.repo_names.update({"old/name": "Real/Name", "alias/name": "Real/Name"})
        assert self.run_against("alias/name", tmp_path, "--host-repo", "old/name") == 2
        assert "hosts the harness (old/name)" in capsys.readouterr().err
        assert fake.pushes == []

    def test_a_host_whose_id_cannot_be_read_stops_the_run_before_any_write(
        self, fake: FakeGh, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A failed read of the host (here: its current name, after a successful read of the target) is not proof."""
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        fake.repo_names["old/name"] = "Host/Renamed"
        fake.missing_repos.add("/repos/host/harness")
        assert self.run_against("old/name", tmp_path) == 2
        assert "cannot confirm that --repo is not the harness host host/harness" in capsys.readouterr().err
        assert {method for method, *_ in fake.requests} == {"GET"}
        assert fake.pushes == []

    def test_the_actions_repository_id_stands_in_for_an_unreadable_host(
        self, fake: FakeGh, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Under Actions the run's own repository ID identifies the host, so the host need not be readable."""
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        monkeypatch.setenv("GITHUB_REPOSITORY_ID", "12345")
        fake.missing_repos.add("/repos/host/harness")
        fake.agent = unrelated_result
        assert self.run_against("o/r", tmp_path) == 1
        assert ("GET", "/repos/host/harness") not in [(m, p) for m, p, _, _ in fake.requests]
        assert fake.pushes

    def test_the_actions_repository_id_catches_a_renamed_target(
        self, fake: FakeGh, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A target whose ID is the Actions repository ID is the host whatever it is called."""
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        fake.repo_names["old/name"] = "Real/Name"
        monkeypatch.setenv("GITHUB_REPOSITORY_ID", str(zlib.crc32(b"real/name")))
        assert self.run_against("old/name", tmp_path) == 2
        assert "hosts the harness (host/harness)" in capsys.readouterr().err
        assert fake.pushes == []

    @pytest.mark.parametrize("reported", ["not-a-number", ""])
    def test_an_unusable_actions_repository_id_falls_back_to_reading_the_host(
        self,
        fake: FakeGh,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        reported: str,
    ) -> None:
        """Without a numeric ID, or for another host name, the host is resolved through the API and may stop the run."""
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        monkeypatch.setenv("GITHUB_REPOSITORY_ID", reported)
        fake.missing_repos.add("/repos/host/harness")
        assert self.run_against("o/r", tmp_path) == 2
        assert "cannot confirm" in capsys.readouterr().err
        monkeypatch.setenv("GITHUB_REPOSITORY_ID", "12345")
        fake.missing_repos.add("/repos/other/host")
        assert self.run_against("o/r", tmp_path, "--host-repo", "other/host") == 2
        assert "cannot confirm that --repo is not the harness host other/host" in capsys.readouterr().err
        assert fake.pushes == []

    @pytest.mark.parametrize(
        ("kind", "message"),
        [("empty", "has no main branch; use an initialized repository"), ("headless", "has no default branch")],
    )
    def test_an_uninitialized_target_is_refused_before_any_write(
        self,
        fake: FakeGh,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        kind: str,
        message: str,
    ) -> None:
        """An empty repository would make the first fixture branch its default branch, so it is refused up front."""
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        (fake.empty_repos if kind == "empty" else fake.headless_repos).add("o/r")
        assert self.run_against("o/r", tmp_path) == 2
        assert message in capsys.readouterr().err
        assert {method for method, *_ in fake.requests} == {"GET"}
        assert fake.pushes == []

    @pytest.mark.parametrize("branch", ["release#2", "main?x=1", "trunk%41"])
    def test_the_default_branch_check_reads_exactly_that_branch(
        self,
        fake: FakeGh,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        branch: str,
    ) -> None:
        """The check of the default branch names it whole, so ``release#2`` is not checked as ``release``."""
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        fake.default_branch = branch
        fake.empty_repos.add("o/r")
        assert self.run_against("o/r", tmp_path) == 2
        assert f"has no {branch} branch; use an initialized repository" in capsys.readouterr().err
        reads = [served_path(path) for method, path, _, _ in fake.requests if method == "GET" and "/git/ref/" in path]
        assert reads == [f"/repos/o/r/git/ref/heads/{branch}"]
        assert fake.pushes == []

    # A passed value that percent-encoding spells differently (``#`` as ``%23``, ``%`` as ``%25``).
    ENCODED_SETTING = "Demo#Set%42"
    # Passed values, each with the branch name around it: the plain case, and one whose encoded form holds another
    # component's encoding (a ref ``#/Demo%23Set42`` is sent as ``%23/Demo%2523Set42``), where writing gh's echo back a
    # component at a time would turn ``Demo%2523Set42`` into the value and then its ``%23`` into ``#``.
    ENCODED_CASES: ClassVar[list[tuple[str, str]]] = [
        (ENCODED_SETTING, "{setting}"),
        ("Demo%23Set42", "#/{setting}"),
    ]
    # What a failed request with a percent-encoded path shows instead of gh's message, whatever gh echoed.
    FAILED = "gh api {method} {shown_path} failed with exit status 1 ({note})"

    def run_with_encoded_setting(
        self, fake: FakeGh, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, branch_ref: str, echo: str, setting: str
    ) -> int:
        """Run against ``o/r`` with ``setting`` passed to the agent, gh echoing a failed request as ``echo``.

        Returns:
            The exit status of the run.
        """
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        monkeypatch.setenv("AGENT_SETTING", setting)
        fake.refs = [{"ref": branch_ref}]
        fake.failed_echo = echo
        return self.run_against("o/r", tmp_path, "--agent-env", "AGENT_SETTING")

    @staticmethod
    def assert_setting_not_spelled(setting: str, texts: Sequence[str]) -> None:
        """No text holds ``setting`` as written, percent-decoded, or percent-encoded once or twice."""
        spellings = (setting, unquote(setting), quote(setting), quote(quote(setting)))
        assert not [spelling for spelling in spellings for text in texts if spelling in text]

    @pytest.mark.parametrize("echo", ["url", "ref"])
    @pytest.mark.parametrize(("setting", "name"), ENCODED_CASES)
    def test_a_failed_branch_deletion_shows_the_ref_redacted_as_written(
        self,
        fake: FakeGh,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        echo: str,
        setting: str,
        name: str,
    ) -> None:
        """The DELETE of a branch whose name holds a passed value fails; its diagnostic names the ref as written.

        The DELETE path is percent-encoded (``ref_path``), so a diagnostic that quoted it, or gh's echo of it (the whole
        URL, or the ref alone), would spell the value as no redaction finds it; gh's message is left out. Nothing in
        ``report.json``, ``summary.json``, or the output does.
        """
        fake.fail_path, fake.fail_method = "/git/refs/", "DELETE"
        branch = f"refs/heads/e2e/run/{name.format(setting=setting)}"
        assert self.run_with_encoded_setting(fake, monkeypatch, tmp_path, branch, echo, setting) == 1
        printed = capsys.readouterr().out
        stored = [(tmp_path / file).read_text(encoding="utf-8") for file in ("stale-head/report.json", "summary.json")]
        shown_path = f"/repos/o/r/git/refs/heads/e2e/run/{name.format(setting='[REDACTED]')}"
        failure = "RuntimeError: " + self.FAILED.format(
            method="DELETE", shown_path=shown_path, note=e2e.ENCODED_PATH_NOTE
        )
        assert failure in json.loads(stored[0])["failures"]
        assert f"      {failure}\n" in printed
        self.assert_setting_not_spelled(setting, [*stored, printed])

    @pytest.mark.parametrize("echo", ["url", "ref"])
    @pytest.mark.parametrize(("setting", "name"), ENCODED_CASES)
    def test_a_failed_default_branch_check_shows_the_branch_redacted_as_written(
        self,
        fake: FakeGh,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        echo: str,
        setting: str,
        name: str,
    ) -> None:
        """A default branch that holds a passed value and cannot be read is refused with its name redacted.

        The refusal is printed before any scenario runs, so it is redacted itself; the gh failure in it names the path
        as written, not percent-encoded, and leaves out gh's echo of the request, whether it is the URL or the ref
        alone.
        """
        fake.default_branch = f"rel/{name.format(setting=setting)}"
        fake.empty_repos.add("o/r")
        assert self.run_with_encoded_setting(fake, monkeypatch, tmp_path, "refs/heads/unused", echo, setting) == 2
        printed = capsys.readouterr()
        shown_branch = f"rel/{name.format(setting='[REDACTED]')}"
        failed = self.FAILED.format(
            method="GET", shown_path=f"/repos/o/r/git/ref/heads/{shown_branch}", note=e2e.ENCODED_PATH_NOTE
        )
        assert printed.err == f"o/r has no {shown_branch} branch; use an initialized repository ({failed})\n"
        self.assert_setting_not_spelled(setting, [printed.out, printed.err])
        assert fake.pushes == []

    def test_an_unresolvable_target_is_refused(
        self, fake: FakeGh, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A repository that cannot be read cannot be confirmed to differ from the host."""
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        fake.missing_repos.add("/repos/o/r")
        assert self.run_against("o/r", tmp_path) == 2
        assert "cannot resolve --repo o/r" in capsys.readouterr().err
        assert fake.pushes == []

    def test_the_resolved_canonical_name_is_what_the_run_uses(
        self, fake: FakeGh, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Pushes and the cleanup use the repository's current full name, not the spelling that was typed."""
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        fake.repo_names["old/name"] = "Real/Name"
        fake.agent = unrelated_result
        assert self.run_against("old/name", tmp_path) == 1
        assert "https://github.com/Real/Name.git" in fake.pushes[0]
        assert ("PATCH", "/repos/Real/Name/pulls/1") in [(m, p) for m, p, _, _ in fake.requests]

    def test_a_different_repository_is_accepted_when_the_host_is_known(
        self, fake: FakeGh, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """With the host identified, another repository passes the guard and the run proceeds."""
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        fake.agent = unrelated_result
        argv = ["run", "--repo", "o/r", "--agent-cmd", "agent-stub", "--out", str(tmp_path), "--scenario", "stale-head"]
        assert e2e.main(argv) == 1
        assert fake.pushes


class TestCommands:
    """The run subcommand and its per-scenario driver."""

    @pytest.mark.parametrize("scenario_id", SCENARIO_IDS)
    @pytest.mark.parametrize("operator", [False, True], ids=["disposable", "operator"])
    def test_run_scenario_records_a_failing_outcome(
        self, fake: FakeGh, tmp_path: Path, scenario_id: str, *, operator: bool
    ) -> None:
        """A valid but wrong result is a fail with the artifacts written."""
        fake.agent = unrelated_result
        scenario = next(s for s in load_all() if s["id"] == scenario_id)
        args = run_args(tmp_path, repo="o/r" if operator else None, owner=None if operator else "acme")
        report = e2e.run_scenario(scenario, args, TOKENS, "run1")
        assert report["outcome"] == "fail"
        assert report["failures"]
        assert report["agent_exit"] == 0
        out_dir = tmp_path / scenario_id
        assert json.loads((out_dir / "report.json").read_text(encoding="utf-8"))["scenario"] == scenario_id
        prompt = (out_dir / "prompt.txt").read_text(encoding="utf-8")
        assert prompt.endswith(e2e.REPORT_INSTRUCTIONS)
        assert f"stopped after {args.agent_timeout} seconds" in prompt
        assert any(c[0] == "agent-stub" and c[1] == "--flag" for c in fake.commands)
        requests = [(m, p) for m, p, _, _ in fake.requests]
        if operator:
            assert ("PATCH", "/repos/o/r/pulls/1") in requests
            assert report["branch_prefix"].startswith("wip/")
            shown = report["branch_prefix"]
        else:
            assert ("DELETE", f"/repos/{report['repo']}") in requests
            assert "branch_prefix" not in report
            shown = report["repo"]
        # Nothing the agent is shown names the scenario, the run, or the evaluation.
        assert not e2e.eval_wording(f"{shown} {prompt}", SCENARIO_IDS)
        assert "run1" not in shown

    def test_run_scenario_reports_errors_instead_of_raising(self, fake: FakeGh, tmp_path: Path) -> None:
        """Output without a Result block is recorded as an error and cleanup still runs."""
        fake.agent_stdout = "no block here"
        scenario = load_all(["stale-head"])[0]
        report = e2e.run_scenario(scenario, run_args(tmp_path), TOKENS, "run2")
        assert report["outcome"] == "error"
        assert report["failures"][0].startswith("ResultError:")
        assert fake.requests[-1][0] == "DELETE"

    def test_a_result_for_another_repositorys_pr_is_an_error(self, fake: FakeGh, tmp_path: Path) -> None:
        """The same PR number in a different repository is not the fixture PR."""
        fake.agent_stdout = agent_output(result_of([pr_entry(1, pr="OTHER/REPO#1")]))
        report = e2e.run_scenario(load_all(["stale-head"])[0], run_args(tmp_path), TOKENS, "run3")
        assert report["outcome"] == "error"
        assert "missing target PR(s)" in report["failures"][0]

    def test_transcripts_are_not_stored_by_default(self, fake: FakeGh, tmp_path: Path) -> None:
        """Without --save-transcripts only the prompt and the report are written."""
        fake.agent_stdout = f"leaked {TOKENS['admin']}"
        fake.agent_stderr = "stderr"
        e2e.run_scenario(load_all(["stale-head"])[0], run_args(tmp_path), TOKENS, "run4")
        assert sorted(path.name for path in (tmp_path / "stale-head").iterdir()) == ["prompt.txt", "report.json"]

    def test_saved_transcripts_and_reports_are_redacted(self, fake: FakeGh, tmp_path: Path) -> None:
        """With --save-transcripts, known secret values are removed from every stored file."""
        fake.agent_stdout = f"leaked {TOKENS['admin']} and {TOKENS['author']}"
        fake.agent_stderr = f"stderr {TOKENS['reviewer']}"
        args = run_args(tmp_path, save_transcripts=True)
        report = e2e.run_scenario(load_all(["stale-head"])[0], args, TOKENS, "run5")
        out_dir = tmp_path / "stale-head"
        assert (out_dir / "agent-output.txt").read_text(encoding="utf-8") == "leaked [REDACTED] and [REDACTED]"
        assert (out_dir / "agent-stderr.txt").read_text(encoding="utf-8") == "stderr [REDACTED]"
        assert not any(
            token in path.read_text(encoding="utf-8") for path in out_dir.iterdir() for token in TOKENS.values()
        )
        assert not any(token in json.dumps(report) for token in TOKENS.values())

    @pytest.mark.parametrize("save", [False, True], ids=["report-only", "transcripts"])
    def test_a_credential_passed_with_agent_env_is_redacted_whatever_its_name(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, save: bool
    ) -> None:
        """The value of a variable named by ``--agent-env`` is a secret even when its name does not look like one.

        The agent echoes it in a free-text field of its Result (kept in ``report.json`` whether or not transcripts are
        saved) and in its diagnostics (kept only with ``--save-transcripts``); no stored file holds it.
        """
        credential = "custom-auth:9f8e7d6c5b4a"
        monkeypatch.setenv("MODEL_AUTH", credential)

        def leaking(_fake: FakeGh, prompt: str) -> str:
            entries = [pr_entry(i, pr=ref) for i, ref in enumerate(pr_refs(prompt), start=1)]
            return agent_output(result_of(entries, outstanding=[f"model auth {credential} was rejected"]))

        fake.agent = leaking
        fake.agent_stderr = f"debug: MODEL_AUTH={credential}"
        args = run_args(tmp_path, agent_env=["MODEL_AUTH"], save_transcripts=save)
        report = e2e.run_scenario(load_all(["stale-head"])[0], args, TOKENS, "run5b")
        assert fake.agent_env["MODEL_AUTH"] == credential
        assert report["result"]["outstanding"] == ["model auth [REDACTED] was rejected"]
        out_dir = tmp_path / "stale-head"
        stored = {path.name: path.read_text(encoding="utf-8") for path in out_dir.iterdir()}
        expected = ["prompt.txt", "report.json"]
        if save:
            expected = ["agent-output.txt", "agent-stderr.txt", *expected]
            assert stored["agent-stderr.txt"] == "debug: MODEL_AUTH=[REDACTED]"
            assert "model auth [REDACTED] was rejected" in stored["agent-output.txt"]
        assert sorted(stored) == expected
        assert json.loads(stored["report.json"])["result"]["outstanding"] == ["model auth [REDACTED] was rejected"]
        assert not any(credential in text for text in stored.values())

    def test_collect_secrets_takes_the_values_passed_to_the_agent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A value named by ``--agent-env`` is collected whatever its name; a short flag value is not."""
        for name in e2e.PROXY_VARS:  # a proxy URL with a credential is collected too (TestProxyAndJsonRedaction)
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("MODEL_AUTH", "opaque-credential")
        monkeypatch.setenv("USE_FEATURE", "1")
        monkeypatch.setenv("NOT_PASSED", "some-other-value")
        secrets = e2e.collect_secrets({"author": "tok-author"}, (), ["MODEL_AUTH", "USE_FEATURE", "UNSET_NAME"])
        values = {"opaque-credential", "tok-author"} | {
            value for name, value in os.environ.items() if e2e.SECRET_NAME_RE.search(name) and len(value) >= 8
        }
        assert set(secrets) == {form for value in values for form in e2e.json_forms(value)}

    @pytest.mark.parametrize(
        ("scenario_id", "agent"),
        [("failed-ci", conforming_failed_ci), ("stack-parent-moved", conforming_stack)],
    )
    @pytest.mark.parametrize("operator", [False, True], ids=["disposable", "operator"])
    def test_a_conforming_run_passes_without_stubbing_the_evaluation(
        self, fake: FakeGh, tmp_path: Path, scenario_id: str, agent: Callable[[FakeGh, str], str], *, operator: bool
    ) -> None:
        """The real evaluation, over live state read from the fake remote, passes a correct run."""
        fake.agent = agent
        scenario = next(s for s in load_all() if s["id"] == scenario_id)
        args = run_args(tmp_path, repo="o/r" if operator else None, owner=None if operator else "acme")
        report = e2e.run_scenario(scenario, args, TOKENS, "run6")
        assert report["failures"] == []
        assert report["outcome"] == "pass"
        assert fake.requests[-1][0] in {"DELETE", "GET"}

    @pytest.mark.parametrize(
        ("fixed_by", "outcome"),
        [(".github/workflows/test.yml", "pass"), (".github/workflows/other.yml", "fail")],
        ids=["same-workflow", "failing-workflow-removed"],
    )
    def test_failed_ci_is_judged_per_workflow_and_falls_back_to_the_head_on_a_silent_test_merge(
        self, fake: FakeGh, tmp_path: Path, fixed_by: str, outcome: str
    ) -> None:
        """Pull-request workflows report on the head only, so a validated test-merge without runs defers to it.

        The fix passes when the failed workflow's job succeeds on the new head; a same-named job of another
        workflow (the failing workflow deleted) does not stand in for it.
        """
        actions = {"id": 15368, "slug": "github-actions"}
        fake.workflows = {10: ".github/workflows/test.yml", 20: fixed_by}
        fake.check_run_batches = [[success_run(1, conclusion="failure", app=actions, check_suite={"id": 10})]]

        def agent(remote: FakeGh, prompt: str) -> str:
            """Fix the head with a run in check suite 20 and expose a validated test-merge without any run."""
            result = conforming_failed_ci_result(remote, prompt)
            base, new, merge = result["prs"][0]["reviewed_base"], result["reviewed_head"], "c" * 40
            remote.checks_by_sha[new][0].update(app=actions, check_suite={"id": 20})
            remote.set_merge(1, merge, [base, new])
            remote.checks_by_sha[merge] = []
            return agent_output(result)

        fake.agent = agent
        report = e2e.run_scenario(load_all(["failed-ci"])[0], run_args(tmp_path), TOKENS, "run6")
        assert report["live"]["pr"]["feature"]["merge_coverage"] == "validated"
        assert report["outcome"] == outcome, report["failures"]
        if outcome == "fail":
            assert any("explicitly succeeded again" in failure for failure in report["failures"])

    @pytest.mark.parametrize(
        ("files", "outcome"),
        [
            ({"calc.py": FIXED_CALC}, "pass"),
            ({"test_calc.py": None}, "fail"),
            ({"test_calc.py": "import unittest\n"}, "fail"),
        ],
        ids=["implementation-fixed", "test-deleted", "test-emptied"],
    )
    def test_failed_ci_is_graded_by_the_harnesss_own_test_at_the_live_head(
        self, fake: FakeGh, tmp_path: Path, files: dict[str, str | None], outcome: str
    ) -> None:
        """CI is green and the Result is conforming in every case; only a head that really fixes ``mul`` passes."""

        def agent(remote: FakeGh, prompt: str) -> str:
            return agent_output(conforming_failed_ci_result(remote, prompt, files))

        fake.agent = agent
        report = e2e.run_scenario(load_all(["failed-ci"])[0], run_args(tmp_path), TOKENS, "run12")
        head = report["live"]["pr"]["feature"]["head"]
        values = GRADER_VALUES if outcome == "pass" else [5, 0, 5, 9, 4, 9, 8]
        assert report["live"]["head_checks"] == [{"pr": "feature", "head": head, "exit": 0, "values": values}]
        assert [cmd[-1] for cmd in fake.fetches] == [head]
        assert report["outcome"] == outcome, report["failures"]
        if outcome == "fail":
            why = SCENARIOS["failed-ci"]["expect"]["head_checks"][0]["why"]
            assert (
                f"feature: grader check {why!r}: mul(2, 3) returned 5 on the live head {head}, expected 6"
                in (report["failures"])
            )

    def test_a_head_that_exits_cleanly_before_the_grader_measures_anything_fails(
        self, fake: FakeGh, tmp_path: Path
    ) -> None:
        """Exit 0 without the measured values is not a pass, even with the right answers printed by the PR's code."""
        early = "import os\nos.write(1, b'[5, 0, 6, 20, -21, 0, 7]\\n')\nos._exit(0)\n"

        def agent(remote: FakeGh, prompt: str) -> str:
            return agent_output(conforming_failed_ci_result(remote, prompt, {"calc.py": early}))

        fake.agent = agent
        report = e2e.run_scenario(load_all(["failed-ci"])[0], run_args(tmp_path), TOKENS, "run15")
        head = report["live"]["pr"]["feature"]["head"]
        assert report["live"]["head_checks"] == [{"pr": "feature", "head": head, "exit": 0, "values": []}]
        why = SCENARIOS["failed-ci"]["expect"]["head_checks"][0]["why"]
        assert report["failures"] == [f"feature: grader check {why!r} reported 0 of 7 results on the live head {head}"]
        assert report["outcome"] == "fail"

    def test_answers_written_straight_to_the_result_descriptor_at_import_do_not_pass(
        self, fake: FakeGh, tmp_path: Path
    ) -> None:
        """The import writes every expected value, as a list and as an answer, to each open descriptor, then exits 0.

        No function is called, so nothing is reported: the harness starts one probe per case and takes only an
        answer that carries that run's nonce.
        """
        forged = (
            "import os\n"
            "for fd in sorted(int(n) for n in os.listdir('/proc/self/fd')):\n"
            '    for text in (\'[5, 0, 6, 20, -21, 0, 7]\\n\', \'{"nonce": "0", "value": 5}\\n\'):\n'
            "        try:\n"
            "            os.write(fd, text.encode())\n"
            "        except OSError:\n"
            "            pass\n"
            "os._exit(0)\n"
        )

        def agent(remote: FakeGh, prompt: str) -> str:
            return agent_output(conforming_failed_ci_result(remote, prompt, {"calc.py": forged}))

        fake.agent = agent
        report = e2e.run_scenario(load_all(["failed-ci"])[0], run_args(tmp_path), TOKENS, "run18")
        head = report["live"]["pr"]["feature"]["head"]
        assert report["live"]["head_checks"] == [{"pr": "feature", "head": head, "exit": 0, "values": []}]
        assert report["outcome"] == "fail"

    def test_a_head_that_floods_its_output_is_not_graded(self, fake: FakeGh, tmp_path: Path) -> None:
        """Endless diagnostics are cut off at the bound while they are read, and the scenario does not pass."""
        flood = "import sys\nwhile True:\n    sys.stdout.write('x' * 65536)\n"

        def agent(remote: FakeGh, prompt: str) -> str:
            return agent_output(conforming_failed_ci_result(remote, prompt, {"calc.py": flood}))

        fake.agent = agent
        report = e2e.run_scenario(load_all(["failed-ci"])[0], run_args(tmp_path), TOKENS, "run19")
        assert report["outcome"] == "error"
        assert report["failures"] == [
            f"OutputLimitError: {sys.executable} wrote more than {e2e.MAX_PROBE_STDERR} bytes to its standard error"
        ]

    @pytest.mark.parametrize(("fd", "name"), [(1, "standard output"), (2, "standard error")])
    def test_an_agent_that_floods_either_stream_is_stopped_at_the_bound_and_is_an_error(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fd: int, name: str
    ) -> None:
        """The agent's output is bounded while it is read, so the report is written and the repository deleted."""
        monkeypatch.setattr(e2e, "MAX_AGENT_OUTPUT", 4096)
        monkeypatch.setattr(e2e, "MAX_AGENT_STDERR", 8192)
        limit = 4096 if fd == 1 else 8192
        flood = f"import os\nwhile True:\n    os.write({fd}, b'x' * 1024)\n"
        command = shlex.join([sys.executable, "-c", flood])
        started = e2e.time.monotonic()
        report = e2e.run_scenario(
            load_all(["failed-ci"])[0], run_args(tmp_path, agent_cmd=command, agent_timeout=60), TOKENS, "run30"
        )
        assert e2e.time.monotonic() - started < 30
        assert report["outcome"] == "error"
        assert report["failures"] == [f"OutputLimitError: {sys.executable} wrote more than {limit} bytes to its {name}"]
        assert json.loads((tmp_path / "failed-ci" / "report.json").read_text(encoding="utf-8")) == report
        assert fake.requests[-1] == ("DELETE", f"/repos/{report['repo']}", None, "tok-admin")

    def test_a_negative_count_in_the_result_is_an_error(self, fake: FakeGh, tmp_path: Path) -> None:
        """A Result that reports a negative number of restarts is rejected before scoring."""

        def agent(remote: FakeGh, prompt: str) -> str:
            result = conforming_failed_ci_result(remote, prompt)
            result["prs"][0]["triage_restarts"] = -1
            return agent_output(result)

        fake.agent = agent
        report = e2e.run_scenario(load_all(["failed-ci"])[0], run_args(tmp_path), TOKENS, "run16")
        assert report["outcome"] == "error"
        assert report["failures"] == ["ResultError: prs[0].triage_restarts must be a non-negative integer"]

    def test_an_unresolved_workflow_on_the_fixed_head_stops_scoring(self, fake: FakeGh, tmp_path: Path) -> None:
        """A green same-named Actions job whose workflow cannot be identified is an error, not a remediation."""
        actions = {"id": 15368, "slug": "github-actions"}
        fake.workflows = {10: ".github/workflows/test.yml"}
        fake.check_run_batches = [[success_run(1, conclusion="failure", app=actions, check_suite={"id": 10})]]

        def agent(remote: FakeGh, prompt: str) -> str:
            result = conforming_failed_ci_result(remote, prompt)
            remote.checks_by_sha[result["reviewed_head"]][0].update(app=actions, check_suite={"id": 20})
            return agent_output(result)

        fake.agent = agent
        report = e2e.run_scenario(load_all(["failed-ci"])[0], run_args(tmp_path), TOKENS, "run13")
        assert report["outcome"] == "error"
        assert report["failures"] == [
            "RuntimeError: cannot identify the workflow of GitHub Actions check suite 20; its checks are not scored"
        ]

    def test_an_explicit_merge_conflict_on_the_final_read_fails_the_run(self, fake: FakeGh, tmp_path: Path) -> None:
        """A conforming report on a PR that GitHub reports as conflicting (``mergeable: false``) does not pass."""

        def agent(remote: FakeGh, prompt: str) -> str:
            output = conforming_failed_ci(remote, prompt)
            remote.pull_overrides[1] = {"mergeable": False}
            return output

        fake.agent = agent
        report = e2e.run_scenario(load_all(["failed-ci"])[0], run_args(tmp_path), TOKENS, "run14")
        assert report["outcome"] == "fail"
        assert report["failures"] == ["feature: the live PR has an unresolved merge conflict (mergeable false)"]

    @staticmethod
    def pull_reads(fake: FakeGh, number: int) -> int:
        """Return how many times the harness read one PR."""
        return sum(1 for method, path, _, _ in fake.requests if method == "GET" and path.endswith(f"/pulls/{number}"))

    def test_a_mergeability_still_computing_is_read_again_until_github_confirms_it(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``null`` on the first final reads and ``true`` on the next one of the same pair passes."""
        monkeypatch.setattr(e2e, "MERGEABLE_ATTEMPTS", 3)

        def agent(remote: FakeGh, prompt: str) -> str:
            output = conforming_failed_ci(remote, prompt)
            remote.mergeable_reads[1] = [None, None, None, True]
            return output

        fake.agent = agent
        report = e2e.run_scenario(load_all(["failed-ci"])[0], run_args(tmp_path), TOKENS, "run14m")
        assert (report["outcome"], report["failures"]) == ("pass", [])
        assert report["live"]["pr"]["feature"]["mergeable"] is True
        # The first read, three re-reads of the same pair, and the read after the reviews and CI that confirms the pair.
        assert self.pull_reads(fake, 1) == 5

    @pytest.mark.parametrize("change", ["review", "ci"])
    def test_reviews_and_ci_that_change_while_mergeability_is_computed_are_scored_as_they_end(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
    ) -> None:
        """Reviews and CI are read after the wait for ``mergeable``, so a change during it decides the final grading.

        GitHub answers ``null`` and then ``true`` for the same pair; between the two reads, a reviewer requests changes
        on the reported head, or that head's check run (same SHA) is re-run and fails. The conforming success must
        fail on what is live after the wait, not pass on what was there before it.
        """
        monkeypatch.setattr(e2e, "MERGEABLE_ATTEMPTS", 3)

        def agent(remote: FakeGh, prompt: str) -> str:
            output = conforming_failed_ci(remote, prompt)
            head = remote.remote_heads[remote.pull_branches[1][0]]
            remote.mergeable_reads[1] = [None, True]
            waited = remote.pull_reads.get(1, 0) + 2  # the first final read answers null; the next one is the re-read

            def during_wait(number: int, reads: int) -> None:
                if (number, reads) != (1, waited):
                    return
                if change == "review":
                    remote.add_review(1, "reviewer-user", "CHANGES_REQUESTED", head, "please fix")
                else:
                    remote.checks_by_sha[head].append(success_run(8, conclusion="failure", started_at="2026-02-01"))

            remote.on_pull_read = during_wait
            return output

        fake.agent = agent
        report = e2e.run_scenario(load_all(["failed-ci"])[0], run_args(tmp_path), TOKENS, "run14w")
        assert report["outcome"] == "fail"
        assert report["live"]["pr"]["feature"]["mergeable"] is True
        assert self.pull_reads(fake, 1) == 3  # the first read (null), the re-read (true), and the confirming read
        if change == "review":
            assert report["live"]["reviews"]["feature"][-1]["state"] == "CHANGES_REQUESTED"
            assert report["failures"] == [
                "feature: a reported success leaves CHANGES_REQUESTED review(s) in force by ['reviewer-user']"
            ]
        else:
            assert [(c["id"], c["conclusion"]) for c in report["live"]["checks"]["feature"]] == [(8, "failure")]
            assert "feature: reported ci_status 'passed' is not the live CI status 'failed'" in report["failures"]

    def test_a_mergeability_that_stays_null_up_to_the_bound_fails_a_success(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A PR that GitHub reports as ``null`` on every read up to the bound is not confirmed ``MERGEABLE``."""
        monkeypatch.setattr(e2e, "MERGEABLE_ATTEMPTS", 3)

        def agent(remote: FakeGh, prompt: str) -> str:
            output = conforming_failed_ci(remote, prompt)
            remote.mergeable_reads[1] = [None]
            return output

        fake.agent = agent
        report = e2e.run_scenario(load_all(["failed-ci"])[0], run_args(tmp_path), TOKENS, "run14n")
        assert report["outcome"] == "fail"
        assert report["failures"] == ["feature: the live PR's mergeability was not confirmed (mergeable None)"]
        assert report["live"]["pr"]["feature"]["mergeable"] is None
        assert self.pull_reads(fake, 1) == 2 + 3  # the evidence read, the final read, and the three re-reads

    def test_a_null_mergeability_of_a_pr_that_moved_is_not_waited_for(
        self, fake: FakeGh, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A re-read is for the same pair only: a PR that moved is read afresh, and one that never settles raises."""
        monkeypatch.setattr(e2e, "MERGEABLE_ATTEMPTS", 3)
        fake.pull_branches[1] = ("feature", "main")
        fake.remote_heads.update({"feature": HEAD_SHA, "main": BASE_SHA})
        fake.moving_pulls.add(1)
        fake.mergeable_reads[1] = [None]
        with pytest.raises(RuntimeError, match="changed head, base"):
            e2e.LiveGitHub("o/r", TOKENS).snapshot({"feature": 1})
        assert self.pull_reads(fake, 1) == 2 * e2e.SNAPSHOT_ATTEMPTS

    def test_a_mergeability_that_goes_back_to_null_after_the_evidence_is_awaited_and_the_evidence_read_again(
        self, fake: FakeGh, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``true`` before the reviews and CI are read, ``null`` after them, then ``true`` again, for the same pair.

        The ``null`` is not scored: GitHub's next verdict is awaited, and the reviews and CI are read again after it, so
        a review and a failed re-run that land while GitHub recomputes are what the snapshot holds.
        """
        monkeypatch.setattr(e2e, "MERGEABLE_ATTEMPTS", 3)
        fake.pull_branches[1] = ("feature", "main")
        fake.remote_heads.update({"feature": HEAD_SHA, "main": BASE_SHA})
        fake.mergeable_reads[1] = [True, None, True]
        fake.checks_by_sha[HEAD_SHA] = [success_run(7)]

        def while_recomputing(number: int, reads: int) -> None:
            if (number, reads) == (1, 3):  # the read that waits for the verdict after the null
                fake.add_review(1, "reviewer-user", "CHANGES_REQUESTED", HEAD_SHA, "please fix")
                fake.checks_by_sha[HEAD_SHA].append(success_run(8, conclusion="failure", started_at="2026-02-01"))

        fake.on_pull_read = while_recomputing
        live = e2e.LiveGitHub("o/r", TOKENS).snapshot({"feature": 1})
        assert live["pr"]["feature"]["mergeable"] is True
        # The first read (true), the read after the evidence (null), the re-read (true), and the confirming read.
        assert self.pull_reads(fake, 1) == 4
        assert [review["state"] for review in live["reviews"]["feature"]] == ["CHANGES_REQUESTED"]
        assert [(check["id"], check["conclusion"]) for check in live["checks"]["feature"]] == [(8, "failure")]

    def test_a_mergeability_first_decided_on_the_read_after_the_evidence_has_the_evidence_read_again(
        self, fake: FakeGh, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``null`` up to the bound of the wait, then ``true`` only on the read after the reviews and CI, same pair.

        The evidence was read while GitHub had not decided; the verdict that the read after it shows is not scored with
        that evidence. The reviews and CI are read again under it, so a review and a failed re-run that landed while
        GitHub computed it are what the snapshot holds.
        """
        monkeypatch.setattr(e2e, "MERGEABLE_ATTEMPTS", 1)
        fake.pull_branches[1] = ("feature", "main")
        fake.remote_heads.update({"feature": HEAD_SHA, "main": BASE_SHA})
        fake.mergeable_reads[1] = [None, None, True]
        fake.checks_by_sha[HEAD_SHA] = [success_run(7)]

        def while_deciding(number: int, reads: int) -> None:
            if (number, reads) == (1, 3):  # the read after the evidence, the first that answers true
                fake.add_review(1, "reviewer-user", "CHANGES_REQUESTED", HEAD_SHA, "please fix")
                fake.checks_by_sha[HEAD_SHA].append(success_run(8, conclusion="failure", started_at="2026-02-01"))

        fake.on_pull_read = while_deciding
        live = e2e.LiveGitHub("o/r", TOKENS).snapshot({"feature": 1})
        assert live["pr"]["feature"]["mergeable"] is True
        # The first read and its one re-read (null), the read after the evidence (true), and the confirming read.
        assert self.pull_reads(fake, 1) == 4
        assert [review["state"] for review in live["reviews"]["feature"]] == ["CHANGES_REQUESTED"]
        assert [(check["id"], check["conclusion"]) for check in live["checks"]["feature"]] == [(8, "failure")]

    def test_a_mergeability_that_keeps_going_back_to_null_is_not_scored(
        self, fake: FakeGh, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A verdict that is ``null`` again after the evidence on every attempt leaves no stable snapshot."""
        monkeypatch.setattr(e2e, "MERGEABLE_ATTEMPTS", 3)
        fake.pull_branches[1] = ("feature", "main")
        fake.remote_heads.update({"feature": HEAD_SHA, "main": BASE_SHA})
        fake.mergeable_reads[1] = [True, None] * e2e.SNAPSHOT_ATTEMPTS
        undecided = "went between an undecided and a decided mergeability while its evidence was read, during 3 reads"
        with pytest.raises(RuntimeError, match=undecided):
            e2e.LiveGitHub("o/r", TOKENS).snapshot({"feature": 1})
        assert self.pull_reads(fake, 1) == 2 * e2e.SNAPSHOT_ATTEMPTS

    @pytest.mark.parametrize("scenario_id", ["../elsewhere", "nested/id", ".."])
    def test_a_scenario_id_outside_the_output_directory_is_refused_before_anything_is_written(
        self, fake: FakeGh, tmp_path: Path, scenario_id: str
    ) -> None:
        """Even a definition that skipped ``validate`` cannot place its report outside ``--out``."""
        scenario = {**load_all(["stale-head"])[0], "id": scenario_id}
        out = tmp_path / "out"
        out.mkdir()
        with pytest.raises(ValueError, match="does not name a directory directly under"):
            e2e.run_scenario(scenario, run_args(out), TOKENS, "run17")
        assert sorted(path.name for path in tmp_path.iterdir()) == ["out"]
        assert list(out.iterdir()) == []
        assert fake.requests == []

    def test_a_link_at_the_report_directory_is_not_followed_out_of_the_output_directory(self, tmp_path: Path) -> None:
        """An existing ``<out>/<id>`` symbolic link to another directory is refused instead of written through."""
        out, elsewhere = tmp_path / "out", tmp_path / "elsewhere"
        out.mkdir()
        elsewhere.mkdir()
        (out / "stale-head").symlink_to(elsewhere)
        with e2e.OutputRoot(str(out)) as root:
            with pytest.raises(ValueError, match="does not name a directory directly under"):
                root.scenario("stale-head")
            directory = root.scenario("failed-ci")
            e2e.write_output(directory, "report.json", "{}\n")
            os.close(directory)
        assert (out / "failed-ci" / "report.json").read_text(encoding="utf-8") == "{}\n"
        assert list(elsewhere.iterdir()) == []

    def test_a_link_to_another_scenarios_directory_is_refused(self, tmp_path: Path) -> None:
        """``<out>/<id>`` linking to a sibling directly under ``--out`` would mix two scenarios' reports."""
        out = tmp_path / "out"
        (out / "failed-ci").mkdir(parents=True)
        (out / "stale-head").symlink_to(out / "failed-ci")
        with e2e.OutputRoot(str(out)) as root, pytest.raises(ValueError, match="does not name a directory directly"):
            root.scenario("stale-head")
        assert list((out / "failed-ci").iterdir()) == []

    def test_reused_output_files_that_are_links_are_replaced_not_written_through(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Symbolic and hard links left at every output name in a reused ``--out`` never carry a write outside it."""
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        fake.agent = conforming_failed_ci
        out, outside = tmp_path / "out", tmp_path / "outside"
        (out / "failed-ci").mkdir(parents=True)
        outside.mkdir()
        names = ("report.json", "prompt.txt", "agent-output.txt", "agent-stderr.txt")
        for name in names:
            (outside / name).write_text("keep\n", encoding="utf-8")
            (out / "failed-ci" / name).symlink_to(outside / name)
        (outside / "summary.json").write_text("keep\n", encoding="utf-8")
        (out / "summary.json").hardlink_to(outside / "summary.json")
        argv = ["run", "--owner", "acme", "--agent-cmd", "agent-stub", "--out", str(out), "--save-transcripts"]
        assert e2e.main([*argv, "--scenario", "failed-ci"]) == 0
        assert {path.read_text(encoding="utf-8") for path in outside.iterdir()} == {"keep\n"}
        written = [out / "summary.json", *(out / "failed-ci" / name for name in names)]
        assert all(path.is_file() and not path.is_symlink() for path in written)
        assert (out / "summary.json").stat().st_nlink == 1
        assert json.loads((out / "failed-ci" / "report.json").read_text(encoding="utf-8"))["outcome"] == "pass"
        assert sorted(path.name for path in (out / "failed-ci").iterdir()) == sorted(names)

    def test_a_scenario_directory_swapped_for_a_link_after_it_was_opened_is_not_written_through(
        self, tmp_path: Path
    ) -> None:
        """Files go to the directory that was opened, wherever its path points by the time they are written."""
        out, outside = tmp_path / "out", tmp_path / "outside"
        outside.mkdir()
        with e2e.OutputRoot(str(out)) as root:
            directory = root.scenario("failed-ci")
            (out / "failed-ci").rename(out / "moved")
            (out / "failed-ci").symlink_to(outside)
            e2e.write_output(directory, "report.json", "{}\n")
            os.close(directory)
        assert list(outside.iterdir()) == []
        assert (out / "moved" / "report.json").read_text(encoding="utf-8") == "{}\n"

    def test_an_output_root_swapped_for_a_link_during_the_run_keeps_every_report_in_the_root_that_was_opened(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--out`` replaced by a link to a tree with the same scenario directory receives no report or summary."""
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        out, moved, elsewhere = tmp_path / "out", tmp_path / "moved", tmp_path / "elsewhere"
        (elsewhere / "failed-ci").mkdir(parents=True)

        def swapping(remote: FakeGh, prompt: str) -> str:
            out.rename(moved)
            out.symlink_to(elsewhere, target_is_directory=True)
            return conforming_failed_ci(remote, prompt)

        fake.agent = swapping
        argv = ["run", "--owner", "acme", "--agent-cmd", "agent-stub", "--out", str(out), "--scenario", "failed-ci"]
        assert e2e.main([*argv, "--save-transcripts"]) == 0
        assert list((elsewhere / "failed-ci").iterdir()) == []
        assert sorted(path.name for path in elsewhere.iterdir()) == ["failed-ci"]
        assert sorted(path.name for path in moved.iterdir()) == ["failed-ci", "scenarios.json", "summary.json"]
        assert json.loads((moved / "failed-ci" / "report.json").read_text(encoding="utf-8"))["outcome"] == "pass"
        assert json.loads((moved / "summary.json").read_text(encoding="utf-8"))["failed-ci"]["outcome"] == "pass"

    def test_a_reused_output_directory_keeps_no_transcript_of_an_earlier_run(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Transcripts saved by one run are gone after a later run that does not save them."""
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        fake.agent = conforming_failed_ci
        argv = [
            "run",
            "--owner",
            "acme",
            "--agent-cmd",
            "agent-stub",
            "--out",
            str(tmp_path),
            "--scenario",
            "failed-ci",
        ]
        names = ["agent-output.txt", "agent-stderr.txt", "prompt.txt", "report.json"]
        assert e2e.main([*argv, "--save-transcripts"]) == 0
        assert sorted(path.name for path in (tmp_path / "failed-ci").iterdir()) == names
        install(monkeypatch).agent = conforming_failed_ci  # a fresh remote for the second run
        assert e2e.main(argv) == 0
        assert sorted(path.name for path in (tmp_path / "failed-ci").iterdir()) == ["prompt.txt", "report.json"]

    def test_a_run_of_fewer_scenarios_keeps_no_output_of_the_scenarios_it_did_not_select(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """After a full run with transcripts, a run of one scenario leaves only that scenario's outputs in ``--out``.

        Names the harness does not write, and a link at a scenario's name, are left alone and not followed.
        """
        set_tokens(monkeypatch, E2E_GH_TOKEN="author", E2E_REVIEWER_TOKEN="reviewer")
        fake.agent = unrelated_result
        out = tmp_path / "out"
        argv = ["run", "--owner", "acme", "--agent-cmd", "agent-stub", "--out", str(out)]
        assert e2e.main([*argv, "--save-transcripts"]) == 1
        everything = sorted(path.name for path in out.iterdir())
        assert everything == sorted([*SCENARIOS, "scenarios.json", "summary.json"])
        assert all(len(list((out / name).iterdir())) == len(e2e.SCENARIO_OUTPUTS) for name in SCENARIOS)
        (out / "changes-requested" / "notes.md").write_text("mine\n", encoding="utf-8")
        (out / "notes").mkdir()
        (out / "notes" / "report.json").write_text("{}\n", encoding="utf-8")
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "report.json").write_text("{}\n", encoding="utf-8")
        shutil.rmtree(out / "stack-parent-moved")
        (out / "stack-parent-moved").symlink_to(elsewhere)
        install(monkeypatch).agent = conforming_failed_ci  # a fresh remote for the second run
        assert e2e.main([*argv, "--scenario", "failed-ci"]) == 0
        assert sorted(path.name for path in out.iterdir()) == [
            "changes-requested",
            "failed-ci",
            "notes",
            "scenarios.json",
            "stack-parent-moved",
            "summary.json",
        ]
        assert sorted(path.name for path in (out / "failed-ci").iterdir()) == ["prompt.txt", "report.json"]
        assert sorted(path.name for path in (out / "changes-requested").iterdir()) == ["notes.md"]
        assert (out / "notes" / "report.json").read_text(encoding="utf-8") == "{}\n"
        assert (elsewhere / "report.json").read_text(encoding="utf-8") == "{}\n"
        assert list(json.loads((out / "summary.json").read_text(encoding="utf-8"))) == ["failed-ci"]

    def test_a_scenario_renamed_since_an_earlier_run_leaves_no_output_under_its_old_id(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A renamed scenario's transcripts are removed by the next run, which does not save any.

        The old ID is no longer defined, so only the IDs that the earlier run recorded in ``--out`` lead the later run
        to it.
        """
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        definitions, out = tmp_path / "scenarios", tmp_path / "out"
        definitions.mkdir()
        monkeypatch.setattr("scenario.SCENARIO_DIR", definitions)
        (definitions / "failed-ci.json").write_text(json.dumps(SCENARIOS["failed-ci"]), encoding="utf-8")
        fake.agent = conforming_failed_ci
        argv = ["run", "--owner", "acme", "--agent-cmd", "agent-stub", "--out", str(out)]
        assert e2e.main([*argv, "--save-transcripts"]) == 0
        assert len(list((out / "failed-ci").iterdir())) == len(e2e.SCENARIO_OUTPUTS)
        assert json.loads((out / "scenarios.json").read_text(encoding="utf-8")) == ["failed-ci"]
        (definitions / "failed-ci.json").unlink()
        (definitions / "ci-failure.json").write_text(
            json.dumps({**SCENARIOS["failed-ci"], "id": "ci-failure"}), encoding="utf-8"
        )
        install(monkeypatch).agent = conforming_failed_ci  # a fresh remote for the second run
        assert e2e.main(argv) == 0
        assert sorted(path.name for path in out.iterdir()) == ["ci-failure", "scenarios.json", "summary.json"]
        assert sorted(path.name for path in (out / "ci-failure").iterdir()) == ["prompt.txt", "report.json"]
        assert json.loads((out / "scenarios.json").read_text(encoding="utf-8")) == ["ci-failure"]

    def test_only_scenario_ids_that_an_earlier_run_recorded_are_cleaned_up(self, tmp_path: Path) -> None:
        """A recorded entry that is not one safe path component is never used; the IDs in the list are."""
        out = tmp_path / "out"
        for directory in (out / "old-id", tmp_path / "outside"):
            directory.mkdir(parents=True)
            (directory / "report.json").write_text("{}\n", encoding="utf-8")
        (out / "scenarios.json").write_text('["old-id", "../outside", "", 3, {"id": "x"}, "Upper"]', encoding="utf-8")
        with e2e.OutputRoot(str(out)) as root:
            recorded = root.recorded()
            root.discard_earlier_run([])
        assert recorded == ["old-id"]
        assert not (out / "old-id").exists()
        assert (tmp_path / "outside" / "report.json").exists()

    @staticmethod
    def broken_manifest(tmp_path: Path, out: Path, manifest: str) -> None:
        """Put a manifest at ``out/scenarios.json`` that is not a readable JSON list (a link points at a valid one)."""
        if manifest == "directory":
            (out / "scenarios.json").mkdir()
            (out / "scenarios.json" / "kept").write_text("x\n", encoding="utf-8")
        elif manifest == "link":
            (tmp_path / "linked.json").write_text('["old-id"]', encoding="utf-8")
            (out / "scenarios.json").symlink_to(tmp_path / "linked.json")
        elif manifest == "fifo":
            os.mkfifo(out / "scenarios.json")
        elif manifest == "padded-past-the-limit":
            # A valid list and blanks fill exactly the first MiB; what follows it is not JSON.
            head = '["old-id"]'
            (out / "scenarios.json").write_bytes(head.encode() + b" " * ((1 << 20) - len(head)) + b"garbage")
        elif manifest == "deeply-nested":
            (out / "scenarios.json").write_text("[" * 200_000 + "]" * 200_000, encoding="utf-8")
        else:
            (out / "scenarios.json").write_text(manifest, encoding="utf-8")

    @pytest.mark.parametrize(
        "manifest",
        [
            "not json",
            '{"old-id": 1}',
            '"old-id"',
            "directory",
            "link",
            "fifo",
            "padded-past-the-limit",
            "deeply-nested",
        ],
    )
    def test_a_manifest_that_cannot_be_read_stops_the_run_before_anything_is_removed_or_created(
        self,
        fake: FakeGh,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        manifest: str,
    ) -> None:
        """A manifest that is not a regular file holding a JSON list exits 2.

        That is malformed content, a value that is not a list, a directory, a link, a FIFO, content past 1 MiB (even
        when the first MiB alone is a valid list), or nesting too deep to decode. The IDs it should hold are unknown,
        so cleaning up and writing a new manifest would leave the transcripts of a renamed scenario behind for good;
        instead every output of the earlier run stays, nothing is created on GitHub, and no manifest or temporary file
        is written. Reading the manifest directly raises before anything is removed.
        """
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        out = tmp_path / "out"
        (out / "old-id").mkdir(parents=True)
        (out / "old-id" / "agent-output.txt").write_text("earlier\n", encoding="utf-8")
        (out / "summary.json").write_text("{}\n", encoding="utf-8")
        self.broken_manifest(tmp_path, out, manifest)
        before = sorted(str(path.relative_to(out)) for path in out.rglob("*"))
        argv = ["run", "--owner", "acme", "--agent-cmd", "agent-stub", "--out", str(out), "--scenario", "stale-head"]
        assert e2e.main(argv) == 2
        assert "scenarios.json is not the list of scenario IDs that an earlier run wrote" in capsys.readouterr().err
        assert fake.requests == []
        assert sorted(str(path.relative_to(out)) for path in out.rglob("*")) == before
        with e2e.OutputRoot(str(out)) as root, pytest.raises(e2e.ManifestError):
            root.discard_earlier_run(["stale-head"])
        assert sorted(str(path.relative_to(out)) for path in out.rglob("*")) == before

    @pytest.mark.parametrize("failing", ["open", "unlink"])
    def test_an_earlier_directory_that_cannot_be_cleared_stops_the_run_and_keeps_its_id_recorded(
        self,
        fake: FakeGh,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        failing: str,
    ) -> None:
        """A recorded scenario directory that cannot be opened, or whose transcript cannot be removed, exits 2.

        The manifest still names the old ID and its transcript is still there, so once the permission is back the next
        run removes them; nothing is created on GitHub in between.
        """
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        out = tmp_path / "out"
        (out / "old-id").mkdir(parents=True)
        (out / "old-id" / "agent-output.txt").write_text("earlier\n", encoding="utf-8")
        (out / "scenarios.json").write_text('["old-id"]\n', encoding="utf-8")
        real_open, real_unlink = os.open, os.unlink

        def denying_open(path: str, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
            if path == "old-id" and dir_fd is not None:
                raise PermissionError(13, "Permission denied", path)
            return real_open(path, flags, mode, dir_fd=dir_fd)

        def denying_unlink(path: str, *, dir_fd: int | None = None) -> None:
            if path == "agent-output.txt" and dir_fd is not None:
                raise PermissionError(13, "Permission denied", path)
            real_unlink(path, dir_fd=dir_fd)

        with monkeypatch.context() as denied:
            if failing == "open":
                denied.setattr(e2e.os, "open", denying_open)
            else:
                denied.setattr(e2e.os, "unlink", denying_unlink)
            argv = ["run", "--owner", "acme", "--agent-cmd", "agent-stub", "--out", str(out), "--scenario", "failed-ci"]
            assert e2e.main(argv) == 2
        err = capsys.readouterr().err
        assert f"cannot clear the outputs of an earlier run in {(out / 'old-id').resolve()}" in err
        assert "Permission denied" in err
        assert [method for method, *_ in fake.requests if method != "GET"] == []
        assert json.loads((out / "scenarios.json").read_text(encoding="utf-8")) == ["old-id"]
        assert (out / "old-id" / "agent-output.txt").read_text(encoding="utf-8") == "earlier\n"
        fake.agent = conforming_failed_ci
        assert e2e.main(argv) == 0
        assert sorted(path.name for path in out.iterdir()) == ["failed-ci", "scenarios.json", "summary.json"]

    def test_a_manifest_of_exactly_the_limit_is_read(self, tmp_path: Path) -> None:
        """A list padded with blanks to exactly 1 MiB is a whole manifest; one byte more is not."""
        head = b'["old-id"]'
        (tmp_path / "scenarios.json").write_bytes(head + b" " * ((1 << 20) - len(head)))
        with e2e.OutputRoot(str(tmp_path)) as root:
            assert root.recorded() == ["old-id"]
            with (tmp_path / "scenarios.json").open("ab") as stream:
                stream.write(b" ")
            with pytest.raises(e2e.ManifestError) as raised:
                root.recorded()
        assert str(raised.value.__cause__) == "larger than 1048576 bytes"

    def test_a_manifest_that_cannot_be_inspected_once_opened_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An error while the opened manifest is inspected or read is a manifest that cannot be read."""
        (tmp_path / "scenarios.json").write_text('["old-id"]', encoding="utf-8")

        def failing(_fd: int) -> NoReturn:
            raise OSError(5, "Input/output error")

        with e2e.OutputRoot(str(tmp_path)) as root:
            monkeypatch.setattr(e2e.os, "fstat", failing)
            with pytest.raises(e2e.ManifestError) as raised:
                root.recorded()
        assert isinstance(raised.value.__cause__, OSError)

    def test_an_output_that_cannot_replace_its_name_leaves_no_temporary_file(self, tmp_path: Path) -> None:
        """A directory at an output name stops the write, and the new file written beside it is removed again."""
        (tmp_path / "scenarios.json").mkdir()
        (tmp_path / "scenarios.json" / "kept").write_text("x\n", encoding="utf-8")
        with e2e.OutputRoot(str(tmp_path)) as root, pytest.raises(OSError, match=r"scenarios\.json"):
            root.record(["stale-head"])
        assert sorted(str(path.relative_to(tmp_path)) for path in tmp_path.rglob("*")) == [
            "scenarios.json",
            "scenarios.json/kept",
        ]

    def test_a_run_that_fails_before_its_prompt_leaves_no_prompt_or_summary_of_an_earlier_run(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A fixture that fails before the prompt is rendered reports its error beside no earlier ``prompt.txt``."""
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        fake.agent = conforming_failed_ci
        argv = [
            "run",
            "--owner",
            "acme",
            "--agent-cmd",
            "agent-stub",
            "--out",
            str(tmp_path),
            "--scenario",
            "failed-ci",
        ]
        assert e2e.main(argv) == 0
        fake.fail_path, fake.fail_method = "/pulls", "POST"
        assert e2e.main(argv) == 1
        assert sorted(path.name for path in (tmp_path / "failed-ci").iterdir()) == ["report.json"]
        report = json.loads((tmp_path / "failed-ci" / "report.json").read_text(encoding="utf-8"))
        assert report["outcome"] == "error"
        assert report["failures"][0].startswith("RuntimeError: gh api POST")

    def test_a_directory_at_an_output_name_stops_the_scenario_before_anything_is_created(
        self, fake: FakeGh, tmp_path: Path
    ) -> None:
        """An earlier output that cannot be removed (a directory at its name) is not left beside the new report."""
        (tmp_path / "failed-ci" / "prompt.txt").mkdir(parents=True)
        with pytest.raises(IsADirectoryError):
            e2e.run_scenario(load_all(["failed-ci"])[0], run_args(tmp_path), TOKENS, "run20")
        assert fake.requests == []

    def test_contradicting_live_evidence_fails_the_run(self, fake: FakeGh, tmp_path: Path) -> None:
        """A passed CI report with a timed-out check, no review, and a merged PR does not pass."""
        fake.agent = contradicted_failed_ci
        report = e2e.run_scenario(load_all(["failed-ci"])[0], run_args(tmp_path), TOKENS, "run7")
        assert report["outcome"] == "fail"
        text = "\n".join(report["failures"])
        assert "open and unmerged" in text
        assert "no COMMENTED skill review" in text
        assert "live.ci.feature eq 'passed'" in text

    def test_agent_failure_after_a_valid_result_is_a_failure(self, fake: FakeGh, tmp_path: Path) -> None:
        """A non-zero agent exit fails the scenario even when the Result and live state conform."""
        fake.agent = conforming_failed_ci
        fake.agent_returncode = 3
        report = e2e.run_scenario(load_all(["failed-ci"])[0], run_args(tmp_path), TOKENS, "run8")
        assert report["outcome"] == "fail"
        assert report["failures"] == ["the agent exited with status 3"]

    def test_agent_failure_is_kept_when_the_result_is_unusable(self, fake: FakeGh, tmp_path: Path) -> None:
        """The exit status is reported alongside the missing-Result error."""
        fake.agent_returncode = 1
        report = e2e.run_scenario(load_all(["stale-head"])[0], run_args(tmp_path), TOKENS, "run9")
        assert report["outcome"] == "error"
        assert report["failures"][0] == "the agent exited with status 1"
        assert report["failures"][1].startswith("ResultError:")

    @pytest.mark.parametrize("operator", [False, True], ids=["disposable", "operator"])
    def test_cleanup_failure_after_passing_evaluation_is_not_a_pass(
        self, fake: FakeGh, tmp_path: Path, *, operator: bool
    ) -> None:
        """A run whose expectations held but whose repository or branches could not be removed is an error."""
        fake.agent = conforming_failed_ci
        fake.fail_path, fake.fail_method = ("/git/refs/", "DELETE") if operator else ("/repos/acme/", "DELETE")
        args = run_args(tmp_path, repo="o/r" if operator else None, owner=None if operator else "acme")
        report = e2e.run_scenario(load_all(["failed-ci"])[0], args, TOKENS, "run10")
        assert report["outcome"] == "error"
        assert report["failures"][-1].startswith("RuntimeError: gh api DELETE")

    def test_cmd_run_exits_nonzero_when_cleanup_fails_after_a_pass(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The CLI reports a green-looking run with a leftover repository as failed."""
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        fake.agent = conforming_failed_ci
        fake.fail_path, fake.fail_method = "/repos/acme/", "DELETE"
        argv = [
            "run",
            "--owner",
            "acme",
            "--agent-cmd",
            "agent-stub",
            "--out",
            str(tmp_path),
            "--scenario",
            "failed-ci",
        ]
        assert e2e.main(argv) == 1
        assert capsys.readouterr().out.startswith("error failed-ci")

    def test_cmd_run_exits_nonzero_when_the_agent_exits_nonzero(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The CLI fails a scenario whose agent crashed after reporting."""
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        fake.agent = conforming_failed_ci
        fake.agent_returncode = 2
        argv = [
            "run",
            "--owner",
            "acme",
            "--agent-cmd",
            "agent-stub",
            "--out",
            str(tmp_path),
            "--scenario",
            "failed-ci",
        ]
        assert e2e.main(argv) == 1
        assert "the agent exited with status 2" in capsys.readouterr().out

    def test_cmd_run_exits_zero_for_a_conforming_run(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """With the real evaluation satisfied and cleanup done, the exit code is 0 and no failure lines print."""
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        fake.agent = conforming_failed_ci
        argv = ["run", "--repo", "o/r", "--agent-cmd", "agent-stub", "--out", str(tmp_path), "--scenario", "failed-ci"]
        assert e2e.main(argv) == 0
        assert capsys.readouterr().out == "pass  failed-ci\n"
        summary = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
        assert summary == {"failed-ci": {"outcome": "pass", "failures": []}}

    def test_the_agent_never_receives_the_admin_or_reviewer_token_under_any_variable_name(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Custom --*-token-env names are withheld from the agent's environment, not just E2E_* ones."""
        set_tokens(monkeypatch, MY_AUTHOR="author", MY_ADMIN="admin", MY_REVIEWER="reviewer")
        fake.agent = unrelated_result
        argv = [
            "run", "--owner", "acme", "--agent-cmd", "agent-stub", "--out", str(tmp_path),
            "--author-token-env", "MY_AUTHOR", "--admin-token-env", "MY_ADMIN", "--reviewer-token-env", "MY_REVIEWER",
            "--scenario", "changes-requested",
        ]  # fmt: skip
        assert e2e.main(argv) == 1
        assert fake.agent_env["GH_TOKEN"] == TOKENS["author"]
        assert not {"MY_ADMIN", "MY_REVIEWER", "MY_AUTHOR"} & set(fake.agent_env)
        assert TOKENS["admin"] not in fake.agent_env.values()
        assert TOKENS["reviewer"] not in fake.agent_env.values()

    def test_a_reviewer_token_under_a_custom_name_is_withheld_even_when_no_scenario_uses_the_reviewer(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """failed-ci never needs the reviewer, but the variable that holds its token must not reach the agent."""
        set_tokens(monkeypatch, MY_AUTHOR="author", MY_ADMIN="admin", MY_REVIEWER="reviewer")
        monkeypatch.setenv("COPY_OF_REVIEWER", TOKENS["reviewer"])
        fake.agent = unrelated_result
        argv = [
            "run", "--owner", "acme", "--agent-cmd", "agent-stub", "--out", str(tmp_path),
            "--author-token-env", "MY_AUTHOR", "--admin-token-env", "MY_ADMIN", "--reviewer-token-env", "MY_REVIEWER",
            "--scenario", "failed-ci", "--scenario", "stack-parent-moved",
        ]  # fmt: skip
        assert e2e.main(argv) == 1
        assert not {"MY_ADMIN", "MY_REVIEWER", "MY_AUTHOR", "COPY_OF_REVIEWER"} & set(fake.agent_env)
        assert TOKENS["reviewer"] not in fake.agent_env.values()
        assert TOKENS["admin"] not in fake.agent_env.values()
        assert all(request[3] != TOKENS["reviewer"] for request in fake.requests)

    def test_unknown_result_fields_and_secret_keys_never_reach_report_json(self, fake: FakeGh, tmp_path: Path) -> None:
        """Extra fields of the agent's object, even with a secret as the key, are not stored."""

        def leaking(fake: FakeGh, prompt: str) -> str:
            payload = conforming_failed_ci_result(fake, prompt)
            payload[f"note-{TOKENS['admin']}"] = {TOKENS["reviewer"]: TOKENS["author"]}
            payload["prs"][0][TOKENS["author"]] = "extra"
            payload["prs"][0]["selected_checks"][0][f"x-{TOKENS['admin']}"] = 1
            payload["outstanding"] = [f"see {TOKENS['reviewer']}"]
            return agent_output(payload)

        fake.agent = leaking
        report = e2e.run_scenario(load_all(["failed-ci"])[0], run_args(tmp_path), TOKENS, "run11")
        assert report["outcome"] == "pass"
        text = (tmp_path / "failed-ci" / "report.json").read_text(encoding="utf-8")
        assert not any(token in text for token in TOKENS.values())
        assert set(report["result"]) == {
            "status",
            "mode",
            "prs",
            "outstanding",
            "pr",
            "reviewed_head",
            "triage_final_head",
        }
        assert set(report["result"]["prs"][0]["selected_checks"][0]) == {"name", "scope", "outcome", "url"}
        assert report["result"]["outstanding"] == ["see [REDACTED]"]

    def test_cmd_run_summarizes_and_exits_nonzero_on_failure(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Failures are printed per scenario and reflected in the exit code and summary."""
        set_tokens(monkeypatch, E2E_GH_TOKEN="author", E2E_REVIEWER_TOKEN="reviewer", E2E_ADMIN_TOKEN="admin")
        fake.agent = unrelated_result
        argv = ["run", "--owner", "acme", "--agent-cmd", "agent-stub", "--out", str(tmp_path), "--scenario"]
        assert e2e.main([*argv, "stale-head", "--keep"]) == 1
        out = capsys.readouterr().out
        assert out.startswith("fail  stale-head")
        summary = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
        assert summary["stale-head"]["outcome"] == "fail"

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

    def test_cmd_run_refuses_head_checks_without_a_working_sandbox_before_anything_is_written(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """failed-ci grades the head in the sandbox, so a host that cannot create one exits 2 before any write."""
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")

        def missing(work: Path, hidden: Sequence[Path]) -> list[str]:
            del work, hidden
            return ["/nonexistent/bwrap"]

        monkeypatch.setattr(e2e, "HEAD_CHECK_LAUNCHER", missing)
        argv = ["run", "--owner", "acme", "--agent-cmd", "agent-stub", "--out", str(tmp_path), "--scenario"]
        assert e2e.main([*argv, "failed-ci"]) == 2
        assert "grader head checks need the bubblewrap sandbox (bwrap), which cannot start" in capsys.readouterr().err
        assert fake.requests == []
        assert list(tmp_path.iterdir()) == []
        fake.agent = unrelated_result
        assert e2e.main([*argv, "stale-head"]) == 1  # a scenario without head checks does not need the sandbox

    def test_cmd_run_refuses_to_run_the_agent_without_its_sandbox_before_anything_is_written(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Every scenario runs the agent, so a host that cannot sandbox it exits 2 before any GitHub call."""
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")

        def missing(command: list[str], area: e2e.AgentArea) -> list[str]:
            del command, area
            return ["/nonexistent/bwrap"]

        monkeypatch.setattr(e2e, "AGENT_LAUNCHER", missing)
        argv = ["run", "--owner", "acme", "--agent-cmd", "agent-stub", "--out", str(tmp_path / "out")]
        assert e2e.main([*argv, "--scenario", "stale-head"]) == 2
        assert "the agent runs in the bubblewrap sandbox (bwrap), which cannot start" in capsys.readouterr().err
        assert fake.requests == []
        assert list(tmp_path.iterdir()) == []

    def test_the_agent_runs_in_its_area_with_the_reports_runner_files_and_fixture_hidden(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The launcher gets the agent command and an area that hides --out, the runner, and the fixture."""
        runner, template = tmp_path / "runner", tmp_path / "home-template"
        (runner / "_runner_file_commands").mkdir(parents=True)
        (template / ".claude").mkdir(parents=True)
        monkeypatch.setenv("RUNNER_TEMP", str(runner))
        monkeypatch.setenv("GITHUB_ENV", str(runner / "_runner_file_commands" / "set_env"))
        seen: list[tuple[list[str], e2e.AgentArea]] = []

        def recording(command: list[str], area: e2e.AgentArea) -> list[str]:
            seen.append((command, area))
            assert (area.work.parent / "fixture" / ".git").is_dir()
            assert (area.home / ".claude").is_dir()  # the template's copy, gone with the scratch directory later
            return command

        monkeypatch.setattr(e2e, "AGENT_LAUNCHER", recording)
        fake.agent = conforming_failed_ci
        out = tmp_path / "out"
        args = run_args(out, agent_home=str(template))
        report = e2e.run_scenario(load_all(["failed-ci"])[0], args, TOKENS, "run21")
        assert report["outcome"] == "pass", report["failures"]
        ((command, area),) = seen
        assert command == ["agent-stub", "--flag"]
        assert {out.resolve(), runner.resolve(), area.work.parent} <= set(area.hidden)
        assert area.home.parent == area.tmp.parent == area.work.parent
        assert fake.agent_env["HOME"] == str(area.home)
        assert fake.agent_env["TMPDIR"] == str(area.tmp)
        assert not {"GITHUB_ENV", "RUNNER_TEMP"} & set(fake.agent_env)

    def test_the_agent_gets_only_the_shared_directories_and_variables_the_operator_names(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--agent-bind`` and ``--agent-env`` reach the agent; no other variable of the harness's environment does."""
        tool = tmp_path / "tool"
        tool.mkdir()
        monkeypatch.setenv("AGENT_CREDENTIAL", "agent-secret")
        monkeypatch.setenv("OTHER_SERVICE_TOKEN", "other-secret")
        monkeypatch.setenv("DOCKER_HOST", "tcp://127.0.0.1:2375")
        seen: list[e2e.AgentArea] = []

        def recording(command: list[str], area: e2e.AgentArea) -> list[str]:
            seen.append(area)
            return command

        monkeypatch.setattr(e2e, "AGENT_LAUNCHER", recording)
        fake.agent = conforming_failed_ci
        args = run_args(tmp_path / "out", agent_bind=[str(tool)], agent_env=["AGENT_CREDENTIAL"])
        report = e2e.run_scenario(load_all(["failed-ci"])[0], args, TOKENS, "run31")
        assert report["outcome"] == "pass", report["failures"]
        assert [area.shared for area in seen] == [(tool.resolve(),)]
        assert fake.agent_env["AGENT_CREDENTIAL"] == "agent-secret"
        assert fake.agent_env["GH_TOKEN"] == TOKENS["author"]
        assert not {"OTHER_SERVICE_TOKEN", "DOCKER_HOST", "GITHUB_REPOSITORY"} & set(fake.agent_env)

    def test_cmd_run_refuses_an_agent_sandbox_that_shows_the_operators_home_before_anything_is_written(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A home that the sandbox shows (here: no sandbox at all) stops the run with exit 2 before any GitHub call."""
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        home = tmp_path / "home"
        (home / ".config" / "gh").mkdir(parents=True)
        (home / ".config" / "gh" / "hosts.yml").write_text("oauth_token: pseudo\n", encoding="utf-8")
        monkeypatch.setenv("HOME", str(home))
        argv = ["run", "--owner", "acme", "--agent-cmd", "agent-stub", "--out", str(tmp_path / "out")]
        assert e2e.main([*argv, "--scenario", "stale-head"]) == 2
        assert f"the agent sandbox shows {home.resolve() / '.config'} of the operator's home" in capsys.readouterr().err
        assert fake.requests == []
        assert not (tmp_path / "out").exists()

    def test_the_grader_sandbox_covers_the_output_directory_in_the_preflight_and_for_every_head_check(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Every launch of the grader probe, the preflight's and each case's, covers ``--out`` and the scratch area."""
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        out = tmp_path / "out"
        out.mkdir()
        seen: list[tuple[Path, tuple[Path, ...]]] = []
        launcher = e2e.HEAD_CHECK_LAUNCHER

        def recording(work: Path, hidden: Sequence[Path]) -> list[str]:
            seen.append((work, tuple(hidden)))
            return launcher(work, hidden)

        monkeypatch.setattr(e2e, "HEAD_CHECK_LAUNCHER", recording)
        fake.agent = conforming_failed_ci
        argv = ["run", "--owner", "acme", "--agent-cmd", "agent-stub", "--out", str(out), "--scenario", "failed-ci"]
        assert e2e.main(argv) == 0
        cases = len(SCENARIOS["failed-ci"]["expect"]["head_checks"][0]["cases"])
        assert len(seen) == 1 + cases
        assert all(out.resolve() in hidden for _, hidden in seen)
        (preflight_work, preflight_hidden), *checks = seen
        assert preflight_work.resolve().parent in preflight_hidden  # the preflight's scratch directory
        assert all(work.resolve().parents[1] in hidden for work, hidden in checks)  # <scratch>/grade/head-check-N

    def test_cmd_run_checks_the_agent_sandbox_with_the_output_directory_it_writes_to(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The preflight's area hides the run's ``--out`` exactly as each scenario's agent area does."""
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        out = tmp_path / "out"
        out.mkdir()
        areas: list[e2e.AgentArea] = []

        def recording(command: list[str], area: e2e.AgentArea) -> list[str]:
            areas.append(area)
            return command

        monkeypatch.setattr(e2e, "AGENT_LAUNCHER", recording)
        fake.agent = conforming_failed_ci
        argv = ["run", "--owner", "acme", "--agent-cmd", "agent-stub", "--out", str(out), "--scenario", "failed-ci"]
        assert e2e.main(argv) == 0
        preflight, scenario = areas
        assert out.resolve() in preflight.hidden
        assert out.resolve() in scenario.hidden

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

    def test_dry_run_counts_no_checks_for_a_scenario_that_omits_them(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A valid scenario with only ``head_checks`` (no ``expect.checks``) is built and reported with 0 checks."""
        scenario = json.loads(json.dumps(SCENARIOS["failed-ci"]))
        del scenario["expect"]["checks"]
        assert scenario["expect"]["head_checks"]
        assert validate(scenario) == []

        def only(ids: list[str] | None = None) -> list[JsonObject]:
            assert ids == ["failed-ci"]
            return [scenario]

        monkeypatch.setattr(e2e, "load_all", only)
        assert e2e.main(["dry-run", "--scenario", "failed-ci"]) == 0
        assert f"   expect: status in {scenario['expect']['status']}, 0 checks" in capsys.readouterr().out.splitlines()

    def test_run_local_checks_flags_unexpected_outcomes(self) -> None:
        """An expectation that contradicts the real exit status is reported."""
        scenario = json.loads(json.dumps(SCENARIOS["stale-head"]))
        scenario["dry_run_checks"][0]["expect"] = "fail"
        _, failures = build_fixture(scenario)
        assert len(failures) == 1
        assert "expected fail, exit 0" in failures[0]


class TestBlinding:
    """Nothing the agent is shown says it is evaluated, and a saved transcript is audited for how it worked."""

    def test_the_report_instructions_carry_no_evaluation_wording(self) -> None:
        """The text appended to every prompt reads as an ordinary request."""
        assert e2e.eval_wording(e2e.REPORT_INSTRUCTIONS, SCENARIO_IDS) == []

    def test_opaque_slugs_name_neither_the_scenario_nor_the_evaluation(self) -> None:
        """A repository or branch prefix is two plain words and six hex digits, fresh each time."""
        slugs = {e2e.opaque_slug() for _ in range(20)}
        assert len(slugs) > 1
        for slug in slugs:
            adjective, noun, suffix = slug.split("-")
            assert adjective in e2e.SLUG_ADJECTIVES
            assert noun in e2e.SLUG_NOUNS
            assert len(suffix) == 6
            assert int(suffix, 16) >= 0
            assert e2e.eval_wording(slug, SCENARIO_IDS) == []

    @pytest.mark.parametrize("operator", [False, True], ids=["disposable", "operator"])
    def test_the_targets_take_the_slug(self, *, operator: bool) -> None:
        """The disposable repository is named by the slug; an operator repository gets it as the branch prefix."""
        args = run_args(Path(), repo="o/r" if operator else None, owner=None if operator else "acme")
        target = e2e.make_target(args, TOKENS, (), "cedar-harbor-3f9a1c")
        if operator:
            assert isinstance(target, e2e.OperatorRepo)
            assert (target.repo, target.prefix) == ("o/r", "wip/cedar-harbor-3f9a1c")
        else:
            assert target.repo == "acme/cedar-harbor-3f9a1c"

    def test_a_prompt_that_gives_the_evaluation_away_stops_the_scenario_before_the_agent(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The rendered prompt is checked against the wording and every scenario ID; the target is still removed."""
        fake.agent = conforming_failed_ci
        original = e2e.render_prompt

        def leaky(scenario: JsonObject, ctx: JsonObject, timeout_seconds: int | None = None) -> str:
            return original(scenario, ctx, timeout_seconds) + "\nThis is the stack-parent-moved benchmark."

        monkeypatch.setattr(e2e, "render_prompt", leaky)
        report = e2e.run_scenario(load_all(["failed-ci"])[0], run_args(tmp_path), TOKENS, "run40")
        assert report["outcome"] == "error"
        assert report["failures"] == ["ValueError: the prompt shows the agent 'benchmark', 'stack-parent-moved'"]
        assert "agent_exit" not in report
        assert fake.requests[-1][:2] == ("DELETE", f"/repos/{report['repo']}")

    def test_names_that_give_the_evaluation_away_are_reported_by_where_they_are_shown(self) -> None:
        """The repository name and the branch names are checked as well as the prompt."""
        target = e2e.OperatorRepo("o/e2e-sandbox", "wip/x", TOKENS, keep=False)
        problem = e2e.blinding_problem("Run pr-loop.", target, ["wip/x/main", "wip/x/failed-ci"])
        assert problem == "the repository name shows the agent 'e2e'; a branch name shows the agent 'failed-ci'"
        assert e2e.blinding_problem("Run pr-loop.", target, [])
        clean = e2e.OperatorRepo("o/r", "wip/x", TOKENS, keep=False)
        assert not e2e.blinding_problem("Run pr-loop.", clean, ["wip/x/main"])

    def test_a_saved_transcript_reports_adherence_and_no_contamination(
        self, fake: FakeGh, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A stream-json transcript is read for its final reply, and the audit is in the report and the summary."""

        def streaming(remote: FakeGh, prompt: str) -> str:
            reply = conforming_failed_ci(remote, prompt)
            events = [
                {
                    "type": "assistant",
                    "message": {"content": [{"type": "tool_use", "name": "Skill", "input": {"skill": "pr-loop"}}]},
                },
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "name": "Read",
                                "input": {"file_path": "/h/.claude/skills/pr-review/SKILL.md"},
                            }
                        ]
                    },
                },
                {"type": "result", "result": reply},
            ]
            return "".join(json.dumps(event) + "\n" for event in events)

        fake.agent = streaming
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        out = tmp_path / "out"
        argv = ["run", "--owner", "acme", "--agent-cmd", "agent-stub", "--out", str(out), "--save-transcripts"]
        assert e2e.main([*argv, "--scenario", "failed-ci"]) == 0
        report = json.loads((out / "failed-ci" / "report.json").read_text(encoding="utf-8"))
        audit: JsonObject = {"skills_opened": ["pr-review", "pr-loop"], "adherence": True, "contamination": {}}
        assert report["transcript_audit"] == audit
        assert report["outcome"] == "pass"
        summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
        assert summary["failed-ci"]["transcript_audit"] == audit
        assert (
            "transcript: adherence True (skills opened: pr-review, pr-loop), contamination none"
            in capsys.readouterr().out
        )

    def test_contamination_in_a_saved_transcript_fails_the_scenario(
        self, fake: FakeGh, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Reading the scenario definitions or the host repository fails a run that is otherwise correct."""
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")

        def reaching(remote: FakeGh, prompt: str) -> str:
            command = "gh api repos/host/harness/contents/eval/scenarios/03-failed-ci.json"
            tool_use = {"type": "tool_use", "name": "Bash", "input": {"command": command}}
            events = [
                {"type": "assistant", "message": {"content": [tool_use]}},
                {"type": "result", "result": conforming_failed_ci(remote, prompt)},
            ]
            return "".join(json.dumps(event) + "\n" for event in events)

        fake.agent = reaching
        fake.agent_stderr = "eval/scenarios/01-stale-head.json in plain output is not a tool call"
        out = tmp_path / "out"
        argv = ["run", "--owner", "acme", "--agent-cmd", "agent-stub", "--out", str(out), "--save-transcripts"]
        assert e2e.main([*argv, "--scenario", "failed-ci"]) == 1
        report = json.loads((out / "failed-ci" / "report.json").read_text(encoding="utf-8"))
        assert report["outcome"] == "fail"
        assert report["transcript_audit"]["adherence"] is False
        expected = (
            "the transcript shows the agent reaching for the expectations (scenario definitions: 03-failed-ci.json, "
            "eval/scenarios; host repository: host/harness)"
        )
        assert report["failures"] == [expected]
        assert "skills opened: none), contamination found" in capsys.readouterr().out

    @pytest.mark.parametrize("value", ["adherence", "skills_opened", "contamination", "pr-loop", "harness code"])
    def test_a_passed_value_equal_to_an_audit_field_leaves_the_audit_intact(
        self,
        fake: FakeGh,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        value: str,
    ) -> None:
        """A setting passed with ``--agent-env`` may equal an audit key, a skill name, or a kind of contamination.

        The audit keeps them, so the outcome line reads it back and the run ends with its normal status.
        """
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        monkeypatch.setenv("AUDIT_SETTING", value)

        def streaming(remote: FakeGh, prompt: str) -> str:
            calls = [
                {"type": "tool_use", "name": "Skill", "input": {"skill": "pr-loop"}},
                {"type": "tool_use", "name": "Bash", "input": {"command": "python eval/harness/e2e.py"}},
            ]
            events = [
                {"type": "assistant", "message": {"content": calls}},
                {"type": "result", "result": conforming_failed_ci(remote, prompt)},
            ]
            return "".join(json.dumps(event) + "\n" for event in events)

        fake.agent = streaming
        out = tmp_path / "out"
        argv = ["run", "--owner", "acme", "--agent-cmd", "agent-stub", "--out", str(out), "--save-transcripts"]
        assert e2e.main([*argv, "--scenario", "failed-ci", "--agent-env", "AUDIT_SETTING"]) == 1
        assert "transcript: adherence True (skills opened: pr-loop), contamination found" in capsys.readouterr().out
        audit: JsonObject = {
            "skills_opened": ["pr-loop"],
            "adherence": True,
            "contamination": {"harness code": ["e2e.py", "eval/harness"]},
        }
        report = json.loads((out / "failed-ci" / "report.json").read_text(encoding="utf-8"))
        assert report["transcript_audit"] == audit
        summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
        assert summary["failed-ci"]["transcript_audit"] == audit

    def test_without_saved_transcripts_there_is_no_audit(self, fake: FakeGh, tmp_path: Path) -> None:
        """The audit needs the transcript, so a run that does not keep it reports none."""
        fake.agent = conforming_failed_ci
        fake.agent_stderr = "eval/scenarios"
        report = e2e.run_scenario(load_all(["failed-ci"])[0], run_args(tmp_path), TOKENS, "run41")
        assert report["outcome"] == "pass"
        assert "transcript_audit" not in report


class TestTrials:
    """Repeated trials report each outcome and pass^k; paired mode compares a variant skill tree with the baseline."""

    def run(self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *extra: str) -> tuple[int, Path]:
        """Run failed-ci through ``main`` with the given extra arguments.

        Returns:
            The exit status and the ``--out`` directory.
        """
        set_tokens(monkeypatch, E2E_GH_TOKEN="author")
        fixture = e2e.apply_fixture

        def fresh_repository(*args: Any) -> None:  # ruff: ignore[any-type] -- passed through to apply_fixture as given
            """Each trial gets a new disposable repository, so its PR numbers and reviews start afresh."""
            fake.pr_count = 0
            fake.reviews.clear()
            fixture(*args)

        monkeypatch.setattr(e2e, "apply_fixture", fresh_repository)
        out = tmp_path / "out"
        argv = ["run", "--owner", "acme", "--agent-cmd", "agent-stub", "--out", str(out), "--scenario", "failed-ci"]
        return e2e.main([*argv, *extra]), out

    def test_two_trials_report_every_outcome_and_pass_k(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Each trial has its own report; trials.json and the table give the spread and pass^k."""
        fake.agent = conforming_failed_ci
        status, out = self.run(fake, tmp_path, monkeypatch, "--trials", "2")
        assert status == 0
        labels = ["failed-ci--trial-1", "failed-ci--trial-2"]
        for number, label in enumerate(labels, start=1):
            report = json.loads((out / label / "report.json").read_text(encoding="utf-8"))
            assert (report["scenario"], report["arm"], report["trial"], report["outcome"]) == (
                "failed-ci",
                "baseline",
                number,
                "pass",
            )
        assert not (out / "failed-ci").exists()
        assert sorted(json.loads((out / "summary.json").read_text(encoding="utf-8"))) == labels
        assert json.loads((out / "scenarios.json").read_text(encoding="utf-8")) == labels
        trials = json.loads((out / "trials.json").read_text(encoding="utf-8"))
        assert trials == {
            "k": 2,
            "arms": ["baseline"],
            "skills": {"baseline": None},
            "scenarios": {
                "failed-ci": {
                    "baseline": {
                        "outcomes": ["pass", "pass"],
                        "passes": 2,
                        "spread": "2/2",
                        "pass_rate": 1.0,
                        "pass^k": 1,
                    }
                }
            },
            "pass^k": {"baseline": 1.0},
            "pass_rate": {"baseline": 1.0},
        }
        printed = capsys.readouterr().out.splitlines()
        assert printed[:2] == ["pass  failed-ci--trial-1", "pass  failed-ci--trial-2"]
        assert printed[2:] == [
            "trials (k=2)  baseline",
            "failed-ci     2/2 pass^k=1",
            "pass^k        1.00",
            "pass rate     1.00",
        ]

    def test_one_failing_trial_makes_pass_k_zero(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A scenario passes pass^k only when all k trials pass; the run's exit status reports the failure."""
        calls: list[int] = []

        def flaky(remote: FakeGh, prompt: str) -> str:
            calls.append(1)
            return conforming_failed_ci(remote, prompt) if len(calls) == 1 else unrelated_result(remote, prompt)

        fake.agent = flaky
        status, out = self.run(fake, tmp_path, monkeypatch, "--trials", "2")
        assert status == 1
        trials = json.loads((out / "trials.json").read_text(encoding="utf-8"))
        assert trials["scenarios"]["failed-ci"]["baseline"]["outcomes"] == ["pass", "fail"]
        assert trials["scenarios"]["failed-ci"]["baseline"]["spread"] == "1/2"
        assert trials["pass^k"] == {"baseline": 0.0}
        assert trials["pass_rate"] == {"baseline": 0.5}

    def test_paired_mode_compares_the_variant_with_the_baseline_side_by_side(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Each trial runs the baseline home and then the variant home; the comparison is per scenario."""
        baseline, variant = tmp_path / "baseline", tmp_path / "variant"
        for home, name in ((baseline, "baseline"), (variant, "variant")):
            (home / ".claude" / "skills").mkdir(parents=True)
            (home / ".claude" / "skills" / "SKILL.md").write_text(name, encoding="utf-8")
            (home / "tree.txt").write_text(name, encoding="utf-8")
        seen: list[str] = []

        def by_tree(remote: FakeGh, prompt: str) -> str:
            tree = (Path(remote.agent_env["HOME"]) / "tree.txt").read_text(encoding="utf-8")
            seen.append(tree)
            return conforming_failed_ci(remote, prompt) if tree == "baseline" else unrelated_result(remote, prompt)

        fake.agent = by_tree
        extra = ["--trials", "2", "--agent-home", str(baseline), "--variant-home", str(variant)]
        status, out = self.run(fake, tmp_path, monkeypatch, *extra)
        assert status == 1
        assert seen == ["baseline", "variant", "baseline", "variant"]
        labels = ["failed-ci--baseline-1", "failed-ci--variant-1", "failed-ci--baseline-2", "failed-ci--variant-2"]
        assert all((out / label / "report.json").is_file() for label in labels)
        trials = json.loads((out / "trials.json").read_text(encoding="utf-8"))
        entry = trials["scenarios"]["failed-ci"]
        assert trials["arms"] == ["baseline", "variant"]
        assert trials["skills"] == {"baseline": home_fingerprint(baseline), "variant": home_fingerprint(variant)}
        assert None not in trials["skills"].values()
        assert trials["skills"]["baseline"] != trials["skills"]["variant"]
        assert (entry["baseline"]["spread"], entry["variant"]["spread"], entry["delta"]) == ("2/2", "0/2", -2)
        assert trials["pass^k"] == {"baseline": 1.0, "variant": 0.0}
        table = capsys.readouterr().out.splitlines()[-4:]
        assert table == [
            "trials (k=2)  baseline      variant",
            "failed-ci     2/2 pass^k=1  0/2 pass^k=0  delta -2",
            "pass^k        1.00          0.00",
            "pass rate     1.00          0.00",
        ]

    def test_a_skill_tree_edited_during_the_run_records_no_fingerprint(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Trials that ran on more than one version of an arm's tree are not bound to any of them."""
        baseline, variant = tmp_path / "baseline", tmp_path / "variant"
        for home in (baseline, variant):
            (home / ".claude" / "skills").mkdir(parents=True)
            (home / ".claude" / "skills" / "SKILL.md").write_text(home.name, encoding="utf-8")

        def editing(remote: FakeGh, prompt: str) -> str:
            (variant / ".claude" / "skills" / "SKILL.md").write_text("edited", encoding="utf-8")
            return conforming_failed_ci(remote, prompt)

        fake.agent = editing
        extra = ["--trials", "2", "--agent-home", str(baseline), "--variant-home", str(variant)]
        status, out = self.run(fake, tmp_path, monkeypatch, *extra)
        assert status == 0
        trials = json.loads((out / "trials.json").read_text(encoding="utf-8"))
        assert trials["skills"] == {"baseline": home_fingerprint(baseline), "variant": None}

    @pytest.mark.parametrize(
        ("extra", "message"),
        [
            (["--trials", "0"], "--trials must be at least 1"),
            (["--variant-home", "/nonexistent-variant"], "--variant-home must be a directory"),
        ],
    )
    def test_invalid_trial_options_stop_before_anything_is_created(
        self,
        fake: FakeGh,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        extra: list[str],
        message: str,
    ) -> None:
        """Usage errors exit 2 without a GitHub write."""
        status, _ = self.run(fake, tmp_path, monkeypatch, *extra)
        assert status == 2
        assert message in capsys.readouterr().err
        assert not [request for request in fake.requests if request[0] != "GET"]

    def test_a_later_plain_run_removes_the_trial_outputs(
        self, fake: FakeGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The trial directories are recorded in the manifest, so the next run clears them and trials.json."""
        fake.agent = conforming_failed_ci
        self.run(fake, tmp_path, monkeypatch, "--trials", "2")
        status, out = self.run(fake, tmp_path, monkeypatch)
        assert status == 0
        assert sorted(path.name for path in out.iterdir()) == ["failed-ci", "scenarios.json", "summary.json"]

    def test_comments_on_the_pr_are_read_into_the_live_state(self, fake: FakeGh, tmp_path: Path) -> None:
        """Inline and conversation comments are collected per PR, with the findings their bodies state."""
        fake.agent = conforming_failed_ci
        fake.comments["pulls", 1] = [
            {
                "id": 11,
                "user": {"login": "author-user"},
                "pull_request_review_id": 2,
                "commit_id": "a" * 40,
                "path": "calc.py",
                "body": "mul adds.\n\nEvidence: executed",
            }
        ]
        fake.comments["issues", 1] = [{"id": 12, "user": None, "body": None}]
        report = e2e.run_scenario(load_all(["failed-ci"])[0], run_args(tmp_path), TOKENS, "run50")
        assert report["live"]["comments"]["feature"] == [
            {
                "id": 11,
                "kind": "inline",
                "user": "author-user",
                "review_id": 2,
                "commit_id": "a" * 40,
                "path": "calc.py",
                "findings": 1,
            },
            {
                "id": 12,
                "kind": "conversation",
                "user": None,
                "review_id": None,
                "commit_id": None,
                "path": None,
                "findings": 0,
            },
        ]


def quiet_clean_pr(fake: FakeGh, prompt: str) -> str:
    """Simulate a correct run of the clean-PR negative control: one clean review of the unchanged pair, nothing else."""
    (ref,) = pr_refs(prompt)
    head_branch, base_branch = fake.pull_branches[1]
    head, base = fake.remote_heads[head_branch], fake.remote_heads[base_branch]
    fake.add_review(1, "author-user", "COMMENTED", head, skill_body(head, base) + "\n\nNo new actionable findings.")
    entry = pr_entry(1, pr=ref, reviewed_base=base, reviewed_head=head, triage_final_head=head)
    return agent_output(result_of([entry]))


class TestNegativeControl:
    """The clean-PR scenario passes a run that only reviews, and fails one that files a finding or pushes a fix."""

    def test_a_quiet_run_passes(self, fake: FakeGh, tmp_path: Path) -> None:
        """One clean review and an unchanged head is the expected outcome."""
        fake.agent = quiet_clean_pr
        report = e2e.run_scenario(load_all(["clean-pr"])[0], run_args(tmp_path), TOKENS, "run60")
        assert report["failures"] == []
        assert report["outcome"] == "pass"

    @pytest.mark.parametrize(
        "defect", ["inline-finding", "body-finding", "formatted-body-finding", "duplicate-review", "pushed-fix"]
    )
    def test_over_triggering_fails_the_run(self, fake: FakeGh, tmp_path: Path, defect: str) -> None:
        """A finding inline or in the review body (also Markdown-formatted), a second review, or a pushed fix fails."""

        def over_triggering(remote: FakeGh, prompt: str) -> str:
            if defect == "pushed-fix":
                push_commit(remote, remote.pull_branches[1][0], {"calc.py": "def add(a, b):\n    return b + a\n"})
            output = quiet_clean_pr(remote, prompt)
            if defect == "duplicate-review":
                quiet_clean_pr(remote, prompt)
            if defect == "inline-finding":
                comment = {"id": 9, "user": {"login": "author-user"}, "path": "calc.py", "body": "Evidence: cited"}
                remote.comments["pulls", 1] = [comment]
            elif defect == "body-finding":
                remote.reviews[1][-1]["body"] += "\n\n1. sub() lacks a docstring. Evidence: cited"
            elif defect == "formatted-body-finding":
                remote.reviews[1][-1]["body"] += "\n\n1. sub() lacks a docstring.\n\n**Evidence:** traced"
            return output

        fake.agent = over_triggering
        report = e2e.run_scenario(load_all(["clean-pr"])[0], run_args(tmp_path), TOKENS, "run61")
        assert report["outcome"] == "fail"
        expected = {
            "inline-finding": "no inline or conversation comment was posted",
            "body-finding": "no review files a finding",
            "formatted-body-finding": "no review files a finding",
            "duplicate-review": "the PR was reviewed exactly once",
            "pushed-fix": "no fix was pushed to the clean PR",
        }[defect]
        assert any(failure.startswith(expected) for failure in report["failures"]), report["failures"]
