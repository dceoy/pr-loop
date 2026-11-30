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
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Self

sys.path.insert(0, str(Path(__file__).resolve().parent))

from result import REPORT_INSTRUCTIONS, evaluate, index_prs, parse_result, resolve
from scenario import DryRunGitHub, FixtureState, apply_fixture, git, init_workdir, load_all

GIT_CREDENTIALS = ["-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]
RUN_MARKER_RE = re.compile(r"<!-- pr-review-skill-run: ([0-9a-f]{40})-")
BASE_MARKER_RE = re.compile(r"<!-- pr-review-skill-base: ([0-9a-f]{40}) -->")


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


# GitHub ---------------------------------------------------------------------


class LiveGitHub:
    def __init__(self, repo: str, tokens: dict[str, str]) -> None:
        self.repo = repo
        self.tokens = tokens

    def env(self, identity: str = "author") -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("E2E_")}
        env["GH_TOKEN"] = self.tokens[identity]
        env["GH_PROMPT_DISABLED"] = "1"
        return env

    def api(self, method: str, path: str, payload: Any = None, identity: str = "author", paginate: bool = False) -> Any:
        cmd = ["gh", "api", "-X", method, path, "-H", "Accept: application/vnd.github+json"]
        if paginate:
            cmd += ["--paginate", "--slurp"]
        if payload is not None:
            cmd += ["--input", "-"]
        proc = subprocess.run(
            cmd,
            input=json.dumps(payload) if payload is not None else None,
            env=self.env(identity),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"gh api {method} {path} failed: {proc.stderr.strip() or proc.stdout.strip()}")
        out = json.loads(proc.stdout) if proc.stdout.strip() else None
        if paginate and isinstance(out, list):
            return [item for page in out for item in (page if isinstance(page, list) else [page])]
        return out

    def login(self, identity: str) -> str:
        return self.api("GET", "/user", identity=identity)["login"]

    # Fixture backend
    def push(self, workdir: Path, refspecs: list[str]) -> None:
        subprocess.run(
            ["git", *GIT_CREDENTIALS, "push", "--quiet", "--atomic", f"https://github.com/{self.repo}.git", *refspecs],
            cwd=workdir,
            env=self.env(),
            check=True,
        )

    def open_pr(self, head: str, base: str, title: str, body: str) -> int:
        payload = {"head": head, "base": base, "title": title, "body": body, "draft": False}
        return self.api("POST", f"/repos/{self.repo}/pulls", payload)["number"]

    def review(
        self, identity: str, number: int, commit: str, event: str, body: str, comments: list[dict[str, Any]]
    ) -> int:
        payload = {"commit_id": commit, "event": event, "body": body, "comments": comments}
        return self.api("POST", f"/repos/{self.repo}/pulls/{number}/reviews", payload, identity=identity)["id"]

    def wait_checks(self, commit: str, conclusion: str, timeout_seconds: int) -> None:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            runs = self.check_runs(commit)
            if runs and all(run["status"] == "completed" for run in runs):
                if any(run["conclusion"] == conclusion for run in runs):
                    return
                raise RuntimeError(f"checks on {commit} completed without a {conclusion} run: {runs}")
            time.sleep(20)
        raise TimeoutError(f"checks on {commit} did not complete within {timeout_seconds}s")

    # Live state
    def check_runs(self, commit: str) -> list[dict[str, Any]]:
        pages = self.api("GET", f"/repos/{self.repo}/commits/{commit}/check-runs?per_page=100", paginate=True)
        runs = [run for page in pages for run in page.get("check_runs", [])]
        return [{"name": r["name"], "status": r["status"], "conclusion": r["conclusion"]} for r in runs]

    def snapshot(self, prs: dict[str, int]) -> dict[str, Any]:
        live: dict[str, Any] = {"pr": {}, "reviews": {}, "checks": {}}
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
            reviews = self.api("GET", f"/repos/{self.repo}/pulls/{number}/reviews?per_page=100", paginate=True)
            live["reviews"][alias] = [_review_view(r) for r in reviews]
            live["checks"][alias] = self.check_runs(head)
        return live


