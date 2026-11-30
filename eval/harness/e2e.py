#!/usr/bin/env python3
"""End-to-end scenario evaluation for pr-loop.

Subcommands:
  validate  statically check every scenario definition (no git, no network)
  dry-run   build each fixture in a local scratch repository, run its local
            checks, and print the GitHub calls a live run would make; nothing
            is written to GitHub
  run       apply fixtures on GitHub, invoke the agent with pr-loop, and assert
            the reported Result and the live PR state

Live runs target either a disposable repository created and deleted per
scenario (--owner) or an operator-provided repository (--repo), where all
branches live under e2e/<run-id>/ and are closed/deleted afterwards.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shlex
import sys
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Self, cast

sys.path.insert(0, str(Path(__file__).resolve().parent))

from result import REPORT_INSTRUCTIONS, JsonObject, JsonValue, evaluate, index_prs, parse_result, resolve
from scenario import (
    DryRunGitHub,
    FixtureState,
    apply_fixture,
    git,
    init_workdir,
    load_all,
    run_process,
)

if TYPE_CHECKING:
    from types import TracebackType

GIT_CREDENTIALS = ["-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]
RUN_MARKER_RE = re.compile(r"<!-- pr-review-skill-run: ([0-9a-f]{40})-")
BASE_MARKER_RE = re.compile(r"<!-- pr-review-skill-base: ([0-9a-f]{40}) -->")
CHECK_POLL_SECONDS = 20
LOCAL_CHECK_TIMEOUT_SECONDS = 120
SHORT_SHA = 12


def log(message: str) -> None:
    """Write a progress line to standard error."""
    sys.stderr.write(f"{message}\n")
    sys.stderr.flush()


def emit(message: str) -> None:
    """Write a result line to standard output."""
    sys.stdout.write(f"{message}\n")


# GitHub ---------------------------------------------------------------------


class LiveGitHub:
    """The GitHub REST API and git remote of one repository, reached through gh and git."""

    def __init__(self, repo: str, tokens: dict[str, str]) -> None:
        """Bind the repository and the token of each identity."""
        self.repo = repo
        self.tokens = tokens

    def env(self, identity: str = "author") -> dict[str, str]:
        """Return the child-process environment authenticated as an identity.

        Args:
            identity: ``author``, ``reviewer``, or ``admin``.

        Returns:
            The environment without any ``E2E_*`` variable and with ``GH_TOKEN`` set.
        """
        env = {k: v for k, v in os.environ.items() if not k.startswith("E2E_")}
        env["GH_TOKEN"] = self.tokens[identity]
        env["GH_PROMPT_DISABLED"] = "1"
        return env

    def _call(self, method: str, path: str, payload: JsonValue, identity: str, *, paginate: bool) -> JsonValue:
        cmd = ["gh", "api", "-X", method, path, "-H", "Accept: application/vnd.github+json"]
        if paginate:
            cmd += ["--paginate", "--slurp"]
        if payload is not None:
            cmd += ["--input", "-"]
        proc = run_process(
            cmd,
            input_text=json.dumps(payload) if payload is not None else None,
            env=self.env(identity),
            check=False,
        )
        if proc.returncode != 0:
            msg = f"gh api {method} {path} failed: {proc.stderr.strip() or proc.stdout.strip()}"
            raise RuntimeError(msg)
        return json.loads(proc.stdout) if proc.stdout.strip() else None

    def api(self, method: str, path: str, payload: JsonValue = None, identity: str = "author") -> JsonObject:
        """Call one REST endpoint.

        Args:
            method: HTTP method.
            path: Endpoint path.
            payload: JSON request body.
            identity: Whose token to use.

        Returns:
            The decoded JSON object; empty when the response has no body.
        """
        return cast("JsonObject", self._call(method, path, payload, identity, paginate=False) or {})

    def api_pages(self, method: str, path: str, identity: str = "author") -> list[JsonObject]:
        """Call a paginated endpoint and flatten its pages.

        Args:
            method: HTTP method.
            path: Endpoint path.
            identity: Whose token to use.

        Returns:
            The items of every page; a page that is an object counts as one item.
        """
        pages = cast("list[JsonValue]", self._call(method, path, None, identity, paginate=True) or [])
        return [
            cast("JsonObject", item)
            for page in pages
            for item in (cast("list[JsonValue]", page) if isinstance(page, list) else [page])
        ]

    def login(self, identity: str) -> str:
        """Return the account login behind an identity.

        Returns:
            The login.
        """
        return self.api("GET", "/user", identity=identity)["login"]

    # Fixture backend
    def push(self, workdir: Path, refspecs: list[str]) -> None:
        """Push refspecs from the scratch repository to the target repository."""
        run_process(
            ["git", *GIT_CREDENTIALS, "push", "--quiet", "--atomic", f"https://github.com/{self.repo}.git", *refspecs],
            cwd=workdir,
            env=self.env(),
            capture=False,
        )

    def open_pr(self, head: str, base: str, title: str, body: str) -> int:
        """Open a non-draft pull request as the author.

        Returns:
            The pull request number.
        """
        payload = {"head": head, "base": base, "title": title, "body": body, "draft": False}
        return self.api("POST", f"/repos/{self.repo}/pulls", payload)["number"]

    def review(
        self,
        identity: str,
        number: int,
        commit: str,
        event: str,
        body: str,
        comments: list[JsonObject],
    ) -> int:
        """Submit a pull request review.

        Returns:
            The review ID.
        """
        payload = {"commit_id": commit, "event": event, "body": body, "comments": comments}
        return self.api("POST", f"/repos/{self.repo}/pulls/{number}/reviews", payload, identity=identity)["id"]

    def wait_checks(self, commit: str, conclusion: str, timeout_seconds: int) -> None:
        """Wait until all check runs on a commit complete, one of them with the given conclusion.

        Args:
            commit: The commit SHA.
            conclusion: The conclusion at least one run must have.
            timeout_seconds: How long to wait.

        Raises:
            RuntimeError: If every run completed and none has the conclusion.
            TimeoutError: If the runs did not complete in time.
        """
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            runs = self.check_runs(commit)
            if runs and all(run["status"] == "completed" for run in runs):
                if any(run["conclusion"] == conclusion for run in runs):
                    return
                msg = f"checks on {commit} completed without a {conclusion} run: {runs}"
                raise RuntimeError(msg)
            time.sleep(CHECK_POLL_SECONDS)
        msg = f"checks on {commit} did not complete within {timeout_seconds}s"
        raise TimeoutError(msg)

    # Live state
    def check_runs(self, commit: str) -> list[JsonObject]:
        """Return the name, status, and conclusion of every check run on a commit.

        Returns:
            One summary object per run.
        """
        pages = self.api_pages("GET", f"/repos/{self.repo}/commits/{commit}/check-runs?per_page=100")
        runs = [run for page in pages for run in page.get("check_runs", [])]
        return [{"name": r["name"], "status": r["status"], "conclusion": r["conclusion"]} for r in runs]

    def snapshot(self, prs: dict[str, int]) -> JsonObject:
        """Read the live PR, review, and check state of each fixture PR.

        Args:
            prs: PR numbers by fixture alias.

        Returns:
            ``pr``, ``reviews``, and ``checks`` mappings keyed by alias.
        """
        live: JsonObject = {"pr": {}, "reviews": {}, "checks": {}}
        for alias, number in prs.items():
            pr = self.api("GET", f"/repos/{self.repo}/pulls/{number}")
            head, base = pr["head"]["sha"], pr["base"]["sha"]
            compare = self.api("GET", f"/repos/{self.repo}/compare/{base}...{head}")
            live["pr"][alias] = {
                "number": number,
                "head": head,
                "base": base,
                "base_ref": pr["base"]["ref"],
                "state": pr["state"],
                "merged": pr.get("merged", False),
                "behind_by": compare["behind_by"],
            }
            reviews = self.api_pages("GET", f"/repos/{self.repo}/pulls/{number}/reviews?per_page=100")
            live["reviews"][alias] = [review_view(r) for r in reviews]
            live["checks"][alias] = self.check_runs(head)
        return live


def review_view(review: JsonObject) -> JsonObject:
    """Reduce a REST review object to the fields the expectations assert on, with its skill markers parsed.

    Returns:
        The review view.
    """
    body = review.get("body") or ""
    run, base = RUN_MARKER_RE.search(body), BASE_MARKER_RE.search(body)
    return {
        "id": review["id"],
        "user": cast("JsonObject", review.get("user") or {}).get("login"),
        "state": review["state"],
        "commit_id": review.get("commit_id"),
        "skill_marker": "<!-- pr-review-skill -->" in body,
        "marker_head": run.group(1) if run else None,
        "marker_base": base.group(1) if base else None,
    }


# Target repositories --------------------------------------------------------


class DisposableRepo:
    """A private repository created for one scenario and deleted afterwards."""

    def __init__(self, owner: str, name: str, tokens: dict[str, str], *, keep: bool) -> None:
        """Name the repository to create under the owner."""
        self.repo = f"{owner}/{name}"
        self.owner, self.name, self.keep = owner, name, keep
        self.github = LiveGitHub(self.repo, tokens)

    @staticmethod
    def branch_map(names: set[str]) -> dict[str, str]:
        """Map fixture branch names to real branch names.

        Returns:
            The names unchanged, since the repository is dedicated to one scenario.
        """
        return {name: name for name in names}

    def __enter__(self) -> Self:
        """Create the repository.

        Returns:
            This target.
        """
        payload = {
            "name": self.name,
            "private": True,
            "auto_init": False,
            "has_issues": False,
            "has_wiki": False,
            "description": "Disposable pr-loop E2E fixture; deleted after the run",
        }
        path = (
            "/user/repos" if self.github.login("admin").lower() == self.owner.lower() else f"/orgs/{self.owner}/repos"
        )
        self.github.api("POST", path, payload, identity="admin")
        log(f"created disposable repository {self.repo}")
        return self

    def add_reviewer(self) -> None:
        """Invite the reviewer identity as a collaborator and accept the invitation."""
        login = self.github.login("reviewer")
        invitation = self.github.api(
            "PUT", f"/repos/{self.repo}/collaborators/{login}", {"permission": "push"}, identity="admin"
        )
        if "id" in invitation:
            self.github.api("PATCH", f"/user/repository_invitations/{invitation['id']}", identity="reviewer")

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Delete the repository unless it is kept for inspection."""
        if self.keep:
            log(f"kept {self.repo} for inspection; delete it manually")
            return
        self.github.api("DELETE", f"/repos/{self.repo}", identity="admin")
        log(f"deleted disposable repository {self.repo}")


