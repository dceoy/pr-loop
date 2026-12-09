"""Load scenario definitions and apply their fixtures.

A fixture is an ordered list of operations. Git operations always run for real
in a local scratch repository; GitHub operations go through a backend, which is
either the live GitHub API or a dry-run recorder that only logs the calls.
"""

from __future__ import annotations

import json
import os
import re
import selectors
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import IO, TYPE_CHECKING, Protocol, cast

from result import OPS, JsonObject, JsonValue, resolve

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence

READ_CHUNK = 1 << 16
SCENARIO_DIR = Path(__file__).resolve().parent.parent / "scenarios"
IDENTITIES = ("author", "reviewer")
REVIEW_EVENTS = ("COMMENT", "REQUEST_CHANGES", "APPROVE")
OP_FIELDS = {
    "commit": {"branch", "files", "message", "record"},
    "branch": {"name", "from"},
    "push": {"branches"},
    "open_pr": {"alias", "head", "base", "title", "body"},
    "review": {"pr", "identity", "event", "commit", "body", "comments", "record"},
    "wait_checks": {"pr", "commit", "conclusion", "timeout_seconds", "record"},
}
REQUIRED_OP_FIELDS = {
    "commit": {"branch", "files", "message", "record"},
    "branch": {"name", "from"},
    "push": {"branches"},
    "open_pr": {"alias", "head", "base", "title"},
    "review": {"pr", "identity", "event", "commit", "body"},
    "wait_checks": {"pr", "commit", "conclusion"},
}
LIVE_SECTIONS = frozenset({"pr", "reviews", "checks", "comments"})
DERIVED_SECTIONS = frozenset({"ci", "ci_scopes", "targets", "change_requests", "selected_runs"})
# A grader-owned check run at a PR's live head after the agent finished: a module of the head's tree is imported in
# the sandbox and called once per case; the returned values are compared with each case's expect by the harness.
HEAD_CHECK_FIELDS = frozenset({"why", "pr", "module", "cases"})
REQUIRED_HEAD_CHECK_FIELDS = frozenset({"pr", "module", "cases"})
HEAD_CHECK_CASE_FIELDS = frozenset({"call", "args", "expect"})
# Op fields that the runtime passes through resolve(); files are resolved per file content.
RESOLVED_FIELDS = {
    "commit": ("files", "message"),
    "open_pr": ("title", "body"),
    "review": ("commit", "body", "comments"),
    "wait_checks": ("commit",),
}
STATUSES = frozenset({"success", "stopped", "unsupported"})
# What an expectation's reference to an undefined fixture value, branch, or identity is reported as.
NAMED_REF_PROBLEMS = {
    "fixture": "unknown fixture value",
    "branch": "unknown branch in",
    "identity": "unknown identity in",
    "pr_number": "unknown PR alias in",
    "pr_url": "unknown PR alias in",
}
LOCAL_CHECK_EXPECTATIONS = ("pass", "fail")
# Fields of one inline review comment as the review API takes them: text fields and line numbers.
COMMENT_TEXT_FIELDS = ("path", "body", "side", "start_side")
COMMENT_INT_FIELDS = ("line", "start_line")
REQUIRED_COMMENT_FIELDS = ("path", "body")
_INTERPOLATION_RE = re.compile(r"\$\{([^}]+)\}")
_RECORD_RE = re.compile(r"[A-Za-z0-9_]+")
# A PR alias is the one path component after the root of every reference to it (``${pr_url.ALIAS}``,
# ``$pr_number.ALIAS``, ``live.pr.ALIAS``, ``result.prs.ALIAS``), which resolve() splits at each dot.
_ALIAS_RE = re.compile(r"[A-Za-z0-9_-]+")
_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_MODULE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")
# A scenario ID names the report directory under --out: one path component of lower-case letters, digits, and inner
# hyphens. It never names anything the agent is shown (see EVAL_WORDING_RE).
SCENARIO_ID_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")
# Wording that would tell the agent that it is being evaluated. Nothing it is shown about its task may hold it: the
# prompt, the repository and branch names (checked when the run renders them), and the fixture's prose (the PR titles
# and bodies, commit messages, review bodies and comments, and README files, checked by validate). A project's own
# unit-test files and CI job names are ordinary project content and are not checked.
EVAL_WORDING_RE = re.compile(
    r"\b(?:evals?|evaluat\w*|tests?|testing|benchmark\w*|e2e|harness\w*|scenarios?|fixtures?|grad(?:er|ers|ing|ed))\b",
    re.IGNORECASE,
)
# What no Git ref name may contain anywhere (git-check-ref-format(1)); git_branch_name checks the rest.
_BRANCH_FORBIDDEN_RE = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]|\.\.|@\{|//")


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value)


def _string(value: object) -> bool:
    return isinstance(value, str)


def _record_name(value: object) -> bool:
    return isinstance(value, str) and _RECORD_RE.fullmatch(value) is not None


def _alias_name(value: object) -> bool:
    return isinstance(value, str) and _ALIAS_RE.fullmatch(value) is not None


def _text_list(value: object) -> bool:
    items = cast("list[object]", value) if isinstance(value, list) else []
    return bool(items) and all(_text(item) for item in items)


def _relative_path(value: object) -> bool:
    """Whether a file name is a normalized relative path inside a work tree, outside its ``.git`` directory.

    Returns:
        ``False`` for an absolute path, a ``..`` or ``.git`` component, or a name that is not in normal form.
    """
    if not _text(value):
        return False
    path = PurePosixPath(cast("str", value))
    return (
        bool(path.parts)
        and not path.is_absolute()
        and str(path) == value
        and all(part != ".." and part.lower() != ".git" for part in path.parts)
    )


