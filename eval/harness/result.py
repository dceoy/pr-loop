"""Parse the machine-readable pr-loop Result and evaluate scenario expectations."""

from __future__ import annotations

import json
import re
from typing import Any

RESULT_INFO_STRING = "json pr-loop-result"
STATUSES = ("success", "stopped", "unsupported")
PR_FIELDS = {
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
    pass


def parse_result(transcript: str) -> dict[str, Any]:
    """Return the last pr-loop-result block in an agent transcript, validated."""
    blocks = _FENCE_RE.findall(transcript)
    if not blocks:
        raise ResultError(f"no ```{RESULT_INFO_STRING} block in the agent output")
    try:
        result = json.loads(blocks[-1])
    except json.JSONDecodeError as exc:
        raise ResultError(f"result block is not valid JSON: {exc}") from exc
    validate_result(result)
    return result


def validate_result(result: Any) -> None:
    problems: list[str] = []
    if not isinstance(result, dict):
        raise ResultError("result must be a JSON object")
    if result.get("status") not in STATUSES:
        problems.append(f"status {result.get('status')!r} not in {STATUSES}")
    if not isinstance(result.get("prs"), list):
        problems.append("prs must be a list")
    for index, pr in enumerate(result.get("prs") or []):
        if not isinstance(pr, dict):
            problems.append(f"prs[{index}] must be an object")
            continue
        for key, kind in PR_FIELDS.items():
            if key not in pr:
                problems.append(f"prs[{index}].{key} is missing")
            elif not isinstance(pr[key], kind) or isinstance(pr[key], bool) and kind is int:
                problems.append(f"prs[{index}].{key} has type {type(pr[key]).__name__}")
        if pr.get("ci_status") not in CI_STATUS:
            problems.append(f"prs[{index}].ci_status {pr.get('ci_status')!r} not in {CI_STATUS}")
        if pr.get("ci_remediation") not in CI_REMEDIATION:
            problems.append(f"prs[{index}].ci_remediation {pr.get('ci_remediation')!r} not in {CI_REMEDIATION}")
    if problems:
        raise ResultError("; ".join(problems))


def index_prs(result: dict[str, Any], numbers: dict[str, int]) -> dict[str, Any]:
    """Key the reported PR entries by fixture alias using the created PR numbers."""
    by_number: dict[int, dict[str, Any]] = {}
    for pr in result.get("prs", []):
        match = re.search(r"#(\d+)$", str(pr.get("pr", "")))
        if match:
            by_number[int(match.group(1))] = pr
    indexed = dict(result)
    indexed["prs"] = {alias: by_number.get(number) for alias, number in numbers.items()}
    return indexed


def lookup(context: dict[str, Any], path: str) -> Any:
    node: Any = context
    for part in path.split("."):
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            node = node[int(part)]
        else:
            raise KeyError(path)
    return node


def resolve(value: Any, context: dict[str, Any]) -> Any:
    """Replace "$path" values and "${path}" interpolations from the context."""
    if isinstance(value, str):
        if value.startswith("$") and not value.startswith("${"):
            return lookup(context, value[1:])
        return _REF_RE.sub(lambda m: str(lookup(context, m.group(1))), value)
    if isinstance(value, list):
        return [resolve(item, context) for item in value]
    if isinstance(value, dict):
        return {key: resolve(item, context) for key, item in value.items()}
    return value


def _matches(item: Any, where: dict[str, Any]) -> bool:
    if not isinstance(item, dict):
        return False
    for key, expected in where.items():
        actual = item.get(key)
        if isinstance(expected, dict) and set(expected) == {"ne"}:
            if actual == expected["ne"]:
                return False
        elif actual != expected:
            return False
    return True


def _compare(op: str, actual: Any, expected: Any) -> bool:
    if op == "eq":
        return actual == expected
    if op == "ne":
        return actual != expected
    if op == "in":
        return actual in expected
    if op == "not_in":
        return actual not in expected
    if op == "contains":
        return expected in actual
    if op == "gte":
        return actual is not None and actual >= expected
    if op == "lte":
        return actual is not None and actual <= expected
    if op == "any":
        return any(_matches(item, expected) for item in actual or [])
    if op == "none":
        return not any(_matches(item, expected) for item in actual or [])
    raise ValueError(f"unknown op {op!r}")


OPS = ("eq", "ne", "in", "not_in", "contains", "gte", "lte", "any", "none")


def evaluate(expect: dict[str, Any], context: dict[str, Any]) -> list[str]:
    """Return failed expectations; an empty list means the scenario passed."""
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
        if not _compare(check["op"], actual, expected):
            failures.append(f"{label}: {check['path']} {check['op']} {expected!r} failed (actual {actual!r})")
    return failures