class OperatorRepo:
    """An existing repository; the run only touches branches under e2e/<run-id>/."""

    def __init__(self, repo: str, prefix: str, tokens: dict[str, str], *, keep: bool) -> None:
        """Bind the repository and the branch prefix reserved for this run."""
        self.repo, self.prefix, self.keep = repo, prefix, keep
        self.github = LiveGitHub(repo, tokens)
        self.prs: dict[str, int] = {}

    def branch_map(self, names: set[str]) -> dict[str, str]:
        """Map fixture branch names to branches under the run prefix.

        Returns:
            The prefixed branch name for each fixture branch.
        """
        return {name: f"{self.prefix}/{name}" for name in names}

    def __enter__(self) -> Self:
        """Enter without creating anything; the repository already exists.

        Returns:
            This target.
        """
        return self

    def add_reviewer(self) -> None:
        """The operator grants the reviewer identity access in advance."""

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the fixture PRs and delete the run's branches unless they are kept."""
        if self.keep:
            log(f"kept PRs and {self.prefix}/* branches in {self.repo} for inspection")
            return
        for number in self.prs.values():
            self.github.api("PATCH", f"/repos/{self.repo}/pulls/{number}", {"state": "closed"})
        refs = self.github.api_pages("GET", f"/repos/{self.repo}/git/matching-refs/heads/{self.prefix}/")
        for ref in refs:
            self.github.api("DELETE", f"/repos/{self.repo}/git/{ref['ref']}")
        log(f"closed {len(self.prs)} PR(s) and deleted {len(refs)} branch(es) under {self.prefix}/ in {self.repo}")