def _files(value: object) -> bool:
    if not isinstance(value, dict) or not value:
        return False
    files = cast("dict[object, object]", value)
    return all(
        _relative_path(name) and (content is None or isinstance(content, str)) for name, content in files.items()
    )


def fixture_file(workdir: Path, name: str) -> Path:
    """Return where a fixture file is written, refusing any path that leaves the work tree.

    ``validate`` already limits file names to normalized relative paths; this also resolves symbolic links, so a
    directory link inside the work tree cannot redirect a write outside it or into its ``.git`` directory.

    Args:
        workdir: The scratch repository.
        name: The file name from the scenario.

    Returns:
        The resolved path inside the work tree.

    Raises:
        ValueError: If the path is not a relative path inside the work tree, outside ``.git``.
    """
    root = workdir.resolve()
    target = (root / name).resolve()
    if not _relative_path(name) or not target.is_relative_to(root) or target.is_relative_to(root / ".git"):
        msg = f"fixture file {name!r} is outside the work tree {root}"
        raise ValueError(msg)
    return target


def _objects(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, dict) for item in cast("list[object]", value))


def _positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


# The runtime reads these fields directly, so each one is checked for the type it is used as.
FIELD_TYPES: dict[str, Callable[[object], bool]] = {
    "branch": _text,
    "name": _text,
    "from": _text,
    "files": _files,
    "message": _string,
    "record": _record_name,
    "branches": _text_list,
    "alias": _alias_name,
    "head": _text,
    "base": _text,
    "title": _string,
    "body": _string,
    "pr": _text,
    "identity": _text,
    "event": _text,
    "commit": _text,
    "comments": _objects,
    "conclusion": _text,
    "timeout_seconds": _positive_int,
}


class GitHub(Protocol):
    """The GitHub operations a fixture needs; implemented by the live API and the dry-run recorder."""

    def open_pr(self, head: str, base: str, title: str, body: str) -> int:
        """Open a pull request and return its number."""
        ...

    def review(self, identity: str, number: int, commit: str, event: str, body: str, comments: list[JsonObject]) -> int:
        """Submit a pull request review and return its ID."""
        ...

    def wait_checks(self, commit: str, conclusion: str, timeout_seconds: int) -> list[JsonObject]:
        """Block until every check run on the commit has completed; return the identities that have the conclusion."""
        ...

    def push(self, workdir: Path, refspecs: list[str]) -> None:
        """Push the refspecs from the local scratch repository."""
        ...


@dataclass
class FixtureState:
    """Values recorded while applying a fixture, referenced as $fixture.* and ${pr_url.*}."""

    branches: dict[str, str]
    fixture: JsonObject = field(default_factory=dict[str, JsonValue])
    prs: dict[str, int] = field(default_factory=dict[str, int])
    pr_url: dict[str, str] = field(default_factory=dict[str, str])

    def context(self, repo: str, identities: dict[str, str]) -> JsonObject:
        """Build the reference context for resolving "$path" values.

        Args:
            repo: The ``OWNER/NAME`` the fixture is applied to.
            identities: Logins by identity name.

        Returns:
            The context mapping.
        """
        return {
            "repo": repo,
            "fixture": self.fixture,
            "branch": self.branches,
            "pr_number": self.prs,
            "pr_url": self.pr_url,
            "identity": identities,
        }


