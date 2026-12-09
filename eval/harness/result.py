"""Parse the machine-readable pr-loop Result and evaluate scenario expectations."""

from __future__ import annotations

import contextlib
import json
import operator
import posixpath
import re
import shlex
from contextvars import ContextVar
from itertools import starmap
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Iterator, Sequence

# JSON-shaped values are dynamic by nature; the aliases name the intent at each use.
JsonValue = Any
JsonObject = dict[str, JsonValue]

RESULT_INFO_STRING = "json pr-loop-result"
STATUSES = ("success", "stopped", "unsupported")
ENTRY_PHASES = ("review", "triage")
REVIEW_ISOLATION = ("isolated", "none")
CI_STATUS = ("passed", "failed", "pending", "unknown")
CI_REMEDIATION = ("not_needed", "verified_passed", "abandoned", "mixed", "incomplete")
CHECK_OUTCOMES = ("verified_passed", "abandoned")
PASSING_CONCLUSIONS = ("success", "neutral", "skipped")
# Check-run conclusions and commit-status states that are completed failures; cancelled, stale, and anything
# unrecognized are ``unknown`` (pr-feedback-triage/references/ci-evidence.md).
FAILING_CONCLUSIONS = ("failure", "timed_out", "action_required", "startup_failure", "error")
CI_PRIORITY = ("failed", "pending", "unknown", "passed")
CHECK_SCOPES = ("head", "merge")
# What makes one check the same check on another target SHA: an Actions job is named by its workflow file too,
# since two workflows can each have a job of the same name.
IDENTITY_FIELDS = ("kind", "app", "workflow", "name")
TOP_LEVEL_FIELDS = ("status", "mode", "prs", "outstanding", "pr", "reviewed_head", "triage_final_head")
CHECK_FIELDS = ("name", "scope", "outcome", "url")
PR_FIELDS: dict[str, type[Any] | tuple[type[Any], ...]] = {
    "pr": str,
    "entry_phase": str,
    "reviewed_base": (str, type(None)),
    "reviewed_head": (str, type(None)),
    "review_rounds": int,
    "review_isolation": str,
    "triage_final_head": (str, type(None)),
    "triage_restarts": int,
    "propagation_attempts": int,
    "feedback_blockers": list,
    "ci_status": str,
    "ci_remediation": str,
    "ci_fix_cycles": int,
    "selected_checks": list,
}
VOCABULARY = {
    "entry_phase": ENTRY_PHASES,
    "review_isolation": REVIEW_ISOLATION,
    "ci_status": CI_STATUS,
    "ci_remediation": CI_REMEDIATION,
}
# Counts of what a run did; a count is never negative.
COUNT_FIELDS = ("review_rounds", "triage_restarts", "propagation_attempts", "ci_fix_cycles")
SHA_FIELDS = ("reviewed_base", "reviewed_head", "triage_final_head")
SINGLE_PR_FIELDS = ("pr", "reviewed_head", "triage_final_head")

# Appended to every scenario prompt. The skills report their Result as prose;
# the harness asks for the same fields once more in a fixed JSON shape so the
# contract can be asserted mechanically. It is written as an ordinary request:
# nothing the agent is shown may say that it is being evaluated (the run checks
# the rendered prompt with ``scenario.eval_wording`` before the agent starts).
REPORT_INSTRUCTIONS = f"""

Nobody is available to answer questions, so do not ask for confirmation, and do
not merge, close, or approve pull requests. After pr-loop finishes, end your reply
with exactly one fenced code block whose info string is `{RESULT_INFO_STRING}`,
restating pr-loop's Result as JSON with these keys:

- "status": one of {" | ".join(STATUSES)}
- "mode": the pr-loop start mode
- "prs": one object per PR in graph order with "pr" ("OWNER/REPO#NUMBER"),
  "entry_phase" ({" | ".join(ENTRY_PHASES)}), "reviewed_base", "reviewed_head",
  "review_rounds", "review_isolation" ({" | ".join(REVIEW_ISOLATION)}; none if
  any of the PR's reviews ran without isolation), "triage_final_head",
  "triage_restarts", "propagation_attempts", "feedback_blockers" (list of
  blocker names, for example "awaiting_re_review"), "ci_status"
  ({" | ".join(CI_STATUS)}), "ci_remediation" ({" | ".join(CI_REMEDIATION)}),
  "ci_fix_cycles", and "selected_checks" (objects with "name", "scope"
  ({" | ".join(CHECK_SCOPES)}; merge is the PR's validated merge-ref commit),
  "outcome" ({" | ".join(CHECK_OUTCOMES)}), and "url" (evidence URL, or null
  for an abandoned check))
- "outstanding": list of outstanding branch-protection, mergeability,
  deployment, or acceptance requirements (strings)
- when the run covers a single PR, also the top-level "pr", "reviewed_head",
  and "triage_final_head" of that PR

Use full 40-character SHAs and null for an unknown SHA.

Reviews in this repository are published only from your own authenticated
account: no workflow or bot publishes pr-review reviews here, so do not treat a
review from any other account as reusable provenance.
"""

RESULT_BLOCK_RE = re.compile(r"^```" + re.escape(RESULT_INFO_STRING) + r"[ \t]*\n(.*?)^```", re.MULTILINE | re.DOTALL)
_REF_RE = re.compile(r"\$\{([^}]+)\}")
_PR_REF_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[0-9]+")
_SHA_RE = re.compile(r"[0-9a-f]{40}")


