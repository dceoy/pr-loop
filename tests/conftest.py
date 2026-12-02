"""Shared fixtures of the harness self-tests."""

from __future__ import annotations

import os
import sys
from typing import TYPE_CHECKING

import e2e
import pytest

if TYPE_CHECKING:
    from pathlib import Path

# Set in CI jobs that install bubblewrap, so the real-sandbox tests fail there instead of being skipped.
REQUIRE_SANDBOX = "E2E_REQUIRE_SANDBOX"


def unsandboxed_launcher(work: Path) -> list[str]:
    """Run the grader probe directly, with the same interpreter flags as in the sandbox but without isolation.

    The self-tests grade real trees through the real probe on hosts that cannot create the bubblewrap sandbox;
    what the sandbox itself keeps out is tested separately (``tests/test_sandbox.py``) with the real launcher.

    Returns:
        The probe command for the work tree.
    """
    return e2e.probe_command(sys.executable, str(e2e.PROBE.parent), str(work))


@pytest.fixture
def probe_without_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use ``unsandboxed_launcher``; the modules that grade trees apply this to every test."""
    monkeypatch.setattr(e2e, "HEAD_CHECK_LAUNCHER", unsandboxed_launcher)


def unsandboxed_agent(command: list[str], area: e2e.AgentArea) -> list[str]:
    """Run the agent command as it is; ``tests/test_sandbox.py`` tests the real agent sandbox separately.

    Returns:
        The command unchanged.
    """
    del area
    return command


@pytest.fixture
def agent_without_sandbox(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Use ``unsandboxed_agent``; the modules that run the agent through a fake apply this to every test.

    Without a sandbox the preflight sees the host as it is, so it is pointed at what a sandbox would show: an empty
    operator home, no host service socket, and an ``agent-stub`` program (the fake agent) on ``PATH``.
    """
    monkeypatch.setattr(e2e, "AGENT_LAUNCHER", unsandboxed_agent)
    host = tmp_path_factory.mktemp("unsandboxed-host")
    (host / "bin").mkdir()
    stub = host / "bin" / "agent-stub"
    stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{host / 'bin'}{os.pathsep}{os.environ.get('PATH', os.defpath)}")
    monkeypatch.setenv("HOME", str(host / "home"))
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setattr(e2e, "HOST_SERVICE_SOCKETS", ())


@pytest.fixture
def bwrap_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """Install the real bubblewrap launcher, skipping where it cannot run unless ``E2E_REQUIRE_SANDBOX`` is set."""
    monkeypatch.setattr(e2e, "HEAD_CHECK_LAUNCHER", e2e.bwrap_launcher)
    monkeypatch.setattr(e2e, "AGENT_LAUNCHER", e2e.agent_launcher)
    if problem := e2e.sandbox_problem() or e2e.agent_sandbox_problem():
        if os.environ.get(REQUIRE_SANDBOX):
            pytest.fail(f"{REQUIRE_SANDBOX} is set but {problem}")
        pytest.skip(problem)


def pytest_runtest_logreport(report: pytest.TestReport) -> None:  # TEMPORARY CI DIAGNOSTIC, to be reverted
    """Emit a GitHub annotation for each failure."""
    if report.failed and os.environ.get("GITHUB_ACTIONS"):
        text = report.longreprtext[-3000:].replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        sys.stdout.write(f"\n::error title={report.nodeid}::{text}\n")


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter, exitstatus: int) -> None:  # TEMPORARY
    """Emit a GitHub annotation with the session's outcome counts."""
    if os.environ.get("GITHUB_ACTIONS"):
        counts = {key: len(value) for key, value in terminalreporter.stats.items() if key}
        sys.stdout.write(f"\n::error title=session::exit {exitstatus} {counts}\n")
