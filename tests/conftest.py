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
def agent_without_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use ``unsandboxed_agent``; the modules that run the agent through a fake apply this to every test."""
    monkeypatch.setattr(e2e, "AGENT_LAUNCHER", unsandboxed_agent)


@pytest.fixture
def bwrap_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """Install the real bubblewrap launcher, skipping where it cannot run unless ``E2E_REQUIRE_SANDBOX`` is set."""
    monkeypatch.setattr(e2e, "HEAD_CHECK_LAUNCHER", e2e.bwrap_launcher)
    monkeypatch.setattr(e2e, "AGENT_LAUNCHER", e2e.agent_launcher)
    if problem := e2e.sandbox_problem() or e2e.agent_sandbox_problem():
        if os.environ.get(REQUIRE_SANDBOX):
            pytest.fail(f"{REQUIRE_SANDBOX} is set but {problem}")
        pytest.skip(problem)