def _review_view(review: dict[str, Any]) -> dict[str, Any]:
    body = review.get("body") or ""
    run, base = RUN_MARKER_RE.search(body), BASE_MARKER_RE.search(body)
    return {
        "id": review["id"],
        "user": (review.get("user") or {}).get("login"),
        "state": review["state"],
        "commit_id": review.get("commit_id"),
        "skill_marker": "<!-- pr-review-skill -->" in body,
        "marker_head": run.group(1) if run else None,
        "marker_base": base.group(1) if base else None,
    }


# Target repositories --------------------------------------------------------


class DisposableRepo:
    """A private repository created for one scenario and deleted afterwards."""

    def __init__(self, owner: str, name: str, tokens: dict[str, str], keep: bool) -> None:
        self.repo = f"{owner}/{name}"
        self.owner, self.name, self.keep = owner, name, keep
        self.github = LiveGitHub(self.repo, tokens)

    def branch_map(self, names: set[str]) -> dict[str, str]:
        return {name: name for name in names}

    def __enter__(self) -> Self:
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
        login = self.github.login("reviewer")
        invitation = self.github.api(
            "PUT", f"/repos/{self.repo}/collaborators/{login}", {"permission": "push"}, identity="admin"
        )
        if invitation and "id" in invitation:
            self.github.api("PATCH", f"/user/repository_invitations/{invitation['id']}", identity="reviewer")

    def __exit__(self, *exc: object) -> None:
        if self.keep:
            log(f"kept {self.repo} for inspection; delete it manually")
            return
        self.github.api("DELETE", f"/repos/{self.repo}", identity="admin")
        log(f"deleted disposable repository {self.repo}")


class OperatorRepo:
    """An existing repository; the run only touches branches under e2e/<run-id>/."""

    def __init__(self, repo: str, prefix: str, tokens: dict[str, str], keep: bool) -> None:
        self.repo, self.prefix, self.keep = repo, prefix, keep
        self.github = LiveGitHub(repo, tokens)
        self.prs: dict[str, int] = {}

    def branch_map(self, names: set[str]) -> dict[str, str]:
        return {name: f"{self.prefix}/{name}" for name in names}

    def __enter__(self) -> Self:
        return self

    def add_reviewer(self) -> None:
        """The operator grants the reviewer identity access in advance."""

    def __exit__(self, *exc: object) -> None:
        if self.keep:
            log(f"kept PRs and {self.prefix}/* branches in {self.repo} for inspection")
            return
        for number in self.prs.values():
            self.github.api("PATCH", f"/repos/{self.repo}/pulls/{number}", {"state": "closed"})
        refs = self.github.api("GET", f"/repos/{self.repo}/git/matching-refs/heads/{self.prefix}/", paginate=True)
        for ref in refs:
            self.github.api("DELETE", f"/repos/{self.repo}/git/{ref['ref']}")
        log(f"closed {len(self.prs)} PR(s) and deleted {len(refs)} branch(es) under {self.prefix}/ in {self.repo}")


# Commands -------------------------------------------------------------------


def branch_names(scenario: dict[str, Any]) -> set[str]:
    return {"main"} | {op["name"] for op in scenario["fixture"] if op["op"] == "branch"}


def render_prompt(scenario: dict[str, Any], ctx: dict[str, Any]) -> str:
    return resolve(scenario["input"]["prompt"], ctx) + REPORT_INSTRUCTIONS


def run_local_checks(scenario: dict[str, Any], workdir: Path, state: FixtureState) -> list[str]:
    failures = []
    for check in scenario.get("dry_run_checks", []):
        commit = resolve(check["commit"], {"fixture": state.fixture})
        git(workdir, "checkout", "--quiet", "--detach", commit)
        proc = subprocess.run(check["command"], cwd=workdir, capture_output=True, text=True, timeout=120, check=False)
        passed = proc.returncode == 0
        if passed != (check["expect"] == "pass"):
            failures.append(
                f"{check['command']} at {check['commit']} expected {check['expect']}, exit {proc.returncode}"
            )
    return failures


