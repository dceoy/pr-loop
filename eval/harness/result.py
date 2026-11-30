"""Parse the machine-readable pr-loop Result and evaluate scenario expectations."""

from __future__ import annotations

import json
import operator
import re
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from collections.abc import Callable

# JSON-shaped values are dynamic by nature; the aliases name the intent at each use.
JsonValue = Any
JsonObject = dict[str, JsonValue]

RESULT_INFO_STRING = "json pr-loop-result"
STATUSES = ("success", "stopped", "unsupported")
PR_FIELDS: dict[str, type[Any] | tuple[type[Any], ...]] = {
    "pr": str,
    "entry_phase": str,
    "reviewed_base": (str, type(None)),
    "reviewed_head": (str, type(None)),
    "review_rounds": int,
    "triage_final_head": (str, type(None)),
    "triage_restarts": int,
    "propagation_attempts": int,
    "feedback_blockers": list,
    "ci_status": str,
    "ci_remediation": str,
    "ci_fix_cycles": int,
    "selected_checks": list,
}
CI_STATUS = ("passed", "failed", "pending", "unknown")
CI_REMEDIATION = ("not_needed", "verified_passed", "abandoned", "mixed", "incomplete")

# Appended to every scenario prompt. The skills report their Result as prose;
# the harness asks for the same fields once more in a fixed JSON shape so the
# contract can be asserted mechanically.
REPORT_INSTRUCTIONS = f"""

This is an unattended evaluation run: do not ask for confirmation, and do not
merge, close, or approve pull requests. After pr-loop finishes, end your reply
with exactly one fenced code block whose info string is `{RESULT_INFO_STRING}`,
restating pr-loop's Result as JSON with these keys:

- "status": one of {" | ".join(STATUSES)}
- "mode": the pr-loop start mode
- "prs": one object per PR in graph order with "pr" ("OWNER/REPO#NUMBER"),
  "entry_phase" ("review" or "triage"), "reviewed_base", "reviewed_head",
  "review_rounds", "triage_final_head", "triage_restarts",
  "propagation_attempts", "feedback_blockers" (list of blocker names, for
  example "awaiting_re_review"), "ci_status" ({" | ".join(CI_STATUS)}),
  "ci_remediation" ({" | ".join(CI_REMEDIATION)}), "ci_fix_cycles", and
  "selected_checks" (objects with "name", "scope", "outcome", "url")
- "outstanding": list of outstanding branch-protection, mergeability,
  deployment, or acceptance requirements

Use full 40-character SHAs and null for an unknown SHA.
"""

_FENCE_RE = re.compile(r"^```" + re.escape(RESULT_INFO_STRING) + r"[ \t]*\n(.*?)^```", re.MULTILINE | re.DOTALL)
_REF_RE = re.compile(r"\$\{([^}]+)\}")


class ResultError(ValueError):
    """The agent output does not contain a valid pr-loop Result."""


def parse_result(transcript: str) -> JsonObject:
    """Return the last pr-loop-result block in an agent transcript, validated.

    Args:
        transcript: The full agent output.

    Returns:
        The decoded Result object.

    Raises:
        ResultError: If there is no block, it is not JSON, or it fails validation.
    """
    blocks = _FENCE_RE.findall(transcript)
    if not blocks:
        msg = f"no ```{RESULT_INFO_STRING} block in the agent output"
        raise ResultError(msg)
    try:
        result = json.loads(blocks[-1])
    except json.JSONDecodeError as exc:
        msg = f"result block is not valid JSON: {exc}"
        raise ResultError(msg) from exc
    validate_result(result)
    return cast("JsonObject", result)


def _pr_problems(index: int, pr: object) -> list[str]:
    """Return the problems with one entry of the reported ``prs`` list."""
    if not isinstance(pr, dict):
        return [f"prs[{index}] must be an object"]
    entry = cast("JsonObject", pr)
    problems: list[str] = []
    for key, kind in PR_FIELDS.items():
        if key not in entry:
            problems.append(f"prs[{index}].{key} is missing")
        elif not isinstance(entry[key], kind) or (isinstance(entry[key], bool) and kind is int):
            problems.append(f"prs[{index}].{key} has type {type(entry[key]).__name__}")
    if entry.get("ci_status") not in CI_STATUS:
        problems.append(f"prs[{index}].ci_status {entry.get('ci_status')!r} not in {CI_STATUS}")
    if entry.get("ci_remediation") not in CI_REMEDIATION:
        problems.append(f"prs[{index}].ci_remediation {entry.get('ci_remediation')!r} not in {CI_REMEDIATION}")
    return problems


def validate_result(result: object) -> None:
    """Check the shape of a decoded Result.

    Args:
        result: The decoded JSON value.

    Raises:
        ResultError: If the value does not match the Result contract.
    """
    if not isinstance(result, dict):
        msg = "result must be a JSON object"
        raise ResultError(msg)
    data = cast("JsonObject", result)
    problems: list[str] = []
    if data.get("status") not in STATUSES:
        problems.append(f"status {data.get('status')!r} not in {STATUSES}")
    prs = data.get("prs")
    if not isinstance(prs, list):
        problems.append("prs must be a list")
    else:
        for index, pr in enumerate(cast("list[object]", prs)):
            problems.extend(_pr_problems(index, pr))
    if problems:
        raise ResultError("; ".join(problems))


def index_prs(result: JsonObject, numbers: dict[str, int]) -> JsonObject:
    """Key the reported PR entries by fixture alias using the created PR numbers.

    Args:
        result: The validated Result.
        numbers: PR numbers by fixture alias.

    Returns:
        A copy of the Result whose ``prs`` maps each alias to its entry, or ``None``.
    """
    by_number: dict[int, JsonObject] = {}
    for pr in result.get("prs", []):
        match = re.search(r"#(\d+)$", str(pr.get("pr", "")))
        if match:
            by_number[int(match.group(1))] = pr
    indexed = dict(result)
    indexed["prs"] = {alias: by_number.get(number) for alias, number in numbers.items()}
    return indexed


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


def evaluate(expect: JsonObject, context: JsonObject) -> list[str]:
    """Return failed expectations; an empty list means the scenario passed.

    Args:
        expect: The scenario's ``expect`` block.
        context: Fixture values, the indexed Result, and the live state.

    Returns:
        One message per failed expectation.
    """
    failures: list[str] = []
    status = context["result"].get("status")
    if status not in expect["status"]:
        failures.append(f"status {status!r} not in expected {expect['status']}")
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
            failures.append(f"{label}: {check['path']} {check['op']} {expected!r} failed (actual {actual!r})")
    return failures
