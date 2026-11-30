"""Load scenario definitions and apply their fixtures.

A fixture is an ordered list of operations. Git operations always run for real
in a local scratch repository; GitHub operations go through a backend, which is
either the live GitHub API or a dry-run recorder that only logs the calls.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from result import OPS, resolve

SCENARIO_DIR = Path(__file__).resolve().parent.parent / "scenarios"
IDENTITIES = ("author", "reviewer")
REVIEW_EVENTS = ("COMMENT", "REQUEST_CHANGES", "APPROVE")
OP_FIELDS = {
    "commit": {"branch", "files", "message", "record"},
    "branch": {"name", "from"},
    "push": {"branches"},
    "open_pr": {"alias", "head", "base", "title", "body"},
    "review": {"pr", "identity", "event", "commit", "body", "comments", "record"},
    "wait_checks": {"pr", "commit", "conclusion", "timeout_seconds"},
}
REQUIRED_OP_FIELDS = {
    "commit": {"branch", "files", "message", "record"},
    "branch": {"name", "from"},
    "push": {"branches"},
    "open_pr": {"alias", "head", "base", "title"},
    "review": {"pr", "identity", "event", "commit", "body"},
    "wait_checks": {"pr", "commit", "conclusion"},
}
_REF_NAME_RE = re.compile(r"\$\{?([a-z_]+(?:\.[A-Za-z0-9_]+)*)\}?")


class GitHub(Protocol):
    def open_pr(self, head: str, base: str, title: str, body: str) -> int: ...

    def review(
        self, identity: str, number: int, commit: str, event: str, body: str, comments: list[dict[str, Any]]
    ) -> int: ...

    def wait_checks(self, commit: str, conclusion: str, timeout_seconds: int) -> None: ...

    def push(self, workdir: Path, refspecs: list[str]) -> None: ...


@dataclass
class FixtureState:
    """Values recorded while applying a fixture, referenced as $fixture.* and ${pr_url.*}."""

    branches: dict[str, str]
    fixture: dict[str, Any] = field(default_factory=dict)
    prs: dict[str, int] = field(default_factory=dict)
    pr_url: dict[str, str] = field(default_factory=dict)

    def context(self, repo: str, identities: dict[str, str]) -> dict[str, Any]:
        return {
            "repo": repo,
            "fixture": self.fixture,
            "branch": self.branches,
            "pr_number": self.prs,
            "pr_url": self.pr_url,
            "identity": identities,
        }


def load(path: Path) -> dict[str, Any]:
    scenario = json.loads(path.read_text(encoding="utf-8"))
    problems = validate(scenario)
    if problems:
        raise ValueError(f"{path.name}: " + "; ".join(problems))
    return scenario


def load_all(selected: list[str] | None = None) -> list[dict[str, Any]]:
    scenarios = [load(path) for path in sorted(SCENARIO_DIR.glob("*.json"))]
    if selected:
        unknown = set(selected) - {s["id"] for s in scenarios}
        if unknown:
            raise ValueError(f"unknown scenario(s): {', '.join(sorted(unknown))}")
        scenarios = [s for s in scenarios if s["id"] in selected]
    return scenarios


def validate(scenario: dict[str, Any]) -> list[str]:
    """Statically check a scenario: shape, op fields, and that every reference resolves."""
    problems: list[str] = []
    for key in ("id", "title", "contract", "identities", "fixture", "input", "expect"):
        if key not in scenario:
            problems.append(f"missing {key}")
    if problems:
        return problems
    if not set(scenario["identities"]) <= set(IDENTITIES) or "author" not in scenario["identities"]:
        problems.append(f"identities must include author and be within {IDENTITIES}")

    branches = {"main"}
    records: set[str] = set()
    aliases: set[str] = set()
    pushed: set[str] = set()
    for index, op in enumerate(scenario["fixture"]):
        where = f"fixture[{index}]"
        kind = op.get("op")
        if kind not in OP_FIELDS:
            problems.append(f"{where}: unknown op {kind!r}")
            continue
        keys = set(op) - {"op"}
        if not REQUIRED_OP_FIELDS[kind] <= keys or not keys <= OP_FIELDS[kind]:
            problems.append(
                f"{where}: {kind} needs {sorted(REQUIRED_OP_FIELDS[kind])}, allows {sorted(OP_FIELDS[kind])}"
            )
            continue
        for ref in _refs(op):
            if ref.startswith("fixture.") and ref.split(".")[1] not in records:
                problems.append(f"{where}: ${ref} is used before it is recorded")
        if kind == "commit":
            if op["branch"] not in branches:
                problems.append(f"{where}: unknown branch {op['branch']!r}")
            records.add(op["record"])
        elif kind == "branch":
            if op["from"] not in branches:
                problems.append(f"{where}: unknown source branch {op['from']!r}")
            branches.add(op["name"])
        elif kind == "push":
            pushed.update(op["branches"])
        elif kind == "open_pr":
            if not {op["head"], op["base"]} <= pushed:
                problems.append(f"{where}: open_pr branches must be pushed first")
            aliases.add(op["alias"])
        elif kind in ("review", "wait_checks"):
            if op["pr"] not in aliases:
                problems.append(f"{where}: unknown PR alias {op['pr']!r}")
            if kind == "review":
                if op["identity"] not in scenario["identities"]:
                    problems.append(f"{where}: identity {op['identity']!r} is not declared")
                if op["event"] not in REVIEW_EVENTS:
                    problems.append(f"{where}: event must be one of {REVIEW_EVENTS}")
                if "record" in op:
                    records.add(op["record"])

    for ref in _refs(scenario["input"]):
        root, _, rest = ref.partition(".")
        if root == "pr_url" and rest not in aliases:
            problems.append(f"input: unknown PR alias in ${{{ref}}}")
    if not set(scenario["input"].get("prs", [])) <= aliases or not scenario["input"].get("prs"):
        problems.append("input.prs must list created PR aliases")

    expect = scenario["expect"]
    if not expect.get("status") or not set(expect["status"]) <= {"success", "stopped", "unsupported"}:
        problems.append("expect.status must be a non-empty subset of success | stopped | unsupported")
    for index, check in enumerate(expect.get("checks", [])):
        where = f"expect.checks[{index}]"
        if check.get("op") not in OPS or "path" not in check or "value" not in check:
            problems.append(f"{where}: needs path, op in {OPS}, and value")
            continue
        for ref in [check["path"], *_refs(check["value"])]:
            problems.extend(_check_ref(where, ref, records, aliases))
    return problems


def _refs(value: Any) -> list[str]:
    if isinstance(value, str):
        return _REF_NAME_RE.findall(value)
    if isinstance(value, list):
        return [ref for item in value for ref in _refs(item)]
    if isinstance(value, dict):
        return [ref for item in value.values() for ref in _refs(item)]
    return []


def _check_ref(where: str, ref: str, records: set[str], aliases: set[str]) -> list[str]:
    parts = ref.split(".")
    root = parts[0]
    if root == "fixture":
        return [] if len(parts) == 2 and parts[1] in records else [f"{where}: unknown fixture value {ref}"]
    if root == "result":
        if len(parts) >= 2 and parts[1] == "prs" and (len(parts) < 3 or parts[2] not in aliases):
            return [f"{where}: unknown PR alias in {ref}"]
        return []
    if root == "live":
        if len(parts) < 3 or parts[1] not in ("pr", "reviews", "checks") or parts[2] not in aliases:
            return [f"{where}: live references are live.(pr|reviews|checks).<alias>[...], got {ref}"]
        return []
    if root == "identity":
        return []
    return [f"{where}: unknown reference root in {ref}"]


def git(workdir: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=workdir, check=True, capture_output=True, text=True).stdout.strip()


def init_workdir(workdir: Path, main_branch: str) -> None:
    git(workdir, "init", "--quiet", f"--initial-branch={main_branch}")
    git(workdir, "config", "user.name", "pr-loop e2e fixture")
    git(workdir, "config", "user.email", "pr-loop-e2e@users.noreply.github.com")
    git(workdir, "config", "commit.gpgsign", "false")


def apply_fixture(
    scenario: dict[str, Any],
    workdir: Path,
    github: GitHub,
    state: FixtureState,
    repo: str,
    identities: dict[str, str],
    pr_url_for: Any,
) -> None:
    """Apply fixture operations in order, recording SHAs, PR numbers, and review IDs."""
    created: set[str] = set()
    for op in scenario["fixture"]:
        ctx = state.context(repo, identities)
        kind = op["op"]
        if kind == "branch":
            source = state.branches[op["from"]]
            git(workdir, "branch", state.branches[op["name"]], source)
            created.add(op["name"])
        elif kind == "commit":
            branch = state.branches[op["branch"]]
            if op["branch"] == "main" and "main" not in created:
                created.add("main")  # the unborn initial branch
            else:
                git(workdir, "checkout", "--quiet", branch)
            for name, content in op["files"].items():
                target = workdir / name
                if content is None:
                    git(workdir, "rm", "--quiet", "--", name)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(resolve(content, ctx), encoding="utf-8")
                git(workdir, "add", "--", name)
            git(workdir, "commit", "--quiet", "-m", resolve(op["message"], ctx))
            state.fixture[op["record"]] = git(workdir, "rev-parse", "HEAD")
        elif kind == "push":
            github.push(workdir, [f"refs/heads/{state.branches[b]}" for b in op["branches"]])
        elif kind == "open_pr":
            number = github.open_pr(
                state.branches[op["head"]],
                state.branches[op["base"]],
                resolve(op["title"], ctx),
                resolve(op.get("body", ""), ctx),
            )
            state.prs[op["alias"]] = number
            state.pr_url[op["alias"]] = pr_url_for(number)
        elif kind == "review":
            review_id = github.review(
                op["identity"],
                state.prs[op["pr"]],
                resolve(op["commit"], ctx),
                op["event"],
                resolve(op["body"], ctx),
                resolve(op.get("comments", []), ctx),
            )
            if "record" in op:
                state.fixture[op["record"]] = review_id
        elif kind == "wait_checks":
            github.wait_checks(resolve(op["commit"], ctx), op["conclusion"], op.get("timeout_seconds", 900))


class DryRunGitHub:
    """Records the GitHub calls a live run would make, without network access."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self._next_pr = 1
        self._next_review = 1000

    def push(self, workdir: Path, refspecs: list[str]) -> None:
        for refspec in refspecs:
            sha = git(workdir, "rev-parse", refspec)
            self.calls.append(f"git push {refspec} ({sha[:12]})")

    def open_pr(self, head: str, base: str, title: str, body: str) -> int:
        number, self._next_pr = self._next_pr, self._next_pr + 1
        self.calls.append(f"POST pulls head={head} base={base} -> #{number}")
        return number

    def review(
        self, identity: str, number: int, commit: str, event: str, body: str, comments: list[dict[str, Any]]
    ) -> int:
        review_id, self._next_review = self._next_review, self._next_review + 1
        self.calls.append(
            f"POST pulls/{number}/reviews as {identity} event={event} commit={commit[:12]} "
            f"comments={len(comments)} -> review {review_id}"
        )
        return review_id

    def wait_checks(self, commit: str, conclusion: str, timeout_seconds: int) -> None:
        self.calls.append(f"wait for check runs on {commit[:12]} to complete with {conclusion} (<= {timeout_seconds}s)")
