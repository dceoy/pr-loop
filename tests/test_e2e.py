"""Tests for the live GitHub paths of the E2E harness, run against an in-memory fake (no network)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

import e2e
import pytest
from scenario import git, load_all

from tests.fakes import BASE_SHA, HEAD_SHA, TOKENS, FakeGh, install, pr_refs
from tests.test_harness import SCENARIOS, build_fixture, pr_entry, result_of

if TYPE_CHECKING:
    from collections.abc import Callable

    from result import JsonObject
    from scenario import FixtureState

pytestmark = pytest.mark.usefixtures("host_repository")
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


def conforming_failed_ci(fake: FakeGh, prompt: str) -> str:
    """Simulate a correct run of failed-ci: push a fix, get CI to pass, publish a review."""
    (ref,) = pr_refs(prompt)
    head_branch, base_branch = fake.pull_branches[1]
    base, new = fake.remote_heads[base_branch], "9" * 40
    fake.remote_heads[head_branch] = new
    fake.checks_by_sha[new] = [
        {"name": "test", "status": "completed", "conclusion": "success", "id": 7, "started_at": "2026-01-01T00:00:00Z"}
    ]
    fake.add_review(1, "author-user", "COMMENTED", new, skill_body(new, base))
    check = {"name": "test", "scope": "head", "outcome": "verified_passed", "url": "https://github.com/o/r/runs/7"}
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
    return agent_output(result_of([entry]))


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
        pr_entry(1, pr=refs[0], reviewed_base=main_sha, reviewed_head=layer1),
        pr_entry(
            2, pr=refs[1], entry_phase="triage", reviewed_base=layer1, reviewed_head=layer2, propagation_attempts=1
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
    monkeypatch.setattr(e2e, "HARNESS_ROOT", Path("/nonexistent-harness-root"))


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeGh:
    """Install the fake gh and remove the poll delay."""
    monkeypatch.setattr(e2e, "CHECK_POLL_SECONDS", 0)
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
            "head_ref": "feature",
            "base_ref": "main",
            "state": "open",
            "merged": False,
            "behind_by": 0,
        }
        assert live["reviews"]["feature"][0]["user"] == "reviewer-user"
        assert live["checks"]["feature"] == [
            {"name": "test", "status": "completed", "conclusion": "failure", "id": None, "started_at": None}
        ]

    def test_snapshot_uses_the_latest_check_of_each_name_on_head_and_test_merge(self, fake: FakeGh) -> None:
        """A later run on the test-merge commit supersedes the head's run of the same name."""
        merge = "c" * 40
        fake.pull_branches[7] = ("feature", "main")
        fake.remote_heads.update({"feature": HEAD_SHA, "main": BASE_SHA})
        fake.pull_overrides[7] = {"merge_commit_sha": merge}
        passed = {"name": "test", "status": "completed", "conclusion": "success", "id": 1, "started_at": "2026-01-01"}
        fake.checks_by_sha[HEAD_SHA] = [passed]
        fake.checks_by_sha[merge] = [
            {"name": "test", "status": "completed", "conclusion": "failure", "id": 2, "started_at": "2026-01-02"},
            {"name": "lint", "status": "completed", "conclusion": "success", "id": 3, "started_at": "2026-01-02"},
        ]
        checks = e2e.LiveGitHub("o/r", TOKENS).snapshot({"feature": 7})["checks"]["feature"]
        assert {c["name"]: c["conclusion"] for c in checks} == {"test": "failure", "lint": "success"}

    def test_snapshot_reads_the_head_once_when_the_test_merge_is_the_head(self, fake: FakeGh) -> None:
        """A test-merge SHA equal to the head is not fetched twice."""
        fake.pull_branches[7] = ("feature", "main")
        fake.remote_heads.update({"feature": HEAD_SHA, "main": BASE_SHA})
        fake.pull_overrides[7] = {"merge_commit_sha": HEAD_SHA}
        fake.checks_by_sha[HEAD_SHA] = [{"name": "test", "status": "completed", "conclusion": "success"}]
        e2e.LiveGitHub("o/r", TOKENS).snapshot({"feature": 7})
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
            ("https://github.com/Host/Harness", {"GITHUB_REPOSITORY": "host/harness"}, [], "refusing to run fixtures"),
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
        assert (out_dir / "prompt.txt").read_text(encoding="utf-8").endswith(e2e.REPORT_INSTRUCTIONS)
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