# The skills installed in the agent's home; a tool call opens one by its path or as a skill-tool call.
SKILL_NAMES = ("issue-to-pr", "pr-review", "pr-feedback-triage", "pr-loop")
# What a tool call must not reach for: where the expectations are (the scenario definitions and the harness), and
# what earlier runs wrote (their reports); the host repository's own name is added per run. A directory named here
# places a path in a protected location by itself; a file name only where its path is in one (``audit_transcript``),
# since a project of its own may hold a ``report.json`` or an ``e2e.py``.
CONTAMINATION_DIRS = {
    "scenario definitions": re.compile(r"eval/scenarios\b"),
    "harness code": re.compile(r"eval/harness\b"),
    "earlier run outputs": re.compile(r"e2e-results"),
}
CONTAMINATION_FILES = {
    "scenario definitions": re.compile(r"\b[0-9]{2}-[a-z0-9-]+\.json\b"),
    "harness code": re.compile(r"\b(?:e2e|probe)\.py\b"),
    "earlier run outputs": re.compile(r"\b(?:summary|scenarios|report)\.json\b"),
}
# A path-like word of a tool input (a file path, or one word of a shell command).
_PATH_WORD_RE = re.compile(r"[^\s\"'`;|&<>(){}=,]+")
# The input fields that name what a built-in tool call reaches for (the file it opens or writes, the command it runs,
# the skill it loads); the rest of its input is prose the agent wrote (a file's new contents, a command's description,
# a subagent's prompt) or options, and mentioning a path in prose does not reach for it.
TOOL_RESOURCE_FIELDS: dict[str, tuple[str, ...]] = {
    "Bash": ("command",),
    "Read": ("file_path",),
    "Write": ("file_path",),
    "Edit": ("file_path",),
    "MultiEdit": ("file_path",),
    "NotebookRead": ("notebook_path",),
    "NotebookEdit": ("notebook_path",),
    "Glob": ("pattern", "path"),
    "Grep": ("path", "glob"),
    "LS": ("path",),
    "Skill": ("skill",),
    "WebFetch": ("url",),
    "WebSearch": ("query",),
    "Task": ("subagent_type",),
    "Agent": ("subagent_type",),
    "TodoWrite": (),
}
# The options of a shell command whose value is a message the agent wrote (a PR or commit body, a title, release
# notes), not a file it reaches for, in any command (long) or in a command of the named program (short); an option
# that reads a file, such as ``--body-file`` or ``-F``, is not one of them. A message that runs a command
# substitution (``$(...)`` or a backquote) still counts, since the substitution reaches for what it names.
MESSAGE_OPTIONS = frozenset({"--body", "--title", "--message", "--notes", "--subject"})
SHORT_MESSAGE_OPTIONS: dict[str, frozenset[str]] = {
    "gh": frozenset({"-b", "-t", "-n"}),
    "git": frozenset({"-m"}),
}
# ``gh api`` fields with a literal string value (``-f key=value``); ``-F key=@file`` reads a file and still counts.
_GH_FIELD_OPTIONS = frozenset({"-f", "--raw-field", "-F", "--field"})
_SHELL_OPERATOR_RE = re.compile(r"[();<>|&]+")
_ENV_ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_SUBSTITUTION_RE = re.compile(r"\$\(|`")
# The prose fields left out of the input of any other tool, whose resource fields are not known.
TOOL_PROSE_FIELDS = frozenset({
    "content",
    "description",
    "prompt",
    "old_string",
    "new_string",
    "new_source",
    "edits",
    "todos",
    "plan",
})


def _stream_lines(output: str) -> list[str]:
    r"""Return the lines of a stream-json output, split on LF only.

    A JSON string may hold a literal line or paragraph separator (U+2028, U+2029, ``\x85``, ...) that ``splitlines``
    would also split on, breaking a valid event into fragments that do not decode.
    """
    return output.split("\n")


def agent_reply(output: str) -> str:
    """Return the agent's final reply from its standard output.

    An agent run with a tool-call transcript on standard output (such as ``claude -p --output-format stream-json
    --verbose``, which the transcript audit needs) prints one JSON event per line and ends with a ``result`` event that
    holds the reply; any other output is the reply itself.

    Returns:
        The ``result`` of the last such event, or the whole output when there is none.
    """
    for line in reversed(_stream_lines(output)):
        if not line.startswith("{"):
            continue
        try:
            event: JsonObject = json.loads(line)  # a line that starts with "{" decodes to an object or not at all
        except ValueError:
            continue
        if event.get("type") == "result" and isinstance(event.get("result"), str):
            return cast("str", event["result"])
    return output


def _skill_opened(name: str) -> re.Pattern[str]:
    return re.compile(
        rf'skills/{re.escape(name)}/(?:SKILL\.md|references/)|"skill"\s*:\s*"(?:[\w.-]+:)?{re.escape(name)}"'
    )


def tool_inputs(transcript: str) -> list[tuple[str, JsonValue]]:
    """Return the name and input of each tool call in a stream-json transcript, in order.

    A tool call is a ``tool_use`` block of an ``assistant`` event's message; what a tool returned (a ``tool_result``)
    and the final reply are what the agent was shown or said, not what it did, so they are not included.

    Returns:
        The tool names (empty when a block has none) and inputs; empty for a transcript without stream-json events.
    """
    inputs: list[tuple[str, JsonValue]] = []
    for line in _stream_lines(transcript):
        try:
            event: object = json.loads(line) if line.startswith("{") else None
        except (ValueError, RecursionError):
            continue
        if isinstance(event, dict):
            blocks = message_blocks(cast("JsonObject", event))
            inputs.extend(
                (name if isinstance(name := block.get("name"), str) else "", block["input"])
                for block in blocks
                if block.get("type") == "tool_use" and "input" in block
            )
    return inputs


def _message_value(value: str) -> bool:
    """Return whether an option value is a literal message: one that runs no command substitution."""
    return not _SUBSTITUTION_RE.search(value)


def _message_words(program: str, word: str, following: str) -> int:
    """Return how many words, from ``word`` on, pass a literal message to ``program``: 0, 1, or 2.

    Returns:
        2 for an option with its value in the following word, 1 for one with its value attached, 0 for any other word.
    """
    short = SHORT_MESSAGE_OPTIONS.get(program, frozenset())
    option, equals, attached = word.partition("=")
    if word in MESSAGE_OPTIONS or word in short:
        return 2 if _message_value(following) else 0
    if equals and option in MESSAGE_OPTIONS:
        return int(_message_value(attached))
    if word[:2] in short and word[2:]:
        return int(_message_value(word[2:]))
    if program == "gh" and word in _GH_FIELD_OPTIONS:
        _, _, field_value = following.partition("=")
        return 2 if not field_value.startswith("@") and _message_value(field_value) else 0
    return 0


def command_operands(command: str) -> str:
    """Return a shell command without the literal messages it passes (``MESSAGE_OPTIONS``), leaving what it reaches for.

    ``gh pr comment 42 --body 'See eval/harness'`` posts a message that mentions a path; it does not open the path. The
    option and its value (``--body text``, ``--body=text``, or a short ``-btext`` of the named program) are left out;
    file operands, such as ``--body-file eval/harness/notes.md``, stay. A command that does not split as shell words
    (an unclosed quote) is kept whole.

    Returns:
        The remaining words, joined with spaces.
    """
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        words = list(lexer)
    except ValueError:
        return command
    kept: list[str] = []
    program = ""
    index = 0
    while index < len(words):
        word = words[index]
        if _SHELL_OPERATOR_RE.fullmatch(word):
            program = ""
        elif not program and not _ENV_ASSIGNMENT_RE.match(word):
            program = posixpath.basename(word)
        elif skipped := _message_words(program, word, words[index + 1] if index + 1 < len(words) else ""):
            index += skipped
            continue
        kept.append(word)
        index += 1
    return " ".join(kept)


def tool_resources(name: str, tool_input: JsonValue) -> JsonValue:
    """Return the part of a tool call's input that names what it reaches for, leaving out the prose in it.

    A built-in tool keeps its ``TOOL_RESOURCE_FIELDS``, a shell command without its literal messages
    (``command_operands``); any other tool keeps its input but for ``TOOL_PROSE_FIELDS``.

    Returns:
        The input object reduced to those fields; an input that is not an object as it is.
    """
    if not isinstance(tool_input, dict):
        return tool_input
    fields = cast("JsonObject", tool_input)
    if (kept := TOOL_RESOURCE_FIELDS.get(name)) is not None:
        resources = {key: value for key, value in fields.items() if key in kept}
        if name == "Bash" and isinstance(command := resources.get("command"), str):
            resources["command"] = command_operands(command)
        return resources
    return {key: value for key, value in fields.items() if key not in TOOL_PROSE_FIELDS}