Target = DisposableRepo | OperatorRepo


# Commands -------------------------------------------------------------------


def branch_names(scenario: JsonObject) -> set[str]:
    """Return every branch a scenario's fixture creates, including ``main``.

    Returns:
        The branch names.
    """
    return {"main"} | {op["name"] for op in scenario["fixture"] if op["op"] == "branch"}


def render_prompt(scenario: JsonObject, ctx: JsonObject) -> str:
    """Return the agent prompt with references resolved and the report instructions appended.

    Returns:
        The prompt text.
    """
    return resolve(scenario["input"]["prompt"], ctx) + REPORT_INSTRUCTIONS


def run_local_checks(scenario: JsonObject, workdir: Path, state: FixtureState) -> list[str]:
    """Run the scenario's local checks at the recorded commits.

    Returns:
        One message per check whose outcome differs from the expectation.
    """
    failures: list[str] = []
    for check in scenario.get("dry_run_checks", []):
        commit = resolve(check["commit"], {"fixture": state.fixture})
        git(workdir, "checkout", "--quiet", "--detach", commit)
        proc = run_process(check["command"], cwd=workdir, timeout=LOCAL_CHECK_TIMEOUT_SECONDS, check=False)
        passed = proc.returncode == 0
        if passed != (check["expect"] == "pass"):
            failures.append(
                f"{check['command']} at {check['commit']} expected {check['expect']}, exit {proc.returncode}"
            )
    return failures