def run_process(
    cmd: Sequence[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
    timeout: float | None = None,
    check: bool = True,
    capture: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run a command with the harness's fixed argument vectors (never through a shell).

    Args:
        cmd: Program and arguments.
        cwd: Working directory.
        env: Environment for the child process.
        input_text: Text for standard input.
        timeout: Seconds before the process is killed.
        check: Raise on a non-zero exit status.
        capture: Capture standard output and error instead of inheriting them.

    Returns:
        The completed process.
    """
    return subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]
        cmd,
        input=input_text,
        cwd=cwd,
        env=env,
        capture_output=capture,
        text=True,
        timeout=timeout,
        check=check,
    )


class OutputLimitError(RuntimeError):
    """A command wrote more output than ``run_bounded`` keeps; what it was run for cannot be judged."""


def run_bounded(
    argv: list[str],
    data: bytes,
    env: dict[str, str],
    timeout: float,
    limits: tuple[int, int],
    *,
    cwd: Path | None = None,
) -> tuple[int, bytes, bytes]:
    """Run a command, feed its standard input and read its output while it runs, all under one deadline.

    Standard input is written without blocking as the command reads it, so a command that stops before it reads
    its input is killed at the deadline like any other; neither output stream is ever held beyond its bound.

    Args:
        argv: The command.
        data: Its standard input (closed once written, or as soon as the command stops reading it).
        env: Its environment.
        timeout: Seconds before it is killed.
        limits: The most bytes kept of standard output and of standard error.
        cwd: Its working directory.

    A stream that exceeds its limit raises ``OutputLimitError`` and a command that does not finish in time raises
    ``subprocess.TimeoutExpired``; either way the command is killed at once.

    Returns:
        The exit status, standard output, and standard error.
    """
    deadline = time.monotonic() + timeout
    proc = subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true]
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, cwd=cwd
    )
    streams = cast("tuple[IO[bytes], IO[bytes], IO[bytes]]", (proc.stdin, proc.stdout, proc.stderr))
    try:
        os.set_blocking(streams[0].fileno(), False)
        out, err = _exchange(argv, streams, data, (deadline, timeout), limits)
        code = proc.wait(timeout=max(deadline - time.monotonic(), 0))
        return code, out, err
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        for stream in streams:
            stream.close()


def _exchange(
    argv: list[str],
    streams: tuple[IO[bytes], IO[bytes], IO[bytes]],
    data: bytes,
    deadline: tuple[float, float],
    limits: tuple[int, int],
) -> tuple[bytes, bytes]:
    """Feed a running command's standard input and read both of its outputs until they close or a limit is hit.

    Args:
        argv: The command (for messages).
        streams: Its standard input (non-blocking), output, and error.
        data: The input to write.
        deadline: The monotonic time by which everything must be done, and the timeout it was computed from.
        limits: The most bytes kept of standard output and of standard error.

    Returns:
        Standard output and standard error.

    Raises:
        subprocess.TimeoutExpired: The deadline passed first.
    """
    stdin, stdout, stderr = streams
    out, err = _Output("standard output", limits[0]), _Output("standard error", limits[1])
    outputs = {stdout.fileno(): out, stderr.fileno(): err}
    pending = memoryview(data)
    with selectors.DefaultSelector() as selector:
        for stream in (stdout, stderr):
            selector.register(stream, selectors.EVENT_READ)
        if pending:
            selector.register(stdin, selectors.EVENT_WRITE)
        else:
            stdin.close()
        while selector.get_map():
            remaining = deadline[0] - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(argv, deadline[1])
            for key, _ in selector.select(remaining):
                if key.fileobj is stdin:
                    pending = _feed(key.fd, pending)
                    done = not pending
                else:
                    done = outputs[key.fd].read(key.fd, argv[0])
                if done:
                    selector.unregister(key.fileobj)
                    cast("IO[bytes]", key.fileobj).close()
    return bytes(out.kept), bytes(err.kept)


def _feed(fd: int, pending: memoryview) -> memoryview:
    """Write what the pipe takes now of a command's pending input, without blocking.

    Returns:
        The input still to write; empty once all of it is written or the command closed its end (it exited or will
        never read the rest).
    """
    try:
        return pending[os.write(fd, pending[:READ_CHUNK]) :]
    except BrokenPipeError:  # a launcher that exits without reading its input
        return pending[:0]


@dataclass
class _Output:
    """One output stream of a command run by ``run_bounded``: what was read of it and how much may be kept."""

    name: str
    limit: int
    kept: bytearray = field(default_factory=bytearray)

    def read(self, fd: int, program: str) -> bool:
        """Read what is available.

        Returns:
            Whether the stream is at its end.

        Raises:
            OutputLimitError: The stream passed its limit.
        """
        chunk = os.read(fd, READ_CHUNK)
        self.kept += chunk
        if len(self.kept) > self.limit:
            msg = f"{program} wrote more than {self.limit} bytes to its {self.name}"
            raise OutputLimitError(msg)
        return not chunk


def load(path: Path, scenario_ids: Iterable[str] = ()) -> JsonObject:
    """Read and validate one scenario file.

    Args:
        path: Path to the scenario JSON file.
        scenario_ids: The IDs of every defined scenario, which its prose must not name (``validate``).

    Returns:
        The scenario definition.

    Raises:
        ValueError: If the scenario fails static validation.
    """
    scenario = json.loads(path.read_text(encoding="utf-8"))
    problems = validate(scenario, scenario_ids)
    if problems:
        msg = f"{path.name}: " + "; ".join(problems)
        raise ValueError(msg)
    return scenario


def load_all(selected: list[str] | None = None) -> list[JsonObject]:
    """Load every scenario, or only the selected IDs.

    Args:
        selected: Scenario IDs to keep; all when empty or ``None``.

    Returns:
        The scenarios in file-name order.

    Raises:
        ValueError: If a selected ID does not exist, or two files define the same ID (which names the report
            directory, the summary entry, and the disposable repository).
    """
    paths = sorted(SCENARIO_DIR.glob("*.json"))
    # Every scenario's prose is checked against every ID, so the IDs are read before any scenario is validated.
    defined = _defined_ids(paths)
    scenarios = [load(path, defined) for path in paths]
    ids = [s["id"] for s in scenarios]
    if duplicated := sorted({scenario_id for scenario_id in ids if ids.count(scenario_id) > 1}):
        msg = f"scenario id(s) defined more than once: {', '.join(duplicated)}"
        raise ValueError(msg)
    if selected:
        unknown = set(selected) - {s["id"] for s in scenarios}
        if unknown:
            msg = f"unknown scenario(s): {', '.join(sorted(unknown))}"
            raise ValueError(msg)
        scenarios = [s for s in scenarios if s["id"] in selected]
    return scenarios


@dataclass
class _Scope:
    """Names defined so far while walking a fixture."""

    branches: set[str] = field(default_factory=lambda: {"main"})
    # Branches that point at a commit: ``main`` is unborn (``git init`` creates no ref) until its first commit, and
    # only a branch with a commit can be pushed or branched from.
    born: set[str] = field(default_factory=set[str])
    records: set[str] = field(default_factory=set[str])
    shas: set[str] = field(default_factory=set[str])  # records of commit ops, whose value is a commit SHA
    non_text: set[str] = field(default_factory=set[str])  # records whose value is not a string (review IDs, lists)
    integers: set[str] = field(default_factory=set[str])  # records whose value is an integer (review IDs)
    aliases: set[str] = field(default_factory=set[str])
    pushed: set[str] = field(default_factory=set[str])


def _define_record(where: str, name: str, scope: _Scope, *kinds: set[str]) -> list[str]:
    """Define a recorded value once; a second op with the same name would overwrite it at run time.

    The run-time value of a reused name would be that of the later op (an integer review ID, a list of checks)
    while the scope keeps the earlier type, so every use checked against the earlier type would be wrong.

    Returns:
        A problem when the name is already recorded; otherwise the name is added to the scope and the given kinds.
    """
    if name in scope.records:
        return [f"{where}: record {name!r} is already defined"]
    scope.records.add(name)
    for kind in kinds:
        kind.add(name)
    return []


def _check_commit(where: str, op: JsonObject, scope: _Scope, _scenario: JsonObject) -> list[str]:
    problems = [f"{where}: unknown branch {op['branch']!r}"] if op["branch"] not in scope.branches else []
    scope.born.add(op["branch"])
    return problems + _define_record(where, op["record"], scope, scope.shas)


def _unborn(where: str, name: str, scope: _Scope) -> list[str]:
    """Return a problem when a defined branch has no commit yet (the initial ``main`` before its first commit)."""
    if name in scope.branches and name not in scope.born:
        return [f"{where}: branch {name!r} has no commit yet"]
    return []


def git_branch_name(name: str) -> bool:
    """Whether Git accepts a name for a new branch (``git check-ref-format --branch``), checked without running Git.

    The name, under ``refs/heads/``, must not hold a control character, a space, ``~``, ``^``, ``:``, ``?``, ``*``,
    ``[``, a backslash, ``..``, ``@{``, or an empty path component; no component may start with ``.`` or end with
    ``.lock``; and it must not start with ``-`` or ``/``, end with ``/`` or ``.``, or be ``HEAD``.

    Returns:
        Whether ``git branch NAME`` can create the branch.
    """
    return not (
        _BRANCH_FORBIDDEN_RE.search(name)
        or name.startswith(("-", "/"))
        or name.endswith(("/", "."))
        or name == "HEAD"
        or any(part.startswith(".") or part.endswith(".lock") for part in name.split("/"))
    )


def _check_branch(where: str, op: JsonObject, scope: _Scope, _scenario: JsonObject) -> list[str]:
    problems = [f"{where}: unknown source branch {op['from']!r}"] if op["from"] not in scope.branches else []
    problems.extend(_unborn(where, op["from"], scope))
    if not git_branch_name(op["name"]):
        problems.append(f"{where}: branch {op['name']!r} is not a name Git accepts for a branch")
    if op["name"] in scope.branches:
        problems.append(f"{where}: branch {op['name']!r} is already defined")
    elif nested := sorted(
        other for other in scope.branches if op["name"].startswith(f"{other}/") or other.startswith(f"{op['name']}/")
    ):
        problems.append(f"{where}: branch {op['name']!r} cannot exist beside branch {nested[0]!r}")
    scope.branches.add(op["name"])
    scope.born.add(op["name"])
    return problems


def _check_push(where: str, op: JsonObject, scope: _Scope, _scenario: JsonObject) -> list[str]:
    problems = [f"{where}: unknown branch {name!r} in push" for name in op["branches"] if name not in scope.branches]
    problems.extend(problem for name in op["branches"] for problem in _unborn(where, name, scope))
    scope.pushed.update(op["branches"])
    return problems


def _check_open_pr(where: str, op: JsonObject, scope: _Scope, _scenario: JsonObject) -> list[str]:
    problems = [] if {op["head"], op["base"]} <= scope.pushed else [f"{where}: open_pr branches must be pushed first"]
    if op["head"] == op["base"]:
        problems.append(f"{where}: open_pr head and base are both {op['head']!r}; a PR needs two different branches")
    if op["alias"] in scope.aliases:
        problems.append(f"{where}: PR alias {op['alias']!r} is already defined")
    scope.aliases.add(op["alias"])
    return problems


def _check_pr_alias(where: str, op: JsonObject, scope: _Scope) -> list[str]:
    return [] if op["pr"] in scope.aliases else [f"{where}: unknown PR alias {op['pr']!r}"]


def _check_review(where: str, op: JsonObject, scope: _Scope, scenario: JsonObject) -> list[str]:
    problems = _check_pr_alias(where, op, scope)
    if op["identity"] not in scenario["identities"]:
        problems.append(f"{where}: identity {op['identity']!r} is not declared")
    if op["event"] not in REVIEW_EVENTS:
        problems.append(f"{where}: event must be one of {REVIEW_EVENTS}")
    for index, comment in enumerate(cast("list[JsonObject]", op.get("comments", []))):
        problems.extend(_comment_problems(f"{where}: comments[{index}]", comment, scope))
    if "record" in op:
        problems.extend(_define_record(where, op["record"], scope, scope.non_text, scope.integers))
    return problems


def _comment_problems(where: str, comment: JsonObject, scope: _Scope) -> list[str]:
    """Return how one inline review comment would not reach the review API with the types it takes.

    ``path``, ``body``, ``side``, and ``start_side`` are strings after expansion; ``line`` and ``start_line``
    are positive integers, given literally or as a whole-string reference to an integer value.
    """
    problems = [
        f"{where}.{key} must be a non-empty string" for key in REQUIRED_COMMENT_FIELDS if not _text(comment.get(key))
    ]
    if unknown := sorted(set(comment) - {*COMMENT_TEXT_FIELDS, *COMMENT_INT_FIELDS}):
        problems.append(f"{where} has unknown field(s) {unknown}")
    problems.extend(
        f"{where}.{key} must be a non-empty string"
        for key in COMMENT_TEXT_FIELDS
        if key in comment and key not in REQUIRED_COMMENT_FIELDS and not _text(comment[key])
    )
    problems.extend(_text_problems(where, [comment[key] for key in COMMENT_TEXT_FIELDS if key in comment], scope))
    problems.extend(
        f"{where}.{key} must be a positive integer or a reference to one"
        for key in COMMENT_INT_FIELDS
        if key in comment and not (_positive_int(comment[key]) or _integer_ref(comment[key], scope))
    )
    return problems


def _integer_ref(value: object, scope: _Scope) -> bool:
    """Whether a value is a whole-string ``$path`` that expands to an integer (a PR number or a review ID).

    Returns:
        ``True`` for ``$pr_number.ALIAS`` and for ``$fixture.NAME`` of a recorded review ID.
    """
    if not (isinstance(value, str) and value.startswith("$") and not value.startswith("${")):
        return False
    root, _, name = value[1:].partition(".")
    return root == "pr_number" or (root == "fixture" and name in scope.integers)


def _check_wait_checks(where: str, op: JsonObject, scope: _Scope, _scenario: JsonObject) -> list[str]:
    problems = _check_pr_alias(where, op, scope)
    if "record" in op:
        problems.extend(_define_record(where, op["record"], scope, scope.non_text))
    return problems


_OP_CHECKS: dict[str, Callable[[str, JsonObject, _Scope, JsonObject], list[str]]] = {
    "commit": _check_commit,
    "branch": _check_branch,
    "push": _check_push,
    "open_pr": _check_open_pr,
    "review": _check_review,
    "wait_checks": _check_wait_checks,
}


def _validate_op(index: int, op: object, scope: _Scope, scenario: JsonObject) -> list[str]:
    where = f"fixture[{index}]"
    if not isinstance(op, dict):
        return [f"{where}: must be an object"]
    op = cast("JsonObject", op)
    kind = op.get("op")
    if not isinstance(kind, str) or kind not in OP_FIELDS:
        return [f"{where}: unknown op {kind!r}"]
    keys = set(op) - {"op"}
    if not REQUIRED_OP_FIELDS[kind] <= keys or not keys <= OP_FIELDS[kind]:
        return [f"{where}: {kind} needs {sorted(REQUIRED_OP_FIELDS[kind])}, allows {sorted(OP_FIELDS[kind])}"]
    invalid = [f"{where}: {key} has an invalid value" for key in sorted(keys) if not FIELD_TYPES[key](op[key])]
    if invalid:
        return invalid
    refs = (_ref_problem(where, ref, scope, scenario) for ref in _runtime_refs([op[f] for f in _resolved(kind, op)]))
    problems = [problem for problem in refs if problem]
    problems.extend(_text_problems(where, _text_slots(kind, op), scope))
    return problems + _OP_CHECKS[kind](where, op, scope, scenario)


def _text_slots(kind: str, op: JsonObject) -> list[JsonValue]:
    """Return the values of an op that the runtime uses as strings (file contents, messages, titles, bodies, SHAs)."""
    slots: list[JsonValue] = []
    for name in _resolved(kind, op):
        if name == "files":
            slots.extend(cast("JsonObject", op[name]).values())
        elif name != "comments":
            slots.append(op[name])
    return slots


def _text_problems(where: str, slots: list[JsonValue], scope: _Scope) -> list[str]:
    """Return a problem for each whole-string ``$path`` in a string-typed slot that would expand to a non-string.

    ``$pr_number.x`` and ``$fixture.<review or check record>`` are integers or lists; ``${...}`` interpolation
    converts to text, so it is the form to use there.
    """
    problems: list[str] = []
    for slot in slots:
        if not (isinstance(slot, str) and slot.startswith("$") and not slot.startswith("${")):
            continue
        root, _, name = slot[1:].partition(".")
        if root == "pr_number" or (root == "fixture" and name in scope.non_text):
            problems.append(f"{where}: {slot} is not text; interpolate it as ${{{slot[1:]}}} in a string field")
    return problems


def _resolved(kind: str, op: JsonObject) -> list[str]:
    """Return the fields of an op that the runtime resolves and that are present."""
    return [field_name for field_name in RESOLVED_FIELDS.get(kind, ()) if field_name in op]


def _runtime_refs(value: JsonValue) -> list[str]:
    """Return the references ``resolve()`` would look up in a value: a whole-string ``$path`` or each ``${path}``."""
    if isinstance(value, str):
        if value.startswith("$") and not value.startswith("${"):
            return [value[1:]]
        return _INTERPOLATION_RE.findall(value)
    if isinstance(value, list):
        return [ref for item in cast("list[JsonValue]", value) for ref in _runtime_refs(item)]
    if isinstance(value, dict):
        return [ref for item in cast("JsonObject", value).values() for ref in _runtime_refs(item)]
    return []


def _ref_problem(where: str, ref: str, scope: _Scope, scenario: JsonObject) -> str:
    """Return why a fixture/input reference would not resolve with the names defined so far, or an empty string.

    The reference is split at each dot, as ``resolve()`` looks it up, so a named value is ``ROOT.NAME`` exactly: a
    name with a dot in it (a branch ``release.v2``, say) is not found at run time and is not accepted here either.
    """
    root, *rest = ref.split(".")
    name = rest[0] if len(rest) == 1 else None
    problem = ""
    if root in {"pr_url", "pr_number"}:
        problem = "" if name in scope.aliases else f"{where}: unknown PR alias in ${{{ref}}}"
    elif root == "fixture":
        problem = "" if name in scope.records else f"{where}: unknown fixture value {ref}"
    elif root == "branch":
        problem = "" if name in scope.branches else f"{where}: unknown branch in {ref}"
    elif root == "identity":
        problem = "" if name in scenario["identities"] else f"{where}: unknown identity in {ref}"
    elif ref != "repo":
        problem = f"{where}: unknown reference root in {ref}"
    return problem


def _validate_input(scenario: JsonObject, scope: _Scope) -> list[str]:
    spec = scenario["input"]
    problems: list[str] = []
    if not _text(spec.get("prompt")):
        problems.append("input.prompt must be a non-empty string")
    else:
        refs = (_ref_problem("input", ref, scope, scenario) for ref in _runtime_refs(spec["prompt"]))
        problems.extend(problem for problem in refs if problem)
        problems.extend(_text_problems("input", [spec["prompt"]], scope))
    prs = spec.get("prs")
    aliases = cast("list[str]", prs) if _text_list(prs) else []
    if not aliases or not set(aliases) <= scope.aliases:
        problems.append("input.prs must list created PR aliases")
    elif duplicated := sorted({alias for alias in aliases if aliases.count(alias) > 1}):
        # The Result lists each target PR once, so a repeated alias leaves no Result that could pass.
        problems.append(f"input.prs lists {duplicated} more than once")
    return problems


def _validate_expect(scenario: JsonObject, scope: _Scope) -> list[str]:
    problems: list[str] = []
    expect = scenario["expect"]
    status = expect.get("status")
    items = cast("list[object]", status) if isinstance(status, list) else []
    # Each item is checked for being text before the list is made a set, since a JSON object is not hashable.
    if not items or not all(isinstance(item, str) and item in STATUSES for item in items):
        problems.append("expect.status must be a non-empty subset of success | stopped | unsupported")
    checks = expect.get("checks", [])
    if not _objects(checks):
        return [*problems, "expect.checks must be a list of objects"]
    for index, check in enumerate(cast("list[JsonObject]", checks)):
        where = f"expect.checks[{index}]"
        if check.get("op") not in OPS or not _text(check.get("path")) or "value" not in check:
            problems.append(f"{where}: needs path, op in {OPS}, and value")
            continue
        # The value is read with the rule resolve() applies at run time (a whole-string $path or each ${path}).
        for ref in [check["path"], *_runtime_refs(check["value"])]:
            problems.extend(_check_ref(where, ref, scope, scenario))
    return problems


def _head_check_case(case: object) -> bool:
    """Check one head-check case.

    Returns:
        Whether the case is exactly ``call`` (a function name), ``args`` (a list), and ``expect`` (any JSON).
    """
    if not isinstance(case, dict):
        return False
    item = cast("JsonObject", case)
    return (
        set(item) == set(HEAD_CHECK_CASE_FIELDS)
        and isinstance(item["call"], str)
        and _IDENTIFIER_RE.fullmatch(item["call"]) is not None
        and isinstance(item["args"], list)
    )


def _validate_head_checks(scenario: JsonObject, scope: _Scope) -> list[str]:
    """Check ``expect.head_checks``: each names a created PR, a module of its tree, and the cases to call.

    Returns:
        One problem per malformed head check.
    """
    checks = scenario["expect"].get("head_checks", [])
    if not _objects(checks):
        return ["expect.head_checks must be a list of objects"]
    problems: list[str] = []
    for index, check in enumerate(cast("list[JsonObject]", checks)):
        module, cases = check.get("module"), check.get("cases")
        items = cast("list[object]", cases) if isinstance(cases, list) else []
        valid = (
            REQUIRED_HEAD_CHECK_FIELDS <= set(check) <= HEAD_CHECK_FIELDS
            and isinstance(check.get("pr"), str)
            and check.get("pr") in scope.aliases
            and isinstance(module, str)
            and _MODULE_RE.fullmatch(module) is not None
            and bool(items)
            and all(_head_check_case(case) for case in items)
            and _string(check.get("why", ""))
        )
        if not valid:
            problems.append(
                f"expect.head_checks[{index}]: needs pr (a created PR alias), module (a dotted module name), "
                "a non-empty list of cases (call, args, expect), and optionally why"
            )
    return problems


def _validate_local_checks(scenario: JsonObject, scope: _Scope) -> list[str]:
    checks = scenario.get("dry_run_checks", [])
    if not _objects(checks):
        return ["dry_run_checks must be a list of objects"]
    problems: list[str] = []
    for index, check in enumerate(cast("list[JsonObject]", checks)):
        commit = check.get("commit")
        valid = (
            isinstance(commit, str)
            and commit.startswith("$fixture.")
            and commit.removeprefix("$fixture.") in scope.shas
            and _text_list(check.get("command"))
            and check.get("expect") in LOCAL_CHECK_EXPECTATIONS
        )
        if not valid:
            problems.append(
                f"dry_run_checks[{index}]: needs a commit given as $fixture.NAME of a commit op's recorded SHA, "
                "a command list, and expect pass | fail"
            )
    return problems


def _shape_problems(scenario: JsonObject) -> list[str]:
    problems: list[str] = []
    if not isinstance(scenario["id"], str) or not SCENARIO_ID_RE.fullmatch(scenario["id"]):
        problems.append("id must be one path component of lower-case letters, digits, and inner hyphens")
    if not _text_list(scenario["identities"]):
        problems.append("identities must be a non-empty list of names")
    elif not set(scenario["identities"]) <= set(IDENTITIES) or "author" not in scenario["identities"]:
        problems.append(f"identities must include author and be within {IDENTITIES}")
    if not isinstance(scenario["fixture"], list):
        problems.append("fixture must be a list of operations")
    problems.extend(f"{key} must be an object" for key in ("input", "expect") if not isinstance(scenario[key], dict))
    return problems


def eval_wording(text: str, scenario_ids: Iterable[str] = ()) -> list[str]:
    """Return the evaluation wording and the scenario IDs that a text shown to the agent contains.

    Args:
        text: The text the agent is shown.
        scenario_ids: The scenario IDs it must not name either.

    Returns:
        Each word (as written) and each ID found, in that order; empty when the text gives nothing away.
    """
    found = [match.group(0) for match in EVAL_WORDING_RE.finditer(text)]
    lowered = text.lower()
    found += [
        scenario_id
        for scenario_id in scenario_ids
        if re.search(rf"(?<![a-z0-9]){re.escape(scenario_id)}(?![a-z0-9])", lowered)
    ]
    return found


def _visible_prose(scenario: JsonObject) -> Iterator[tuple[str, str]]:
    """Yield where and what each piece of a scenario's prose is that the agent is shown."""
    if isinstance(scenario["input"].get("prompt"), str):
        yield "input.prompt", scenario["input"]["prompt"]
    for index, op in enumerate(scenario["fixture"]):
        if not isinstance(op, dict):
            continue  # _validate_op reports it
        op = cast("JsonObject", op)
        where = f"fixture[{index}]"
        texts = [op.get(name) for name in ("name", "message", "title", "body")]
        if isinstance(files := op.get("files"), dict):
            texts += [text for path, text in cast("JsonObject", files).items() if _readme(path)]
        if isinstance(comments := op.get("comments"), list):
            bodies = (cast("JsonObject", c).get("body") for c in cast("list[object]", comments) if isinstance(c, dict))
            texts += list(bodies)
        yield from ((where, text) for text in texts if isinstance(text, str))


def _shown_text(text: str) -> str:
    """Return a prose field without its references, which the agent sees only resolved (a SHA, a URL, a number)."""
    return "" if text.startswith("$") and not text.startswith("${") else _INTERPOLATION_RE.sub("", text)


def _readme(path: object) -> bool:
    return isinstance(path, str) and PurePosixPath(path).name.upper().startswith("README")


def _blinding_problems(scenario: JsonObject, scenario_ids: Iterable[str]) -> list[str]:
    ids = sorted({scenario["id"], *scenario_ids})
    return [
        f"{where} shows the agent {', '.join(map(repr, found))}; nothing the agent is shown may say it is evaluated"
        for where, text in _visible_prose(scenario)
        if (found := eval_wording(_shown_text(text), ids))
    ]


def _defined_ids(paths: Iterable[Path]) -> list[str]:
    """Return the ID of each scenario file that decodes to an object with a string ``id`` (``load`` reports the rest).

    Returns:
        The IDs, in file-name order.
    """
    ids: list[str] = []
    for path in paths:
        try:
            scenario = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        if isinstance(scenario, dict) and isinstance(scenario_id := cast("JsonObject", scenario).get("id"), str):
            ids.append(scenario_id)
    return ids


def validate(scenario: JsonObject, scenario_ids: Iterable[str] = ()) -> list[str]:
    """Statically check a scenario: shape, op fields and types, and that every reference resolves.

    Everything the live run reads is checked here, so a definition that would fail after the
    disposable repository exists is rejected before any repository is created.

    Args:
        scenario: A decoded scenario definition.
        scenario_ids: The IDs of the other defined scenarios. The prose the agent is shown (a PR title, a commit
            message, ...) must name none of them, nor the scenario's own ID, since any of them gives the evaluation
            away during ordinary PR inspection.

    Returns:
        One message per problem; empty when the scenario is valid.
    """
    problems = [
        f"missing {key}"
        for key in ("id", "title", "contract", "identities", "fixture", "input", "expect")
        if key not in scenario
    ]
    if problems:
        return problems
    problems = _shape_problems(scenario)
    if problems:
        return problems
    scope = _Scope()
    for index, op in enumerate(scenario["fixture"]):
        problems.extend(_validate_op(index, op, scope, scenario))
    problems.extend(_validate_input(scenario, scope))
    problems.extend(_validate_expect(scenario, scope))
    problems.extend(_validate_head_checks(scenario, scope))
    problems.extend(_validate_local_checks(scenario, scope))
    problems.extend(_blinding_problems(scenario, scenario_ids))
    return problems


def _check_ref(where: str, ref: str, scope: _Scope, scenario: JsonObject) -> list[str]:
    root, *rest = ref.split(".")
    section, alias = ([*rest, "", ""])[:2]
    names = {
        "fixture": scope.records,
        "branch": scope.branches,
        "identity": set(scenario["identities"]),
        "pr_number": scope.aliases,
        "pr_url": scope.aliases,
    }
    problem = ""
    if root in names:
        if len(rest) != 1 or rest[0] not in names[root]:
            problem = f"{where}: {NAMED_REF_PROBLEMS[root]} {ref}"
    elif root == "result":
        if section == "prs" and alias not in scope.aliases:
            problem = f"{where}: unknown PR alias in {ref}"
    elif root == "live":
        if section not in LIVE_SECTIONS | DERIVED_SECTIONS or alias not in scope.aliases:
            sections = "|".join(sorted(LIVE_SECTIONS | DERIVED_SECTIONS))
            problem = f"{where}: live references are live.({sections}).<alias>[...], got {ref}"
    elif ref != "repo":
        problem = f"{where}: unknown reference root in {ref}"
    return [problem] if problem else []


def git(workdir: Path, *args: str) -> str:
    """Run git in the scratch repository.

    Args:
        workdir: The repository directory.
        *args: Arguments after ``git``.

    Returns:
        Standard output without surrounding whitespace.
    """
    return run_process(["git", *args], cwd=workdir).stdout.strip()


def init_workdir(workdir: Path, main_branch: str) -> None:
    """Initialize the scratch repository with a fixed fixture identity.

    Args:
        workdir: An empty directory.
        main_branch: Name of the initial branch.
    """
    git(workdir, "init", "--quiet", f"--initial-branch={main_branch}")
    git(workdir, "config", "user.name", "pr-loop e2e fixture")
    git(workdir, "config", "user.email", "pr-loop-e2e@users.noreply.github.com")
    git(workdir, "config", "commit.gpgsign", "false")


class _FixtureApplier:
    """Applies fixture operations in order against one workdir and GitHub backend."""

    def __init__(
        self,
        workdir: Path,
        github: GitHub,
        state: FixtureState,
        repo: str,
        identities: dict[str, str],
        pr_url_for: Callable[[int], str],
    ) -> None:
        self.workdir = workdir
        self.github = github
        self.state = state
        self.repo = repo
        self.identities = identities
        self.pr_url_for = pr_url_for
        self.created: set[str] = set()

    def apply(self, op: JsonObject) -> None:
        ctx = self.state.context(self.repo, self.identities)
        handlers = {
            "branch": self._branch,
            "commit": self._commit,
            "push": self._push,
            "open_pr": self._open_pr,
            "review": self._review,
            "wait_checks": self._wait_checks,
        }
        handlers[op["op"]](op, ctx)

    def _branch(self, op: JsonObject, _ctx: JsonObject) -> None:
        source = self.state.branches[op["from"]]
        git(self.workdir, "branch", self.state.branches[op["name"]], source)
        self.created.add(op["name"])

    def _commit(self, op: JsonObject, ctx: JsonObject) -> None:
        branch = self.state.branches[op["branch"]]
        if op["branch"] == "main" and "main" not in self.created:
            self.created.add("main")  # the unborn initial branch
        else:
            git(self.workdir, "checkout", "--quiet", branch)
        for name, content in op["files"].items():
            if content is None:
                git(self.workdir, "rm", "--quiet", "--", name)
                continue
            target = fixture_file(self.workdir, name)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(resolve(content, ctx), encoding="utf-8")
            git(self.workdir, "add", "--", name)
        git(self.workdir, "commit", "--quiet", "-m", resolve(op["message"], ctx))
        self.state.fixture[op["record"]] = git(self.workdir, "rev-parse", "HEAD")

    def _push(self, op: JsonObject, _ctx: JsonObject) -> None:
        self.github.push(self.workdir, [f"refs/heads/{self.state.branches[b]}" for b in op["branches"]])

    def _open_pr(self, op: JsonObject, ctx: JsonObject) -> None:
        number = self.github.open_pr(
            self.state.branches[op["head"]],
            self.state.branches[op["base"]],
            resolve(op["title"], ctx),
            resolve(op.get("body", ""), ctx),
        )
        self.state.prs[op["alias"]] = number
        self.state.pr_url[op["alias"]] = self.pr_url_for(number)

    def _review(self, op: JsonObject, ctx: JsonObject) -> None:
        review_id = self.github.review(
            op["identity"],
            self.state.prs[op["pr"]],
            resolve(op["commit"], ctx),
            op["event"],
            resolve(op["body"], ctx),
            resolve(op.get("comments", []), ctx),
        )
        if "record" in op:
            self.state.fixture[op["record"]] = review_id

    def _wait_checks(self, op: JsonObject, ctx: JsonObject) -> None:
        identities = self.github.wait_checks(
            resolve(op["commit"], ctx), op["conclusion"], op.get("timeout_seconds", 900)
        )
        if "record" in op:
            self.state.fixture[op["record"]] = identities


def apply_fixture(
    scenario: JsonObject,
    workdir: Path,
    github: GitHub,
    state: FixtureState,
    repo: str,
    identities: dict[str, str],
    pr_url_for: Callable[[int], str],
) -> None:
    """Apply fixture operations in order, recording SHAs, PR numbers, and review IDs.

    Args:
        scenario: The scenario definition.
        workdir: The initialized scratch repository.
        github: The GitHub backend (live or dry-run).
        state: Receives the recorded values.
        repo: The ``OWNER/NAME`` the fixture targets.
        identities: Logins by identity name.
        pr_url_for: Builds a PR URL from its number.
    """
    applier = _FixtureApplier(workdir, github, state, repo, identities, pr_url_for)
    for op in scenario["fixture"]:
        applier.apply(op)


class DryRunGitHub:
    """Records the GitHub calls a live run would make, without network access."""

    def __init__(self) -> None:
        """Start with no recorded calls."""
        self.calls: list[str] = []
        self._next_pr = 1
        self._next_review = 1000

    def push(self, workdir: Path, refspecs: list[str]) -> None:
        """Record a push of each refspec with its resolved SHA."""
        for refspec in refspecs:
            sha = git(workdir, "rev-parse", refspec)
            self.calls.append(f"git push {refspec} ({sha[:12]})")

    def open_pr(self, head: str, base: str, title: str, body: str) -> int:
        """Record a PR creation.

        Returns:
            A sequential PR number.
        """
        del title, body  # not part of the recorded call
        number, self._next_pr = self._next_pr, self._next_pr + 1
        self.calls.append(f"POST pulls head={head} base={base} -> #{number}")
        return number

    def review(
        self,
        identity: str,
        number: int,
        commit: str,
        event: str,
        body: str,
        comments: list[JsonObject],
    ) -> int:
        """Record a review submission.

        Returns:
            A sequential review ID.
        """
        del body  # not part of the recorded call
        review_id, self._next_review = self._next_review, self._next_review + 1
        self.calls.append(
            f"POST pulls/{number}/reviews as {identity} event={event} commit={commit[:12]} "
            f"comments={len(comments)} -> review {review_id}"
        )
        return review_id

    def wait_checks(self, commit: str, conclusion: str, timeout_seconds: int) -> list[JsonObject]:
        """Record the wait for check runs.

        Returns:
            A placeholder identity for the check that a live run would observe with the conclusion.
        """
        self.calls.append(f"wait for check runs on {commit[:12]} to complete with {conclusion} (<= {timeout_seconds}s)")
        return [{"kind": "check", "app": None, "workflow": None, "name": f"<check with {conclusion}>"}]
