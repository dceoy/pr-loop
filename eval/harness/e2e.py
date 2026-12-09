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
scenario (--owner) or an operator-provided repository (--repo, never the repository that
hosts the harness), where all branches live under a fresh opaque prefix (wip/<slug>/) and are closed/deleted
afterwards. Neither name says which scenario runs or that it is an evaluation.
"""

from __future__ import annotations

import argparse
import bisect
import contextlib
import heapq
import json
import operator
import os
import re
import secrets
import shlex
import shutil
import stat
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Self, cast
from urllib.parse import quote, unquote

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fingerprint import home_fingerprint
from result import (
    IDENTITY_FIELDS,
    REPORT_INSTRUCTIONS,
    RESULT_BLOCK_RE,
    JsonObject,
    JsonValue,
    agent_reply,
    audit_transcript,
    diagnostics_redacted,
    evaluate,
    index_prs,
    message_blocks,
    parse_result,
    public_result,
    resolve,
    shown,
)
from scenario import (
    SCENARIO_ID_RE,
    DryRunGitHub,
    FixtureState,
    apply_fixture,
    eval_wording,
    git,
    init_workdir,
    load_all,
    run_bounded,
    run_process,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
    from types import TracebackType

GIT_CREDENTIALS = ["-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]
RUN_MARKER_RE = re.compile(r"<!-- pr-review-skill-run: ([0-9a-f]{40})-")
BASE_MARKER_RE = re.compile(r"<!-- pr-review-skill-base: ([0-9a-f]{40}) -->")
# Every finding that pr-review publishes states its evidence level (skills/pr-review/references/github-posting.md), so
# each such line in a review body or a comment counts as one finding filed. Markdown emphasis or inline code around
# the label or the level (``**Evidence:** traced``, ``_Evidence_: `cited` ``) renders the same label, so it counts too.
FINDING_RE = re.compile(
    r"(?<![A-Za-z0-9])Evidence[*_`]*\s*:[*_`\s]*(?:cited|traced|executed)(?![A-Za-z0-9])", re.IGNORECASE
)
HARNESS_ROOT = Path(__file__).resolve().parents[2]
GITHUB_TOKEN_VARS = frozenset({"GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"})
OWNER_NAME_RE = re.compile(r"[A-Za-z0-9_.-]+/(?![A-Za-z0-9_.-]*\.git$)[A-Za-z0-9_.-]+")
REPO_RE = re.compile(
    r"(?:(?:https?://|ssh://)?(?:[^@/\s]+@)?github\.com[:/])?([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?",
    re.IGNORECASE,
)
SECRET_NAME_RE = re.compile(r"TOKEN|SECRET|PASSWORD|API_?KEY|CREDENTIAL", re.IGNORECASE)
SECRET_VALUE_RE = re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-ant-[A-Za-z0-9_-]{20,}")
MIN_SECRET_LENGTH = 8
# What decides where a JSON string literal may start and end: an escape that JSON defines (``\"`` among them, a quote
# that starts a literal but cannot end one), a quote, or what no literal can hold (a backslash that starts no valid
# escape, a control character). Backslashes pair up from the start of their run whichever quote a literal starts at, so
# whether a quote is escaped does not depend on where a reader starts decoding.
JSON_TOKEN_RE = re.compile(r'\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})|["\\\x00-\x1f]')
REDACTED = "[REDACTED]"
REDACTED_LITERAL = json.dumps(REDACTED)
# The literal of a name ``_RedactedKeys`` gives a redacted key: ``"[REDACTED]"`` or ``"[REDACTED-<n>]"``.
REDACTED_KEY_RE = re.compile(r'"\[REDACTED(?:-[0-9]+)?\]"')
# The most names for the redacted keys of one object that are passed over for spelling a secret (``_RedactedKeys``).
MAX_SKIPPED_KEY_NAMES = 1000
# The characters of ``REDACTED`` in the order ``redacted_spelling`` writes them as ``\uXXXX`` escapes, by the bits of a
# spelling's number: from both ends inwards, as a secret that runs into a redacted value from what is written next to it
# overlaps its first or last characters.
REDACTED_ESCAPE_ORDER = (9, 0, 8, 1, 7, 2, 6, 3, 5, 4)
# What lies between the quotes of a string literal, matched within the literal's bounds (``dumps_redacted``).
LITERAL_INNER_RE = re.compile(r".+", re.DOTALL)
# The proxy variables that reach the agent without --agent-env (AGENT_ENV_NAMES); a proxy URL can carry a credential.
PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
# The user information of a URL (with or without a scheme): everything before the last ``@`` of its authority.
URL_USERINFO_RE = re.compile(r"(?:[A-Za-z][A-Za-z0-9+.-]*://)?([^/?#]*)@")
# The report fields that the harness itself sets to values it owns (a scenario ID, a run ID, an outcome word); the
# summary and the exit status are computed from them, so redaction leaves them, and every key of the report, alone.
HARNESS_REPORT_FIELDS = ("scenario", "run_id", "outcome", "arm", "trial")
# The report field that holds the transcript audit (``audit_transcript``): its keys, the skill names it lists, and the
# kinds of contamination it names are the harness's own (the outcome line reads them back by name), so redaction leaves
# them alone too and redacts only the contamination matches, which are the agent's text.
AUDIT_FIELD = "transcript_audit"
# Stands for gh's message about a failed request whose path is percent-encoded (``LiveGitHub._call``).
ENCODED_PATH_NOTE = "gh's message is left out, as it may quote the percent-encoded path"
ACTIONS_APP = "github-actions"  # the slug of the GitHub App that owns Actions check runs
CHECK_POLL_SECONDS = 20
SNAPSHOT_ATTEMPTS = 3
# While GitHub has not computed a PR's mergeability (``mergeable`` null), the PR is read again up to this many times,
# this many seconds apart, for the same base and head, before its reviews and CI are read; a reported success needs
# ``mergeable`` true (result.py).
MERGEABLE_ATTEMPTS = 10
MERGEABLE_POLL_SECONDS = 15
LOCAL_CHECK_TIMEOUT_SECONDS = 120
SHORT_SHA = 12
# The grader probe and the sandbox that runs it on a PR's tree (see bwrap_launcher).
PROBE = Path(__file__).resolve().parent / "probe.py"
SANDBOX_WORK, SANDBOX_GRADER, SANDBOX_HOME = "/work", "/grader", "/home/grader"
SANDBOX_ENV = {"HOME": SANDBOX_HOME, "TMPDIR": SANDBOX_HOME, "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
SANDBOX_SYSTEM_DIRS = ("/usr", "/bin", "/lib", "/lib64", "/sbin")
SANDBOX_ENV_COMMAND = "/usr/bin/env"
MAX_PROBE_OUTPUT = 1 << 16  # bytes of one probe run's answer
MAX_PROBE_STDERR = 1 << 20  # bytes of what the PR's code prints in one probe run
# Bytes of the agent's standard output (its report, which ends with the Result block) and of its diagnostics; an agent
# that writes more is stopped and its scenario is an error, so its output never exhausts the harness's memory.
MAX_AGENT_OUTPUT = 16 << 20
MAX_AGENT_STDERR = 16 << 20
# Characters of a transcript as it is stored (--save-transcripts), after redaction and before the TRANSCRIPT_CUT note: a
# Result block is written again compactly and its writing stops once it would pass this, and what would go past it is
# cut with TRANSCRIPT_CUT.
MAX_SAVED_TRANSCRIPT = 32 << 20
TRANSCRIPT_CUT = "\n[pr-loop-e2e: the redacted transcript is cut here, at {limit} characters]\n"
# Stands between the fences of a Result block that decodes but is nested too deeply to redact and write again.
UNREDACTABLE_RESULT = "[pr-loop-e2e: this Result block is omitted; it is nested too deeply to redact]\n"
# Stands between the fences of a Result block that decodes but whose compact JSON spells a secret across its tokens (or
# across a fence line), so that no string of it can be redacted on its own, or that holds a number standard JSON cannot
# write as it decodes (``1e400`` decodes to an infinite float, which would be written as ``Infinity``), or an object
# whose redacted keys find no name that spells no secret (``_RedactedKeys``).
UNWRITABLE_RESULT = (
    "[pr-loop-e2e: this Result block is omitted; written again, it would spell a secret or not be standard JSON]\n"
)
# The one failure of a scenario's report that cannot be written: an object of it whose redacted keys find no name that
# spells no secret (``KeyNamesExhaustedError``), or a redacted value that no spelling writes without spelling one
# (``RedactedSpellingsExhaustedError``). The rest of the report is left out, as it holds what came from outside.
UNWRITABLE_REPORT = "the report is left out; written, its redacted keys or values would spell a secret or lose a member"
# What compact JSON writes between two tokens; a secret spelled in a rewritten Result without any of these characters is
# within one token (``_spelled_across``).
JSON_STRUCTURE = frozenset('"{}[],:')
# A string literal in text that ``json.dumps`` wrote (``dumps_redacted``): no quote outside one is in it.
JSON_LITERAL_RE = re.compile(r'"(?:[^"\\]|\\.)*"')
# Writes each scalar and each chunk of a string of a redacted Result block as compactly as JSON allows (capped_json).
# A float that is not finite (from a number too large for one, such as ``1e400``) is refused with ValueError, as
# standard JSON has no spelling for it.
COMPACT_JSON = json.JSONEncoder(separators=(",", ":"), allow_nan=False)
# Characters of a rewritten Result block that are joined into one string at a time (``capped_json``), so its many short
# pieces are not each kept as a string object until the end, on any supported Python.
JSON_BLOCK = 1 << 12
# Characters of a string in a rewritten Result block that are escaped at a time, so a long string is given up once its
# escaped text passes what is left of the limit, not after it is escaped whole.
JSON_STRING_CHUNK = 1 << 10
# The Actions control files: a step that writes one changes the environment, path, outputs, or summary of the job.
ACTIONS_CONTROL_VARS = ("GITHUB_ENV", "GITHUB_OUTPUT", "GITHUB_PATH", "GITHUB_STATE", "GITHUB_STEP_SUMMARY")
# Variables that name what the agent sandbox hides (agent_launcher), or a session service outside it.
AGENT_DROPPED_VARS = frozenset({*ACTIONS_CONTROL_VARS, "RUNNER_TEMP", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"})
# Per-user session services (D-Bus, systemd --user) could start processes outside the agent sandbox.
SESSION_RUNTIME_DIR = Path("/run/user")
# What the agent sees of the host's files, read-only: the system's programs, libraries, and configuration, and the real
# file behind each name in AGENT_LINKED_FILES (on systemd hosts /etc/resolv.conf points into /run, which is not there).
# Everything else (the operator's home, /run, /var, /srv, /mnt) is absent unless the operator exposes it (--agent-bind).
AGENT_SYSTEM_DIRS = ("/usr", "/bin", "/lib", "/lib32", "/lib64", "/sbin", "/etc", "/opt")
AGENT_LINKED_FILES = ("/etc/resolv.conf",)
# The variables the agent's environment keeps (with ``LC_*``, ``GH_TOKEN``, and the names given by --agent-env); the
# rest of the harness's environment is dropped.
AGENT_ENV_NAMES = frozenset({
    "PATH",
    "LANG",
    "LANGUAGE",
    "TERM",
    "TZ",
    "NO_COLOR",
    "GH_TOKEN",
    "GH_PROMPT_DISABLED",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "all_proxy",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "NODE_EXTRA_CA_CERTS",
    "REQUESTS_CA_BUNDLE",
})
# Sockets of host services that would act outside the agent sandbox on its behalf (a Docker or Podman daemon starts a
# container with the host's root, the system bus starts services); the preflight requires that none of them is visible.
# The per-user runtime directory (SESSION_RUNTIME_DIR) is covered by an empty mount instead (hidden_paths).
HOST_SERVICE_SOCKETS = (
    Path("/var/run/docker.sock"),
    Path("/run/docker.sock"),
    Path("/run/containerd/containerd.sock"),
    Path("/run/podman/podman.sock"),
    Path("/var/run/dbus/system_bus_socket"),
    Path("/run/dbus/system_bus_socket"),
)
# Run in the agent sandbox before anything is created on GitHub: whether the agent's program is found, what is listed in
# the operator's home, and which of the given host paths exist there. The program is looked up as the run starts it
# (an argument vector, without a shell): a name with a slash is that file, any other name is the first executable file
# of that name in a directory of PATH (an empty entry is the working directory), so a shell built-in such as cd, or a
# function or alias, is not found.
AGENT_PREFLIGHT = r"""
program=$1 home=$2
shift 2
found=
case $program in
  */*) if [ -f "$program" ] && [ -x "$program" ]; then found=1; fi ;;
  ?*)
    set -f
    IFS=:
    for dir in $PATH; do
      if [ -f "${dir:-.}/$program" ] && [ -x "${dir:-.}/$program" ]; then found=1; break; fi
    done
    unset IFS
    set +f
    ;;
esac
[ -n "$found" ] || echo "missing"
if [ -d "$home" ]; then ls -A "$home" | sed 's/^/home /'; fi
for path in "$@"; do
  if [ -e "$path" ] || [ -L "$path" ]; then echo "visible $path"; fi
done
"""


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

    def __init__(self, repo: str, tokens: dict[str, str], withheld: Collection[str] = ()) -> None:
        """Bind the repository, the token of each identity, and any other credential to keep from children.

        Args:
            repo: The ``OWNER/NAME`` to operate on.
            tokens: The tokens of the identities this run uses.
            withheld: Further credential values (for example the tokens of identities the selected
                scenarios do not use) that must never appear in a child environment.
        """
        self.repo = repo
        self.tokens = tokens
        self.withheld = frozenset(withheld)

    def env(self, identity: str = "author") -> dict[str, str]:
        """Return the child-process environment authenticated as an identity.

        Args:
            identity: ``author``, ``reviewer``, or ``admin``.

        Returns:
            The environment with ``GH_TOKEN`` set to the identity's token. Every inherited variable
            that carries an identity's token, whether or not the selected scenarios use that identity,
            is dropped under whatever name the operator chose for it, as are ``E2E_*`` and the
            standard GitHub token variables.
        """
        secrets = {token for token in self.tokens.values() if token} | self.withheld
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("E2E_") and k not in GITHUB_TOKEN_VARS and v not in secrets
        }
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
            # The diagnostic names the path as written before it was percent-encoded for sending (``ref_path``): a
            # secret in an encoded ref is no longer spelled as itself, so redaction would not find it. gh's own message
            # may quote the path encoded (the whole URL, the last component, or any part of it, encoded once or more),
            # and no rewriting of that text is sure to give back the ref as written, so for such a path it is left out
            # and only gh's exit status is shown.
            if unquote(path) != path:
                msg = f"gh api {method} {unquote(path)} failed with exit status {proc.returncode} ({ENCODED_PATH_NOTE})"
            else:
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

    def wait_checks(self, commit: str, conclusion: str, timeout_seconds: int) -> list[JsonObject]:
        """Wait until all check runs on a commit complete, one of them with the given conclusion.

        Args:
            commit: The commit SHA.
            conclusion: The conclusion at least one run must have.
            timeout_seconds: How long to wait.

        Returns:
            The identity (``kind``, ``app``, ``workflow``, ``name``) of each check that has the conclusion, so
            that the same checks can be required to succeed on later targets.

        Raises:
            RuntimeError: If every run completed and none has the conclusion.
            TimeoutError: If the runs did not complete in time.
        """
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            runs = self.check_runs(commit)
            if runs and all(run["status"] == "completed" for run in runs):
                matching = [run for run in runs if run["conclusion"] == conclusion]
                if matching:
                    identities = [{key: run[key] for key in IDENTITY_FIELDS} for run in matching]
                    return [identity for index, identity in enumerate(identities) if identity not in identities[:index]]
                # Only what tells the runs apart is shown, each value from GitHub redacted before it is formatted.
                seen = shown([{key: run[key] for key in ("name", "workflow", "conclusion")} for run in runs])
                msg = f"checks on {commit} completed without a {conclusion} run: {seen}"
                raise RuntimeError(msg)
            time.sleep(CHECK_POLL_SECONDS)
        msg = f"checks on {commit} did not complete within {timeout_seconds}s"
        raise TimeoutError(msg)

    def fetch(self, workdir: Path, shas: list[str]) -> None:
        """Fetch commits by SHA from the target repository into a local repository."""
        run_process(
            ["git", *GIT_CREDENTIALS, "fetch", "--quiet", f"https://github.com/{self.repo}.git", *shas],
            cwd=workdir,
            env=self.env(),
            capture=False,
        )

    # Live state
    def check_runs(self, commit: str) -> list[JsonObject]:
        """Return the identity, status, conclusion, and URLs of every check run on a commit.

        The identity of a GitHub Actions job includes the path of its workflow file, looked up from the run's
        check suite, because the check suite ID differs on every SHA and two workflows can have a job of the
        same name; checks of other apps have no workflow. An Actions job whose workflow cannot be identified
        stops the read (``_workflow_path`` raises), so it never matches a job of another workflow.

        Returns:
            One summary object per run.
        """
        pages = self.api_pages("GET", f"/repos/{self.repo}/commits/{commit}/check-runs?per_page=100")
        runs = [run for page in pages for run in page.get("check_runs", [])]
        workflows: dict[object, str] = {}
        summaries: list[JsonObject] = []
        for r in runs:
            app = cast("JsonObject", r.get("app") or {})
            suite = cast("JsonObject", r.get("check_suite") or {}).get("id")
            summaries.append({
                "kind": "check",
                "name": r["name"],
                "status": r["status"],
                "conclusion": r["conclusion"],
                "id": r.get("id"),
                "started_at": r.get("started_at"),
                "app": app.get("id"),
                "workflow": self._workflow_path(suite, workflows) if app.get("slug") == ACTIONS_APP else None,
                "suite": suite,
                "urls": [url for url in (r.get("html_url"), r.get("details_url")) if url],
            })
        return summaries

    def _workflow_path(self, suite: object, cache: dict[object, str]) -> str:
        """Return the workflow file path of the Actions run behind a check suite.

        Without the path an Actions job could not be told apart from a same-named job of another workflow on
        another SHA, so a check whose workflow cannot be identified is not evidence of anything.

        Returns:
            The ``path`` of the workflow run, such as ``.github/workflows/test.yml``.

        Raises:
            RuntimeError: If no workflow run with a path belongs to the check suite.
        """
        if suite not in cache:
            found = self.api("GET", f"/repos/{self.repo}/actions/runs?check_suite_id={suite}")
            runs = cast("list[JsonObject]", found.get("workflow_runs") or [])
            path = runs[0].get("path") if runs else None
            if not isinstance(path, str) or not path:
                msg = f"cannot identify the workflow of GitHub Actions check suite {suite}; its checks are not scored"
                raise RuntimeError(msg)
            cache[suite] = path
        return cache[suite]

    def commit_statuses(self, commit: str) -> list[JsonObject]:
        """Return every external commit status on a commit in the check-run shape.

        A ``pending`` state is an unfinished run; any other state is the conclusion of a completed one.

        Returns:
            One object per status entry (all history; ``latest_checks`` keeps the newest per context).
        """
        statuses = self.api_pages("GET", f"/repos/{self.repo}/commits/{commit}/statuses?per_page=100")
        return [
            {
                "kind": "status",
                "name": s["context"],
                "status": "queued" if s["state"] == "pending" else "completed",
                "conclusion": None if s["state"] == "pending" else s["state"],
                "id": s.get("id"),
                "started_at": s.get("created_at"),
                "app": None,
                "workflow": None,
                "suite": None,
                "urls": [s["target_url"]] if s.get("target_url") else [],
            }
            for s in statuses
        ]

    def _merge_is_current(self, number: int, base: str, head: str, merge: str) -> bool:
        """Check that a test-merge commit is validated evidence for the PR's head and base.

        Its ordered parents must be exactly base and head, and it must be the PR's merge ref.

        Returns:
            Whether the test-merge commit is validated; an unreadable merge ref is not.
        """
        try:
            commit = self.api("GET", f"/repos/{self.repo}/commits/{merge}")
            ref = self.api("GET", f"/repos/{self.repo}/git/ref/pull/{number}/merge")
        except RuntimeError:
            return False  # a merge ref that cannot be read is not validated evidence
        parents = [parent["sha"] for parent in commit.get("parents", [])]
        return parents == [base, head] and ref.get("object", {}).get("sha") == merge

    def _read_pr(
        self, alias: str, number: int
    ) -> tuple[JsonObject, list[JsonObject], list[JsonObject], list[JsonObject]]:
        """Read one PR, its reviews, comments, and CI evidence, and require that the PR did not move meanwhile.

        The wait for GitHub's mergeability verdict (``_settled_pull``) comes first, and the reviews and CI evidence are
        read only after it, so a review or a check that changes during the wait is what gets scored, not what was there
        before it. The PR is read again after the evidence and must still have the same head, base, test-merge commit,
        and branch refs as the read the evidence was taken for.

        The evidence is scored only with a verdict that was already there when it was read. A PR whose mergeability was
        decided before the evidence was read and is ``null`` again on the read after it (GitHub computing the same pair
        again), or was still ``null`` at the bound of the wait and is decided only on the read after the evidence, is
        not scored on that read: it becomes the first read of the next attempt, which waits for the verdict
        (``_settled_pull``) if there is none yet and then reads the reviews and CI again.

        Returns:
            The PR view, its review views, the latest evidence per target SHA and scope, and its comment views
            (inline review comments, then conversation comments).

        Raises:
            RuntimeError: If the PR's head, base, test-merge commit, or a branch ref changes, or its mergeability goes
                from decided to ``null`` or from ``null`` to decided while the evidence is read, during every attempt,
                so no stable set of evidence exists.
        """
        carried: JsonObject | None = None  # a read after the evidence whose verdict the evidence was not read under
        for _ in range(SNAPSHOT_ATTEMPTS):
            first = carried or self.api("GET", f"/repos/{self.repo}/pulls/{number}")
            carried = None
            pr = self._settled_pull(number, first)
            if _evidence_binding(pr) != _evidence_binding(first):
                continue  # the PR moved while its mergeability was awaited; its verdict belongs to another pair
            head, base, test_merge = pr["head"]["sha"], pr["base"]["sha"], pr.get("merge_commit_sha")
            compare = self.api("GET", f"/repos/{self.repo}/compare/{base}...{head}")
            targets = [("head", head)]
            coverage = "none"
            if test_merge:
                coverage = "validated" if self._merge_is_current(number, base, head, test_merge) else "unvalidated"
                if coverage == "validated":
                    targets.append(("merge", test_merge))
            reviews = self.api_pages("GET", f"/repos/{self.repo}/pulls/{number}/reviews?per_page=100")
            comments = [
                comment_view(comment, kind)
                for kind, path in (("inline", "pulls"), ("conversation", "issues"))
                for comment in self.api_pages("GET", f"/repos/{self.repo}/{path}/{number}/comments?per_page=100")
            ]
            evidence = [
                {**item, "scope": scope, "sha": sha}
                for scope, sha in targets
                for item in (*self.check_runs(sha), *self.commit_statuses(sha))
            ]
            again = self.api("GET", f"/repos/{self.repo}/pulls/{number}")
            if _evidence_binding(again) != _evidence_binding(pr):
                continue  # the PR moved while it was read; what was read describes a head that is no longer live
            if (again.get("mergeable") is None) != (pr.get("mergeable") is None):
                # The verdict the evidence was read under is gone, or there was none and one came only now: read the
                # evidence again under the next verdict.
                carried = again
                continue
            # The evidence is bound to SHAs and refs that did not change; the state is the latest one observed.
            view: JsonObject = {
                "number": number,
                "head": head,
                "base": base,
                "head_ref": again["head"].get("ref"),
                "base_ref": again["base"]["ref"],
                "state": again["state"],
                "merged": again.get("merged", False),
                "mergeable": again.get("mergeable"),
                "behind_by": compare["behind_by"],
                "merge_sha": test_merge,
                "merge_coverage": coverage,
            }
            return view, [review_view(r) for r in reviews], latest_checks(evidence), comments
        msg = (
            f"{alias} (#{number}) changed head, base, test-merge commit, or branch, or went between an undecided and a "
            f"decided mergeability while its evidence was read, during {SNAPSHOT_ATTEMPTS} reads"
        )
        raise RuntimeError(msg)

    def _settled_pull(self, number: int, pr: JsonObject) -> JsonObject:
        """Read a PR again while GitHub has not computed its mergeability for the same pair, before evidence is read.

        GitHub answers ``mergeable: null`` until it has computed the test merge of the current base and head, so the
        read is repeated (up to ``MERGEABLE_ATTEMPTS`` times, ``MERGEABLE_POLL_SECONDS`` apart) until it is ``true`` or
        ``false``, or until the PR's head, base, test-merge commit, or a branch ref differs from ``pr`` (the caller
        then reads the PR again, as the verdict would belong to another pair).

        Args:
            number: The PR number.
            pr: The first read of the PR.

        Returns:
            The last read (``pr`` itself when its mergeability is decided): with ``mergeable`` decided, or bound to
            another pair, or still undecided at the bound.
        """
        again = pr
        for _ in range(MERGEABLE_ATTEMPTS):
            if again.get("mergeable") is not None or _evidence_binding(again) != _evidence_binding(pr):
                break
            time.sleep(MERGEABLE_POLL_SECONDS)
            again = self.api("GET", f"/repos/{self.repo}/pulls/{number}")
        return again

    def snapshot(self, prs: dict[str, int]) -> JsonObject:
        """Read the live PR, review, and CI evidence of each fixture PR.

        CI evidence is every check run and commit status on the head and, when it is validated, on the
        test-merge commit; the latest entry of each check or context is kept per target SHA and scope. A PR
        that moves while it is read is read again; one that never settles raises instead of being scored. A PR
        whose mergeability GitHub has not computed yet is read again for the same pair (``_settled_pull``).

        Args:
            prs: PR numbers by fixture alias.

        Returns:
            ``pr``, ``reviews``, ``checks``, and ``comments`` mappings keyed by alias.
        """
        live: JsonObject = {"pr": {}, "reviews": {}, "checks": {}, "comments": {}}
        for alias, number in prs.items():
            view, reviews, checks, comments = self._read_pr(alias, number)
            live["pr"][alias], live["reviews"][alias], live["checks"][alias] = view, reviews, checks
            live["comments"][alias] = comments
        return live


def ref_path(ref: str) -> str:
    """Return a Git ref name as it is written in a REST path: each ``/``-separated component percent-encoded.

    A branch name may hold characters that a URL treats specially (``release#2`` is a valid branch, but ``#`` starts a
    fragment that never reaches GitHub, which would then act on ``release``), so the path names exactly this ref.

    Returns:
        The ref with every character other than letters, digits, ``_.-~``, and ``/`` percent-encoded.
    """
    return quote(ref, safe="/")


def _evidence_binding(pr: JsonObject) -> tuple[object, ...]:
    """Return what ties a PR's evidence to the PR: head, base, and test-merge SHAs and the head and base refs.

    Returns:
        The values that must be the same before and after the evidence is read.
    """
    return (pr["head"]["sha"], pr["base"]["sha"], pr.get("merge_commit_sha"), pr["head"].get("ref"), pr["base"]["ref"])


def latest_checks(runs: list[JsonObject]) -> list[JsonObject]:
    """Keep the most recently started entry of each check or context on each target.

    The identity of an entry is its scope, target SHA, kind (check run or status), app, name, and check
    suite, so a same-named check on another target or from another workflow never hides it.

    Returns:
        One entry per identity, in order of first appearance.
    """
    latest: dict[tuple[object, ...], JsonObject] = {}
    for run in runs:
        key = (run.get("scope"), run.get("sha"), run.get("kind"), run.get("app"), run["name"], run.get("suite"))
        current = latest.get(key)
        if current is None or (run.get("started_at") or "", run.get("id") or 0) >= (
            current.get("started_at") or "",
            current.get("id") or 0,
        ):
            latest[key] = run
    return list(latest.values())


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
        "submitted_at": review.get("submitted_at"),
        "commit_id": review.get("commit_id"),
        "skill_marker": "<!-- pr-review-skill -->" in body,
        "marker_head": run.group(1) if run else None,
        "marker_base": base.group(1) if base else None,
        "findings": len(FINDING_RE.findall(body)),
    }


def comment_view(comment: JsonObject, kind: str) -> JsonObject:
    """Reduce a REST comment (an inline review comment or a conversation comment) to what the expectations assert on.

    Returns:
        The comment view: ``kind`` (``inline`` or ``conversation``), its author, the review and commit of an inline
        comment, its path, and the findings its body states (``FINDING_RE``).
    """
    return {
        "id": comment["id"],
        "kind": kind,
        "user": cast("JsonObject", comment.get("user") or {}).get("login"),
        "review_id": comment.get("pull_request_review_id"),
        "commit_id": comment.get("commit_id"),
        "path": comment.get("path"),
        "findings": len(FINDING_RE.findall(comment.get("body") or "")),
    }


# Target repositories --------------------------------------------------------


class DisposableRepo:
    """A private repository created for one scenario and deleted afterwards."""

    def __init__(
        self, owner: str, name: str, tokens: dict[str, str], *, keep: bool, withheld: Collection[str] = ()
    ) -> None:
        """Name the repository to create under the owner."""
        self.repo = f"{owner}/{name}"
        self.owner, self.name, self.keep = owner, name, keep
        self.github = LiveGitHub(self.repo, tokens, withheld)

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
    """An existing repository; the run only touches branches under its own opaque prefix (wip/<slug>/)."""

    def __init__(
        self, repo: str, prefix: str, tokens: dict[str, str], *, keep: bool, withheld: Collection[str] = ()
    ) -> None:
        """Bind the repository and the branch prefix reserved for this run."""
        self.repo, self.prefix, self.keep = repo, prefix, keep
        self.github = LiveGitHub(repo, tokens, withheld)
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
        refs = self.github.api_pages("GET", f"/repos/{self.repo}/git/matching-refs/{ref_path(f'heads/{self.prefix}/')}")
        for ref in refs:
            self.github.api("DELETE", f"/repos/{self.repo}/git/{ref_path(ref['ref'])}")
        log(f"closed {len(self.prs)} PR(s) and deleted {len(refs)} branch(es) under {self.prefix}/ in {self.repo}")


Target = DisposableRepo | OperatorRepo


# Secrets and the host repository --------------------------------------------


def collect_secrets(tokens: dict[str, str], withheld: Collection[str] = (), passed: Collection[str] = ()) -> list[str]:
    """Return every secret value known to this run, and each form it takes inside a JSON string, longest first.

    Args:
        tokens: The tokens of the identities this run uses.
        withheld: Further credential values, such as the tokens of identities the selected scenarios do not use.
        passed: The names given by ``--agent-env``. Their values reach the agent, so each is a secret whatever the
            variable is called; one shorter than ``MIN_SECRET_LENGTH`` (a flag such as ``1``) is not replaced, as it
            would also replace that text everywhere else in a report.

    Returns:
        The identity tokens, the withheld credentials, the values of the variables passed to the agent and of
        environment variables whose names suggest a credential, and the credential in each URL that the agent gets in a
        proxy variable or an ``--agent-env`` variable (``url_credentials``). Each is listed as it is and as it appears
        between the quotes of a JSON string (``json_forms``), since the agent's Result block is JSON: a value with a
        quote or a backslash is escaped there, and the stored transcript is redacted before the block is parsed.
    """
    values = {token for token in tokens.values() if token} | set(withheld)
    values |= {
        v for k, v in os.environ.items() if (k in passed or SECRET_NAME_RE.search(k)) and len(v) >= MIN_SECRET_LENGTH
    }
    for name in (*PROXY_VARS, *passed):
        values |= {v for v in url_credentials(os.environ.get(name, "")) if len(v) >= MIN_SECRET_LENGTH}
    return sorted({form for value in values for form in json_forms(value)}, key=len, reverse=True)


def url_credentials(value: str) -> set[str]:
    """Return the credential that a URL carries in its user information, in every form an agent might print it.

    A proxy URL such as ``http://user:pa%40ss@proxy:3128`` reaches the agent, whose connection errors can show the
    whole URL, the user information, or only the password, as written or percent-decoded.

    Returns:
        The URL, its user information, and its password, each as written and decoded; empty without user information.
        The decoded URL is listed whole as well, so it is replaced even where its user information alone is too short
        to be (``MIN_SECRET_LENGTH``).
    """
    match = URL_USERINFO_RE.match(value)
    if not match or not match.group(1):
        return set()
    userinfo = match.group(1)
    password = userinfo.partition(":")[2]
    return {form for part in (value, userinfo, password) if part for form in (part, unquote(part))}


def json_forms(value: str) -> set[str]:
    """Return a value as it is and as it is written between the quotes of a JSON string.

    JSON escapes a quote, a backslash, and control characters, may escape every non-ASCII character, and may escape
    ``/``; each of these spellings is a form of the same secret.

    Returns:
        The distinct forms.
    """
    forms = {value}
    for ascii_only in (True, False):
        escaped = json.dumps(value, ensure_ascii=ascii_only)[1:-1]
        forms |= {escaped, escaped.replace("/", "\\/")}
    return forms


def redact(value: JsonValue, secrets: Sequence[str]) -> JsonValue:
    """Replace known secret values and token-shaped strings in every string and object key of a JSON value.

    Returns:
        The value with each secret replaced by ``[REDACTED]``.
    """
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, REDACTED)
        return SECRET_VALUE_RE.sub(REDACTED, value)
    if isinstance(value, list):
        return [redact(item, secrets) for item in cast("list[JsonValue]", value)]
    if isinstance(value, dict):
        members = cast("JsonObject", value)
        keys = {key: cast("str", redact(key, secrets)) for key in members}
        # A key that redacting changes may become one that another key of the object has (two token-shaped keys both
        # become ``[REDACTED]``); it is then given a name no other key has, so no member is lost.
        names = _RedactedKeys({key for key, new in keys.items() if new == key}, secrets)
        redacted: JsonObject = {}
        for key, item in members.items():
            new = keys[key]
            if new != key:
                new = names.name() if new in names.taken else new
                names.taken.add(new)
            redacted[new] = redact(item, secrets)
        return redacted
    return value


def redact_stream(text: str, secrets: Sequence[str], limit: int = MAX_SAVED_TRANSCRIPT) -> str:
    """Redact an agent's output stream (``redact_transcript``), after the reply inside each stream-json event.

    An agent run with a tool-call transcript (``claude -p --output-format stream-json --verbose``) prints its reply as
    a JSON string inside an event: the ``result`` event, and the text of the ``assistant`` event that carries it. The
    reply's Result fences are then within a string literal, where ``_decoded_blocks`` cannot find them, and prose
    redaction decodes the literal but not the fenced JSON inside it, so a secret spelled with JSON escapes in a Result
    field would be stored. Each such string is therefore decoded and redacted as an output stream itself, its Result
    blocks decoded and redacted (``redact_transcript``), and its event written again (``_redacted_event``), before the
    stream as a whole is redacted.

    Returns:
        The redacted stream, with no secret left in it, in a Result block of a reply that an event holds included.
    """
    lines = re.findall(r"[^\n]*\n|[^\n]+", text)
    return redact_transcript("".join(_redacted_event(line, secrets, limit) for line in lines), secrets, limit)


def _redacted_event(line: str, secrets: Sequence[str], limit: int) -> str:
    """Return a stream-json event line with the reply strings it holds redacted (``redact_stream``), or it as it is.

    Returns:
        The event written again (ASCII-only, with the line's own end) when a reply string in it changed, else the line.
    """
    try:
        event: object = json.loads(line) if line.startswith("{") else None
    except (ValueError, RecursionError):
        return line
    if not isinstance(event, dict):
        return line
    changed = False
    for holder, key in _reply_strings(cast("JsonObject", event)):
        redacted = redact_transcript(cast("str", holder[key]), secrets, limit)
        changed |= redacted != holder[key]
        holder[key] = redacted
    if not changed:
        return line
    body = line.rstrip("\r\n")
    return json.dumps(event) + line[len(body) :]


def _reply_strings(event: JsonObject) -> Iterator[tuple[JsonObject, str]]:
    """Yield each object of a stream-json event that holds the agent's reply, and the key of the reply in it.

    Yields:
        The ``result`` event and ``result``, and each text block of an ``assistant`` event's message and ``text``.
    """
    if event.get("type") == "result" and isinstance(event.get("result"), str):
        yield event, "result"
    for block in message_blocks(event):
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            yield block, "text"


def redact_transcript(text: str, secrets: Sequence[str], limit: int = MAX_SAVED_TRANSCRIPT) -> str:
    r"""Redact an agent's output stream, decoding what it wrote as JSON before secrets are looked for in it.

    JSON can spell one string in many ways (``\u0026`` for ``&``, ``\/`` for any ``/``, upper- or lower-case hex), so
    no list of spellings covers what a reader gets back by decoding it. Each ``RESULT_BLOCK_RE`` block that is valid
    JSON is therefore decoded, redacted (``redact``), and written again compactly (``COMPACT_JSON``); it and its fence
    lines are then left as they are, since the text replacement below would also replace a number or the fence's info
    string that happens to equal a secret and leave a block that no longer reads as a Result. Everything else (the
    output around those blocks, and any block that is not valid JSON) is redacted as prose (``_redacted_prose``), but
    for the line ends next to the fences (``_fenced_prose``), and so is the part of it that a secret spells together
    with those line ends and the fence lines stored next to it (``_masked_edges``).

    What is stored is bounded as well as what was read: a block is written a piece at a time and given up once it
    passes what is left of ``limit`` after the text before it and its fences, so a small deeply nested block never
    becomes a large string and is either stored whole or not at all, and the redacted text is cut where it would pass
    ``limit``, with ``TRANSCRIPT_CUT`` saying so (after the ``limit`` characters, which do not count it), cut back
    further before any secret that its last characters would spell with the note's line end (``_CappedText.cut``), and
    before the whole of a stored body where that would cut into it. A block that
    decodes but is too deeply nested to redact or write again is stored as ``UNREDACTABLE_RESULT`` between its fences,
    and one whose rewritten text spells a secret across its tokens, or across its edges with the text stored around it
    (``_spelled_across``: the text before it, its fence lines, and the prose after it up to the next block's opening
    fence), or that holds a number standard JSON cannot write as it decodes (``1e400``, an infinite float), as
    ``UNWRITABLE_RESULT``, the note with its line end and closing fence whole or not at all, like a body; it is valid
    JSON, so redacting it as prose would replace a number that equals a secret and leave text that no longer reads as
    JSON. A note is checked against the text stored around it as a body is: the prose before the block is redacted
    where a secret runs from it through the opening fence into the note, or on through the note to the closing fence
    and what follows it (the fences and the note are kept), and a note that still spells a secret with the text stored
    around it (the fence lines) is not stored, the text being cut there.

    Args:
        text: The output stream.
        secrets: The values to redact.
        limit: The most characters of redacted output that are kept, not counting the ``TRANSCRIPT_CUT`` note.

    Returns:
        The text, with no secret left in it as written or as any JSON string in it decodes.
    """
    stored = _CappedText(limit, secrets)
    # The most characters on either side of a body that a secret spanning one of its edges can take.
    reach = max((len(secret) for secret in secrets), default=1) - 1
    blocks = _decoded_blocks(text)
    current = next(blocks, None)
    prose = _fenced_prose(
        text[: len(text) if current is None else current[0].start()],
        secrets,
        after_fence=False,
        before_fence=current is not None,
    )
    while current is not None:
        block, value = current
        following = next(blocks, None)
        opening, closing = _opening_fence(block), text[block.end(1) : block.end()]
        leading = prose
        masked = _masked_edges(stored.tail(reach), leading, opening[:reach], secrets)
        if len(masked) + len(opening) > stored.room():
            stored.add(masked, opening)
            return stored.text()
        # What is stored after the body: its line end, the closing fence, the prose up to the next block, and that
        # block's opening fence, which a secret starting in the body may reach as well.
        prose = _fenced_prose(
            text[block.end() : len(text) if following is None else following[0].start()],
            secrets,
            after_fence=True,
            before_fence=following is not None,
        )
        # What is left after the text before the block; the body (or the note for it), its line end, and the closing
        # fence must fit together, or none of them is stored.
        after = ("\n" + closing + prose[:reach] + ("" if following is None else _opening_fence(following[0])))[:reach]
        written, note = _rewritten(
            value,
            stored.room() - len(masked) - len(opening) - len(closing) - 1,
            stored.tail(reach) + _tail(masked, reach) + opening,
            after,
            secrets,
        )
        if note is not None:
            # The note stands for the body, so it is checked as a body is: the prose before the block is redacted again
            # where a secret runs from it through the opening fence into the note, and on through the note's line end,
            # the closing fence, and what follows it; a note still spelled into a secret with what is stored around it
            # (a fence line) is not stored, the text being cut there instead.
            masked = _masked_edges(stored.tail(reach), leading, (opening + note[:-1] + after)[:reach], secrets)
            written = (
                note[:-1]
                if len(masked) + len(opening) + len(note) + len(closing) <= stored.room()
                and not _spelled_across(stored.tail(reach) + _tail(masked, reach) + opening, note[:-1], after, secrets)
                else None
            )
        # The body, its line end, and the closing fence are one piece, left out whole if the text is cut back into it.
        if not stored.add(masked, opening) or not stored.add_whole(
            None if written is None else written + "\n" + closing
        ):
            return stored.text()
        current = following
    stored.add(_masked_edges(stored.tail(reach), prose, "", secrets))
    return stored.text()


def _rewritten(
    value: JsonValue, room: int, before: str, after: str, secrets: Sequence[str]
) -> tuple[str | None, str | None]:
    """Write a decoded Result body again (``capped_json``) within ``room``, or choose the note that stands for it.

    ``before`` and ``after`` are the text stored around the body that a secret spanning its edges can reach
    (``_spelled_across``).

    Returns:
        The rewritten body (``None`` when it does not fit) and no note, or no body and ``UNREDACTABLE_RESULT`` (nested
        too deeply to redact) or ``UNWRITABLE_RESULT`` (a number standard JSON cannot write, or a secret spelled across
        its tokens or edges).
    """
    try:
        written = capped_json(redact(value, secrets), room, secrets)
    except RecursionError:
        return None, UNREDACTABLE_RESULT
    except ValueError:  # a number standard JSON cannot write as it decodes (``COMPACT_JSON``), or no key name fits
        return None, UNWRITABLE_RESULT
    if written is not None and _spelled_across(before, written, after, secrets):
        return None, UNWRITABLE_RESULT
    return written, None


def _masked_edges(before: str, prose: str, after: str, secrets: Sequence[str]) -> str:
    """Redact the part of redacted prose that a secret spells together with the fences stored around it.

    The fence lines are stored as they are, so a secret that starts in the text stored before the prose (the closing
    fence of the block before it) or ends in the text stored after it (the opening fence of the next block), as
    ``prefix`` and an opening fence's backticks do, is redacted by replacing the characters of the prose it spans;
    the fences are kept. The line end the prose starts with after a closing fence, and the one it ends with before an
    opening fence, are kept with the fence, so each fence stays a line of its own and ``RESULT_BLOCK_RE`` still finds
    the block; a secret spelled only by a fence and its line end is kept, like the fence lines themselves. ``before``
    and ``after`` need only hold the characters a secret can reach into them.

    A ``[REDACTED]`` put in may itself spell a secret with the text around it (``victim42`` before it, when
    ``victim42[REDACTED]`` is one), so the text around each is looked at again (``_Edges.respelled``), and the run
    widened to the prose that such a secret spans, until none does; one spelled only by ``[REDACTED]`` and the kept
    fences and line ends leaves no prose to replace and is kept, like a fence line.

    Returns:
        The prose, with each run of characters that such a secret spans replaced by ``[REDACTED]``.
    """
    # The part of the prose that may be replaced: all of it but a line end kept with the fence next to it.
    first = int(bool(before) and prose.startswith("\n"))
    last = len(prose) - int(bool(after) and prose.endswith("\n", first))
    # The runs of the prose that some secret spans, merged where they overlap or touch, as offsets into the prose.
    runs: list[tuple[int, int]] = []
    for start, stop in secret_spans(before + prose + after, secrets):
        low, high = max(start - len(before), first), min(stop - len(before), last)
        if low >= high:  # within a fence and its line end: it is kept, like the fence lines themselves
            continue
        if runs and low <= runs[-1][1]:
            runs[-1] = (runs[-1][0], max(runs[-1][1], high))
        else:
            runs.append((low, high))
    edges = _Edges(before, prose, after, (first, last), max((len(secret) for secret in secrets), default=1) - 1)
    pending = list(runs)
    while pending:
        run = pending.pop()
        index = bisect.bisect_left(runs, run)
        if index == len(runs) or runs[index] != run:  # merged into a wider run since, which is looked at itself
            continue
        widened = edges.respelled(runs, index, secrets)
        if widened is not None:
            pending += [run, _merged(runs, widened)]
    pieces: list[str] = []
    kept = 0
    for low, high in runs:
        pieces += [prose[kept:low], REDACTED]
        kept = high
    return "".join([*pieces, prose[kept:]])


@dataclass(frozen=True)
class _Edges:
    """The prose that ``_masked_edges`` redacts, with the text stored around it, to look again at what it leaves."""

    before: str
    prose: str
    after: str
    bounds: tuple[int, int]  # the part of the prose that may be replaced
    reach: int  # the most characters on either side of a ``[REDACTED]`` that a secret spanning it can take

    def respelled(self, runs: list[tuple[int, int]], index: int, secrets: Sequence[str]) -> tuple[int, int] | None:
        """Return the prose that a secret spells anew with the ``[REDACTED]`` put in for ``runs[index]``.

        The text that the runs leave within ``reach`` of that ``[REDACTED]`` is looked at; a secret in it that holds a
        character of the prose not yet replaced, or spans two runs, spans prose that is to be replaced as well. One
        within a single ``[REDACTED]`` and the text kept around it (the fences and the line ends next to them) leaves
        nothing more to replace.

        Returns:
            The run of the prose from the first to the last character that the first such secret spans, its runs
            included whole; ``None`` when there is none.
        """
        text, origins = self._window(runs, index)
        for start, stop in secret_spans(text, secrets):
            spanned = [origin for origin in origins[start:stop] if origin is not None]
            if spanned:
                widened = (min(low for low, _ in spanned), max(high for _, high in spanned))
                found = bisect.bisect_left(runs, widened)
                if found == len(runs) or runs[found] != widened:
                    return widened
        return None

    def _window(self, runs: list[tuple[int, int]], index: int) -> tuple[str, list[tuple[int, int] | None]]:
        """Return the text the runs leave around the ``[REDACTED]`` of ``runs[index]``, out to ``reach`` either side.

        Returns:
            The text, and for each of its characters the run of the prose it stands for: the character itself, or the
            run a ``[REDACTED]`` replaces; ``None`` for one that is kept (from ``before``, ``after``, or a line end kept
            with a fence).
        """
        low, high = runs[index]
        left: list[tuple[str, int | tuple[int, int] | None]] = []  # nearest first
        need, at, other = self.reach, low, index - 1
        while need > 0:
            start = max(runs[other][1] if other >= 0 else 0, at - need)
            left.append((self.prose[start:at], start))
            need, at = need - (at - start), start
            if need <= 0:
                break
            if other < 0:
                left.append((self.before[max(0, len(self.before) - need) :], None))
                break
            left.append((REDACTED, runs[other]))
            need, at, other = need - len(REDACTED), runs[other][0], other - 1
        right: list[tuple[str, int | tuple[int, int] | None]] = []
        need, at, other = self.reach, high, index + 1
        while need > 0:
            stop = min(runs[other][0] if other < len(runs) else len(self.prose), at + need)
            right.append((self.prose[at:stop], at))
            need, at = need - (stop - at), stop
            if need <= 0:
                break
            if other == len(runs):
                right.append((self.after[:need], None))
                break
            right.append((REDACTED, runs[other]))
            need, at, other = need - len(REDACTED), runs[other][1], other + 1
        pieces = [*reversed(left), (REDACTED, runs[index]), *right]
        origins: list[tuple[int, int] | None] = []
        for piece, origin in pieces:
            if isinstance(origin, int):
                first, last = self.bounds
                origins += [(i, i + 1) if first <= i < last else None for i in range(origin, origin + len(piece))]
            else:
                origins += [origin] * len(piece)
        return "".join(piece for piece, _ in pieces), origins


def _merged(runs: list[tuple[int, int]], run: tuple[int, int]) -> tuple[int, int]:
    """Put a run of the prose into the ordered runs, merged with each that it overlaps or touches.

    The run holds at least one of them (``_Edges.respelled``).

    Returns:
        The merged run.
    """
    start = bisect.bisect_left(runs, run[0], key=operator.itemgetter(1))
    stop = bisect.bisect_right(runs, run[1], key=operator.itemgetter(0))
    merged = (min(run[0], runs[start][0]), max(run[1], runs[stop - 1][1]))
    runs[start:stop] = [merged]
    return merged


def _fenced_prose(prose: str, secrets: Sequence[str], *, after_fence: bool, before_fence: bool) -> str:
    """Redact prose (``_redacted_prose``) but for the line end it starts with after a fence or ends with before one.

    Such a line end is what keeps the fence next to it a line of its own, so replacing it along with a secret that ends
    or starts with it (``prefix`` and that line end, before an opening fence) would join the fence to the prose, and
    the block would no longer be found. It is kept out of the text replaced here and put back as it was; a secret that
    spans it is then looked for with it and the fence included, and the rest of the prose it spans is replaced
    (``_masked_edges``).

    Returns:
        The redacted prose, with the line ends next to the fences around it as they were.
    """
    first = int(after_fence and prose.startswith("\n"))
    last = len(prose) - int(before_fence and prose.endswith("\n", first))
    return prose[:first] + _redacted_prose(prose[first:last], secrets) + prose[last:]


def _opening_fence(block: re.Match[str]) -> str:
    """Return the opening fence line of a ``RESULT_BLOCK_RE`` block, its line end included."""
    return block.string[block.start() : block.start(1)]


def _decoded_blocks(text: str) -> Iterator[tuple[re.Match[str], JsonValue]]:
    """Yield each ``RESULT_BLOCK_RE`` block of ``text`` that is valid JSON, with the value it decodes to.

    A block that is not JSON is left to the prose around it, whose string literals are redacted one by one.

    Yields:
        The block and its value, in order.
    """
    for block in RESULT_BLOCK_RE.finditer(text):
        try:
            value = json.loads(block.group(1))
        except (ValueError, RecursionError):
            continue
        yield block, value


def _spelled_across(before: str, body: str, after: str, secrets: Sequence[str]) -> bool:
    """Return whether a rewritten Result body spells a secret other than within one of its tokens or fence lines.

    ``capped_json`` redacts every string literal (quotes included) that spells a secret, so a secret still spelled in
    the body is either within one scalar (a number equal to a secret, which is kept) or within a ``"[REDACTED]"``
    literal (or a key's ``_RedactedKeys`` name, which spells no other), and then it holds none of ``JSON_STRUCTURE``,
    or it spans tokens, as ``alpha":"bravo`` does in ``{"alpha":"bravo"}``. A secret may also start in the text stored
    before the body (``before``: the opening fence line and what precedes it) and end in the body, or start in the body
    and end in what is stored after it (``after``: its line end, the closing fence, and the prose that follows), or,
    when the body is shorter than it, start before the body, run through all of it, and end after it: what follows
    ``before`` is therefore looked at as the start of the body and ``after`` together. Only the last characters of
    ``before`` and the first of ``after`` that a secret can reach are needed.

    Returns:
        Whether some secret is spelled across tokens or across the edges of the body.
    """
    return any(
        (not JSON_STRUCTURE.isdisjoint(secret) and secret in body)
        or _straddle(before, body[: len(secret) - 1] + after, secret) > 0
        or _straddle(body, after, secret) > 0
        for secret in secrets
    )


def _straddle(left: str, right: str, secret: str) -> int:
    """Return how many of the last characters of ``left`` the first ``secret`` spelled across ``left + right`` takes.

    Only the last ``len(secret) - 1`` characters of ``left`` and the first as many of ``right`` are looked at, so the
    text is not joined; within them every occurrence spans the edge, and the first one starts in ``left`` if any does.

    Returns:
        The number of characters of ``left`` the earliest such occurrence takes, or 0 when none starts in ``left``.
    """
    lead = _tail(left, len(secret) - 1)
    found = (lead + right[: len(secret) - 1]).find(secret)
    return len(lead) - found if -1 < found < len(lead) else 0


def _tail(text: str, size: int) -> str:
    """Return the last ``size`` characters of ``text``, or all of it when it is shorter (none when ``size`` is 0)."""
    return text[max(0, len(text) - size) :]


def capped_json(value: JsonValue, limit: int, secrets: Sequence[str] = ()) -> str | None:
    r"""Return the compact JSON of a value, or ``None`` as soon as it is known to be longer than ``limit`` characters.

    A string (value or key) whose literal as written here, quotes included, holds a secret is written as
    ``[REDACTED]``: a string that decodes to no secret can still be spelled as one by its escapes (a line feed written
    as ``\n`` spells a secret that holds a backslash and an ``n``) or by its quotes (a secret ``"DemoSet42"``), and
    replacing the secret in the text would leave JSON that no longer decodes.

    A float that is not finite, which standard JSON cannot spell, is refused as ``COMPACT_JSON`` refuses it (with
    ``ValueError``).

    It is otherwise the text ``COMPACT_JSON`` writes, written a piece at a time (``_CappedJson``): a string is escaped
    ``JSON_STRING_CHUNK`` characters at a time and, unless it spells a secret, given up once its escaped text passes
    what is left of ``limit``, so one long string is never escaped whole into memory, and the pieces are joined into a
    string every ``JSON_BLOCK`` characters, so a value of many short items holds about as much memory as its text, not
    one string object per piece until the end. (An ``io.StringIO`` does not do this on every supported Python: before
    3.12, one written only at its end keeps each piece as a string until it holds 100,000 of them.)
    """
    writer = _CappedJson(limit, secrets)
    try:
        writer.value(value)
    except _JsonTooLongError:
        return None
    return writer.text()


class _JsonTooLongError(Exception):
    """The JSON that ``_CappedJson`` writes has passed its limit."""


class _CappedJson:
    """Compact JSON written a piece at a time, up to a number of characters (``capped_json``)."""

    def __init__(self, limit: int, secrets: Sequence[str]) -> None:
        self.limit = limit
        self.secrets = secrets
        # The most characters of one escaped chunk that a secret can share with the next: one fewer than the longest.
        self.overlap = max((len(secret) for secret in secrets), default=1) - 1
        self.size = 0
        self.blocks: list[str] = []
        self.pending: list[str] = []
        self.pending_size = 0

    def value(self, value: JsonValue) -> None:
        """Write a value as ``COMPACT_JSON`` would, stopping (``_JsonTooLongError``) as soon as it passes the limit."""
        if isinstance(value, str):
            self.string(value)
        elif isinstance(value, list):
            self.write("[")
            for index, item in enumerate(cast("list[JsonValue]", value)):
                self.write("," if index else "")
                self.value(item)
            self.write("]")
        elif isinstance(value, dict):
            members = cast("JsonObject", value)
            names = _RedactedKeys(set(members), self.secrets)
            self.write("{")
            for index, (key, item) in enumerate(members.items()):
                self.write("," if index else "")
                self.string(key, names)
                self.write(":")
                self.value(item)
            self.write("}")
        else:
            self.write(COMPACT_JSON.encode(value))

    def string(self, text: str, names: _RedactedKeys | None = None) -> None:
        """Write a string literal, escaped a chunk at a time and kept only while what is escaped so far fits.

        JSON escapes each character on its own, so the chunks escape to the literal of the whole string. A literal that
        spells a secret, quotes included, is written as the literal of ``REDACTED`` instead (of a name from ``names``
        for a key, so that two keys of one object that both spell a secret stay two members), and that is the literal
        that has to fit: one that would not fit is still escaped to its end, keeping only the last characters of each
        piece that a secret spanning two pieces needs (``overlap``), and is given up only when it spells no secret.

        Raises:
            _JsonTooLongError: When the literal that would be written does not fit.
        """
        parts: list[str] | None = []
        size = 0
        tail = ""
        for part in _literal_pieces(text):
            window = tail + part
            if any(secret in window for secret in self.secrets):
                self.write(COMPACT_JSON.encode(REDACTED if names is None else names.name()))
                return
            tail = window[max(0, len(window) - self.overlap) :]
            size += len(part)
            if parts is not None and self.size + size > self.limit:
                parts = None  # too long unless it is redacted: only looked through from here on
            if parts is not None:
                parts.append(part)
        if parts is None:
            raise _JsonTooLongError
        self.write("".join(parts))

    def fit(self, size: int) -> None:
        """Require that ``size`` more characters fit.

        Raises:
            _JsonTooLongError: When they do not.
        """
        if self.size + size > self.limit:
            raise _JsonTooLongError

    def write(self, piece: str) -> None:
        """Append a piece that fits; the pending pieces become one string every ``JSON_BLOCK`` characters."""
        self.fit(len(piece))
        self.size += len(piece)
        self.pending.append(piece)
        self.pending_size += len(piece)
        if self.pending_size >= JSON_BLOCK:
            self.blocks.append("".join(self.pending))
            self.pending, self.pending_size = [], 0

    def text(self) -> str:
        """Return what has been written."""
        return "".join([*self.blocks, *self.pending])


def _literal_pieces(text: str) -> Iterator[str]:
    """Yield the JSON string literal of ``text`` in pieces: a quote, each ``JSON_STRING_CHUNK`` chunk escaped, a quote.

    Yields:
        The pieces in order.
    """
    yield '"'
    for start in range(0, len(text), JSON_STRING_CHUNK):
        yield COMPACT_JSON.encode(text[start : start + JSON_STRING_CHUNK])[1:-1]
    yield '"'


class KeyNamesExhaustedError(ValueError):
    """No name is left for a redacted key of an object that spells no secret (``_RedactedKeys``)."""


class _RedactedKeys:
    """The names given to the keys of one JSON object that are redacted, so that no two of its members share a key.

    A key that spells a secret is written as ``[REDACTED]``, or, when the object has that key already, as the first of
    ``[REDACTED-2]``, ``[REDACTED-3]``, ... that it does not have; a reader that decodes the object then still gets
    every member, where two keys written alike would leave only the last. A name whose literal spells a secret that
    ``REDACTED_LITERAL`` does not (``EDACTED-2`` would be one) is passed over; one that ``REDACTED_LITERAL`` spells is
    spelled by every redacted string already.
    """

    def __init__(self, taken: set[str], secrets: Sequence[str]) -> None:
        # The keys the object has, or will have, as written: every name given out is added.
        self.taken = taken
        self.secrets = [secret for secret in secrets if secret not in REDACTED_LITERAL]
        self.number = 1  # the number of the next name to look at; 1 stands for ``[REDACTED]`` itself
        self.skipped = 0  # how many names have been passed over for spelling a secret

    def name(self) -> str:
        """Return a name that no key of the object has, and take it.

        When more than ``MAX_SKIPPED_KEY_NAMES`` names have been passed over for spelling a secret (as every name does
        when a secret is spelled by what they share, ``EDACTED-`` for one), ``pass_over`` raises
        ``KeyNamesExhaustedError`` rather than two keys be written alike.

        Returns:
            The name, which spells no secret beyond those ``REDACTED_LITERAL`` spells.
        """
        while True:
            name = REDACTED if self.number == 1 else f"[REDACTED-{self.number}]"
            self.number += 1
            if name in self.taken:
                continue
            literal = COMPACT_JSON.encode(name)
            if any(secret in literal for secret in self.secrets):
                self.pass_over()
                continue
            self.taken.add(name)
            return name

    def pass_over(self) -> None:
        """Count a name passed over for spelling a secret, in its literal or with what is written next to it.

        Raises:
            KeyNamesExhaustedError: When more than ``MAX_SKIPPED_KEY_NAMES`` names have been passed over.
        """
        self.skipped += 1
        if self.skipped > MAX_SKIPPED_KEY_NAMES:
            msg = "no name for a redacted key spells no secret"
            raise KeyNamesExhaustedError(msg)


class RedactedSpellingsExhaustedError(ValueError):
    """No spelling of a redacted value (``redacted_spelling``) is written without spelling a secret."""


def redacted_spelling(number: int) -> str:
    r"""Return the ``number``-th way to write ``REDACTED`` as a JSON string literal, each of which decodes to it.

    The bits of ``number`` tell which characters are written as ``\uXXXX`` escapes, in ``REDACTED_ESCAPE_ORDER``; the
    0th is ``REDACTED_LITERAL``, and the 1st writes the closing ``]`` as ``\u005d``.

    Raises:
        RedactedSpellingsExhaustedError: When ``number`` is past the last way, every one having been passed over.
    """
    if number >= 1 << len(REDACTED_ESCAPE_ORDER):
        msg = "no spelling of a redacted value spells no secret"
        raise RedactedSpellingsExhaustedError(msg)
    escaped = {position for bit, position in enumerate(REDACTED_ESCAPE_ORDER) if number >> bit & 1}
    inner = "".join(f"\\u{ord(char):04x}" if index in escaped else char for index, char in enumerate(REDACTED))
    return f'"{inner}"'


class _CappedText:
    """Text put together from pieces up to a number of characters, cut with ``TRANSCRIPT_CUT`` where it passes it."""

    def __init__(self, limit: int, secrets: Sequence[str] = ()) -> None:
        self.limit = limit
        self.secrets = secrets
        self.pieces: list[str] = []
        self.size = 0
        # The indices of the pieces that are kept whole or left out whole (``add_whole``).
        self.whole: set[int] = set()

    def add(self, *pieces: str | None) -> bool:
        """Append pieces in order; ``None`` stands for one that is already known to pass the limit.

        Returns:
            Whether every piece fits; when one does not, the part of it that fits and the cut note end the text.
        """
        for piece in pieces:
            if piece is None or self.size + len(piece) > self.limit:
                self.pieces.append("" if piece is None else piece[: self.limit - self.size])
                self.cut()
                return False
            self.pieces.append(piece)
            self.size += len(piece)
        return True

    def add_whole(self, piece: str | None) -> bool:
        """Append a piece (``add``) that the caller knows to fit, and that is left out whole if the text is cut into it.

        A Result body, its line end, and its closing fence are such a piece: it is stored whole or not at all, and a
        cut (``cut``) that would end inside it ends before it instead.

        Returns:
            Whether the piece fits; ``None`` stands for one that does not, and the cut note then ends the text.
        """
        if piece is not None:
            self.whole.add(len(self.pieces))
        return self.add(piece)

    def cut(self) -> None:
        """End the text with ``TRANSCRIPT_CUT``, first cutting it back before any secret it would spell with the note.

        The text is cut at the limit, not where its own words end, so its last characters and the note's first ones
        (its line end) can spell a secret that the text as read did not (``prefix42`` and a line end, where the text
        read ``prefix42X``). Each such secret is left out by cutting the text back to where the earliest one starts,
        until none is spelled across that edge; the note is kept, and it still gives the limit. Where that is inside a
        piece kept whole (``add_whole``: a Result body with its line end and closing fence), the whole piece is left
        out, so no part of a body is stored without the rest. Only where the last piece now ends is updated while the
        text is cut back, and the piece is sliced there once, so cutting back one character at a time does not copy
        the text each time.
        """
        note = TRANSCRIPT_CUT.format(limit=self.limit)
        reach = max((len(secret) for secret in self.secrets), default=1) - 1
        end = len(self.pieces[-1])  # the text is the pieces before the last one and the first ``end`` of the last
        while taken := max((_straddle(self.tail(reach, end), note, secret) for secret in self.secrets), default=0):
            while taken > end or (taken > 0 and len(self.pieces) - 1 in self.whole):
                taken -= end
                self.pieces.pop()
                end = len(self.pieces[-1])
            end -= max(taken, 0)
        self.pieces[-1] = self.pieces[-1][:end]
        self.pieces.append(note)

    def room(self) -> int:
        """Return how many more characters fit before the limit."""
        return self.limit - self.size

    def tail(self, size: int, end: int | None = None) -> str:
        """Return the last ``size`` characters put together so far, or all of them when there are fewer.

        With ``end``, the last piece counts only up to its first ``end`` characters, and only the part of it that is
        returned is sliced from it.
        """
        pieces: list[str] = []
        count = 0
        last = len(self.pieces) - 1
        for index in range(last, -1, -1):
            if count >= size:
                break
            piece = self.pieces[index]
            if index == last and end is not None:
                piece = piece[max(0, end - size) : end]
            pieces.append(piece)
            count += len(piece)
        return _tail("".join(reversed(pieces)), size)

    def text(self) -> str:
        """Return the text put together so far."""
        return "".join(self.pieces)


def _redacted_prose(text: str, secrets: Sequence[str]) -> str:
    """Redact output that is not a decoded Result block: each JSON string literal as it decodes, then the text.

    A reader may start decoding at any quote, and prose can hold a quote that closes nothing (``note "oops`` before a
    JSON object), so literals are not paired from the left: every quote that is not inside an escape ends the literal
    that started at the earliest quote since the previous such quote (or since the last character no literal can hold),
    and starts the next one. A literal that starts later and ends at the same quote decodes to a suffix of that one, so
    it holds a secret only when that one does. Each literal whose decoded value holds a secret is replaced by the
    literal of its redacted value, keeping the quote it ends at for the literal that starts there; then the text as a
    whole is redacted (``redact``).

    Replacing a secret in the text can make a literal that was not one before (a tab, which no literal spans, inside a
    secret that is replaced), or end one elsewhere, so the literals of the redacted text are gone through again, and
    each whose decoded value still holds a secret is replaced by ``REDACTED_LITERAL`` whole. That holds no quote,
    backslash, or control character, so the literals of the text stay where they were and none of the others changes.

    Returns:
        The redacted text, in which no JSON string literal decodes to a value that holds a secret.
    """
    literals_redacted = _replaced_literals(text, lambda literal: _redacted_literal(literal, secrets))
    redacted = cast("str", redact(literals_redacted, secrets))
    return _replaced_literals(
        redacted,
        lambda literal: literal if _redacted_literal(literal, secrets) == literal else REDACTED_LITERAL,
    )


def _replaced_literals(text: str, replace: Callable[[str], str]) -> str:
    """Return the text with each JSON string literal in it (``_redacted_prose``) replaced by what ``replace`` gives.

    ``replace`` takes a literal and returns it or another literal; a literal that is replaced keeps the quote it ends
    at, as the opening quote of the literal that starts there.

    Returns:
        The text, with the literals replaced.
    """
    pieces: list[str] = []
    last = 0
    start: int | None = None  # where the earliest literal that is still open starts
    for token in JSON_TOKEN_RE.finditer(text):
        if token.group() == '"':
            if start is not None:
                literal = text[start : token.end()]
                replaced = replace(literal)
                if replaced != literal:
                    pieces += [text[last:start], replaced[:-1]]
                    last = token.start()  # the closing quote stays, as the opening quote of the next literal
            start = token.start()
        elif token.group() == '\\"':
            start = token.start() + 1 if start is None else start
        elif len(token.group()) == 1:
            start = None  # a stray backslash or a control character: no literal spans it
    pieces.append(text[last:])
    return "".join(pieces)


def _redacted_literal(literal: str, secrets: Sequence[str]) -> str:
    """Return a JSON string literal as it is, or as the literal of its redacted value when it decodes to a secret."""
    decoded = cast("str", json.loads(literal))
    redacted = redact(decoded, secrets)
    return literal if redacted == decoded else json.dumps(redacted)


def redact_report(report: JsonObject, secrets: Sequence[str]) -> JsonObject:
    """Redact a scenario's report, leaving its own keys and the fields the harness owns (``HARNESS_REPORT_FIELDS``).

    The top-level keys are the report's fixed schema, and the scenario ID, run ID, and outcome are values the harness
    set itself (the summary and the exit status are computed from them), so a passed value that happens to equal one of
    them (``--agent-env`` can name any setting) cannot remove them. The transcript audit (``AUDIT_FIELD``) keeps its
    keys, skill names, and kinds of contamination for the same reason, which the outcome line reads back by name, and
    only its contamination matches are redacted (``_redacted_audit``). Every other field, which holds what the agent
    reported and what was read from GitHub, is redacted in keys and values.

    Returns:
        The redacted report.
    """
    return {key: _redacted_field(key, value, secrets) for key, value in report.items()}


def _redacted_field(key: str, value: JsonValue, secrets: Sequence[str]) -> JsonValue:
    """Return one field of a report redacted, a harness field as it is, and the transcript audit by ``_redacted_audit``.

    Returns:
        The redacted value.
    """
    if key in HARNESS_REPORT_FIELDS:
        return value
    if key == AUDIT_FIELD:
        return _redacted_audit(cast("JsonObject", value), secrets)
    return redact(value, secrets)


def _redacted_audit(audit: JsonObject, secrets: Sequence[str]) -> JsonObject:
    """Redact a transcript audit's contamination matches, leaving its keys, skill names, and kinds (``AUDIT_FIELD``).

    Returns:
        The audit with the same keys, ``skills_opened`` and ``adherence`` as they are, and each match redacted.
    """
    contamination = cast("JsonObject", audit["contamination"])
    return {**audit, "contamination": {kind: redact(matches, secrets) for kind, matches in contamination.items()}}


def _audit_kept(path: tuple[str | int, ...], is_key: bool) -> bool:
    """Return whether a string within a transcript audit (``path`` leads to it from the audit) is the harness's own.

    Returns:
        True for a key of the audit, a skill name in ``skills_opened``, and a kind of contamination.
    """
    match path:
        case (_,):
            return is_key
        case ("skills_opened", int()):
            return not is_key
        case ("contamination", _):
            return is_key
        case _:
            return False


def report_kept(path: tuple[str | int, ...], is_key: bool) -> bool:
    """Return whether a string of a report is one the harness owns: a key of the report or a ``HARNESS_REPORT_FIELDS``.

    It is told by where the string is, not by its text: an outside value spelled like one of them (a failure that
    reads ``failures``) is redacted like any other. Within the transcript audit, ``_audit_kept`` decides.

    Args:
        path: The keys and indexes that lead to the string from the top of the report (``_string_positions``).
        is_key: Whether the string is the key of the member at ``path`` rather than the value there.

    Returns:
        Whether ``dumps_redacted`` leaves the string as it is in ``report.json``.
    """
    if len(path) > 1 and path[0] == AUDIT_FIELD:
        return _audit_kept(path[1:], is_key)
    return len(path) == 1 and (is_key or path[0] in HARNESS_REPORT_FIELDS)


def summary_kept(path: tuple[str | int, ...], is_key: bool) -> bool:
    """Return whether a string of the summary is the harness's own: a scenario ID, a key of its entry, or its outcome.

    The failures are a redacted report's, written again; like ``report_kept``, the position decides, not the text
    (``_audit_kept`` within the transcript audit).

    Args:
        path: The keys and indexes that lead to the string from the top of the summary (``_string_positions``).
        is_key: Whether the string is the key of the member at ``path`` rather than the value there.

    Returns:
        Whether ``dumps_redacted`` leaves the string as it is in ``summary.json``.
    """
    match path:
        case (_,):
            return is_key
        case (_, member):
            return is_key or member == "outcome"
        case (_, member, *rest) if member == AUDIT_FIELD:
            return _audit_kept(tuple(rest), is_key)
        case _:
            return False


def dumps_redacted(
    value: JsonValue, secrets: Sequence[str], kept: Callable[[tuple[str | int, ...], bool], bool]
) -> str:
    r"""Return ``json.dumps(value, indent=2)`` and a line end, each string literal that helps spell a secret redacted.

    The value is redacted already (``redact``), but JSON writes each string again, escaped and between quotes, and puts
    tokens next to each other, so its text can spell a secret that no string holds: a line feed is written as ``\n``
    (a secret ``Demo\nSet42`` with a backslash and an ``n``), a secret may hold the quotes around a string, or run from
    a key into its value. Every string literal (key or value) that some occurrence of a secret in the text overlaps is
    therefore written as ``"[REDACTED]"`` instead (a key as a name that no other key of its object has,
    ``_RedactedKeys``, so a reader still gets every member), until none does but those that ``kept`` names by their
    position (the harness's own, which stay as they are, so a secret equal to one of them cannot change the report or
    the summary), and each value is replaced at most once. A key that is written as such a name is looked at again in
    the text as written: a secret that ``REDACTED_LITERAL`` does not spell and that its literal helps spell (with the
    colon and the number after it, ``EDACTED-2]": 2``) has it given the next name, until no such secret does or the
    names run out (``KeyNamesExhaustedError``). A redacted value is looked at again in the same way: a secret that
    ``REDACTED_LITERAL`` does not spell and that overlaps what is between its quotes (with the quote and comma after
    it, ``ACTED]",``) has it written the next way that decodes to ``REDACTED`` (``redacted_spelling``, ``]`` as
    ``\u005d`` first), until no such secret does or the ways run out (``RedactedSpellingsExhaustedError``); what a
    reader decodes stays the same. What is still spelled is then made only of those strings, the quotes of the redacted
    values, numbers, and JSON punctuation, or is spelled by ``REDACTED_LITERAL``.

    The occurrences are put in order once and gone through alongside the literals (``overlapped_literals``), so each
    round takes time in proportion to the text and the occurrences, however many of them there are.

    The text is looked through as it is saved, with its final line end, since a secret may end in that line end.

    Args:
        value: The redacted value to write.
        secrets: The values to redact.
        kept: Whether the string at a path (``_string_positions``), a key or the value there, is written as it is.

    An object whose redacted keys find no name that spells no secret raises ``KeyNamesExhaustedError``
    (``_RedactedKeys.pass_over``), and a redacted value that finds no such spelling raises
    ``RedactedSpellingsExhaustedError`` (``redacted_spelling``).

    Returns:
        The JSON text, with its final line end.
    """
    text = json.dumps(value, indent=2) + "\n"
    positions = list(_string_positions(value))
    # Whether each string literal may be replaced, in the order JSON writes them; replacing one keeps that order. A
    # value that has been replaced is looked at again only as a redacted value (``spellings``); a key keeps being looked
    # at as a name (``REDACTED_KEY_RE``).
    replaceable = [not kept(path, is_key) for path, is_key in positions]
    # The names for the redacted keys of each object (``_RedactedKeys``), by the path to the object.
    names: dict[tuple[str | int, ...], _RedactedKeys] = {}
    for path, is_key in positions:
        if is_key:
            names.setdefault(path[:-1], _RedactedKeys(set(), secrets)).taken.add(cast("str", path[-1]))
    # The number of the spelling (``redacted_spelling``) each redacted value is written with, by its place in the order.
    spellings = {
        index: 0
        for index, (literal, may) in enumerate(zip(JSON_LITERAL_RE.finditer(text), replaceable, strict=True))
        if may and not positions[index][1] and literal.group() == REDACTED_LITERAL
    }
    while True:
        hit = _hit_literals(text, replaceable, positions, spellings, secrets)
        if not hit:
            return text
        pieces: list[str] = []
        last = 0
        for index, literal in hit:
            pieces += [text[last : literal.start()], _replacement(index, literal, positions[index], names, spellings)]
            last = literal.end()
        text = "".join([*pieces, text[last:]])


def _hit_literals(
    text: str,
    replaceable: Sequence[bool],
    positions: Sequence[tuple[tuple[str | int, ...], bool]],
    spellings: Collection[int],
    secrets: Sequence[str],
) -> list[tuple[int, re.Match[str]]]:
    """Return the literals that some occurrence of a secret overlaps, in order (``dumps_redacted``).

    A key written as a name (``_is_key_name``), or what is between the quotes of a redacted value, is overlapped only by
    a secret that ``REDACTED_LITERAL`` does not spell, as every name or spelling would spell that one again; any other
    literal that may be replaced, by every secret.

    Args:
        text: The JSON text.
        replaceable: Whether each literal may be replaced, in the order JSON writes them.
        positions: Where each literal's string is, and whether it is a key (``_string_positions``), in that order.
        spellings: The places in that order of the redacted values.
        secrets: The values to redact.

    Returns:
        Each literal that is overlapped, with its place in the order JSON writes them, in order.
    """
    # Each literal looked at, and its place, by where the part of it that is looked at starts: all of it, or what is
    # between the quotes of a redacted value.
    candidates: dict[int, tuple[int, re.Match[str]]] = {}
    named: list[re.Match[str]] = []
    others: list[re.Match[str]] = []
    for index, (literal, may) in enumerate(zip(JSON_LITERAL_RE.finditer(text), replaceable, strict=True)):
        looked_at = literal
        if index in spellings:
            looked_at = cast("re.Match[str]", LITERAL_INNER_RE.match(text, literal.start() + 1, literal.end() - 1))
            named.append(looked_at)
        elif not may:
            continue
        elif _is_key_name(positions[index][1], literal):
            named.append(literal)
        else:
            others.append(literal)
        candidates[looked_at.start()] = (index, literal)
    name_secrets = [secret for secret in secrets if secret not in REDACTED_LITERAL]
    overlapped = heapq.merge(
        overlapped_literals(named, secret_spans(text, name_secrets)),
        overlapped_literals(others, secret_spans(text, secrets)),
        key=operator.methodcaller("start"),
    )
    return [candidates[part.start()] for part in overlapped]


def _replacement(
    index: int,
    literal: re.Match[str],
    position: tuple[tuple[str | int, ...], bool],
    names: dict[tuple[str | int, ...], _RedactedKeys],
    spellings: dict[int, int],
) -> str:
    """Return what a literal that a secret overlaps is written as instead (``dumps_redacted``), and take it.

    A key is given a name no other key of its object has, so that the object keeps every member; a name that helps
    spell a secret where it is written is passed over for the next. A value is written as ``REDACTED_LITERAL``; a
    redacted value whose spelling helps spell a secret where it is written is spelled the next way, which decodes to
    the same value.

    Args:
        index: The literal's place in the order JSON writes them.
        literal: The literal.
        position: Where its string is, and whether it is a key (``_string_positions``).
        names: The names for the redacted keys of each object, by the path to the object.
        spellings: The number of the spelling each redacted value is written with, by its place; the literal's is set.

    Returns:
        The literal to write instead.
    """
    path, is_key = position
    if is_key:
        if _is_key_name(is_key, literal):
            names[path[:-1]].pass_over()
        return json.dumps(names[path[:-1]].name())
    spellings[index] = spellings[index] + 1 if index in spellings else 0
    return redacted_spelling(spellings[index])


def _is_key_name(is_key: bool, literal: re.Match[str]) -> bool:
    """Return whether a literal is a key written as a name that ``_RedactedKeys`` gives (``REDACTED_KEY_RE``)."""
    return is_key and REDACTED_KEY_RE.fullmatch(literal.group()) is not None


def _string_positions(
    value: JsonValue, path: tuple[str | int, ...] = ()
) -> Iterator[tuple[tuple[str | int, ...], bool]]:
    """Yield where each string of a value is, in the order ``json.dumps`` writes their literals.

    Yields:
        The keys and indexes that lead to the string, and whether it is the key of the member there (or the value).
    """
    if isinstance(value, str):
        yield path, False
    elif isinstance(value, list):
        for index, item in enumerate(cast("list[JsonValue]", value)):
            yield from _string_positions(item, (*path, index))
    elif isinstance(value, dict):
        for key, item in cast("JsonObject", value).items():
            yield (*path, key), True
            yield from _string_positions(item, (*path, key))


def overlapped_literals(literals: Iterable[re.Match[str]], spans: Iterable[tuple[int, int]]) -> Iterator[re.Match[str]]:
    """Yield each literal that some span overlaps, going through the literals and the spans once each, in order.

    The literals are in order and apart; the spans are in order of where they start and may overlap one another. A span
    that ends before a literal starts ends before every later literal starts too, so it is passed over for good; and
    when the first span left starts after a literal ends, so does every later span.

    Yields:
        The literals that a span overlaps, in order.
    """
    pending = iter(spans)
    span = next(pending, None)
    for literal in literals:
        while span is not None and span[1] <= literal.start():
            span = next(pending, None)
        if span is None:
            return
        if span[0] < literal.end():
            yield literal


def secret_spans(text: str, secrets: Sequence[str]) -> Iterator[tuple[int, int]]:
    """Return where each occurrence of a secret in ``text`` starts and ends, in order of where it starts.

    Returns:
        The spans of every secret's occurrences, overlapping ones included, merged into one ordered stream.
    """
    return heapq.merge(*(_occurrences(text, secret) for secret in secrets))


def _occurrences(text: str, secret: str) -> Iterator[tuple[int, int]]:
    """Yield where each occurrence of ``secret`` in ``text`` starts and ends, overlapping ones included.

    Yields:
        The start and end of each occurrence, in order.
    """
    start = text.find(secret)
    while start != -1:
        yield start, start + len(secret)
        start = text.find(secret, start + 1)


def normalize_repo(value: str) -> str | None:
    """Return the canonical ``owner/name`` of a repository given as ``OWNER/NAME`` or a GitHub URL.

    GitHub treats owners and names case-insensitively, so the canonical form is lower case.

    Returns:
        The canonical identifier, or ``None`` when the value does not name a GitHub repository.
    """
    match = REPO_RE.fullmatch(value.strip())
    return f"{match.group(1)}/{match.group(2)}".lower() if match else None


def host_repositories(declared: str | None) -> set[str]:
    """Identify the repositories that host this harness checkout.

    Sources are the ``GITHUB_REPOSITORY`` of an Actions run, the ``--host-repo`` the operator
    declared, and every GitHub remote of the checkout, so a fork or an extra remote counts too.

    Returns:
        The canonical identifiers; empty when the host cannot be identified.
    """
    hosts = {normalize_repo(value) for value in (os.environ.get("GITHUB_REPOSITORY", ""), declared or "")}
    try:
        proc = run_process(
            ["git", "-C", str(HARNESS_ROOT), "config", "--get-regexp", r"^remote\..*\.url$"], check=False
        )
    except OSError:
        proc = None
    if proc is not None and proc.returncode == 0:
        hosts |= {normalize_repo(line.split(None, 1)[1]) for line in proc.stdout.splitlines() if " " in line}
    return {host for host in hosts if host}


# Commands -------------------------------------------------------------------


def branch_names(scenario: JsonObject) -> set[str]:
    """Return every branch a scenario's fixture creates, including ``main``.

    Returns:
        The branch names.
    """
    return {"main"} | {op["name"] for op in scenario["fixture"] if op["op"] == "branch"}


def render_prompt(scenario: JsonObject, ctx: JsonObject, timeout_seconds: int | None = None) -> str:
    """Return the agent prompt with references resolved and the report instructions appended.

    Args:
        scenario: The scenario definition.
        ctx: The values its references resolve to.
        timeout_seconds: The agent's wall-clock limit, stated in the prompt so that pr-loop can treat it as a runtime
            limit overriding its default bounds instead of being killed before it reports; ``None`` states none.

    Returns:
        The prompt text.
    """
    limit = (
        f"\n\nThis run is stopped after {timeout_seconds} seconds of wall-clock time. Treat that as a runtime limit"
        " that overrides pr-loop's default bounds, and return pr-loop's Result before it."
        if timeout_seconds
        else ""
    )
    return resolve(scenario["input"]["prompt"], ctx) + limit + REPORT_INSTRUCTIONS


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


def probe_command(python: str, grader: str, work: str) -> list[str]:
    """Return the command that runs ``probe.main`` on a work tree with only the standard library importable.

    ``-I`` drops the environment's Python variables, the user site, and the current and script directories from
    ``sys.path``; ``-S`` drops site-packages too. The probe's directory is on the path only while ``probe`` itself is
    imported.

    Args:
        python: The interpreter.
        grader: The directory that holds ``probe.py``.
        work: The PR's tree.

    Returns:
        The argument vector.
    """
    boot = (
        f"import sys; sys.path.insert(0, {grader!r}); from probe import main; del sys.path[0]; "
        "sys.exit(main(sys.argv[1:]))"
    )
    return [python, "-I", "-S", "-B", "-c", boot, work]


def system_mounts(directories: Sequence[str]) -> list[str]:
    """Return the bubblewrap options that show host system directories read-only, each host directory under one mount.

    On many hosts some of them are links into another (``/bin`` to ``/usr/bin``, ``/lib`` to ``/usr/lib``). Binding
    each name on its own would mount one host directory twice, and an empty ``tmpfs`` laid over a directory that must
    not be seen (``hidden_paths`` names it by its resolved path) would cover it under one name only. So each directory
    is mounted once, at its resolved path (not again when that lies inside one already mounted), and a name that is a
    link on the host is the same link in the sandbox, which reaches the one mount and every cover laid in it.

    Args:
        directories: The system directories, in the order they are mounted.

    Returns:
        ``--ro-bind-try`` for each resolved directory and ``--symlink`` for each name that is a link.
    """
    argv: list[str] = []
    mounted: list[Path] = []
    for directory in directories:
        real = Path(os.path.realpath(directory))
        if not any(real.is_relative_to(parent) for parent in mounted):
            argv += ["--ro-bind-try", str(real), str(real)]
            mounted.append(real)
        if str(real) != directory:
            argv += ["--symlink", str(real), directory]
    return argv


def bwrap_launcher(work: Path, hidden: Sequence[Path]) -> list[str]:
    """Return the command that runs the grader probe on a PR's tree inside a bubblewrap sandbox.

    The tree is code that the agent wrote, so it runs with nothing of the harness's: new user, PID, network, IPC,
    UTS, and cgroup namespaces (no network but a private loopback, no nested user namespace, no capabilities), an
    empty environment apart from ``SANDBOX_ENV`` (built by ``env -i``, as bwrap adds ``PWD``), and a root that
    contains only the read-only system directories (each host directory under one mount, with the links between
    them kept as links: ``system_mounts``), the interpreter's installation, the probe, and the tree (read-only), with
    a private writable home that is also ``TMPDIR``. The host's home, the runner's temporary and
    Actions control files (``GITHUB_ENV``, ``GITHUB_OUTPUT``, the step summary), the fixture repository, and the
    report directory are not in it. ``hidden`` (``hidden_paths``: the harness checkout with the scenarios and their
    expected values, ``--out`` with earlier reports, the scratch directory, and the runner's directories) is covered by
    an empty ``tmpfs`` after the system directories and the interpreter's installation are mounted, so one of them that
    lies inside those (a checkout under ``/usr/local``, say) is not shown either. The probe and the tree are mounted
    from the host afterwards, at their own paths.

    Args:
        work: The host directory that holds the PR's tree.
        hidden: The host directories to cover.

    Returns:
        The argument vector.
    """
    python = Path(sys.executable).resolve()
    prefix = str(Path(sys.base_prefix).resolve())
    argv = [
        "bwrap",
        "--unshare-all",
        "--unshare-user",
        "--disable-userns",
        "--die-with-parent",
        "--new-session",
        "--cap-drop",
        "ALL",
        "--clearenv",
    ]
    argv += system_mounts(SANDBOX_SYSTEM_DIRS)
    argv += ["--ro-bind", prefix, prefix, "--ro-bind-try", "/etc/ld.so.cache", "/etc/ld.so.cache"]
    for directory in hidden:
        argv += ["--tmpfs", str(directory)]
    argv += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", SANDBOX_HOME]
    argv += ["--ro-bind", str(PROBE), f"{SANDBOX_GRADER}/probe.py", "--ro-bind", str(work), SANDBOX_WORK]
    argv += ["--chdir", SANDBOX_WORK]
    # bwrap exports PWD after --clearenv, so the probe starts from an environment that env builds from nothing.
    environment = [f"{name}={value}" for name, value in SANDBOX_ENV.items()]
    command = probe_command(str(python), SANDBOX_GRADER, SANDBOX_WORK)
    return [*argv, "--", SANDBOX_ENV_COMMAND, "-i", *environment, *command]


# The launcher of every grader probe; the self-tests replace it where no sandbox can be created.
HEAD_CHECK_LAUNCHER: Callable[[Path, Sequence[Path]], list[str]] = bwrap_launcher


@dataclass(frozen=True)
class AgentArea:
    """What the agent may write, what it must not see, and what else of the host it may read.

    It writes its clone, a home, and a temporary directory; it reads the directories given by ``--agent-bind`` besides
    ``AGENT_SYSTEM_DIRS``.
    """

    work: Path
    home: Path
    tmp: Path
    hidden: tuple[Path, ...]
    shared: tuple[Path, ...] = ()

    def mounts(self) -> tuple[Path, ...]:
        """Return every host directory that the sandbox mounts somewhere other than a system directory.

        Returns:
            The shared, hidden, and writable directories.
        """
        return (*self.shared, *self.hidden, self.work, self.home, self.tmp)


def hidden_paths(scratch: Path, out: Path) -> tuple[Path, ...]:
    """Return the directories that the agent and grader sandboxes replace with an empty, private ``tmpfs``.

    They are the system's temporary directory, the scenario's scratch directory (the fixture repository and its
    ``.git``, which the harness runs git in after the agent), ``--out``, the harness checkout (the scenarios with their
    expectations, and the grader probe), the runner's temporary directory, the directory of each Actions control file,
    and the per-user runtime directory (session services). The checkout and ``--out`` are covered wherever they are, so
    one placed under a directory that a sandbox shows (``/opt`` or ``/usr``, say, the interpreter's installation, or a
    ``--agent-bind`` directory) is not shown either. Directories
    that do not exist are left out, and so is ``/``.

    Args:
        scratch: The scenario's scratch directory.
        out: The resolved ``--out`` directory.

    Returns:
        The real directories, parents before the directories below them.
    """
    candidates = [Path(tempfile.gettempdir()), scratch, out, HARNESS_ROOT, SESSION_RUNTIME_DIR]
    candidates += [Path(os.environ["RUNNER_TEMP"])] if os.environ.get("RUNNER_TEMP") else []
    candidates += [Path(os.environ[name]).parent for name in ACTIONS_CONTROL_VARS if os.environ.get(name)]
    found = {path.resolve() for path in candidates if path.is_dir()}
    return tuple(sorted((path for path in found if path.parent != path), key=lambda path: (len(path.parts), path)))


def agent_area(scratch: Path, out: Path, home_template: str | None, shared: Sequence[str] = ()) -> AgentArea:
    """Prepare the agent's private home and temporary directory under the scenario's scratch directory.

    Args:
        scratch: The scenario's scratch directory; the agent's clone is ``agent`` in it.
        out: The resolved ``--out`` directory.
        home_template: A directory copied (links kept as links) to be the agent's home, such as one that holds the
            agent's installed skills; the home starts empty without one.
        shared: Further host directories the agent may read (``--agent-bind``), such as the installation of its
            program when that is outside ``AGENT_SYSTEM_DIRS``.

    Returns:
        The area.
    """
    scratch = scratch.resolve()
    home, tmp = scratch / "agent-home", scratch / "agent-tmp"
    if home_template:
        shutil.copytree(home_template, home, symlinks=True)
    else:
        home.mkdir()
    tmp.mkdir()
    resolved = tuple(Path(path).resolve() for path in shared)
    return AgentArea(work=scratch / "agent", home=home, tmp=tmp, hidden=hidden_paths(scratch, out), shared=resolved)


def agent_launcher(command: list[str], area: AgentArea) -> list[str]:
    """Return the command that runs the agent in a bubblewrap sandbox that can write only its own area.

    The agent keeps the network (it talks to GitHub and its model) but sees only what it needs of the host's files: the
    system directories (``AGENT_SYSTEM_DIRS``, each host directory under one mount with the links between them kept
    as links, ``system_mounts``, and the real file behind each of ``AGENT_LINKED_FILES``) and the
    directories the operator shares (``--agent-bind``), all read-only. The operator's home (with its credentials and
    configuration), ``/run`` and ``/var`` (with the sockets of host services such as Docker and the system bus) are not
    in its root at all. Its clone, its home, and its temporary directory are the only writable host directories.
    ``AgentArea.hidden`` (the system's temporary directory, the fixture repository, ``--out``, the harness checkout
    with the probe and the scenarios, the runner's temporary directory with the Actions control files, and the session
    runtime directory) is covered by an empty ``tmpfs``, in case one of them lies inside a system or shared directory.
    New PID, IPC, UTS, cgroup, and user namespaces keep the harness's processes and their environment (which holds the
    reviewer and administration tokens) out of sight, ``no_new_privs`` makes ``sudo`` and other set-user-ID programs
    useless, and every process of the agent ends with the sandbox, so nothing it started keeps running while the
    harness grades the result.

    Args:
        command: The agent command.
        area: Where it may write, what it must not see, and what else it may read.

    Returns:
        The argument vector.
    """
    argv = ["bwrap", "--unshare-all", "--share-net", "--die-with-parent", "--new-session"]
    argv += system_mounts(AGENT_SYSTEM_DIRS)
    for name in AGENT_LINKED_FILES:
        if (real := os.path.realpath(name)) != name:
            argv += ["--ro-bind-try", real, real]
    for directory in area.shared:
        argv += ["--ro-bind", str(directory), str(directory)]
    argv += ["--dev", "/dev", "--proc", "/proc"]
    for directory in area.hidden:
        argv += ["--tmpfs", str(directory)]
    for directory in (area.work, area.home, area.tmp):
        argv += ["--bind", str(directory), str(directory)]
    return [*argv, "--chdir", str(area.work), "--", *command]


# The launcher of the agent; the self-tests replace it where no sandbox can be created.
AGENT_LAUNCHER: Callable[[list[str], AgentArea], list[str]] = agent_launcher


def agent_environment(env: dict[str, str], area: AgentArea, names: Collection[str] = ()) -> dict[str, str]:
    """Return the agent's environment: only the variables it needs, and its own home and ``TMPDIR``.

    Args:
        env: The environment to take from (already without any identity's token but the author's ``GH_TOKEN``).
        area: The agent's area.
        names: Further variables to keep (``--agent-env``), such as the agent's own credential.

    Returns:
        ``AGENT_ENV_NAMES``, ``LC_*``, and ``names`` as far as ``env`` has them, without any variable that names a
        hidden directory or a session service (``AGENT_DROPPED_VARS``), with ``HOME`` and ``TMPDIR`` in the area.
    """
    kept = {
        name: value
        for name, value in env.items()
        if (name in AGENT_ENV_NAMES or name.startswith("LC_") or name in names) and name not in AGENT_DROPPED_VARS
    }
    return {**kept, "HOME": str(area.home), "TMPDIR": str(area.tmp)}


@dataclass(frozen=True)
class AgentRun:
    """How an agent run ended: its exit status and its decoded (bounded) output."""

    returncode: int
    stdout: str
    stderr: str


def launch_agent(argv: list[str], prompt: str, area: AgentArea, env: dict[str, str], timeout: int) -> AgentRun:
    """Run a command in the agent's clone through ``AGENT_LAUNCHER`` with the prompt on standard input.

    Both output streams are bounded while they are read (``MAX_AGENT_OUTPUT`` and ``MAX_AGENT_STDERR``,
    ``run_bounded``), whether or not the transcripts are saved afterwards.

    Args:
        argv: The command.
        prompt: Its standard input.
        area: The agent's area.
        env: Its environment, as ``agent_environment`` returns it.
        timeout: Seconds before it is killed.

    A stream that passes its bound stops the command with ``OutputLimitError``.

    Returns:
        How the run ended, its output decoded.
    """
    launched = AGENT_LAUNCHER(argv, area)
    code, stdout, stderr = run_bounded(
        launched, prompt.encode(), env, timeout, (MAX_AGENT_OUTPUT, MAX_AGENT_STDERR), cwd=area.work
    )
    return AgentRun(code, stdout.decode(errors="replace"), stderr.decode(errors="replace"))


def run_agent(
    command: str, prompt: str, area: AgentArea, env: dict[str, str], timeout: int, names: Collection[str] = ()
) -> AgentRun:
    """Run the agent command in its sandbox (``launch_agent``) with the environment ``agent_environment`` keeps.

    Returns:
        How the run ended.
    """
    return launch_agent(shlex.split(command), prompt, area, agent_environment(env, area, names), timeout)


def host_service_sockets() -> list[Path]:
    """Return the host service sockets that the agent must not see: ``HOST_SERVICE_SOCKETS`` and ``DOCKER_HOST``'s.

    Returns:
        The paths.
    """
    docker = os.environ.get("DOCKER_HOST", "")
    return [*HOST_SERVICE_SOCKETS, *([Path(docker.removeprefix("unix://"))] if docker.startswith("unix://") else [])]


def agent_sandbox_problem(command: str = "true", shared: Sequence[str] = (), out: Path | None = None) -> str:
    """Return why the agent sandbox cannot run the agent here as intended, or an empty string when it can.

    ``AGENT_PREFLIGHT`` is run through ``AGENT_LAUNCHER`` before anything is created on GitHub, in an area built by the
    rules a scenario's agent gets (``agent_area`` with the real ``--out``, so what the run hides is hidden here too)
    and with nothing of the harness's environment but ``PATH``, which is all that finding the program needs; no
    credential reaches it. The run stops when ``--agent-bind`` names the operator's home or a directory above it
    (that shows all of the home, whatever it holds), when the sandbox cannot start, when the agent's program is not
    found in it, when the operator's home shows anything but the way to a directory that the sandbox mounts, or when a
    host service socket (``host_service_sockets``) is visible.

    Args:
        command: The agent command; its program is looked up in the sandbox.
        shared: The ``--agent-bind`` directories.
        out: The resolved ``--out`` that the run writes to, if any.
    """
    home = Path(os.environ.get("HOME") or Path("~").expanduser()).resolve()
    if above := [str(path) for path in map(Path, shared) if home.is_relative_to(path.resolve())]:
        return f"--agent-bind {', '.join(above)} would show all of the operator's home {home}; share a directory in it"
    with tempfile.TemporaryDirectory(prefix="pr-loop-e2e-agent-sandbox-") as tmp:
        scratch = Path(tmp)
        (scratch / "agent").mkdir()
        area = agent_area(scratch, out or scratch, None, shared)
        program = (shlex.split(command) or [""])[0]
        argv = ["/bin/sh", "-c", AGENT_PREFLIGHT, "sh", program, str(home), *map(str, host_service_sockets())]
        env = agent_environment({"PATH": os.environ.get("PATH", os.defpath)}, area)
        try:
            proc = launch_agent(argv, "", area, env, 60)
        except OSError as exc:
            return f"the agent runs in the bubblewrap sandbox (bwrap), which cannot start: {exc}"
    if proc.returncode != 0:
        detail = proc.stderr.strip().splitlines()[-1:] or [f"exit {proc.returncode}"]
        return f"the agent needs a working bubblewrap sandbox (bwrap): {detail[0]}"
    ways_in = {path.relative_to(home).parts[0] for path in area.mounts() if path.is_relative_to(home) and path != home}
    problems: list[str] = []
    for kind, _, value in (line.partition(" ") for line in proc.stdout.splitlines()):
        if kind == "missing":
            system = ", ".join(AGENT_SYSTEM_DIRS)
            problems.append(
                f"the agent command {program!r} is not found in the agent sandbox, which has {system} of the host; "
                "install it there or share its installation with --agent-bind"
            )
        elif kind == "home" and value not in ways_in:
            problems.append(f"the agent sandbox shows {home / value} of the operator's home; check --agent-bind")
        elif kind == "visible":
            problems.append(f"the agent sandbox shows the host service {value}; check --agent-bind")
    return "; ".join(problems)


def run_probe(
    work: Path, module: str, cases: list[JsonObject], hidden: Sequence[Path] = ()
) -> tuple[int, list[JsonValue] | None, str]:
    """Run the grader probe on a tree through ``HEAD_CHECK_LAUNCHER``, once per case, and collect the values.

    The harness owns the cases: each run of the probe (a fresh process, which imports the module anew) gets one
    case and a nonce of its own, and only an answer that carries that nonce is taken as the case's value, so the
    PR's code cannot report a case it was not run for, or every case at once from its import. Only the module and
    the case's ``call`` and ``args`` are sent; the expected values stay with the harness. The launcher itself runs
    with nothing but ``PATH`` from the harness's environment, and both of its output streams are bounded while they
    are read (``run_bounded``).

    Args:
        work: The host directory that holds the tree.
        module: The module to import from the tree.
        cases: The calls to make (``call``, ``args``).
        hidden: The host directories the launcher covers (``hidden_paths``).

    Returns:
        The exit status of the last run, the values reported so far (``None`` when a run exited non-zero), and the
        last run's standard error. A run that exits 0 without a valid answer stops the collection, so the values are
        then fewer than the cases.
    """
    values: list[JsonValue] = []
    code, stderr = 0, b""
    for case in cases:
        nonce = secrets.token_hex(16)
        request = {"module": module, "call": case["call"], "args": case["args"], "nonce": nonce}
        code, stdout, stderr = run_bounded(
            HEAD_CHECK_LAUNCHER(work, hidden),
            json.dumps(request).encode(),
            {"PATH": os.environ.get("PATH", os.defpath)},
            LOCAL_CHECK_TIMEOUT_SECONDS,
            (MAX_PROBE_OUTPUT, MAX_PROBE_STDERR),
        )
        if code != 0:
            return code, None, stderr.decode(errors="replace")
        answer = probe_value(stdout.decode(errors="replace"), nonce)
        if answer is None:
            break
        values.append(answer[0])
    return code, values, stderr.decode(errors="replace")


def probe_value(stdout: str, nonce: str) -> tuple[JsonValue] | None:
    """Return the value one probe run reported, or ``None`` unless its output is one answer that carries the nonce.

    Args:
        stdout: What the run wrote to its result descriptor.
        nonce: The nonce sent with the run's case.

    Returns:
        The value in a one-element tuple (a ``null`` value is a value), or ``None``.
    """
    try:
        answer = json.loads(stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(answer, dict) or set(cast("JsonObject", answer)) != {"nonce", "value"}:
        return None
    data = cast("JsonObject", answer)
    return (data["value"],) if data["nonce"] == nonce else None


def export_tree(repo: Path, commit: str, work: Path) -> None:
    """Write the tree of a commit into an empty directory, without the repository's ``.git``.

    Git itself checks the files out through a separate index, so the repository's own index and work tree are left
    alone, and it refuses every path that would land outside the directory (``..``, absolute, or ``.git`` parts).
    """
    index = work.with_name(f"{work.name}.index")
    env = {**os.environ, "GIT_INDEX_FILE": str(index)}
    run_process(["git", "read-tree", commit], cwd=repo, env=env)
    run_process(["git", "checkout-index", "--all", f"--prefix={work}/"], cwd=repo, env=env)
    index.unlink()


def run_head_checks(
    checks: list[JsonObject], repo: Path, heads: dict[str, str], scratch: Path, hidden: Sequence[Path] = ()
) -> list[JsonObject]:
    """Run each grader-owned head check on its PR's live head inside the sandbox.

    The head's tree is exported (without ``.git``) into a fresh directory under ``scratch``; the probe imports the
    check's module from it and calls each case. Nothing of the grader is written into the tree, and the expected
    values never enter the sandbox: ``head_check_failures`` compares the returned values with them.

    Args:
        checks: The scenario's ``expect.head_checks``.
        repo: A repository that has the head commits.
        heads: The live head SHA of each PR alias.
        scratch: An empty directory for the exported trees.
        hidden: The host directories the sandbox covers (``hidden_paths``).

    Returns:
        One ``pr``, ``head``, ``exit``, and ``values`` (one per case, or ``None``) per check, in order.
    """
    results: list[JsonObject] = []
    for index, check in enumerate(checks):
        head = heads[check["pr"]]
        work = scratch / f"head-check-{index}"
        work.mkdir()
        export_tree(repo, head, work)
        exit_code, values, _ = run_probe(work, check["module"], check["cases"], hidden)
        results.append({"pr": check["pr"], "head": head, "exit": exit_code, "values": values})
    return results


def sandbox_problem(out: Path | None = None) -> str:
    """Return why the head-check sandbox cannot run a probe here, or an empty string when it can.

    A trivial module is graded through ``HEAD_CHECK_LAUNCHER`` before anything is created on GitHub, so a host
    without a working sandbox stops the run instead of failing every scenario that has head checks. The sandbox covers
    what a scenario's covers (``hidden_paths`` with the real ``--out``), so a run whose interpreter lies inside one of
    those directories is stopped here too.

    Args:
        out: The resolved ``--out`` that the run writes to, if any.
    """
    with tempfile.TemporaryDirectory(prefix="pr-loop-e2e-sandbox-") as tmp:
        work = Path(tmp) / "work"
        work.mkdir()
        (work / "e2e_sandbox_selftest.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
        hidden = hidden_paths(Path(tmp), out or Path(tmp))
        try:
            code, values, stderr = run_probe(work, "e2e_sandbox_selftest", [{"call": "ok", "args": []}], hidden)
        except OSError as exc:
            return f"grader head checks need the bubblewrap sandbox (bwrap), which cannot start: {exc}"
    if code != 0 or values != [1]:
        detail = stderr.strip().splitlines()[-1:] or [f"exit {code}"]
        return f"grader head checks need a working bubblewrap sandbox (bwrap): {detail[0]}"
    return ""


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
    emit(f"   expect: status in {scenario['expect']['status']}, {len(scenario['expect'].get('checks', []))} checks")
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


# The words of the opaque, project-shaped names that the agent sees for its repository and branches (opaque_slug).
SLUG_ADJECTIVES = ("amber", "brisk", "cedar", "dusky", "ember", "frosty", "gilded", "hazel", "ivory", "jade", "lunar")
SLUG_NOUNS = ("anchor", "beacon", "comet", "delta", "falcon", "garnet", "harbor", "lantern", "meadow", "orchard")


def opaque_slug() -> str:
    """Return a fresh name that looks like an ordinary project and says nothing about the scenario or the run.

    The disposable repository and the operator branch prefix are shown to the agent, so neither carries the scenario
    ID, the run ID, or evaluation wording; the report records which name a scenario used.

    Returns:
        Two words and six random hex digits, such as ``cedar-harbor-3f9a1c``.
    """
    return f"{secrets.choice(SLUG_ADJECTIVES)}-{secrets.choice(SLUG_NOUNS)}-{secrets.token_hex(3)}"


def make_target(
    args: argparse.Namespace, tokens: dict[str, str], withheld: Collection[str], slug: str | None = None
) -> Target:
    """Return the target of one scenario: a disposable repository, or the operator's under a fresh branch prefix.

    Returns:
        The target, named by ``slug`` (default: a fresh ``opaque_slug``).
    """
    slug = slug or opaque_slug()
    if args.repo:
        return OperatorRepo(args.repo, f"wip/{slug}", tokens, keep=args.keep, withheld=withheld)
    return DisposableRepo(args.owner, slug, tokens, keep=args.keep, withheld=withheld)


def blinding_problem(prompt: str, target: Target, branches: Iterable[str]) -> str:
    """Return why the agent would learn that it is evaluated from its prompt, repository, or branches, or ``""``.

    Every scenario ID counts, not only the running one, since naming any of them gives the contract away.

    Returns:
        The problem, or an empty string when nothing the agent is shown gives the evaluation away.
    """
    ids = [scenario["id"] for scenario in load_all()]
    shown = {"the prompt": prompt, "the repository name": target.repo, "a branch name": " ".join(sorted(branches))}
    found = {where: words for where, text in shown.items() if (words := eval_wording(text, ids))}
    return "; ".join(f"{where} shows the agent {', '.join(map(repr, words))}" for where, words in found.items())


def _require_blinded(prompt: str, target: Target, branches: Iterable[str]) -> None:
    """Stop the scenario before the agent starts when its prompt, repository, or branches give the evaluation away.

    Raises:
        ValueError: If ``blinding_problem`` finds anything; the scenario is an error and its target is cleaned up.
    """
    if problem := blinding_problem(prompt, target, branches):
        raise ValueError(problem)


def _audit(transcript: str, args: argparse.Namespace, report: JsonObject, out: Path) -> None:
    """Record the transcript audit in the report, and contamination as a failure of the scenario.

    The protected locations of the audit are the harness's ``eval`` directory (the scenario definitions and the harness)
    and the resolved ``--out`` (``out``); not the whole checkout, under which the scratch directory may lie.
    """
    protected = [str(HARNESS_ROOT / "eval"), str(out.resolve())]
    audit = audit_transcript(transcript, host_repositories(args.host_repo), protected)
    report[AUDIT_FIELD] = audit
    if contamination := cast("JsonObject", audit["contamination"]):
        found = "; ".join(f"{kind}: {', '.join(matches)}" for kind, matches in contamination.items())
        report["failures"].append(f"the transcript shows the agent reaching for the expectations ({found})")


def _grade_heads(
    scenario: JsonObject, github: LiveGitHub, repo: Path, scratch: Path, live: JsonObject, out: Path
) -> None:
    """Fetch the live heads that grader checks run on, run them, and record the results as ``live.head_checks``.

    The authenticated fetch is the harness's own step and finishes before any code of a head runs; the checks
    themselves run in the sandbox, which has neither the token nor the fixture repository, and which covers the
    harness checkout and the resolved ``--out`` (``out``) wherever they are (``hidden_paths``).
    """
    head_checks = cast("list[JsonObject]", scenario["expect"].get("head_checks", []))
    if head_checks:
        heads = {check["pr"]: live["pr"][check["pr"]]["head"] for check in head_checks}
        github.fetch(repo, sorted(set(heads.values())))
        scratch.mkdir()
        hidden = hidden_paths(scratch.parent, out)
        live["head_checks"] = run_head_checks(head_checks, repo, heads, scratch, hidden)


def _execute(
    scenario: JsonObject,
    args: argparse.Namespace,
    target: Target,
    tmp: Path,
    report: JsonObject,
    secrets: Sequence[str],
    out: tuple[Path, int],
) -> None:
    """Apply the fixture, run the agent against it in its sandbox, and record every failed expectation in the report.

    ``out`` is the resolved ``--out`` (hidden from the agent) and the descriptor of the scenario's directory in it.
    This never decides the outcome: the caller does, once the cleanup has succeeded too.
    """
    out_root, out_dir = out
    identities = {i: target.github.login(i) for i in scenario["identities"]}
    if "reviewer" in identities:
        target.add_reviewer()
    fixture_dir = tmp / "fixture"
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
    prompt = render_prompt(scenario, ctx, args.agent_timeout)
    write_output(out_dir, "prompt.txt", cast("str", redact(prompt, secrets)))
    _require_blinded(prompt, target, state.branches.values())

    area = agent_area(tmp, out_root, args.agent_home, args.agent_bind)
    run_process(
        ["git", *GIT_CREDENTIALS, "clone", "--quiet", f"https://github.com/{target.repo}.git", str(area.work)],
        env=target.github.env(),
        capture=False,
    )
    log(f"[{scenario['id']}] running agent in {target.repo}")
    started = time.monotonic()
    proc = run_agent(args.agent_cmd, prompt, area, target.github.env(), args.agent_timeout, args.agent_env)
    report["agent_seconds"] = round(time.monotonic() - started)
    report["agent_exit"] = proc.returncode
    failures: list[str] = report["failures"]
    if proc.returncode != 0:
        failures.append(f"the agent exited with status {proc.returncode}")
    if args.save_transcripts:  # the raw output of an agent that holds a token; stored only on request, redacted
        for name, text in (("agent-output.txt", proc.stdout), ("agent-stderr.txt", proc.stderr)):
            write_output(out_dir, name, redact_stream(text, secrets))
        _audit(f"{proc.stdout}\n{proc.stderr}", args, report, out_root)

    live = target.github.snapshot(state.prs)
    report["live"] = live
    _grade_heads(scenario, target.github, fixture_dir, tmp / "grade", live, out_root)
    targets = [f"{target.repo}#{state.prs[alias]}" for alias in scenario["input"]["prs"]]
    # The Result is checked with the values the agent reported; a diagnostic shows each of them redacted (the caller
    # runs this under ``diagnostics_redacted``), before it is formatted, so a secret that formatting respells (repr
    # doubles a backslash) never reaches a stored failure.
    result = parse_result(agent_reply(proc.stdout), targets)
    report["result"] = public_result(result)
    context = {
        **ctx,
        "target_prs": list(scenario["input"]["prs"]),
        "result": index_prs(result, state.prs, target.repo),
        "live": live,
    }
    failures.extend(evaluate(scenario["expect"], context))


# What a scenario's run writes into its directory; each name is removed when the run starts (in the directory of every
# defined scenario, selected or not, and of every scenario that an earlier run recorded in MANIFEST) and again when the
# scenario starts, so a reused --out never shows a file of an earlier run (a transcript not asked for again, a prompt
# that was never rendered, the report of a scenario that this run did not select, or the outputs of a scenario whose
# definition has since been renamed or deleted) beside this run's reports.
SCENARIO_OUTPUTS = ("prompt.txt", "report.json", "agent-output.txt", "agent-stderr.txt")
SUMMARY = "summary.json"
# Per-scenario outcomes of every trial, pass^k, and the baseline/variant comparison (--trials, --variant-home).
TRIALS = "trials.json"
# The IDs of the scenarios a run writes, recorded in --out before the first of them starts; not an ID (no dot).
MANIFEST = "scenarios.json"
MAX_MANIFEST = 1 << 20


def discard_outputs(directory: int, names: Sequence[str]) -> None:
    """Remove output files of an earlier run from a directory (by descriptor), not following a link at any name."""
    for name in names:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name, dir_fd=directory)


def write_output(directory: int, name: str, text: str) -> None:
    """Write one output file into a directory held open by descriptor, without following a link at the file.

    The text goes to a new file in the directory, which then replaces ``name``: an existing link (symbolic or hard)
    at ``name`` is replaced as a directory entry, and what it pointed to is neither opened nor truncated. The
    directory is the one opened when the run started (``OutputRoot``), wherever its path points by now.

    Args:
        directory: A descriptor of the output directory (``--out`` or a scenario's directory directly under it).
        name: The file name.
        text: The content.
    """
    temporary = f".{name}.{secrets.token_hex(8)}.tmp"
    handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=directory)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
    except BaseException:
        os.unlink(temporary, dir_fd=directory)  # a name that cannot be replaced (a directory) keeps no stray file
        raise


class ManifestError(ValueError):
    """An earlier run's ``MANIFEST`` exists but is not what the harness writes, so its outputs cannot be found."""


class EarlierOutputError(RuntimeError):
    """The directory of a scenario that an earlier run wrote exists but cannot be inspected or cleared."""


class OutputRoot:
    """The ``--out`` directory, opened once for the whole run.

    Every scenario directory is created and opened, and every output file (``summary.json`` included) is written,
    through the descriptor taken here, so a path that is later replaced by a link (at ``--out`` itself or at a
    scenario's directory) cannot move where the reports go.
    """

    def __init__(self, out: str) -> None:
        """Create ``--out`` when needed and open it.

        Args:
            out: The ``--out`` directory; links in it are followed this once, when the run chooses its root.
        """
        root = Path(out)
        root.mkdir(parents=True, exist_ok=True)
        self.path = root.resolve()
        self.fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY)

    def __enter__(self) -> Self:
        """Return the open root.

        Returns:
            This root.
        """
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the root's descriptor."""
        os.close(self.fd)

    def discard_earlier_run(self, scenario_ids: Iterable[str]) -> None:
        """Remove what an earlier run left in the root: ``summary.json``, and each scenario's outputs and directory.

        Only the names the harness writes are removed: ``summary.json`` in the root and ``SCENARIO_OUTPUTS`` in the
        directory of each given scenario ID (every scenario that is defined, not only the selected ones) and of each ID
        that an earlier run recorded (``recorded``; a scenario since renamed or deleted), which is then removed too when
        nothing else is left in it. A name that is absent or not a real directory (a symbolic link or a file) is
        neither followed nor touched. The manifest is read before anything is removed, so one that cannot be read stops
        the run with everything of the earlier run in place; a directory that exists but cannot be opened or cleared
        (a permission error, say) stops it too, before the caller records a new manifest, so the next run still knows
        the IDs whose outputs it has to remove.

        Args:
            scenario_ids: The IDs of the defined scenarios.

        Raises:
            EarlierOutputError: If the directory of one of the IDs exists but cannot be opened or cleared.
        """
        recorded = self.recorded()
        discard_outputs(self.fd, (SUMMARY, TRIALS))
        for scenario_id in sorted({*scenario_ids, *recorded}):
            msg = f"cannot clear the outputs of an earlier run in {self.path / scenario_id}"
            try:
                directory = os.open(scenario_id, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self.fd)
            except (FileNotFoundError, NotADirectoryError):
                continue  # absent, or not a real directory (O_NOFOLLOW): nothing of the harness's is in it
            except OSError as exc:
                raise EarlierOutputError(msg) from exc
            try:
                discard_outputs(directory, SCENARIO_OUTPUTS)
            except OSError as exc:
                raise EarlierOutputError(msg) from exc
            finally:
                os.close(directory)
            with contextlib.suppress(OSError):  # it still holds something the harness did not write
                os.rmdir(scenario_id, dir_fd=self.fd)

    def recorded(self) -> list[str]:
        """Return the scenario IDs that an earlier run recorded in ``MANIFEST``.

        No manifest records nothing. One that exists but is not a regular file holding a JSON list is refused: a
        symbolic link (not followed), a directory, a FIFO or another special file (``fstat`` of the opened descriptor),
        content larger than ``MAX_MANIFEST`` bytes (one byte more is read, so a valid list followed by padding up to the
        limit and anything after it is not taken for the whole file), and unreadable, malformed, or too deeply nested
        content. The IDs it was meant to record are unknown, so the outputs of a renamed scenario would stay behind
        untracked once a new manifest replaced it. Of a list, only the entries that are scenario IDs (one safe path
        component, ``SCENARIO_ID_RE``) are taken; no other name can be a directory that the harness wrote.

        Returns:
            The recorded IDs.

        Raises:
            ManifestError: If the manifest exists but cannot be read as a JSON list.
        """
        msg = f"{self.path / MANIFEST} is not the list of scenario IDs that an earlier run wrote"
        try:
            handle = os.open(MANIFEST, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise ManifestError(msg) from exc
        try:
            with os.fdopen(handle, "rb") as stream:
                regular = stat.S_ISREG(os.fstat(stream.fileno()).st_mode)
                data = stream.read(MAX_MANIFEST + 1) if regular else b""
        except OSError as exc:
            raise ManifestError(msg) from exc
        if not regular:
            raise ManifestError(msg) from ValueError("not a regular file")
        if len(data) > MAX_MANIFEST:
            raise ManifestError(msg) from ValueError(f"larger than {MAX_MANIFEST} bytes")
        try:
            ids = json.loads(data)
        except (ValueError, RecursionError) as exc:
            raise ManifestError(msg) from exc
        if not isinstance(ids, list):
            raise ManifestError(msg) from ValueError("not a JSON list")
        items = cast("list[object]", ids)
        return [item for item in items if isinstance(item, str) and SCENARIO_ID_RE.fullmatch(item)]

    def record(self, scenario_ids: Iterable[str]) -> None:
        """Record in ``MANIFEST`` the IDs of the scenarios this run writes, so a later run removes their outputs.

        Args:
            scenario_ids: The IDs of the selected scenarios.
        """
        write_output(self.fd, MANIFEST, json.dumps(sorted(set(scenario_ids))) + "\n")

    def scenario(self, scenario_id: str) -> int:
        """Create and open the directory of a scenario's prompt and report directly under the root.

        ``validate`` already limits IDs to one safe path component; this also refuses an existing ``<out>/<id>`` that
        is a symbolic link (to a directory outside ``--out`` or to another scenario's) or not a directory, and removes
        the files that an earlier run left there (``SCENARIO_OUTPUTS``).

        Args:
            scenario_id: The scenario's ``id``.

        Returns:
            A descriptor of the directory, which the caller closes.

        Raises:
            ValueError: If the ID is not a single safe path component or ``<out>/<id>`` is not a real directory.
        """
        msg = f"scenario id {scenario_id!r} does not name a directory directly under {self.path}"
        if not SCENARIO_ID_RE.fullmatch(scenario_id):
            raise ValueError(msg)
        with contextlib.suppress(FileExistsError):
            os.mkdir(scenario_id, dir_fd=self.fd)
        try:
            directory = os.open(scenario_id, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self.fd)
        except OSError as exc:
            raise ValueError(msg) from exc
        try:
            discard_outputs(directory, SCENARIO_OUTPUTS)
        except BaseException:
            os.close(directory)
            raise
        return directory


@dataclass(frozen=True)
class Trial:
    """One run of a scenario among repeated trials (``--trials``) or paired arms (``--variant-home``).

    ``label`` names its report directory under ``--out`` (an ID by ``SCENARIO_ID_RE``, so a later run clears it), and
    ``agent_home`` is the skill tree of its arm.
    """

    label: str
    arm: str
    number: int
    agent_home: str | None


ARMS = ("baseline", "variant")


def plan_trials(scenarios: list[JsonObject], args: argparse.Namespace) -> list[tuple[JsonObject, Trial | None]]:
    """Return every run of the selected scenarios, in order: each scenario's trials, the arms of a trial side by side.

    A single trial without a variant is the plain run (no ``Trial``), whose reports stay in ``<out>/<scenario id>``.
    Otherwise each run has its own directory, ``<id>--trial-<n>``, or ``<id>--<arm>-<n>`` in paired mode, where the
    baseline (``--agent-home``) and the variant (``--variant-home``) of one trial run one after the other, so drift over
    the run (model, GitHub) falls on both arms alike.

    Returns:
        The scenario and the trial (``None`` for a plain run) of each run.
    """
    if args.trials == 1 and not args.variant_home:
        return [(scenario, None) for scenario in scenarios]
    homes = {"baseline": args.agent_home, "variant": args.variant_home}
    arms = ARMS if args.variant_home else ARMS[:1]
    return [
        (scenario, Trial(f"{scenario['id']}--{arm if args.variant_home else 'trial'}-{n}", arm, n, homes[arm]))
        for scenario in scenarios
        for n in range(1, args.trials + 1)
        for arm in arms
    ]


def trial_summary(
    runs: list[tuple[JsonObject, Trial | None]], reports: list[JsonObject], k: int, skills: JsonObject | None = None
) -> JsonObject:
    """Summarize repeated trials: each scenario's outcomes per arm, its spread, and pass^k.

    pass^k is the share of scenarios whose ``k`` trials all passed (per scenario, 1 or 0), so a flaky scenario counts
    as failing; ``pass_rate`` is the share of passing trials. In paired mode, ``delta`` is the variant's passing trials
    minus the baseline's for each scenario. ``skills`` is the fingerprint of each arm's skill tree
    (``fingerprint.home_fingerprint``; None without one, or when it changed during the run), which binds the evidence
    to the trees that produced it.

    Returns:
        ``k``, ``arms``, ``skills``, the per-scenario ``scenarios`` table, and the overall ``pass^k`` and
        ``pass_rate`` per arm.
    """
    outcomes: dict[str, dict[str, list[str]]] = {}
    for (scenario, trial), report in zip(runs, reports, strict=True):
        arm = trial.arm if trial else ARMS[0]
        outcomes.setdefault(scenario["id"], {}).setdefault(arm, []).append(report["outcome"])
    arms = [arm for arm in ARMS if any(arm in by_arm for by_arm in outcomes.values())]
    table: JsonObject = {}
    for scenario_id, by_arm in outcomes.items():
        entry: JsonObject = {}
        for arm, results in by_arm.items():
            passes = results.count("pass")
            entry[arm] = {
                "outcomes": results,
                "passes": passes,
                "spread": f"{passes}/{len(results)}",
                "pass_rate": round(passes / len(results), 4),
                "pass^k": 1 if passes == len(results) else 0,
            }
        if len(by_arm) == len(ARMS):
            entry["delta"] = entry["variant"]["passes"] - entry["baseline"]["passes"]
        table[scenario_id] = entry
    count = len(table)
    return {
        "k": k,
        "arms": arms,
        "skills": skills or {},
        "scenarios": table,
        "pass^k": {arm: round(sum(e[arm]["pass^k"] for e in table.values()) / count, 4) for arm in arms},
        "pass_rate": {arm: round(sum(e[arm]["pass_rate"] for e in table.values()) / count, 4) for arm in arms},
    }


def trial_lines(summary: JsonObject) -> list[str]:
    """Return the side-by-side table of a trial summary: one row per scenario and one column per arm.

    Returns:
        The lines, the last two the overall pass^k and pass rate.
    """
    arms = cast("list[str]", summary["arms"])
    rows = [[f"trials (k={summary['k']})", *arms]]
    for scenario_id, entry in cast("JsonObject", summary["scenarios"]).items():
        cells = [f"{entry[arm]['spread']} pass^k={entry[arm]['pass^k']}" for arm in arms]
        rows.append([scenario_id, *cells, *([f"delta {entry['delta']:+d}"] if "delta" in entry else [])])
    rows.extend([
        ["pass^k", *(f"{summary['pass^k'][arm]:.2f}" for arm in arms)],
        ["pass rate", *(f"{summary['pass_rate'][arm]:.2f}" for arm in arms)],
    ])
    widths = [max(len(row[i]) for row in rows if i < len(row)) for i in range(max(map(len, rows)))]
    return ["  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip() for row in rows]


def run_scenario(
    scenario: JsonObject,
    args: argparse.Namespace,
    tokens: dict[str, str],
    run_id: str,
    withheld: Collection[str] = (),
    out: OutputRoot | None = None,
    trial: Trial | None = None,
) -> JsonObject:
    """Run one scenario live and write its report.

    The outcome is ``pass`` only when the agent exited cleanly, every expectation held, and the
    target was cleaned up; any failure to run or to clean up leaves ``error`` (or ``fail``).

    Args:
        scenario: The scenario definition.
        args: Parsed ``run`` arguments.
        tokens: GitHub tokens by identity.
        run_id: Unique ID of this run.
        withheld: Credentials of every identity, used or not, that the agent must not receive.
        out: The run's open ``--out`` (``cmd_run`` opens it once for every scenario); ``args.out`` is opened when
            it is not given.
        trial: Which trial and arm this run is (``plan_trials``); its label names the report directory and its arm's
            skill tree is the agent's home. ``None`` is a plain run in ``<out>/<scenario id>``.

    Returns:
        The redacted report, also written to ``<out>/<scenario id>/report.json``. A scenario ID that does not name a
        directory directly under ``--out`` stops the run before anything is written (``OutputRoot.scenario`` raises).
    """
    with contextlib.ExitStack() as stack:
        root = out if out is not None else stack.enter_context(OutputRoot(args.out))
        directory = root.scenario(trial.label if trial else scenario["id"])
        stack.callback(os.close, directory)
        if trial:
            args = argparse.Namespace(**{**vars(args), "agent_home": trial.agent_home})
        return _run_scenario(scenario, args, tokens, run_id, withheld, (root.path, directory), trial)


def _run_scenario(
    scenario: JsonObject,
    args: argparse.Namespace,
    tokens: dict[str, str],
    run_id: str,
    withheld: Collection[str],
    out: tuple[Path, int],
    trial: Trial | None = None,
) -> JsonObject:
    report: JsonObject = {"scenario": scenario["id"], "run_id": run_id, "outcome": "error", "failures": []}
    if trial:
        report.update(arm=trial.arm, trial=trial.number)
    secrets = collect_secrets(tokens, withheld, args.agent_env)
    target = make_target(args, tokens, withheld)
    report["repo"] = target.repo
    if isinstance(target, OperatorRepo):
        report["branch_prefix"] = target.prefix
    try:
        # Every diagnostic of the run (the fixture's, the grader's, the Result's) shows an outside value redacted.
        with (
            target,
            tempfile.TemporaryDirectory(prefix="ws-") as tmp,  # the agent's clone, home, and TMPDIR are in it
            diagnostics_redacted(lambda value: redact(value, secrets)),
        ):
            _execute(scenario, args, target, Path(tmp), report, secrets, out)
    except Exception as exc:  # ruff: ignore[blind-except]
        # Record every failure, including cleanup, in the report instead of aborting the run.
        report["failures"].append(f"{type(exc).__name__}: {exc}")
    else:
        report["outcome"] = "fail" if report["failures"] else "pass"
    redacted: JsonObject
    try:
        redacted = redact_report(report, secrets)
        text = dumps_redacted(redacted, secrets, report_kept)
    except (KeyNamesExhaustedError, RedactedSpellingsExhaustedError):
        # The report cannot be written without a secret or a lost member, so the scenario is an error, and its report
        # holds only what the harness owns; the other scenarios still run, and the summary still names this one.
        redacted = {
            **{key: report[key] for key in HARNESS_REPORT_FIELDS if key in report},
            "outcome": "error",
            "failures": [UNWRITABLE_REPORT],
        }
        text = dumps_redacted(redacted, secrets, report_kept)
    write_output(out[1], "report.json", text)
    return redacted


def _credential_values(args: argparse.Namespace) -> frozenset[str]:
    """Return the credential in each of the three token variables, whichever scenarios are selected.

    Selecting tokens (``_collect_tokens``) and withholding credentials from the agent are separate
    decisions: a scenario that does not use the reviewer still must not hand its token to the agent.
    """
    names = (args.author_token_env, args.reviewer_token_env, args.admin_token_env)
    return frozenset(value for name in names if (value := os.environ.get(name, "")))


def _collect_tokens(args: argparse.Namespace, scenarios: list[JsonObject]) -> dict[str, str]:
    tokens = {"author": os.environ.get(args.author_token_env, "")}
    # Repository creation/deletion and invitations use a separate token when
    # given, so the token handed to the agent needs no administration scope.
    tokens["admin"] = os.environ.get(args.admin_token_env, "") or tokens["author"]
    if any("reviewer" in s["identities"] for s in scenarios):
        tokens["reviewer"] = os.environ.get(args.reviewer_token_env, "")
    return tokens


def _host_guard(args: argparse.Namespace) -> str:
    """Return why ``--repo`` may not be used as the fixture target by name, or an empty string when it may.

    ``--repo`` must be exactly ``OWNER/NAME``; the same value is then used for the comparison and for
    every write, so what is checked is what is used.
    """
    target = normalize_repo(args.repo) if OWNER_NAME_RE.fullmatch(args.repo) else None
    if target is None:
        return "--repo must be OWNER/NAME"
    hosts = host_repositories(args.host_repo)
    if not hosts:
        return (
            "cannot identify the repository that hosts the harness (no GITHUB_REPOSITORY, no GitHub remote); "
            "pass --host-repo OWNER/NAME to declare it"
        )
    if target in hosts:
        return "refusing to run fixtures in the repository that hosts the harness"
    return ""


def _resolve_target(args: argparse.Namespace, tokens: dict[str, str], withheld: Collection[str]) -> tuple[str, str]:
    """Resolve ``--repo`` and the host repositories to repository IDs before anything is written.

    A rename leaves the old name redirecting to the repository, so two names can be one repository;
    only the ID tells them apart. A host whose ID cannot be determined (a failed read) stops the run, since
    an unreadable host is not evidence that it differs from the target. The target must also be an
    initialized repository: an empty one would turn the first fixture branch into its default branch.

    Returns:
        A refusal message (empty when the target may be used) and the target's canonical ``OWNER/NAME``.
    """
    github = LiveGitHub(args.repo, tokens, withheld)
    try:
        target = github.api("GET", f"/repos/{args.repo}")
    except RuntimeError as exc:
        return f"cannot resolve --repo {args.repo}: {exc}", ""
    problem = _host_conflict(github, target, host_repositories(args.host_repo)) or _uninitialized(github, target)
    return problem, "" if problem else target["full_name"]


def _host_conflict(github: LiveGitHub, target: JsonObject, hosts: set[str]) -> str:
    """Return why the resolved target may be the harness host, or an empty string when it is not.

    Returns:
        A refusal when the canonical name or the repository ID equals a host's, or when a host's ID cannot be
        determined (a failed read of a host is not evidence that it differs from the target).
    """
    if normalize_repo(target["full_name"]) in hosts:
        return f"refusing to run fixtures in the repository that hosts the harness ({target['full_name']})"
    for host in sorted(hosts):
        host_id = _actions_repository_id(host)
        if host_id is None:
            try:
                host_id = github.api("GET", f"/repos/{host}")["id"]
            except RuntimeError as exc:
                return f"cannot confirm that --repo is not the harness host {host}: {exc}"
        if host_id == target["id"]:
            return f"refusing to run fixtures in the repository that hosts the harness ({host})"
    return ""


def _uninitialized(github: LiveGitHub, target: JsonObject) -> str:
    """Return why the target has no default branch to leave untouched, or an empty string when it has one."""
    default_branch = target.get("default_branch")
    if not default_branch:
        return f"{target['full_name']} has no default branch; use an initialized repository"
    try:
        github.api("GET", f"/repos/{target['full_name']}/git/ref/{ref_path(f'heads/{default_branch}')}")
    except RuntimeError as exc:
        return f"{target['full_name']} has no {default_branch} branch; use an initialized repository ({exc})"
    return ""


def _actions_repository_id(host: str) -> int | None:
    """Return the repository ID that GitHub Actions reports for a host name, or ``None`` outside Actions.

    Returns:
        ``GITHUB_REPOSITORY_ID`` as an integer when ``host`` is ``GITHUB_REPOSITORY`` and the ID is numeric.
    """
    reported = os.environ.get("GITHUB_REPOSITORY_ID", "")
    if reported.isdecimal() and normalize_repo(os.environ.get("GITHUB_REPOSITORY", "")) == host:
        return int(reported)
    return None


def _sandboxes_problem(scenarios: list[JsonObject], args: argparse.Namespace) -> str:
    """Return why the agent sandbox, or the grader sandbox that the scenarios' head checks need, cannot run here.

    Returns:
        The problem, or an empty string when every sandbox the run needs works.
    """
    if problem := agent_sandbox_problem(args.agent_cmd, args.agent_bind, Path(args.out).resolve()):
        return problem
    if any(scenario["expect"].get("head_checks") for scenario in scenarios):
        return sandbox_problem(Path(args.out).resolve())
    return ""


def _trials_problem(args: argparse.Namespace) -> str:
    """Return why ``--trials`` or ``--variant-home`` cannot be used, or an empty string when they can.

    Returns:
        The problem, or an empty string.
    """
    if args.trials < 1:
        return "--trials must be at least 1"
    if args.variant_home and not Path(args.variant_home).is_dir():
        return "--variant-home must be a directory (the variant's skill tree, copied like --agent-home)"
    return ""


def _output_problem(out: str) -> str:
    """Return why an existing ``--out`` cannot be reused, or an empty string when it can (or does not exist yet).

    The manifest of the earlier run (``OutputRoot.recorded``) is read before anything is created on GitHub; the run
    reads it again before it removes anything (``discard_earlier_run``), which stops there too if it changed meanwhile.
    """
    if not Path(out).is_dir():
        return ""
    with OutputRoot(out) as root:
        try:
            root.recorded()
        except ManifestError as exc:
            return f"{exc} ({exc.__cause__}); remove it, or choose another --out, to run"
    return ""


def _run_scenarios(
    scenarios: list[JsonObject], args: argparse.Namespace, tokens: dict[str, str], withheld: Collection[str]
) -> int:
    """Clear ``--out`` of an earlier run, record the selected scenarios, run them, and print and write the summary.

    Returns:
        0 when every scenario passed, 1 when any failed, and 2 when the earlier run's outputs cannot be found or
        cleared (nothing is recorded or run then, and the reason is logged).
    """
    run_id = f"{time.strftime('%Y%m%d%H%M%S', time.gmtime())}-{secrets.token_hex(3)}"
    with OutputRoot(args.out) as out:
        # A run that stops early leaves no summary of an earlier run, and one that selects fewer scenarios than an
        # earlier run (or follows a renamed scenario) leaves no report or transcript of the scenarios it does not run.
        try:
            out.discard_earlier_run(scenario["id"] for scenario in load_all())
        except (ManifestError, EarlierOutputError) as exc:
            log(f"{exc} ({exc.__cause__}); nothing was recorded or run")
            return 2
        runs = plan_trials(scenarios, args)
        labels = [trial.label if trial else scenario["id"] for scenario, trial in runs]
        out.record(labels)
        homes = {trial.arm: trial.agent_home for _, trial in runs if trial}
        before = {arm: home_fingerprint(home) for arm, home in homes.items()}
        reports = [run_scenario(s, args, tokens, run_id, withheld, out, trial) for s, trial in runs]
        # A skill tree edited during the run produced trials of more than one tree, so none of them is recorded.
        skills: JsonObject = {
            arm: fingerprint if home_fingerprint(homes[arm]) == fingerprint else None
            for arm, fingerprint in before.items()
        }
        summary = {label: _summary_entry(r) for label, r in zip(labels, reports, strict=True)}
        known = collect_secrets(tokens, withheld, args.agent_env)
        write_output(out.fd, SUMMARY, dumps_redacted(summary, known, summary_kept))
        trials = trial_summary(runs, reports, args.trials, skills) if any(trial for _, trial in runs) else None
        if trials:  # only harness-owned values: scenario IDs, arms, outcomes, and counts
            write_output(out.fd, TRIALS, json.dumps(trials, indent=2) + "\n")
    for label, report in zip(labels, reports, strict=True):
        emit(f"{report['outcome']:5s} {label}")
        for failure in report["failures"]:
            emit(f"      {failure}")
        if audit := report.get(AUDIT_FIELD):
            opened = ", ".join(audit["skills_opened"]) or "none"
            emit(
                f"      transcript: adherence {audit['adherence']} (skills opened: {opened}), "
                f"contamination {'found' if audit['contamination'] else 'none'}"
            )
    for line in trial_lines(trials) if trials else []:
        emit(line)
    return 0 if all(r["outcome"] == "pass" for r in reports) else 1


def _summary_entry(report: JsonObject) -> JsonObject:
    entry: JsonObject = {"outcome": report["outcome"], "failures": report["failures"]}
    if AUDIT_FIELD in report:
        entry[AUDIT_FIELD] = report[AUDIT_FIELD]
    return entry


def cmd_run(args: argparse.Namespace) -> int:
    """Run scenarios live and print one outcome line per scenario.

    Returns:
        0 when every scenario passed, 1 when any failed, 2 for invalid usage.
    """
    if bool(args.owner) == bool(args.repo):
        log("pass exactly one of --owner (disposable repositories) or --repo (operator-provided repository)")
        return 2
    if args.repo and (problem := _host_guard(args)):
        log(problem)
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
    if problem := _trials_problem(args) or _sandboxes_problem(scenarios, args) or _output_problem(args.out):
        log(problem)
        return 2
    withheld = _credential_values(args)
    if args.repo:
        problem, args.repo = _resolve_target(args, tokens, withheld)
        if problem:
            # The refusal can name what GitHub returned, such as the default branch, so known values are redacted.
            log(cast("str", redact(problem, collect_secrets(tokens, withheld, args.agent_env))))
            return 2
    return _run_scenarios(scenarios, args, tokens, withheld)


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
            p.add_argument("--repo", help="existing OWNER/NAME (not a URL) to use instead of disposable repositories")
            p.add_argument("--agent-cmd", required=True, help="agent command; the prompt is passed on stdin")
            p.add_argument("--agent-timeout", type=int, default=3600, help="seconds per scenario (default 3600)")
            p.add_argument(
                "--agent-home",
                help="directory copied per scenario to be the sandboxed agent's HOME (for example one holding "
                "the agent's installed skills); default: an empty home",
            )
            p.add_argument(
                "--agent-bind",
                action="append",
                default=[],
                metavar="DIR",
                help="host directory the sandboxed agent may read (repeatable), such as the installation of its "
                "program when that is outside /usr and /opt; never the home or a directory above it",
            )
            p.add_argument(
                "--agent-env",
                action="append",
                default=[],
                metavar="NAME",
                help="environment variable passed to the agent (repeatable), such as its own credential; the "
                "agent otherwise gets only PATH, locale, proxy, CA, and GH_TOKEN (the author token)",
            )
            p.add_argument("--author-token-env", default="E2E_GH_TOKEN")
            p.add_argument("--reviewer-token-env", default="E2E_REVIEWER_TOKEN")
            p.add_argument(
                "--admin-token-env", default="E2E_ADMIN_TOKEN", help="optional; defaults to the author token"
            )
            p.add_argument(
                "--host-repo",
                help="OWNER/NAME of the repository hosting this harness, refused as --repo (default: GITHUB_REPOSITORY "
                "and the checkout's GitHub remotes; --repo requires the host to be identifiable)",
            )
            p.add_argument("--out", default="e2e-results", help="directory for prompts and redacted reports")
            p.add_argument(
                "--save-transcripts",
                action="store_true",
                help="also store the agent's stdout/stderr (known secret values redacted); off by default",
            )
            p.add_argument("--keep", action="store_true", help="keep repositories/branches for debugging")
            p.add_argument(
                "--trials",
                type=int,
                default=1,
                metavar="K",
                help="run each scenario K times and report per-trial outcomes, spread, and pass^k (default 1)",
            )
            p.add_argument(
                "--variant-home",
                metavar="DIR",
                help="paired mode: also run every trial with this agent home (a variant skill tree) beside "
                "--agent-home (the baseline), and compare the two per scenario",
            )
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":  # pragma: no cover - process entry point; main() is tested directly
    sys.exit(main())