def cmd_validate(args: argparse.Namespace) -> int:
    """Statically validate scenarios.

    Returns:
        Always 0; validation failures raise.
    """
    for scenario in load_all(args.scenario):
        emit(f"ok  {scenario['id']}: {scenario['title']}")
    return 0


def _dry_run_one(scenario: JsonObject) -> list[str]:
    """Build one fixture locally and print what a live run would do.

    Returns:
        The local-check failures.
    """
    with tempfile.TemporaryDirectory(prefix=f"pr-loop-e2e-{scenario['id']}-") as tmp:
        workdir = Path(tmp)
        state = FixtureState(branches={n: n for n in branch_names(scenario)})
        init_workdir(workdir, state.branches["main"])
        github = DryRunGitHub()
        identities = {i: f"<{i}>" for i in scenario["identities"]}
        repo = "OWNER/DISPOSABLE-REPO"
        apply_fixture(
            scenario,
            workdir,
            github,
            state,
            repo,
            identities,
            lambda n: f"https://github.com/{repo}/pull/{n}",
        )
        problems = run_local_checks(scenario, workdir, state)
        prompt = render_prompt(scenario, state.context(repo, identities))
    emit(f"== {scenario['id']}: {scenario['title']}")
    for call in github.calls:
        emit(f"   {call}")
    emit(f"   recorded: {', '.join(f'{k}={str(v)[:SHORT_SHA]}' for k, v in state.fixture.items())}")
    emit(f"   prompt: {prompt.splitlines()[0]}")
    emit(f"   expect: status in {scenario['expect']['status']}, {len(scenario['expect']['checks'])} checks")
    for problem in problems:
        emit(f"   FAIL local check: {problem}")
    return problems