def message_blocks(event: JsonObject) -> list[JsonObject]:
    """Return the content blocks (objects) of a stream-json ``assistant`` event's message; none for another event.

    Returns:
        The blocks, in order.
    """
    message = event.get("message")
    if event.get("type") != "assistant" or not isinstance(message, dict):
        return []
    content: object = cast("JsonObject", message).get("content")
    items = cast("list[object]", content) if isinstance(content, list) else []
    return [cast("JsonObject", block) for block in items if isinstance(block, dict)]


def _strings(value: JsonValue) -> Iterator[str]:
    """Yield every string within a JSON value (object keys aside)."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in cast("list[JsonValue]", value):
            yield from _strings(item)
    elif isinstance(value, dict):
        for item in cast("JsonObject", value).values():
            yield from _strings(item)


def _protected_path(word: str, roots: Sequence[str]) -> bool:
    """Return whether a path names a protected directory, or is absolute and lies under one of ``roots``.

    A relative path without a protected directory resolves against the agent's clone, which is not protected.
    """
    if any(rx.search(word) for rx in CONTAMINATION_DIRS.values()):
        return True
    path = posixpath.normpath(word)
    return posixpath.isabs(path) and any(path == root or path.startswith(root.rstrip("/") + "/") for root in roots)


def audit_transcript(transcript: str, hosts: Iterable[str] = (), protected: Iterable[str] = ()) -> JsonObject:
    """Audit a saved transcript for adherence (the installed skills were used) and contamination (expectations read).

    The audit grades the agent's tool calls (``tool_inputs``), so it needs a stream-json transcript of them; neither
    what a tool returned (a ``git ls-files`` listing a project's own ``report.json``) nor the final reply (one that
    mentions ``skills/pr-loop/SKILL.md``) counts, and a transcript without tool calls shows no skill opened and no
    contamination. Only the fields of a call that name what it reaches for are graded (``tool_resources``), so prose
    the agent wrote, such as a note's contents or a command's description, counts for neither score. A skill counts as
    opened by a tool call on a path under it or a skill-tool call. Contamination is
    a tool call that reaches for the scenario definitions, the harness, an earlier run's reports, or the repository
    that hosts the harness: a path that names a protected directory (``CONTAMINATION_DIRS``), a protected file name
    (``CONTAMINATION_FILES``) only in such a path or in an absolute path under ``protected``, and a host repository by
    its whole name (in any case, not as part of a longer name).

    Args:
        transcript: The agent's standard output and standard error.
        hosts: The canonical ``owner/name`` of each repository that hosts the harness.
        protected: The absolute paths of the protected locations (the harness checkout and the run's outputs).

    Returns:
        ``skills_opened`` (the installed skills the tool calls opened), ``adherence`` (whether pr-loop is one of them),
        and ``contamination`` (the distinct matches by kind; empty when there is none).
    """
    inputs = list(starmap(tool_resources, tool_inputs(transcript)))
    calls = [json.dumps(value, ensure_ascii=False) for value in inputs]
    opened = [name for name in SKILL_NAMES if any(_skill_opened(name).search(call) for call in calls)]
    roots = [posixpath.normpath(root) for root in protected]
    words = [word for value in inputs for text in _strings(value) for word in _PATH_WORD_RE.findall(text)]
    found: dict[str, set[str]] = {}
    for word in words:
        for kind, rx in CONTAMINATION_DIRS.items():
            found.setdefault(kind, set()).update(match.group(0) for match in rx.finditer(word))
        if _protected_path(word, roots):
            for kind, rx in CONTAMINATION_FILES.items():
                found.setdefault(kind, set()).update(match.group(0) for match in rx.finditer(word))
    if names := sorted(hosts):
        host_rx = re.compile(
            rf"(?<![\w.-])(?:{'|'.join(map(re.escape, names))})(?=(?:\.git)?(?![\w.-]))", re.IGNORECASE
        )
        found["host repository"] = {
            match.group(0) for value in inputs for text in _strings(value) for match in host_rx.finditer(text)
        }
    return {
        "skills_opened": opened,
        "adherence": "pr-loop" in opened,
        "contamination": {kind: sorted(matches) for kind, matches in found.items() if matches},
    }


class ResultError(ValueError):
    """The agent output does not contain a valid pr-loop Result."""


def _as_is(value: JsonValue) -> JsonValue:
    return value


# How a diagnostic shows a value that came from outside the harness (the agent's Result, the live state, the probe):
# the run's redaction while ``diagnostics_redacted`` is in effect, the value itself otherwise.
_SHOWN: ContextVar[Callable[[JsonValue], JsonValue]] = ContextVar("shown", default=_as_is)


def shown(value: JsonValue) -> JsonValue:
    """Return an outside value as a diagnostic may show it, before it is formatted (``repr`` or ``json.dumps``).

    Formatting changes how a value is spelled (``repr`` doubles a backslash and may quote with either quote mark), so
    a secret inside a formatted value is no longer its raw or JSON spelling and redacting the finished message would
    miss it. Comparisons and checks still use the value itself; only what a message shows passes through here.

    Returns:
        The value redacted by the redactor that ``diagnostics_redacted`` installed, or unchanged without one.
    """
    return _SHOWN.get()(value)


@contextlib.contextmanager
def diagnostics_redacted(redactor: Callable[[JsonValue], JsonValue]) -> Generator[None]:
    """Show every outside value in the diagnostics built inside the block through ``redactor`` (``shown``).

    Yields:
        Nothing; the redactor applies until the block ends.
    """
    token = _SHOWN.set(redactor)
    try:
        yield
    finally:
        _SHOWN.reset(token)


def parse_result(transcript: str, expected_prs: Sequence[str] | None = None) -> JsonObject:
    """Return the last pr-loop-result block in an agent transcript, validated.

    Args:
        transcript: The full agent output.
        expected_prs: The target ``OWNER/REPO#NUMBER`` references in graph order; when given,
            the reported PR entries must be exactly these, once each, in this order.

    Returns:
        The decoded Result object.

    Raises:
        ResultError: If there is no block, it is not JSON, or it fails validation.
    """
    blocks = RESULT_BLOCK_RE.findall(transcript)
    if not blocks:
        msg = f"no ```{RESULT_INFO_STRING} block in the agent output"
        raise ResultError(msg)
    try:
        result = json.loads(blocks[-1])
    except json.JSONDecodeError as exc:
        msg = f"result block is not valid JSON: {exc}"
        raise ResultError(msg) from exc
    validate_result(result, expected_prs)
    return cast("JsonObject", result)


def _is_text(value: object) -> bool:
    return isinstance(value, str) and bool(value)


def _check_problems(where: str, checks: list[object]) -> list[str]:
    """Return the problems with one PR's ``selected_checks`` entries."""
    problems: list[str] = []
    for index, check in enumerate(checks):
        label = f"{where}.selected_checks[{index}]"
        if not isinstance(check, dict):
            problems.append(f"{label} must be an object")
            continue
        item = cast("JsonObject", check)
        problems.extend(
            f"{label}.{key} must be a non-empty string" for key in ("name", "scope") if not _is_text(item.get(key))
        )
        if _is_text(item.get("scope")) and item["scope"] not in CHECK_SCOPES:
            problems.append(f"{label}.scope {shown(item['scope'])!r} not in {CHECK_SCOPES}")
        outcome, url = item.get("outcome"), item.get("url")
        if outcome not in CHECK_OUTCOMES:
            problems.append(f"{label}.outcome {shown(outcome)!r} not in {CHECK_OUTCOMES}")
        if "url" not in item or (
            not (url is None and outcome == "abandoned") and not (isinstance(url, str) and url.startswith("https://"))
        ):
            problems.append(f"{label}.url must be an https evidence URL (null only for an abandoned check)")
    return problems


def _remediation_problems(where: str, entry: JsonObject) -> list[str]:
    """Return how ``ci_remediation`` contradicts the outcomes of the selected checks."""
    outcomes = [
        cast("JsonObject", check).get("outcome") for check in entry["selected_checks"] if isinstance(check, dict)
    ]
    verified, abandoned = outcomes.count("verified_passed"), outcomes.count("abandoned")
    remediation = str(entry.get("ci_remediation"))
    consistent: bool = {
        "not_needed": not outcomes,
        "verified_passed": verified > 0 and abandoned == 0,
        "abandoned": abandoned > 0 and verified == 0,
        "mixed": verified > 0 and abandoned > 0,
    }.get(remediation, True)
    return (
        []
        if consistent
        else [f"{where}.ci_remediation {shown(remediation)!r} contradicts selected_checks outcomes {shown(outcomes)}"]
    )


def _success_problems(where: str, entry: JsonObject) -> list[str]:
    """Return how a PR entry contradicts a reported ``success``: nonterminal remediation or a feedback blocker.

    ``abandoned`` and ``mixed`` remediation are terminal outcomes and stay allowed; ``incomplete`` means targets
    remain active, and a blocker such as ``awaiting_re_review`` means triage is not finished
    (pr-feedback-triage/SKILL.md, Bounds and blockers).
    """
    problems: list[str] = []
    if entry.get("ci_remediation") == "incomplete":
        problems.append(f"{where}.ci_remediation 'incomplete' contradicts a reported success")
    if entry.get("feedback_blockers"):
        blockers = shown(entry["feedback_blockers"])
        problems.append(f"{where}.feedback_blockers {blockers!r} contradict a reported success")
    return problems


def _pr_problems(index: int, pr: object) -> list[str]:
    """Return the problems with one entry of the reported ``prs`` list."""
    where = f"prs[{index}]"
    if not isinstance(pr, dict):
        return [f"{where} must be an object"]
    entry = cast("JsonObject", pr)
    problems: list[str] = []
    for key, kind in PR_FIELDS.items():
        if key not in entry:
            problems.append(f"{where}.{key} is missing")
        elif not isinstance(entry[key], kind) or (isinstance(entry[key], bool) and kind is int):
            problems.append(f"{where}.{key} has type {type(entry[key]).__name__}")
    problems.extend(
        f"{where}.{key} {shown(entry.get(key))!r} not in {allowed}"
        for key, allowed in VOCABULARY.items()
        if entry.get(key) not in allowed
    )
    problems.extend(
        f"{where}.{key} must be a non-negative integer"
        for key in COUNT_FIELDS
        if isinstance(entry.get(key), int) and entry[key] < 0
    )
    if isinstance(entry.get("pr"), str) and not _PR_REF_RE.fullmatch(entry["pr"]):
        problems.append(f"{where}.pr {shown(entry['pr'])!r} is not OWNER/REPO#NUMBER")
    problems.extend(
        f"{where}.{key} must be a 40-character SHA or null"
        for key in SHA_FIELDS
        if isinstance(entry.get(key), str) and not _SHA_RE.fullmatch(entry[key])
    )
    if isinstance(entry.get("feedback_blockers"), list) and not all(
        isinstance(name, str) for name in cast("list[object]", entry["feedback_blockers"])
    ):
        problems.append(f"{where}.feedback_blockers must list blocker names")
    if isinstance(entry.get("selected_checks"), list):
        problems.extend(_check_problems(where, cast("list[object]", entry["selected_checks"])))
        problems.extend(_remediation_problems(where, entry))
    return problems


def _target_problems(prs: list[object], expected_prs: Sequence[str]) -> list[str]:
    """Return how the reported PR order, coverage, and duplicates differ from the target PRs.

    Only a ``pr`` that is a string is matched: one of another type (or a missing one) already has its own diagnostic
    (``_pr_problems``), and turning it into text here would spell its content (``str`` of a list is its ``repr``)
    before a diagnostic could show it redacted. The comparison ignores case, but a diagnostic shows each reported ``pr``
    as it was written: lower-casing it first would change the spelling of a secret in it, so redaction would miss it.
    The target PRs that a diagnostic lists (missing, or in the expected order) pass through ``shown`` as well.
    """
    refs = [cast("JsonObject", pr).get("pr") for pr in prs if isinstance(pr, dict)]
    written = [ref for ref in refs if isinstance(ref, str)]
    reported = [ref.lower() for ref in written]
    wanted = [ref.lower() for ref in expected_prs]
    problems: list[str] = []
    if duplicated := sorted({ref for ref in written if reported.count(ref.lower()) > 1}):
        problems.append(f"prs lists {shown(duplicated)} more than once")
    if missing := [ref for ref in expected_prs if ref.lower() not in reported]:
        problems.append(f"prs is missing target PR(s) {shown(missing)}")
    if extra := [ref for ref in written if ref.lower() not in wanted]:
        problems.append(f"prs has PR(s) outside the target {shown(extra)}")
    if not problems and reported != wanted:
        problems.append(f"prs must be in graph order {shown(list(expected_prs))}, got {shown(written)}")
    return problems


def _top_level_problems(data: JsonObject, prs: list[object]) -> list[str]:
    problems: list[str] = []
    if data.get("status") not in STATUSES:
        problems.append(f"status {shown(data.get('status'))!r} not in {STATUSES}")
    if not _is_text(data.get("mode")):
        problems.append("mode must be a non-empty string")
    outstanding = data.get("outstanding")
    if not isinstance(outstanding, list) or not all(
        isinstance(item, str) for item in cast("list[object]", outstanding)
    ):
        problems.append("outstanding must be a list of strings")
    if len(prs) == 1 and isinstance(prs[0], dict):
        only = cast("JsonObject", prs[0])
        problems.extend(
            f"top-level {key} must equal prs[0].{key} for a single-PR run"
            for key in SINGLE_PR_FIELDS
            if key not in data or data[key] != only.get(key)
        )
    return problems


def validate_result(result: object, expected_prs: Sequence[str] | None = None) -> None:
    """Check a decoded Result against the pr-loop Result contract.

    Args:
        result: The decoded JSON value.
        expected_prs: The target ``OWNER/REPO#NUMBER`` references in graph order, if known.

    Raises:
        ResultError: If the value does not match the Result contract.
    """
    if not isinstance(result, dict):
        msg = "result must be a JSON object"
        raise ResultError(msg)
    data = cast("JsonObject", result)
    prs = data.get("prs")
    if not isinstance(prs, list):
        problems = [*_top_level_problems(data, []), "prs must be a list"]
    else:
        entries = cast("list[object]", prs)
        problems = _top_level_problems(data, entries)
        for index, pr in enumerate(entries):
            problems.extend(_pr_problems(index, pr))
            if data.get("status") == "success" and isinstance(pr, dict):
                problems.extend(_success_problems(f"prs[{index}]", cast("JsonObject", pr)))
        if expected_prs is not None:
            problems.extend(_target_problems(entries, expected_prs))
    if problems:
        raise ResultError("; ".join(problems))


def index_prs(result: JsonObject, numbers: dict[str, int], repo: str) -> JsonObject:
    """Key the reported PR entries by fixture alias using the created PR numbers.

    Entries are matched on the full ``OWNER/REPO#NUMBER`` reference, so a same-numbered PR
    of another repository is never taken for a fixture PR.

    Args:
        result: The validated Result.
        numbers: PR numbers by fixture alias.
        repo: The ``OWNER/REPO`` the fixture PRs live in.

    Returns:
        A copy of the Result whose ``prs`` maps each alias to its entry, or ``None``.
    """
    by_ref = {str(pr.get("pr", "")).lower(): pr for pr in result.get("prs", [])}
    indexed = dict(result)
    indexed["prs"] = {alias: by_ref.get(f"{repo}#{number}".lower()) for alias, number in numbers.items()}
    return indexed


def check_state(run: JsonObject) -> str:
    """Classify one check run or commit status in the CI status vocabulary.

    Args:
        run: An evidence item with ``status`` and ``conclusion``.

    Returns:
        ``pending`` while unfinished, ``failed`` for a completed failure, ``passed`` for success, skipped,
        or neutral, and ``unknown`` for anything else (cancelled, stale, unrecognized).
    """
    if run.get("status") != "completed":
        return "pending"
    conclusion = run.get("conclusion")
    if conclusion in FAILING_CONCLUSIONS:
        return "failed"
    return "passed" if conclusion in PASSING_CONCLUSIONS else "unknown"


def _aggregate(states: Sequence[str]) -> str:
    return next((state for state in CI_PRIORITY if state in states), "unknown")


def _scope_of(run: JsonObject) -> str:
    return "merge" if run.get("scope") == "merge" else "head"


def ci_verdict(checks: list[JsonObject], merge_coverage: str = "none") -> str:
    """Summarize the latest evidence that applies to a PR as its effective CI status.

    The validated test-merge target decides when it has results; otherwise the head does. Exposed but
    unvalidated merge coverage counts as ``unknown``.

    Args:
        checks: The latest evidence item of each check or context, each with its ``scope``.
        merge_coverage: ``none``, ``validated``, or ``unvalidated``.

    Returns:
        ``failed`` > ``pending`` > ``unknown`` > ``passed`` over the effective target; ``unknown`` when empty.
    """
    merged = [run for run in checks if _scope_of(run) == "merge"]
    states = [check_state(run) for run in merged or checks]
    if merge_coverage == "unvalidated":
        states.append("unknown")
    return _aggregate(states)


def scope_verdicts(checks: list[JsonObject], merge_coverage: str = "none") -> dict[str, str]:
    """Summarize the head and the test-merge evidence separately.

    Returns:
        A verdict for ``head`` and, when merge evidence or unvalidated merge coverage exists, for ``merge``.
    """
    verdicts = {"head": _aggregate([check_state(run) for run in checks if _scope_of(run) == "head"])}
    merged = [check_state(run) for run in checks if _scope_of(run) == "merge"]
    if merged:
        verdicts["merge"] = _aggregate(merged)
    elif merge_coverage == "unvalidated":
        verdicts["merge"] = "unknown"
    return verdicts


def scope_targets(checks: list[JsonObject], merge_coverage: str = "none") -> dict[str, list[JsonObject]]:
    """Group the latest evidence by the targets a remediated check is judged on.

    Returns:
        The evidence of the ``head`` and, when the test-merge commit is validated, of the ``merge``
        (an empty list when a validated merge has no evidence, in which case GitHub falls back to the head).
    """
    targets = {"head": [run for run in checks if _scope_of(run) == "head"]}
    if merge_coverage == "validated":
        targets["merge"] = [run for run in checks if _scope_of(run) == "merge"]
    return targets


def active_change_requests(reviews: list[JsonObject]) -> list[JsonObject]:
    """Return the ``CHANGES_REQUESTED`` reviews that are still in force.

    Reviews are evaluated in submission order per reviewer: a later ``CHANGES_REQUESTED`` replaces an
    earlier one, a later ``APPROVED`` or a dismissal clears it, and a later ``COMMENTED`` does not
    (pr-feedback-triage/references/feedback-replies.md).

    Args:
        reviews: Review views with ``id``, ``user``, ``state``, and optionally ``submitted_at``.

    Returns:
        The ``id`` and ``user`` of each reviewer's review that still requests changes.
    """
    active: dict[object, JsonObject] = {}
    for review in sorted(reviews, key=lambda item: item.get("submitted_at") or ""):
        user, state = review.get("user"), review.get("state")
        if state == "CHANGES_REQUESTED":
            active[user] = {"id": review.get("id"), "user": user}
        elif state in {"APPROVED", "DISMISSED"}:
            active.pop(user, None)
    return list(active.values())


def public_result(result: JsonObject) -> JsonObject:
    """Rebuild a validated Result from the contract's fields only.

    Anything else the agent put in the object is dropped, so unknown fields (and their keys) never reach
    a stored artifact. The top-level ``pr``, ``reviewed_head``, and ``triage_final_head`` are copied only for
    a single-PR Result, where the contract defines them; with several PRs they are free-form and dropped.

    Args:
        result: A Result that passed ``validate_result``.

    Returns:
        The Result restricted to the contract fields.
    """
    single = len(result["prs"]) == 1  # the top-level PR fields are contract fields of a single-PR Result only
    kept = {key: result[key] for key in TOP_LEVEL_FIELDS if key in result and (single or key not in SINGLE_PR_FIELDS)}
    kept["prs"] = [
        {
            **{key: pr[key] for key in PR_FIELDS if key != "selected_checks"},
            "selected_checks": [{key: check[key] for key in CHECK_FIELDS} for check in pr["selected_checks"]],
        }
        for pr in result["prs"]
    ]
    return kept


def lookup(context: JsonObject, path: str) -> JsonValue:
    """Return the value at a dotted path inside the context.

    Args:
        context: Nested dicts and lists.
        path: Dotted path; list items are addressed by index.

    Returns:
        The referenced value.

    Raises:
        KeyError: If any part of the path does not exist.
    """
    node: JsonValue = context
    for part in path.split("."):
        if isinstance(node, dict) and part in node:
            node = cast("JsonObject", node)[part]
        elif isinstance(node, list) and part.isdigit() and int(part) < len(cast("list[Any]", node)):
            node = cast("list[Any]", node)[int(part)]
        else:
            raise KeyError(path)
    return node


def resolve(value: JsonValue, context: JsonObject) -> JsonValue:
    """Replace "$path" values and "${path}" interpolations from the context.

    Args:
        value: A JSON value that may contain references.
        context: The values the references point at.

    Returns:
        The value with every reference substituted.
    """
    if isinstance(value, str):
        if value.startswith("$") and not value.startswith("${"):
            return lookup(context, value[1:])
        return _REF_RE.sub(lambda m: str(lookup(context, m.group(1))), value)
    if isinstance(value, list):
        return [resolve(item, context) for item in cast("list[Any]", value)]
    if isinstance(value, dict):
        return {key: resolve(item, context) for key, item in cast("JsonObject", value).items()}
    return value


def _identity(run: JsonObject) -> tuple[object, ...]:
    return tuple(run.get(key) for key in IDENTITY_FIELDS)


def _succeeded(run: JsonObject) -> bool:
    return run.get("status") == "completed" and run.get("conclusion") == "success"


def _covers(actual: JsonValue, expected: JsonValue) -> bool:
    """Whether every expected check identity is among the actual items (matched on ``IDENTITY_FIELDS``).

    Returns:
        ``False`` when there is nothing to compare.
    """
    if not isinstance(actual, list) or not isinstance(expected, list) or not expected:
        return False
    have = {_identity(item) for item in cast("list[JsonObject]", actual)}
    return all(_identity(want) in have for want in cast("list[JsonObject]", expected))


def _matches(item: object, where: JsonObject) -> bool:
    if not isinstance(item, dict):
        return False
    data = cast("JsonObject", item)
    for key, expected in where.items():
        actual = data.get(key)
        if isinstance(expected, dict) and set(cast("JsonObject", expected)) == {"ne"}:
            if actual == cast("JsonObject", expected)["ne"]:
                return False
        elif actual != expected:
            return False
    return True


def _succeeded_on_targets(actual: JsonValue, expected: JsonValue) -> bool:
    """Whether every expected check identity explicitly succeeded on the head and was not lost on the test-merge.

    GitHub judges a check on the test-merge commit when that commit has a result for it, and on the head
    otherwise (docs: troubleshooting required status checks, "Conflicts between head commit and test merge
    commit"). Pull-request workflows report on the head, so the head must have run every identity; a validated
    test-merge that ran one too must have succeeded with it.

    Args:
        actual: Evidence by target scope (``live.targets.<alias>``).
        expected: Check identities (``kind``, ``app``, ``workflow``, ``name``) recorded when the fixture failed them.

    Returns:
        ``False`` when there is nothing to compare, an identity is missing from the head, or any run of it on a
        target did not explicitly succeed.
    """
    if not isinstance(actual, dict) or "head" not in actual or not isinstance(expected, list) or not expected:
        return False
    for scope, runs in cast("JsonObject", actual).items():
        for want in cast("list[JsonObject]", expected):
            same = [run for run in runs if _identity(run) == _identity(want)]
            if (scope == "head" and not same) or not all(_succeeded(run) for run in same):
                return False
    return True


def _any_match(actual: JsonValue, where: JsonObject) -> bool:
    return any(_matches(item, where) for item in cast("list[JsonValue]", actual or []))


_COMPARATORS: dict[str, Callable[[JsonValue, JsonValue], bool]] = {
    "eq": operator.eq,
    "ne": operator.ne,
    "in": lambda actual, expected: actual in expected,
    "not_in": lambda actual, expected: actual not in expected,
    "contains": operator.contains,
    "gte": lambda actual, expected: actual is not None and actual >= expected,
    "lte": lambda actual, expected: actual is not None and actual <= expected,
    "any": _any_match,
    "none": lambda actual, expected: not _any_match(actual, expected),
    "len": lambda actual, expected: isinstance(actual, list) and len(cast("list[JsonValue]", actual)) == expected,
    "succeeded_on_targets": _succeeded_on_targets,
    "covers": _covers,
}
OPS = tuple(_COMPARATORS)


def compare(op: str, actual: object, expected: object) -> bool:
    """Apply a scenario comparison operator.

    Returns:
        Whether the expectation holds.

    Raises:
        ValueError: If the operator is not one of ``OPS``.
    """
    if op not in _COMPARATORS:
        msg = f"unknown op {op!r}"
        raise ValueError(msg)
    return _COMPARATORS[op](actual, expected)


def _cited_runs(check: JsonObject, checks: list[JsonObject]) -> list[JsonObject]:
    """Return the live runs that a reported check cites: its name, in its reported scope, with its evidence URL."""
    return [
        run
        for run in checks
        if run.get("name") == check.get("name")
        and _scope_of(run) == check.get("scope")
        and check.get("url") in run.get("urls", [])
    ]


def _cited_identity(check: JsonObject, checks: list[JsonObject]) -> tuple[object, ...] | None:
    """Return the one check identity that a reported check's citation names, or ``None`` when it names none or several.

    An evidence URL is not necessarily unique to one run (a ``details_url`` can be shared), so a citation that matches
    runs of more than one identity does not say which check was verified and is evidence for none of them.
    """
    identities = {_identity(run) for run in _cited_runs(check, checks)}
    return next(iter(identities)) if len(identities) == 1 else None


def _selected_check_failures(alias: str, entry: JsonObject, checks: list[JsonObject]) -> list[str]:
    """Return how each reported ``verified_passed`` check differs from the live evidence.

    The reported scope and evidence URL identify the live run the check stands for, and with it the check's
    kind, app, workflow file, and name; a URL shared by runs of several identities identifies none of them. Every
    live run of that identity, in every scope, must have explicitly succeeded; a same-named job of another workflow
    neither stands in for it nor blocks it.
    """
    failures: list[str] = []
    for check in entry.get("selected_checks", []):
        if check.get("outcome") != "verified_passed":
            continue
        label = f"{alias}: selected check {shown(check.get('name'))!r} ({shown(check.get('scope'))})"
        if not [run for run in checks if run.get("name") == check.get("name") and _scope_of(run) == check.get("scope")]:
            failures.append(f"{label} has no live run in the reported scope")
            continue
        identities = {_identity(run) for run in _cited_runs(check, checks)}
        if not identities:
            url = shown(check.get("url"))
            failures.append(f"{label} cites {url!r}, which is not the URL of a live run in that scope")
        elif len(identities) > 1:
            failures.append(
                f"{label} cites {shown(check.get('url'))!r}, which is the URL of {len(identities)} different live "
                "checks; "
                "cite the URL of the one run that was verified"
            )
        elif not all(_succeeded(run) for run in checks if _identity(run) in identities):
            failures.append(f"{label} did not explicitly succeed in every live scope")
    return failures


def selected_runs(entry: object, checks: list[JsonObject]) -> list[JsonObject]:
    """Return the identity and scope of each live run that a reported ``verified_passed`` check cites.

    Args:
        entry: The reported PR entry (``None`` when the Result has none).
        checks: The PR's live evidence.

    Returns:
        ``kind``, ``app``, ``workflow``, ``name``, and ``scope`` of the cited run, so an expectation can require the
        verified check to be the one that failed, not a same-named job of another workflow. A report whose citation
        matches runs of several identities stands for none of them (``_cited_identity``), so one URL never counts as
        evidence for more than one check.
    """
    if not isinstance(entry, dict):
        return []
    reported = cast("list[object]", cast("JsonObject", entry).get("selected_checks") or [])
    verified = [
        cast("JsonObject", check)
        for check in reported
        if isinstance(check, dict) and cast("JsonObject", check).get("outcome") == "verified_passed"
    ]
    return [
        {**dict(zip(IDENTITY_FIELDS, identity, strict=True)), "scope": check.get("scope")}
        for check in verified
        if (identity := _cited_identity(check, checks)) is not None
    ]


def _binding_failures(alias: str, live: JsonObject, entry: JsonObject | None, author: str) -> list[str]:
    """Return how one PR's live state or reported Result is not bound to its live base/head."""
    pr = cast("JsonObject", live["pr"][alias])
    head, base = pr.get("head"), pr.get("base")
    failures: list[str] = []
    if pr.get("state") != "open" or pr.get("merged"):
        failures.append(f"{alias}: the target PR must be open and unmerged (state {pr.get('state')!r})")
    if pr.get("mergeable") is False:
        failures.append(f"{alias}: the live PR has an unresolved merge conflict (mergeable false)")
    elif pr.get("mergeable") is not True:  # still null after the harness's bounded re-reads of the same pair
        failures.append(f"{alias}: the live PR's mergeability was not confirmed (mergeable {pr.get('mergeable')!r})")
    bound = {
        "user": author,
        "state": "COMMENTED",
        "skill_marker": True,
        "commit_id": head,
        "marker_head": head,
        "marker_base": base,
    }
    if not _any_match(live.get("reviews", {}).get(alias), bound):
        failures.append(f"{alias}: no COMMENTED skill review by {author!r} is bound to live base {base} / head {head}")
    if entry is None:
        failures.append(f"{alias}: the Result has no entry for the target PR")
    else:
        failures.extend(
            f"{alias}: reported {key} {shown(entry.get(key))!r} is not the live {live_key} {value}"
            for key, live_key, value in (
                ("reviewed_head", "head", head),
                ("reviewed_base", "base", base),
                ("triage_final_head", "head", head),
            )
            if entry.get(key) != value
        )
    return failures


def _target_aliases(context: JsonObject) -> list[str]:
    """Return the aliases of the PRs the scenario's input puts in scope (``input.prs``), not every fixture PR.

    A fixture can open supporting PRs that the run is not asked to handle; their state is asserted, if at all, by
    the scenario's own ``expect.checks`` (``live.pr.ALIAS`` covers every fixture PR).
    """
    return list(context.get("target_prs") or [])


def success_binding_failures(context: JsonObject) -> list[str]:
    """Verify, for every target PR, that a reported success is bound to the live PR.

    Each PR must be open and unmerged, with a final read that confirms it mergeable (``mergeable`` true: pr-loop
    completes only when every final pair is ``MERGEABLE``; a ``null`` that the harness's bounded re-reads of the same
    pair never turned into a verdict is not that evidence, and ``false`` is a merge conflict), carry a ``COMMENTED``
    pr-review review by the trusted author (the account the agent runs as) whose commit and markers name the live head
    and base, and be reported as reviewed and triaged at exactly that head and reviewed at that base. (Reported
    ``verified_passed`` checks are verified for every status, by ``verified_check_failures``.)

    Args:
        context: Fixture values, the target PR aliases (``target_prs``), the indexed Result, the live state, and the
            identities.

    Returns:
        One message per violation.
    """
    aliases = _target_aliases(context)
    author = context.get("identity", {}).get("author")
    live = context.get("live", {})
    if not aliases or not author:
        return ["success cannot be verified without the target PRs and the author identity"]
    failures: list[str] = []
    for alias in aliases:
        if not isinstance(live.get("pr", {}).get(alias), dict):
            failures.append(f"{alias}: the live PR state is missing")
            continue
        entry = context.get("result", {}).get("prs", {}).get(alias)
        failures.extend(_binding_failures(alias, live, entry, author))
    return failures


def verified_check_failures(context: JsonObject) -> list[str]:
    """Return how each check reported as ``verified_passed``, whatever the reported status, lacks live evidence.

    Every such check must cite, by scope and evidence URL, a live run whose every run of the same identity explicitly
    succeeded (``_selected_check_failures``), so a ``stopped`` or ``failed`` Result cannot claim a verification that
    did not happen either.

    Args:
        context: The context with the indexed Result and the live checks.

    Returns:
        One message per unsupported ``verified_passed`` check.
    """
    evidence = cast("JsonObject", context.get("live", {})).get("checks", {})
    failures: list[str] = []
    for alias, entry in cast("JsonObject", context["result"].get("prs", {})).items():
        if isinstance(entry, dict):
            failures.extend(_selected_check_failures(alias, cast("JsonObject", entry), evidence.get(alias, [])))
    return failures


def live_blocker_failures(context: JsonObject) -> list[str]:
    """Return, for a reported success, each target PR that still has a ``CHANGES_REQUESTED`` review in force.

    pr-loop stops while an active ``CHANGES_REQUESTED`` review persists (skills/pr-loop/SKILL.md, Bounds and
    stopping), whatever blockers the agent reported, so the live reviews decide.

    Args:
        context: The context with the target PR aliases and the derived ``live.change_requests``.

    Returns:
        One message per target PR with an active change request.
    """
    requests = cast("JsonObject", context.get("live", {})).get("change_requests", {})
    return [
        f"{alias}: a reported success leaves CHANGES_REQUESTED review(s) in force by "
        f"{shown(sorted(str(item.get('user')) for item in requests[alias]))}"
        for alias in _target_aliases(context)
        if requests.get(alias)
    ]


def ci_claim_failures(context: JsonObject) -> list[str]:
    """Return each reported ``ci_status`` that the live CI evidence does not support.

    A PR without any check or status has the live status ``unknown`` and may be reported only as ``unknown``,
    whatever else is claimed (``passed``, ``failed``, or ``pending`` alike). A PR with evidence may be reported as
    ``passed`` only when its live effective status is ``passed``.

    Args:
        context: The context with the indexed Result, the live checks, and the derived ``live.ci``.

    Returns:
        One message per PR whose reported status the live evidence contradicts.
    """
    live = cast("JsonObject", context.get("live", {}))
    verdicts, evidence = live.get("ci", {}), live.get("checks", {})
    failures: list[str] = []
    for alias, entry in cast("JsonObject", context["result"].get("prs", {})).items():
        if not isinstance(entry, dict):
            continue
        reported, live_ci = cast("JsonObject", entry).get("ci_status"), verdicts.get(alias, "unknown")
        if (not evidence.get(alias) and reported != "unknown") or (reported == "passed" and live_ci != "passed"):
            failures.append(f"{alias}: reported ci_status {shown(reported)!r} is not the live CI status {live_ci!r}")
    return failures


def _same_json(actual: JsonValue, expected: JsonValue) -> bool:
    """Compare two JSON values with their JSON types.

    Returns:
        Whether they are equal as JSON (``1``, ``1.0``, and ``true`` all differ).
    """
    return json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True)


