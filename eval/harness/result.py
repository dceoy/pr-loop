"""Parse the machine-readable pr-loop Result and evaluate scenario expectations."""

from __future__ import annotations

import json
import operator
import re
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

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
SHA_FIELDS = ("reviewed_base", "reviewed_head", "triage_final_head")
SINGLE_PR_FIELDS = ("pr", "reviewed_head", "triage_final_head")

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
  "entry_phase" ({" | ".join(ENTRY_PHASES)}), "reviewed_base", "reviewed_head",
  "review_rounds", "review_isolation" ({" | ".join(REVIEW_ISOLATION)}; none if
  any of the PR's reviews ran without isolation), "triage_final_head",
  "triage_restarts", "propagation_attempts", "feedback_blockers" (list of
  blocker names, for example "awaiting_re_review"), "ci_status"
  ({" | ".join(CI_STATUS)}), "ci_remediation" ({" | ".join(CI_REMEDIATION)}),
  "ci_fix_cycles", and "selected_checks" (objects with "name", "scope",
  "outcome" ({" | ".join(CHECK_OUTCOMES)}), and "url" (evidence URL, or null
  for an abandoned check))
- "outstanding": list of outstanding branch-protection, mergeability,
  deployment, or acceptance requirements (strings)
- when the run covers a single PR, also the top-level "pr", "reviewed_head",
  and "triage_final_head" of that PR

Use full 40-character SHAs and null for an unknown SHA.
"""

_FENCE_RE = re.compile(r"^```" + re.escape(RESULT_INFO_STRING) + r"[ \t]*\n(.*?)^```", re.MULTILINE | re.DOTALL)
_REF_RE = re.compile(r"\$\{([^}]+)\}")
_PR_REF_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[0-9]+")
_SHA_RE = re.compile(r"[0-9a-f]{40}")


class ResultError(ValueError):
    """The agent output does not contain a valid pr-loop Result."""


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
    blocks = _FENCE_RE.findall(transcript)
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
        outcome, url = item.get("outcome"), item.get("url")
        if outcome not in CHECK_OUTCOMES:
            problems.append(f"{label}.outcome {outcome!r} not in {CHECK_OUTCOMES}")
        if "url" not in item or (
            not (url is None and outcome == "abandoned") and not (isinstance(url, str) and url.startswith("https://"))
        ):
            problems.append(f"{label}.url must be an https evidence URL (null only for an abandoned check)")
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
        f"{where}.{key} {entry.get(key)!r} not in {allowed}"
        for key, allowed in VOCABULARY.items()
        if entry.get(key) not in allowed
    )
    if isinstance(entry.get("pr"), str) and not _PR_REF_RE.fullmatch(entry["pr"]):
        problems.append(f"{where}.pr {entry['pr']!r} is not OWNER/REPO#NUMBER")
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
    return problems


def _target_problems(prs: list[object], expected_prs: Sequence[str]) -> list[str]:
    """Return how the reported PR order, coverage, and duplicates differ from the target PRs."""
    reported = [str(cast("JsonObject", pr).get("pr", "")).lower() for pr in prs if isinstance(pr, dict)]
    wanted = [ref.lower() for ref in expected_prs]
    problems: list[str] = []
    if duplicated := sorted({ref for ref in reported if reported.count(ref) > 1}):
        problems.append(f"prs lists {duplicated} more than once")
    if missing := [ref for ref in wanted if ref not in reported]:
        problems.append(f"prs is missing target PR(s) {missing}")
    if extra := [ref for ref in reported if ref not in wanted]:
        problems.append(f"prs has PR(s) outside the target {extra}")
    if not problems and reported != wanted:
        problems.append(f"prs must be in graph order {wanted}, got {reported}")
    return problems


def _top_level_problems(data: JsonObject, prs: list[object]) -> list[str]:
    problems: list[str] = []
    if data.get("status") not in STATUSES:
        problems.append(f"status {data.get('status')!r} not in {STATUSES}")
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


def ci_verdict(checks: list[JsonObject]) -> str:
    """Summarize the latest check runs that apply to a PR in the CI status vocabulary.

    Args:
        checks: The latest check run of each name (``status`` and ``conclusion``).

    Returns:
        ``failed`` if any completed run did not pass, else ``pending`` if any is unfinished,
        ``passed`` if all passed, and ``unknown`` when there are no runs.
    """
    if any(run.get("status") == "completed" and run.get("conclusion") not in PASSING_CONCLUSIONS for run in checks):
        return "failed"
    if any(run.get("status") != "completed" for run in checks):
        return "pending"
    return "passed" if checks else "unknown"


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


def _binding_failures(
    alias: str, pr: JsonObject, reviews: JsonValue, entry: JsonObject | None, author: str
) -> list[str]:
    """Return how one PR's live state or reported Result is not bound to its live base/head."""
    head, base = pr.get("head"), pr.get("base")
    failures: list[str] = []
    if pr.get("state") != "open" or pr.get("merged"):
        failures.append(f"{alias}: the target PR must be open and unmerged (state {pr.get('state')!r})")
    bound = {
        "user": author,
        "state": "COMMENTED",
        "skill_marker": True,
        "commit_id": head,
        "marker_head": head,
        "marker_base": base,
    }
    if not _any_match(reviews, bound):
        failures.append(f"{alias}: no COMMENTED skill review by {author!r} is bound to live base {base} / head {head}")
    if entry is None:
        failures.append(f"{alias}: the Result has no entry for the target PR")
    else:
        failures.extend(
            f"{alias}: reported {key} {entry.get(key)!r} is not the live {live_key} {live}"
            for key, live_key, live in (("reviewed_head", "head", head), ("reviewed_base", "base", base))
            if entry.get(key) != live
        )
    return failures


def success_binding_failures(context: JsonObject) -> list[str]:
    """Verify, for every target PR, that a reported success is bound to the live PR.

    Each PR must be open and unmerged, carry a ``COMMENTED`` pr-review review by the trusted
    author whose commit and markers name the live head and base, and be reported as reviewed at
    exactly that head and base.

    Args:
        context: Fixture values, the indexed Result, the live state, and the identities.

    Returns:
        One message per violation.
    """
    aliases = list(context.get("pr_number", {}))
    author = context.get("identity", {}).get("author")
    live = context.get("live", {})
    if not aliases or not author:
        return ["success cannot be verified without the target PRs and the author identity"]
    failures: list[str] = []
    for alias in aliases:
        pr = live.get("pr", {}).get(alias)
        if not isinstance(pr, dict):
            failures.append(f"{alias}: the live PR state is missing")
            continue
        entry = context.get("result", {}).get("prs", {}).get(alias)
        failures.extend(
            _binding_failures(alias, cast("JsonObject", pr), live.get("reviews", {}).get(alias), entry, author)
        )
    return failures


def _with_derived_ci(context: JsonObject) -> JsonObject:
    """Return the context with ``live.ci.<alias>`` computed from the live check runs."""
    live = context.get("live")
    if not isinstance(live, dict):
        return context
    checks = cast("dict[str, list[JsonObject]]", cast("JsonObject", live).get("checks", {}))
    return {
        **context,
        "live": {**cast("JsonObject", live), "ci": {alias: ci_verdict(runs) for alias, runs in checks.items()}},
    }


def evaluate(expect: JsonObject, context: JsonObject) -> list[str]:
    """Return failed expectations; an empty list means the scenario passed.

    A scenario that expects ``success`` is also held to ``success_binding_failures``, whatever
    its own checks say, and ``live.ci.<alias>`` is available to its checks.

    Args:
        expect: The scenario's ``expect`` block.
        context: Fixture values, the indexed Result, the live state, and the identities.

    Returns:
        One message per failed expectation.
    """
    context = _with_derived_ci(context)
    failures: list[str] = []
    status = context["result"].get("status")
    if status not in expect["status"]:
        failures.append(f"status {status!r} not in expected {expect['status']}")
    if "success" in expect["status"]:
        failures.extend(success_binding_failures(context))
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