def cmd_dry_run(args: argparse.Namespace) -> int:
    """Build every fixture locally and print the GitHub calls a live run would make.

    Returns:
        1 when any local check failed, otherwise 0.
    """
    failed = sum(bool(_dry_run_one(scenario)) for scenario in load_all(args.scenario))
    return 1 if failed else 0


def _make_target(scenario: JsonObject, args: argparse.Namespace, tokens: dict[str, str], run_id: str) -> Target:
    if args.repo:
        return OperatorRepo(args.repo, f"e2e/{run_id}/{scenario['id']}", tokens, keep=args.keep)
    return DisposableRepo(args.owner, f"pr-loop-e2e-{scenario['id']}-{run_id}", tokens, keep=args.keep)


def _execute(scenario: JsonObject, args: argparse.Namespace, target: Target, tmp: Path, report: JsonObject) -> None:
    """Apply the fixture, run the agent against it, and evaluate the live state into the report."""
    out_dir = Path(args.out) / scenario["id"]
    identities = {i: target.github.login(i) for i in scenario["identities"]}
    if "reviewer" in identities:
        target.add_reviewer()
    fixture_dir, agent_dir = tmp / "fixture", tmp / "agent"
    fixture_dir.mkdir()
    state = FixtureState(branches=target.branch_map(branch_names(scenario)))
    init_workdir(fixture_dir, state.branches["main"])
    if isinstance(target, OperatorRepo):
        target.prs = state.prs  # filled in as PRs are opened, so cleanup sees partial fixtures
    apply_fixture(
        scenario,
        fixture_dir,
        target.github,
        state,
        target.repo,
        identities,
        lambda n: f"https://github.com/{target.repo}/pull/{n}",
    )
    report.update(fixture=state.fixture, prs=state.prs)
    ctx = state.context(target.repo, identities)
    prompt = render_prompt(scenario, ctx)
    (out_dir / "prompt.txt").write_text(prompt, encoding="utf-8")

    run_process(
        ["git", *GIT_CREDENTIALS, "clone", "--quiet", f"https://github.com/{target.repo}.git", str(agent_dir)],
        env=target.github.env(),
        capture=False,
    )
    log(f"[{scenario['id']}] running agent in {target.repo}")
    started = time.monotonic()
    proc = run_process(
        shlex.split(args.agent_cmd),
        input_text=prompt,
        cwd=agent_dir,
        env=target.github.env(),
        timeout=args.agent_timeout,
        check=False,
    )
    report["agent_seconds"] = round(time.monotonic() - started)
    report["agent_exit"] = proc.returncode
    (out_dir / "agent-output.txt").write_text(proc.stdout, encoding="utf-8")
    (out_dir / "agent-stderr.txt").write_text(proc.stderr, encoding="utf-8")

    live = target.github.snapshot(state.prs)
    report["live"] = live
    result = parse_result(proc.stdout)
    report["result"] = result
    context = {**ctx, "result": index_prs(result, state.prs), "live": live}
    report["failures"] = evaluate(scenario["expect"], context)
    report["outcome"] = "fail" if report["failures"] else "pass"