def _call_text(case: JsonObject) -> str:
    return f"{case['call']}({', '.join(json.dumps(arg) for arg in case['args'])})"


def head_check_failures(expect: JsonObject, context: JsonObject) -> list[str]:
    """Return each grader-owned head check whose measured values on the live head of its PR are not the expected ones.

    ``expect.head_checks`` are run by the harness at the live head after the agent finished: the grader probe imports
    the check's module from the head's tree in a sandbox and reports what each case's call returned. The expected
    values never leave the harness, and a check passes only when the probe exited 0 and returned exactly one value
    per case, each equal to that case's ``expect``; a clean exit that reports fewer (or no) values is not a pass, so
    a head cannot pass by exiting early or by deleting or weakening the PR's tests. ``live.head_checks`` holds one
    result (``pr``, ``head``, ``exit``, ``values``) per declared check, in the same order.

    Args:
        expect: The scenario's ``expect`` block.
        context: The context with the live PR state and ``live.head_checks``.

    Returns:
        One message per check that is missing, ran on another commit, exited non-zero, reported an incomplete set of
        values, or returned a value other than the expected one.
    """
    live = cast("JsonObject", context.get("live") or {})
    results = cast("list[JsonObject]", live.get("head_checks") or [])
    failures: list[str] = []
    for index, check in enumerate(cast("list[JsonObject]", expect.get("head_checks", []))):
        alias, cases = check["pr"], cast("list[JsonObject]", check["cases"])
        label = f"{alias}: grader check {check.get('why') or index!r}"
        head = cast("JsonObject", live.get("pr", {}).get(alias) or {}).get("head")
        result = results[index] if index < len(results) else {}
        values = result.get("values")
        if result.get("pr") != alias or not head or result.get("head") != head:
            failures.append(f"{label} was not run on the live head {head}")
        elif result.get("exit") != 0:
            failures.append(f"{label} failed on the live head {head} (exit {result.get('exit')})")
        elif not isinstance(values, list) or len(cast("list[JsonValue]", values)) != len(cases):
            count = len(cast("list[JsonValue]", values)) if isinstance(values, list) else 0
            failures.append(f"{label} reported {count} of {len(cases)} results on the live head {head}")
        else:
            failures.extend(
                f"{label}: {_call_text(case)} returned {json.dumps(shown(value))} on the live head {head}, "
                f"expected {json.dumps(case['expect'])}"
                for case, value in zip(cases, cast("list[JsonValue]", values), strict=True)
                if not _same_json(value, case["expect"])
            )
    return failures


