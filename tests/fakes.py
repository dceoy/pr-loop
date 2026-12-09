"""An in-memory stand-in for the ``gh`` CLI and the network-facing git/agent commands (no real network)."""

from __future__ import annotations

import json
import re
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import zlib
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

import e2e
from scenario import run_bounded as real_run_bounded
from scenario import run_process as real_run_process

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    import pytest
    from result import JsonObject, JsonValue

REVIEW_STATES = {"COMMENT": "COMMENTED", "REQUEST_CHANGES": "CHANGES_REQUESTED", "APPROVE": "APPROVED"}
PR_URL_RE = re.compile(r"github\.com/([^\s/]+/[^\s/]+)/pull/(\d+)")
TOKENS = {"author": "tok-author", "reviewer": "tok-reviewer", "admin": "tok-admin"}
LOGINS = {"tok-author": "author-user", "tok-reviewer": "reviewer-user", "tok-admin": "admin-user"}
HEAD_SHA = "1" * 40
BASE_SHA = "2" * 40
PULL: JsonObject = {
    "head": {"sha": HEAD_SHA, "ref": "feature"},
    "base": {"sha": BASE_SHA, "ref": "main"},
    "state": "open",
}


def completed(
    cmd: Sequence[str], returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    """Build a finished process result."""
    return subprocess.CompletedProcess(list(cmd), returncode, stdout, stderr)


def served_path(path: str) -> str:
    """Return a request path as GitHub resolves it: without a ``#`` fragment, then percent-decoded."""
    return unquote(urlsplit(path).path)


def pr_refs(prompt: str) -> list[str]:
    """Return the ``OWNER/REPO#NUMBER`` of every PR URL in a prompt, in order."""
    return [f"{repo}#{number}" for repo, number in PR_URL_RE.findall(prompt)]


class FakeGh:
    """Replaces ``e2e.run_process``: serves ``gh api`` from memory and records every command.

    Pushed branches, opened PRs, and submitted reviews are remembered, so the live state that
    ``snapshot`` reads follows what the fixture and the simulated agent did. Local git and other
    commands fall through to the real implementation.
    """

    def __init__(self) -> None:
        """Start with an empty repository, a pending-then-complete check run, and one reviewer invitation."""
        self.commands: list[list[str]] = []
        self.requests: list[tuple[str, str, Any, str]] = []
        self.pr_count = 0
        self.review_count = 0
        self.invitation: JsonObject = {"id": 5}
        self.check_run_batches: list[list[JsonObject]] = [
            [{"name": "test", "status": "completed", "conclusion": "failure"}]
        ]
        self.refs: list[JsonObject] = [{"ref": "refs/heads/e2e/run/one"}, {"ref": "refs/heads/e2e/run/two"}]
        self.fail_path = ""
        self.empty_pages = False
        self.agent_stdout = ""
        self.agent_stderr = ""
        self.agent_returncode = 0
        self.agent: Callable[[FakeGh, str], str] | None = None
        self.agent_env: dict[str, str] = {}
        self.pushes: list[list[str]] = []
        self.fetches: list[list[str]] = []
        self.workdir: Path | None = None  # the fixture repository the harness pushes from
        self.remote_heads: dict[str, str] = {}
        self.pull_branches: dict[int, tuple[str, str]] = {}
        self.pull_overrides: dict[int, JsonObject] = {}
        self.reviews: dict[int, list[JsonObject]] = {}
        # Inline review comments and conversation comments by PR number; none unless a test (or its agent) adds them.
        self.comments: dict[tuple[str, int], list[JsonObject]] = {}
        self.checks_by_sha: dict[str, list[JsonObject]] = {}
        self.behind_by = 0
        self.fail_method = ""
        self.fail_message = "boom\n"  # gh's error for a request that ``fail_path`` fails
        self.statuses_by_sha: dict[str, list[JsonObject]] = {}
        self.merge_parents: dict[str, list[str]] = {}
        self.merge_refs: dict[int, str] = {}
        self.pull_reads: dict[int, int] = {}
        self.pull_later: dict[int, JsonObject] = {}
        # What each read of a PR reports as ``mergeable``, in order; the last value stays. Opened PRs default to true.
        self.mergeable_reads: dict[int, list[bool | None]] = {}
        # Called with the PR number and the count of its reads so far, before a read of an opened PR is answered.
        self.on_pull_read: Callable[[int, int], None] | None = None
        self.repo_names: dict[str, str] = {}
        self.missing_repos: set[str] = set()
        self.empty_repos: set[str] = set()
        self.headless_repos: set[str] = set()
        self.default_branch = "main"  # of every repository that is not headless
        self.moving_pulls: set[int] = set()
        self.workflows: dict[int, str] = {}  # workflow file path of the Actions run behind each check suite ID
        # What a failed ``gh api`` names in its error, as sent: ``url`` the URL it requested, ``ref`` only the last
        # component of the path (as GitHub names a ref that does not exist), ``""`` neither.
        self.failed_echo = ""

    def __call__(
        self,
        cmd: Sequence[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        input_text: str | None = None,
        timeout: float | None = None,
        check: bool = True,
        capture: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        """Serve a command from memory, or run it for real when it is local."""
        self.commands.append(list(cmd))
        if cmd[0] == "gh":
            proc = self._gh(list(cmd), env or {}, input_text)
            echoes = {
                "url": f"gh: Not Found (HTTP 404) https://api.github.com{cmd[4]}\n",
                "ref": f"gh: Reference {cmd[4].rsplit('/', 1)[1]} does not exist\n",
            }
            if self.failed_echo and proc.returncode:
                return completed(cmd, 1, "", echoes[self.failed_echo])
            return proc
        if cmd[0] == "git" and "push" in cmd:
            self.pushes.append(list(cmd))
            self._remember_push(list(cmd), cwd)
            return completed(cmd)
        if cmd[0] == "git" and "fetch" in cmd:  # the commits a simulated agent pushes are made in the fixture repo
            self.fetches.append(list(cmd))
            return completed(cmd)
        if cmd[0] == "git" and "clone" in cmd:
            Path(cmd[-1]).mkdir()  # the agent's clone, which an agent run for real starts in
            return completed(cmd)
        return real_run_process(
            cmd, cwd=cwd, env=env, input_text=input_text, timeout=timeout, check=check, capture=capture
        )

    def bounded(
        self,
        argv: list[str],
        data: bytes,
        env: dict[str, str],
        timeout: float,
        limits: tuple[int, int],
        *,
        cwd: Path | None = None,
    ) -> tuple[int, bytes, bytes]:
        """Replace ``e2e.run_bounded``: simulate the ``agent-stub`` agent, and run anything else for real."""
        if argv[0] != "agent-stub":
            return real_run_bounded(argv, data, env, timeout, limits, cwd=cwd)
        self.commands.append(list(argv))
        self.agent_env = dict(env)
        stdout = self.agent(self, data.decode()) if self.agent else self.agent_stdout
        return self.agent_returncode, stdout.encode(), self.agent_stderr.encode()

    def _remember_push(self, cmd: list[str], cwd: Path | None) -> None:
        self.workdir = cwd
        url = next((i for i, part in enumerate(cmd) if part.startswith("https://github.com/")), len(cmd))
        for refspec in cmd[url + 1 :]:
            proc = real_run_process(["git", "rev-parse", refspec], cwd=cwd, check=False)
            if proc.returncode == 0:
                self.remote_heads[refspec.removeprefix("refs/heads/")] = proc.stdout.strip()

    def add_review(self, number: int, login: str, state: str, commit: str, body: str) -> int:
        """Record a review on a PR as the simulated agent would publish it.

        Returns:
            The review ID.
        """
        self.review_count += 1
        review_id = 100 + self.review_count
        review = {"id": review_id, "user": {"login": login}, "state": state, "commit_id": commit, "body": body}
        self.reviews.setdefault(number, []).append(review)
        return review_id

    @staticmethod
    def failing_with_stdout(cmd: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
        """Fail with a message on stdout only."""
        return completed(cmd, 1, "from stdout", "")

    def _gh(self, cmd: list[str], env: dict[str, str], input_text: str | None) -> subprocess.CompletedProcess[str]:
        method, path = cmd[3], cmd[4]
        payload: JsonValue = json.loads(input_text) if input_text is not None else None
        token = env["GH_TOKEN"]
        self.requests.append((method, path, payload, token))
        if method == "GET" and re.fullmatch(r"/repos/[^/]+/[^/]+", path) and path.lower() in self.missing_repos:
            return completed(cmd, 1, "", "HTTP 404\n")
        repo_of_ref = path.split("/git/ref/heads/")[0].removeprefix("/repos/").lower()
        if method == "GET" and "/git/ref/heads/" in path and repo_of_ref in self.empty_repos:
            return completed(cmd, 1, "", "HTTP 409 Git Repository is empty\n")
        if self.fail_path and self.fail_path in path and self.fail_method in {"", method}:
            return completed(cmd, 1, "", self.fail_message)
        if method == "DELETE" and "/git/refs/" in path:
            return self._delete_ref(cmd, path)
        body = self._route(method, path, token)
        if "--paginate" in cmd:
            body = [] if self.empty_pages else [body]
        return completed(cmd, 0, "" if body is None else json.dumps(body))

    def _route(self, method: str, path: str, token: str) -> JsonValue:
        routes: list[tuple[str, str, Callable[[str, str], JsonValue]]] = [
            ("GET", r"^/user$", lambda _path, tok: {"login": LOGINS[tok]}),
            ("POST", r"^/(user|orgs/[^/]+)/repos$", lambda _path, _tok: {}),
            ("PUT", r"/collaborators/", lambda _path, _tok: self.invitation),
            ("POST", r"/pulls$", self._open_pr),
            ("POST", r"/reviews$", self._submit_review),
            ("GET", r"/reviews\?", self._reviews),
            ("GET", r"/(pulls|issues)/\d+/comments\?", self._comments),
            ("GET", r"/compare/", lambda _path, _tok: {"behind_by": self.behind_by}),
            ("GET", r"/check-runs", self._check_runs),
            ("GET", r"/actions/runs\?check_suite_id=", self._workflow_runs),
            ("GET", r"/commits/[0-9a-f]+/statuses", self._statuses),
            ("GET", r"/commits/[0-9a-f]+$", self._commit),
            ("GET", r"/git/ref/pull/\d+/merge$", self._merge_ref),
            ("GET", r"^/repos/[^/]+/[^/]+$", self._repository),
            ("GET", r"/git/ref/heads/", self._branch_ref),
            ("GET", r"/git/matching-refs/", lambda _path, _tok: self.refs),
            ("GET", r"/pulls/\d+$", self._pull),
        ]
        for verb, pattern, handler in routes:
            if method == verb and re.search(pattern, path):
                return handler(path, token)
        return None  # PATCH/DELETE answers carry no body

    def _open_pr(self, _path: str, _token: str) -> JsonValue:
        self.pr_count += 1
        payload = self.requests[-1][2]
        if "head" in payload:
            self.pull_branches[self.pr_count] = (payload["head"], payload["base"])
        return {"number": self.pr_count}

    def _submit_review(self, path: str, token: str) -> JsonValue:
        payload = self.requests[-1][2]
        number = int(path.split("/")[-2])
        review_id = self.add_review(
            number, LOGINS[token], REVIEW_STATES[payload["event"]], payload["commit_id"], payload["body"]
        )
        return {"id": review_id}

    def _pull(self, path: str, _token: str) -> JsonValue:
        number = int(path.rsplit("/", 1)[1])
        if number not in self.pull_branches:
            return PULL
        head, base = self.pull_branches[number]
        self.pull_reads[number] = self.pull_reads.get(number, 0) + 1
        if self.on_pull_read:
            self.on_pull_read(number, self.pull_reads[number])
        later = self.pull_later.get(number, {}) if self.pull_reads[number] > 1 else {}
        reads = self.mergeable_reads.get(number, [True])
        mergeable = reads.pop(0) if len(reads) > 1 else reads[0]
        pull: JsonObject = {
            "head": {"sha": self.remote_heads[head], "ref": head},
            "base": {"sha": self.remote_heads[base], "ref": base},
            "state": "open",
            "merged": False,
            "mergeable": mergeable,
        }
        moving: JsonObject = {"head": {"sha": f"{self.pull_reads[number]:040x}", "ref": head}}
        return {
            **pull,
            **self.pull_overrides.get(number, {}),
            **later,
            **(moving if number in self.moving_pulls else {}),
        }

    def _reviews(self, path: str, _token: str) -> JsonValue:
        number = int(path.split("/")[-2])
        if number in self.reviews:
            return self.reviews[number]
        return [{"id": 1, "user": {"login": "reviewer-user"}, "state": "APPROVED", "commit_id": HEAD_SHA, "body": None}]

    def _comments(self, path: str, _token: str) -> JsonValue:
        kind, number = path.split("/")[-3:-1]
        return self.comments.get((kind, int(number)), [])

    def _workflow_runs(self, path: str, _token: str) -> JsonValue:
        suite = int(path.rsplit("=", 1)[1])
        return {"workflow_runs": [{"path": self.workflows[suite]}] if suite in self.workflows else []}

    def _statuses(self, path: str, _token: str) -> JsonValue:
        sha = path.split("/commits/")[1].split("/", maxsplit=1)[0]
        return self.statuses_by_sha.get(sha, [])

    def _commit(self, path: str, _token: str) -> JsonValue:
        sha = path.rsplit("/", 1)[1]
        return {"sha": sha, "parents": [{"sha": parent} for parent in self.merge_parents.get(sha, [])]}

    def _merge_ref(self, path: str, _token: str) -> JsonValue:
        number = int(path.split("/")[-2])
        return {"object": {"sha": self.merge_refs.get(number, "")}}

    def _repository(self, path: str, _token: str) -> JsonValue:
        full_name = self.repo_names.get(path.removeprefix("/repos/").lower(), path.removeprefix("/repos/"))
        repository: JsonObject = {"id": zlib.crc32(full_name.lower().encode()), "full_name": full_name}
        if full_name.lower() not in self.headless_repos:
            repository["default_branch"] = self.default_branch
        return repository

    def _branch_ref(self, path: str, _token: str) -> JsonValue:
        return {"ref": served_path(path).split("/git/ref/", 1)[1]}

    def _delete_ref(self, cmd: list[str], path: str) -> subprocess.CompletedProcess[str]:
        """Delete the one ref that GitHub resolves the path to; a ref that does not exist is an error, as on GitHub."""
        ref = served_path(path).split("/git/", 1)[1]
        if not any(entry["ref"] == ref for entry in self.refs):
            return completed(cmd, 1, "", "HTTP 422 Reference does not exist\n")
        self.refs = [entry for entry in self.refs if entry["ref"] != ref]
        return completed(cmd)

    def set_merge(self, number: int, merge: str, parents: list[str], *, ref: bool = True) -> None:
        """Expose a test-merge commit on a PR with the given ordered parents and, optionally, its merge ref."""
        self.pull_overrides.setdefault(number, {})["merge_commit_sha"] = merge
        self.merge_parents[merge] = parents
        if ref:
            self.merge_refs[number] = merge

    def _check_runs(self, path: str, _token: str) -> JsonValue:
        sha = path.split("/commits/")[1].split("/", maxsplit=1)[0]
        if sha in self.checks_by_sha:
            return {"check_runs": self.checks_by_sha[sha]}
        runs = self.check_run_batches.pop(0) if len(self.check_run_batches) > 1 else self.check_run_batches[0]
        return {"check_runs": runs}


def install(monkeypatch: pytest.MonkeyPatch) -> FakeGh:
    """Route the harness's process calls through a new fake.

    Returns:
        The fake, for inspecting what the harness asked of it.
    """
    fake = FakeGh()
    monkeypatch.setattr(e2e, "run_process", fake)
    monkeypatch.setattr(e2e, "run_bounded", fake.bounded)
    return fake