def run_scenario(scenario: JsonObject, args: argparse.Namespace, tokens: dict[str, str], run_id: str) -> JsonObject:
    """Run one scenario live and write its report.

    Args:
        scenario: The scenario definition.
        args: Parsed ``run`` arguments.
        tokens: GitHub tokens by identity.
        run_id: Unique ID of this run.

    Returns:
        The report, also written to ``<out>/<scenario id>/report.json``.
    """
    report: JsonObject = {"scenario": scenario["id"], "run_id": run_id, "outcome": "error", "failures": []}
    out_dir = Path(args.out) / scenario["id"]
    out_dir.mkdir(parents=True, exist_ok=True)
    target = _make_target(scenario, args, tokens, run_id)
    report["repo"] = target.repo
    try:
        with target, tempfile.TemporaryDirectory(prefix="pr-loop-e2e-") as tmp:
            _execute(scenario, args, target, Path(tmp), report)
    except Exception as exc:  # ruff: ignore[blind-except]
        # Record every failure, including cleanup, in the report instead of aborting the run.
        report["failures"].append(f"{type(exc).__name__}: {exc}")
    (out_dir / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def _collect_tokens(args: argparse.Namespace, scenarios: list[JsonObject]) -> dict[str, str]:
    tokens = {"author": os.environ.get(args.author_token_env, "")}
    # Repository creation/deletion and invitations use a separate token when
    # given, so the token handed to the agent needs no administration scope.
    tokens["admin"] = os.environ.get(args.admin_token_env, "") or tokens["author"]
    if any("reviewer" in s["identities"] for s in scenarios):
        tokens["reviewer"] = os.environ.get(args.reviewer_token_env, "")
    return tokens


def cmd_run(args: argparse.Namespace) -> int:
    """Run scenarios live and print one outcome line per scenario.

    Returns:
        0 when every scenario passed, 1 when any failed, 2 for invalid usage.
    """
    if bool(args.owner) == bool(args.repo):
        log("pass exactly one of --owner (disposable repositories) or --repo (operator-provided repository)")
        return 2
    if args.repo and args.repo == os.environ.get("GITHUB_REPOSITORY"):
        log("refusing to run fixtures in the repository that hosts the harness")
        return 2
    scenarios = load_all(args.scenario)
    tokens = _collect_tokens(args, scenarios)
    missing = [
        env
        for env, key in ((args.author_token_env, "author"), (args.reviewer_token_env, "reviewer"))
        if key in tokens and not tokens[key]
    ]
    if missing:
        log(f"missing token environment variable(s): {', '.join(missing)}")
        return 2
    run_id = f"{time.strftime('%Y%m%d%H%M%S', time.gmtime())}-{secrets.token_hex(3)}"
    reports = [run_scenario(s, args, tokens, run_id) for s in scenarios]
    summary = {r["scenario"]: {"outcome": r["outcome"], "failures": r["failures"]} for r in reports}
    (Path(args.out) / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    for report in reports:
        emit(f"{report['outcome']:5s} {report['scenario']}")
        for failure in report["failures"]:
            emit(f"      {failure}")
    return 0 if all(r["outcome"] == "pass" for r in reports) else 1


def main(argv: list[str] | None = None) -> int:
    """Parse the command line and run the chosen subcommand.

    Args:
        argv: Arguments without the program name; defaults to ``sys.argv``.

    Returns:
        The process exit status.
    """
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name, func in (("validate", cmd_validate), ("dry-run", cmd_dry_run), ("run", cmd_run)):
        p = sub.add_parser(name)
        p.set_defaults(func=func)
        p.add_argument("--scenario", action="append", help="scenario id (repeatable; default: all)")
        if name == "run":
            p.add_argument("--owner", help="user or organization that receives one disposable repo per scenario")
            p.add_argument("--repo", help="existing OWNER/NAME to use instead of disposable repositories")
            p.add_argument("--agent-cmd", required=True, help="agent command; the prompt is passed on stdin")
            p.add_argument("--agent-timeout", type=int, default=3600, help="seconds per scenario (default 3600)")
            p.add_argument("--author-token-env", default="E2E_GH_TOKEN")
            p.add_argument("--reviewer-token-env", default="E2E_REVIEWER_TOKEN")
            p.add_argument(
                "--admin-token-env", default="E2E_ADMIN_TOKEN", help="optional; defaults to the author token"
            )
            p.add_argument("--out", default="e2e-results", help="directory for prompts, transcripts, and reports")
            p.add_argument("--keep", action="store_true", help="keep repositories/branches for debugging")
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":  # pragma: no cover - process entry point; main() is tested directly
    sys.exit(main())