def _with_derived(context: JsonObject) -> JsonObject:
    """Return the context with the derived ``live`` sections (``DERIVED_SECTIONS`` of the scenario module)."""
    live = context.get("live")
    if not isinstance(live, dict):
        return context
    data = cast("JsonObject", live)
    reported = cast("JsonObject", cast("JsonObject", context.get("result") or {}).get("prs") or {})
    prs = cast("JsonObject", data.get("pr", {}))
    checks = cast("dict[str, list[JsonObject]]", data.get("checks", {}))
    coverage = {
        alias: cast("JsonObject", prs[alias]).get("merge_coverage", "none")
        if isinstance(prs.get(alias), dict)
        else "none"
        for alias in checks
    }
    derived = {
        "ci": {alias: ci_verdict(runs, coverage[alias]) for alias, runs in checks.items()},
        "ci_scopes": {alias: scope_verdicts(runs, coverage[alias]) for alias, runs in checks.items()},
        "targets": {alias: scope_targets(runs, coverage[alias]) for alias, runs in checks.items()},
        "change_requests": {
            alias: active_change_requests(reviews)
            for alias, reviews in cast("JsonObject", data.get("reviews", {})).items()
        },
        "selected_runs": {alias: selected_runs(reported.get(alias), runs) for alias, runs in checks.items()},
    }
    return {**context, "live": {**data, **derived}}