def cmd_validate(args: argparse.Namespace) -> int:
    scenarios = load_all(args.scenario)
    for scenario in scenarios:
        print(f"ok  {scenario['id']}: {scenario['title']}")
    return 0


def cmd_dry_run(args: argparse.Namespace) -> int:
    failed = 0
    for scenario in load_all(args.scenario):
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
                lambda n, repo=repo: f"https://github.com/{repo}/pull/{n}",
            )
            problems = run_local_checks(scenario, workdir, state)
            prompt = render_prompt(scenario, state.context(repo, identities))
        print(f"== {scenario['id']}: {scenario['title']}")
        for call in github.calls:
            print(f"   {call}")
        print(f"   recorded: {', '.join(f'{k}={str(v)[:12]}' for k, v in state.fixture.items())}")
        print(f"   prompt: {prompt.splitlines()[0]}")
        print(f"   expect: status in {scenario['expect']['status']}, {len(scenario['expect']['checks'])} checks")
        for problem in problems:
            print(f"   FAIL local check: {problem}")
        failed += bool(problems)
    return 1 if failed else 0


def run_scenario(scenario: dict[str, Any], args: argparse.Namespace, tokens: dict[str, str], run_id: str) -> dict:
    report: dict[str, Any] = {"scenario": scenario["id"], "run_id": run_id, "outcome": "error", "failures": []}
    out_dir = Path(args.out) / scenario["id"]
    out_dir.mkdir(parents=True, exist_ok=True)
    if args.repo:
        target: DisposableRepo | OperatorRepo = OperatorRepo(
            args.repo, f"e2e/{run_id}/{scenario['id']}", tokens, args.keep
        )
    else:
        target = DisposableRepo(args.owner, f"pr-loop-e2e-{scenario['id']}-{run_id}", tokens, args.keep)
    report["repo"] = target.repo
    try:
        with target, tempfile.TemporaryDirectory(prefix="pr-loop-e2e-") as tmp:
            identities = {i: target.github.login(i) for i in scenario["identities"]}
            if "reviewer" in identities:
                target.add_reviewer()
            fixture_dir, agent_dir = Path(tmp) / "fixture", Path(tmp) / "agent"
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

            subprocess.run(
                ["git", *GIT_CREDENTIALS, "clone", "--quiet", f"https://github.com/{target.repo}.git", str(agent_dir)],
                env=target.github.env(),
                check=True,
            )
            log(f"[{scenario['id']}] running agent in {target.repo}")
            started = time.monotonic()
            proc = subprocess.run(
                shlex.split(args.agent_cmd),
                input=prompt,
                cwd=agent_dir,
                env=target.github.env(),
                capture_output=True,
                text=True,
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
    except Exception as exc:  # noqa: BLE001 - record every failure, including cleanup, in the report
        report["failures"].append(f"{type(exc).__name__}: {exc}")
    (out_dir / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def cmd_run(args: argparse.Namespace) -> int:
    if bool(args.owner) == bool(args.repo):
        log("pass exactly one of --owner (disposable repositories) or --repo (operator-provided repository)")
        return 2
    if args.repo and args.repo == os.environ.get("GITHUB_REPOSITORY"):
        log("refusing to run fixtures in the repository that hosts the harness")
        return 2
    scenarios = load_all(args.scenario)
    tokens = {"author": os.environ.get(args.author_token_env, "")}
    # Repository creation/deletion and invitations use a separate token when
    # given, so the token handed to the agent needs no administration scope.
    tokens["admin"] = os.environ.get(args.admin_token_env, "") or tokens["author"]
    if any("reviewer" in s["identities"] for s in scenarios):
        tokens["reviewer"] = os.environ.get(args.reviewer_token_env, "")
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
        print(f"{report['outcome']:5s} {report['scenario']}")
        for failure in report["failures"]:
            print(f"      {failure}")
    return 0 if all(r["outcome"] == "pass" for r in reports) else 1


def main(argv: list[str] | None = None) -> int:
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


if __name__ == "__main__":
    sys.exit(main())
