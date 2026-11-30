"""An in-memory stand-in for the ``gh`` CLI and the network-facing git/agent commands (no real network)."""

from __future__ import annotations

import json
import re
import subprocess  # ruff: ignore[suspicious-subprocess-import]
from typing import TYPE_CHECKING, Any

import e2e
from scenario import run_process as real_run_process

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    import pytest
    from result import JsonObject, JsonValue

TOKENS = {"author": "tok-author", "reviewer": "tok-reviewer", "admin": "tok-admin"}
LOGINS = {"tok-author": "author-user", "tok-reviewer": "reviewer-user", "tok-admin": "admin-user"}
HEAD_SHA = "1" * 40
BASE_SHA = "2" * 40
PULL: JsonObject = {"head": {"sha": HEAD_SHA}, "base": {"sha": BASE_SHA, "ref": "main"}, "state": "open"}


def completed(
    cmd: Sequence[str], returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    """Build a finished process result."""
    return subprocess.CompletedProcess(list(cmd), returncode, stdout, stderr)


class FakeGh:
    """Replaces ``e2e.run_process``: serves ``gh api`` from memory and records every command.

    Local git and other commands fall through to the real implementation.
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
        self.pushes: list[list[str]] = []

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
            return self._gh(list(cmd), env or {}, input_text)
        if cmd[0] == "git" and "push" in cmd:
            self.pushes.append(list(cmd))
            return completed(cmd)
        if cmd[0] == "git" and "clone" in cmd:
            return completed(cmd)
        if cmd[0] == "agent-stub":
            return completed(cmd, self.agent_returncode, self.agent_stdout, self.agent_stderr)
        return real_run_process(
            cmd, cwd=cwd, env=env, input_text=input_text, timeout=timeout, check=check, capture=capture
        )

    @staticmethod
    def failing_with_stdout(cmd: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
        """Fail with a message on stdout only."""
        return completed(cmd, 1, "from stdout", "")

    def _gh(self, cmd: list[str], env: dict[str, str], input_text: str | None) -> subprocess.CompletedProcess[str]:
        method, path = cmd[3], cmd[4]
        payload: JsonValue = json.loads(input_text) if input_text is not None else None
        token = env["GH_TOKEN"]
        self.requests.append((method, path, payload, token))
        if self.fail_path and self.fail_path in path:
            return completed(cmd, 1, "", "boom\n")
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
            ("GET", r"/compare/", lambda _path, _tok: {"behind_by": 0}),
            ("GET", r"/check-runs", self._check_runs),
            ("GET", r"/git/matching-refs/", lambda _path, _tok: self.refs),
            ("GET", r"/pulls/\d+$", lambda _path, _tok: PULL),
        ]
        for verb, pattern, handler in routes:
            if method == verb and re.search(pattern, path):
                return handler(path, token)
        return None  # PATCH/DELETE answers carry no body

    def _open_pr(self, _path: str, _token: str) -> JsonValue:
        self.pr_count += 1
        return {"number": self.pr_count}

    def _submit_review(self, _path: str, _token: str) -> JsonValue:
        self.review_count += 1
        return {"id": 100 + self.review_count}

    @staticmethod
    def _reviews(_path: str, _token: str) -> JsonValue:
        return [{"id": 1, "user": {"login": "reviewer-user"}, "state": "APPROVED", "commit_id": HEAD_SHA, "body": None}]

    def _check_runs(self, _path: str, _token: str) -> JsonValue:
        runs = self.check_run_batches.pop(0) if len(self.check_run_batches) > 1 else self.check_run_batches[0]
        return {"check_runs": runs}


def install(monkeypatch: pytest.MonkeyPatch) -> FakeGh:
    """Route the harness's process calls through a new fake.

    Returns:
        The fake, for inspecting what the harness asked of it.
    """
    fake = FakeGh()
    monkeypatch.setattr(e2e, "run_process", fake)
    return fake