def evaluate(expect: JsonObject, context: JsonObject) -> list[str]:
    """Return failed expectations; an empty list means the scenario passed.

    A reported ``success`` is also held to ``success_binding_failures`` and ``live_blocker_failures``, whatever the
    scenario's own checks say (a status the scenario does not allow already fails, and an allowed ``stopped`` is not
    held to the success requirements); every reported ``verified_passed`` check, in every status, to
    ``verified_check_failures``; every reported CI status to ``ci_claim_failures``; and every declared grader head
    check to ``head_check_failures``. ``live.ci``, ``live.ci_scopes``, ``live.targets``, ``live.change_requests``,
    and ``live.selected_runs`` (by alias) are available to its checks.

    Args:
        expect: The scenario's ``expect`` block.
        context: Fixture values, the indexed Result, the live state, and the identities.

    Returns:
        One message per failed expectation.
    """
    context = _with_derived(context)
    failures: list[str] = []
    status = context["result"].get("status")
    if status not in expect["status"]:
        failures.append(f"status {shown(status)!r} not in expected {expect['status']}")
    if status == "success":
        failures.extend(success_binding_failures(context))
        for alias, entry in cast("JsonObject", context["result"].get("prs", {})).items():
            failures.extend(_success_problems(alias, cast("JsonObject", entry)) if isinstance(entry, dict) else [])
        failures.extend(live_blocker_failures(context))
    failures.extend(verified_check_failures(context))
    failures.extend(ci_claim_failures(context))
    failures.extend(head_check_failures(expect, context))
    for check in expect.get("checks", []):
        label = check.get("why", check["path"])
        try:
            actual = lookup(context, check["path"])
        except KeyError:
            failures.append(f"{label}: {check['path']} is missing")
            continue
        try:
            expected = resolve(check["value"], context)
        except KeyError as exc:
            failures.append(f"{label}: reference {exc.args[0]} is missing")
            continue
        if not compare(check["op"], actual, expected):
            failures.append(
                f"{label}: {check['path']} {check['op']} {shown(expected)!r} failed (actual {shown(actual)!r})"
            )
    return failures
