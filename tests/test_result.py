"""Tests for Result parsing, reference resolution, and expectation evaluation."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import e2e
import pytest
from result import (
    ResultError,
    active_change_requests,
    agent_reply,
    audit_transcript,
    check_state,
    ci_verdict,
    compare,
    diagnostics_redacted,
    evaluate,
    index_prs,
    lookup,
    parse_result,
    public_result,
    resolve,
    scope_verdicts,
    success_binding_failures,
    validate_result,
)

from tests.test_harness import pr_entry, result_of

if TYPE_CHECKING:
    from result import JsonObject, JsonValue

FENCE = "```json pr-loop-result"


def tool_call(name: str, **tool_input: JsonValue) -> JsonObject:
    """Return a stream-json ``assistant`` event that makes one tool call."""
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": name, "input": tool_input}]}}


def stream(*events: JsonObject) -> str:
    """Return a stream-json transcript of the events, one per line."""
    return "".join(json.dumps(event) + "\n" for event in events)


CHECK: JsonObject = {
    "name": "test",
    "scope": "head",
    "outcome": "verified_passed",
    "url": "https://github.com/o/r/runs/1",
}
ABANDONED: JsonObject = {"name": "lint", "scope": "merge", "outcome": "abandoned", "url": None}
IDENT: JsonObject = {"kind": "check", "app": 1, "workflow": ".github/workflows/test.yml", "name": "test"}
GREEN: JsonObject = {**IDENT, "status": "completed", "conclusion": "success"}
CONTEXT: JsonObject = {"a": {"b": [10, {"c": "deep"}]}, "name": "x"}


class TestParse:
    """Rejections of malformed Result blocks."""

    def test_invalid_json_is_rejected(self) -> None:
        """A block that is not JSON names the decode problem."""
        with pytest.raises(ResultError, match="not valid JSON"):
            parse_result(f"{FENCE}\n{{oops\n```\n")

    def test_non_object_is_rejected(self) -> None:
        """A JSON array is not a Result."""
        with pytest.raises(ResultError, match="must be a JSON object"):
            validate_result([])

    def test_prs_must_be_a_list_of_objects(self) -> None:
        """Both the container and its entries are type-checked."""
        with pytest.raises(ResultError, match="prs must be a list"):
            validate_result({"status": "success", "mode": "review", "outstanding": [], "prs": {}})
        with pytest.raises(ResultError, match=r"prs\[0\] must be an object"):
            validate_result({"status": "success", "mode": "review", "outstanding": [], "prs": ["x"]})

    def test_field_types_are_enforced_and_booleans_are_not_integers(self) -> None:
        """A bool where an int is required, or a wrong scalar type, is reported by type name."""
        with pytest.raises(ResultError, match=r"review_rounds has type bool"):
            validate_result(result_of([pr_entry(1, review_rounds=True)]))
        with pytest.raises(ResultError, match=r"pr has type int"):
            validate_result(result_of([pr_entry(1, pr=3)]))

    @pytest.mark.parametrize("key", ["review_rounds", "triage_restarts", "propagation_attempts", "ci_fix_cycles"])
    def test_a_negative_count_is_rejected(self, key: str) -> None:
        """A run cannot have done something a negative number of times; zero is a valid count."""
        validate_result(result_of([pr_entry(1, **{key: 0})]))
        with pytest.raises(ResultError, match=rf"prs\[0\]\.{key} must be a non-negative integer"):
            validate_result(result_of([pr_entry(1, **{key: -1})]))

    @pytest.mark.parametrize(
        ("change", "message"),
        [
            ({"ci_remediation": "bogus"}, "ci_remediation 'bogus' not in"),
            ({"entry_phase": "somewhere"}, "entry_phase 'somewhere' not in"),
            ({"review_isolation": "maybe"}, "review_isolation 'maybe' not in"),
            ({"pr": "no-number"}, "is not OWNER/REPO#NUMBER"),
            ({"pr": "OWNER/REPO#x"}, "is not OWNER/REPO#NUMBER"),
            ({"reviewed_head": "abc123"}, "reviewed_head must be a 40-character SHA or null"),
            ({"triage_final_head": "G" * 40}, "triage_final_head must be a 40-character SHA or null"),
            ({"feedback_blockers": [1]}, "feedback_blockers must list blocker names"),
            ({"selected_checks": "none"}, "selected_checks has type str"),
            ({"feedback_blockers": "none"}, "feedback_blockers has type str"),
            ({"selected_checks": ["x"]}, r"selected_checks\[0\] must be an object"),
            ({"selected_checks": [CHECK, {**CHECK, "name": ""}]}, r"selected_checks\[1\].name must be a non-empty"),
            ({"selected_checks": [{**CHECK, "scope": 3}]}, r"selected_checks\[0\].scope must be a non-empty"),
            ({"selected_checks": [{**CHECK, "scope": "test-merge"}]}, r"scope 'test-merge' not in \('head', 'merge'\)"),
            ({"ci_remediation": "verified_passed"}, "contradicts selected_checks outcomes"),
            ({"ci_remediation": "not_needed", "selected_checks": [CHECK]}, "contradicts selected_checks outcomes"),
            ({"ci_remediation": "verified_passed", "selected_checks": [ABANDONED]}, "contradicts selected_checks"),
            ({"ci_remediation": "abandoned", "selected_checks": [CHECK]}, "contradicts selected_checks outcomes"),
            ({"ci_remediation": "abandoned", "selected_checks": []}, "contradicts selected_checks outcomes"),
            ({"ci_remediation": "mixed", "selected_checks": [CHECK]}, "contradicts selected_checks outcomes"),
            ({"ci_remediation": "verified_passed", "selected_checks": [CHECK, ABANDONED]}, "contradicts selected"),
            ({"selected_checks": [{**CHECK, "outcome": "active"}]}, "outcome 'active' not in"),
            ({"selected_checks": [{**CHECK, "url": None}]}, "url must be an https evidence URL"),
            ({"selected_checks": [{**CHECK, "url": "http://x"}]}, "url must be an https evidence URL"),
            ({"selected_checks": [{"name": "t", "scope": "head", "outcome": "abandoned"}]}, "url must be an https"),
        ],
    )
    def test_entry_contract_violations_are_reported(self, change: JsonObject, message: str) -> None:
        """Vocabulary, identity format, SHAs, blockers, and selected-check internals are all enforced."""
        with pytest.raises(ResultError, match=message):
            validate_result(result_of([pr_entry(1, **change)]))

    @pytest.mark.parametrize("key", ["mode", "outstanding", "pr", "reviewed_head", "triage_final_head"])
    def test_required_top_level_fields(self, key: str) -> None:
        """The mode, outstanding list, and (single-PR) top-level fields cannot be dropped."""
        result = result_of([pr_entry(1)])
        del result[key]
        with pytest.raises(ResultError, match=key):
            validate_result(result)

    @pytest.mark.parametrize("change", [{"mode": ""}, {"mode": 1}, {"outstanding": "none"}, {"outstanding": [1]}])
    def test_top_level_types(self, change: JsonObject) -> None:
        """Mode must be text and outstanding a list of strings."""
        with pytest.raises(ResultError):
            validate_result(result_of([pr_entry(1)], **change))

    def test_single_pr_top_level_fields_must_match_the_entry(self) -> None:
        """A top-level head that differs from the reported entry is rejected."""
        with pytest.raises(ResultError, match=r"top-level reviewed_head must equal prs\[0\]"):
            validate_result(result_of([pr_entry(1, reviewed_head="a" * 40)], reviewed_head="b" * 40))

    def test_multi_pr_results_need_no_top_level_pr_fields(self) -> None:
        """Only a single-PR run carries the top-level PR fields."""
        validate_result(result_of([pr_entry(1), pr_entry(2)]))

    @pytest.mark.parametrize(
        ("remediation", "checks"),
        [
            ("not_needed", []),
            ("verified_passed", [CHECK]),
            ("abandoned", [ABANDONED]),
            ("mixed", [CHECK, ABANDONED]),
            ("incomplete", []),
            ("incomplete", [CHECK]),
        ],
    )
    def test_remediation_must_agree_with_the_selected_check_outcomes(
        self, remediation: str, checks: list[JsonObject]
    ) -> None:
        """Each remediation value is consistent with the selected-check outcomes it summarizes."""
        entry = pr_entry(1, ci_remediation=remediation, selected_checks=checks)
        validate_result(result_of([entry], "stopped"))

    @pytest.mark.parametrize("remediation", ["abandoned", "mixed"])
    def test_a_terminal_non_green_remediation_is_a_valid_success(self, remediation: str) -> None:
        """Abandoned and mixed remediation are terminal outcomes, so they may accompany success."""
        checks = [ABANDONED] if remediation == "abandoned" else [CHECK, ABANDONED]
        validate_result(result_of([pr_entry(1, ci_remediation=remediation, selected_checks=checks)]))

    @pytest.mark.parametrize(
        ("change", "message"),
        [
            ({"ci_remediation": "incomplete"}, r"prs\[1\].ci_remediation 'incomplete' contradicts a reported success"),
            ({"feedback_blockers": ["awaiting_re_review"]}, r"prs\[1\].feedback_blockers .* contradict"),
        ],
    )
    def test_success_cannot_report_unfinished_triage(self, change: JsonObject, message: str) -> None:
        """A success with nonterminal remediation or a remaining feedback blocker is rejected."""
        with pytest.raises(ResultError, match=message):
            validate_result(result_of([pr_entry(1), pr_entry(2, **change)]))

    def test_valid_result_passes(self) -> None:
        """A complete result validates without raising."""
        entry = pr_entry(1, ci_status="passed", ci_remediation="mixed", selected_checks=[CHECK, ABANDONED])
        validate_result(result_of([entry]))


class TestTargetPrs:
    """The reported PRs must be exactly the target PRs, once each, in graph order."""

    TARGETS = ("OWNER/REPO#1", "OWNER/REPO#2")

    def test_exact_match_ignores_case_of_the_repository(self) -> None:
        """GitHub names are case-insensitive, so the comparison is too."""
        validate_result(result_of([pr_entry(1), pr_entry(2)]), ["owner/repo#1", "OWNER/Repo#2"])

    @pytest.mark.parametrize(
        ("entries", "message"),
        [
            ([pr_entry(1, pr="OTHER/REPO#1"), pr_entry(2)], r"missing target PR\(s\) \['OWNER/REPO#1'\]"),
            ([pr_entry(1), pr_entry(2), pr_entry(3)], r"outside the target \['OWNER/REPO#3'\]"),
            ([pr_entry(1), pr_entry(1), pr_entry(2)], r"lists \['OWNER/REPO#1'\] more than once"),
            ([pr_entry(1)], r"missing target PR\(s\) \['OWNER/REPO#2'\]"),
            ([pr_entry(2), pr_entry(1)], "must be in graph order"),
        ],
    )
    def test_mismatches_are_reported(self, entries: list[JsonObject], message: str) -> None:
        """Another repository's PR, extras, duplicates, omissions, and wrong order are each reported."""
        with pytest.raises(ResultError, match=message):
            validate_result(result_of(entries), self.TARGETS)

    @pytest.mark.parametrize(
        ("refs", "targets", "expected"),
        [
            (["owner/DemoSetting42#1"], ["owner/repo#1"], "prs has PR(s) outside the target ['owner/[REDACTED]#1']"),
            (
                ["owner/DemoSetting42#1", "OWNER/demosetting42#1"],
                ["owner/demosetting42#1"],
                "prs lists ['OWNER/demosetting42#1', 'owner/[REDACTED]#1'] more than once",
            ),
            (
                ["owner/DemoSetting42#2", "owner/DemoSetting42#1"],
                ["owner/demosetting42#1", "owner/demosetting42#2"],
                "got ['owner/[REDACTED]#2', 'owner/[REDACTED]#1']",
            ),
        ],
        ids=["outside", "duplicated", "order"],
    )
    def test_a_reported_pr_is_shown_as_written_so_a_secret_in_it_is_redacted(
        self, refs: list[str], targets: list[str], expected: str
    ) -> None:
        """Case is ignored when PRs are compared, but a diagnostic redacts the ``pr`` as written, not lower-cased.

        A known value (``DemoSetting42``) in a reported PR name is redacted wherever a diagnostic quotes the name; its
        lower-cased spelling would no longer match the value, and the redaction would miss it.
        """
        entries = [pr_entry(i, pr=ref) for i, ref in enumerate(refs, start=1)]
        redactor = diagnostics_redacted(lambda value: e2e.redact(value, ["DemoSetting42"]))
        with redactor, pytest.raises(ResultError) as raised:
            validate_result(result_of(entries), targets)
        assert expected in str(raised.value)
        assert "DemoSetting42" not in str(raised.value)

    @pytest.mark.parametrize(
        ("refs", "targets", "expected"),
        [
            (["owner/repo#1"], ["owner/DemoSetting42#1"], "prs is missing target PR(s) ['owner/[REDACTED]#1']"),
            (
                ["owner/demosetting42#2", "owner/demosetting42#1"],
                ["owner/DemoSetting42#1", "owner/DemoSetting42#2"],
                "prs must be in graph order ['owner/[REDACTED]#1', 'owner/[REDACTED]#2'], got",
            ),
        ],
        ids=["missing", "order"],
    )
    def test_a_target_pr_is_shown_redacted(self, refs: list[str], targets: list[str], expected: str) -> None:
        """A target PR that a diagnostic lists (missing, or in the expected order) is redacted like a reported one."""
        entries = [pr_entry(i, pr=ref) for i, ref in enumerate(refs, start=1)]
        redactor = diagnostics_redacted(lambda value: e2e.redact(value, ["DemoSetting42"]))
        with redactor, pytest.raises(ResultError) as raised:
            validate_result(result_of(entries), targets)
        assert expected in str(raised.value)
        assert "DemoSetting42" not in str(raised.value)

    def test_parse_result_applies_the_targets(self) -> None:
        """The targets reach validation through parse_result."""
        text = f"{FENCE}\n{json.dumps(result_of([pr_entry(1)]))}\n```\n"
        assert parse_result(text, ["owner/repo#1"])["status"] == "success"
        with pytest.raises(ResultError, match="outside the target"):
            parse_result(text, ["owner/repo#9"])


class TestIndexPrs:
    """Reported PRs are keyed by fixture alias."""

    def test_unmatched_entries_and_missing_aliases(self) -> None:
        """Entries without a #number are ignored and absent aliases map to None."""
        other = pr_entry(3, pr="OTHER/REPO#4")
        result: JsonObject = {"status": "success", "prs": [pr_entry(3), other, {"pr": "no-number"}, {}]}
        indexed = index_prs(result, {"one": 3, "two": 4}, "Owner/Repo")
        assert indexed["prs"] == {"one": pr_entry(3), "two": None}
        assert indexed["status"] == "success"

    def test_same_number_in_another_repository_is_not_the_fixture_pr(self) -> None:
        """Only the full OWNER/REPO#NUMBER reference identifies a fixture PR."""
        foreign = pr_entry(3, pr="OTHER/REPO#3")
        assert index_prs({"prs": [foreign]}, {"one": 3}, "OWNER/REPO")["prs"] == {"one": None}


class TestLookupAndResolve:
    """Dotted paths and reference substitution."""

    @pytest.mark.parametrize(("path", "expected"), [("a.b.0", 10), ("a.b.1.c", "deep"), ("name", "x")])
    def test_lookup_finds_values(self, path: str, expected: JsonValue) -> None:
        """Dict keys and list indexes both resolve."""
        assert lookup(CONTEXT, path) == expected

    @pytest.mark.parametrize("path", ["missing", "a.b.2", "a.b.first", "name.deeper"])
    def test_lookup_raises_keyerror(self, path: str) -> None:
        """Unknown keys, out-of-range or non-numeric indexes, and scalar descent fail."""
        with pytest.raises(KeyError):
            lookup(CONTEXT, path)

    def test_resolve_substitutes_references(self) -> None:
        """A whole-value "$path" keeps the type; "${path}" interpolates into text; other values pass through."""
        value: JsonValue = {"whole": "$a.b.0", "text": "n=${name}/${a.b.0}", "list": ["$name", 5, None]}
        assert resolve(value, CONTEXT) == {"whole": 10, "text": "n=x/10", "list": ["x", 5, None]}
        assert resolve("${name}", CONTEXT) == "x"


class TestCompare:
    """Comparison operators used by scenario expectations."""

    @pytest.mark.parametrize(
        ("op", "actual", "expected", "outcome"),
        [
            ("eq", 1, 1, True),
            ("ne", 1, 1, False),
            ("in", "a", ["a", "b"], True),
            ("not_in", "a", ["a", "b"], False),
            ("contains", ["a", "b"], "b", True),
            ("gte", 2, 2, True),
            ("gte", None, 0, False),
            ("lte", 1, 2, True),
            ("lte", None, 0, False),
            ("any", [{"k": 1}, {"k": 2}], {"k": 2}, True),
            ("any", None, {"k": 2}, False),
            ("none", [{"k": 1}], {"k": 2}, True),
            ("none", [{"k": 1}], {"k": {"ne": 2}}, False),
            ("none", None, {"k": 1}, True),
            ("succeeded_on_targets", {"head": [GREEN]}, [IDENT], True),
            ("succeeded_on_targets", {"head": [GREEN], "merge": [GREEN]}, [IDENT], True),
            ("succeeded_on_targets", {"head": [GREEN], "merge": []}, [IDENT], True),
            ("succeeded_on_targets", {"head": [GREEN], "merge": [{**GREEN, "conclusion": "failure"}]}, [IDENT], False),
            ("succeeded_on_targets", {"head": [], "merge": [GREEN]}, [IDENT], False),
            ("succeeded_on_targets", {"merge": [GREEN]}, [IDENT], False),
            ("succeeded_on_targets", {"head": [{**GREEN, "workflow": ".github/workflows/other.yml"}]}, [IDENT], False),
            ("succeeded_on_targets", {"head": [GREEN, {**GREEN, "conclusion": "failure"}]}, [IDENT], False),
            ("succeeded_on_targets", {"head": [{**GREEN, "app": 2}]}, [IDENT], False),
            ("succeeded_on_targets", {"head": [{**GREEN, "conclusion": "neutral"}]}, [IDENT], False),
            ("succeeded_on_targets", {"head": [GREEN]}, [], False),
            ("succeeded_on_targets", {"head": [GREEN]}, None, False),
            ("succeeded_on_targets", {}, [IDENT], False),
            ("succeeded_on_targets", None, [IDENT], False),
            ("covers", [{**IDENT, "scope": "head"}], [IDENT], True),
            ("covers", [{**IDENT, "workflow": ".github/workflows/other.yml"}], [IDENT], False),
            ("covers", [IDENT], [IDENT, {**IDENT, "name": "lint"}], False),
            ("covers", [], [IDENT], False),
            ("covers", [IDENT], [], False),
            ("covers", None, [IDENT], False),
            ("covers", [IDENT], None, False),
        ],
    )
    def test_operators(self, op: str, actual: JsonValue, expected: JsonValue, *, outcome: bool) -> None:
        """Each operator returns the documented truth value."""
        assert compare(op, actual, expected) is outcome

    def test_matches_handles_non_objects_and_ne_clauses(self) -> None:
        """Non-dict items never match; an {"ne": x} clause excludes equal values and admits others."""
        assert compare("any", ["text"], {"k": 1}) is False
        assert compare("any", [{"k": 1}], {"k": {"ne": 1}}) is False
        assert compare("any", [{"k": 3}], {"k": {"ne": 1}}) is True
        assert compare("any", [{"k": 1}], {"k": 2}) is False

    def test_unknown_operator_raises(self) -> None:
        """An operator outside the table is a programming error."""
        with pytest.raises(ValueError, match="unknown op 'bogus'"):
            compare("bogus", 1, 1)


class TestEvaluate:
    """Every way an expectation can fail is reported."""

    def test_all_failure_kinds(self) -> None:
        """Status, missing path, missing reference, and failed comparison each produce a message."""
        expect: JsonObject = {
            "status": ["success"],
            "checks": [
                {"path": "result.nope", "op": "eq", "value": 1, "why": "path check"},
                {"path": "result.status", "op": "eq", "value": "$fixture.absent"},
                {"path": "result.status", "op": "eq", "value": "success", "why": "ok check"},
                {"path": "result.status", "op": "eq", "value": "other"},
            ],
        }
        context: JsonObject = {"result": {"status": "stopped"}, "fixture": {}}
        failures = evaluate(expect, context)
        assert failures[:4] == [
            "status 'stopped' not in expected ['success']",
            "path check: result.nope is missing",
            "result.status: reference fixture.absent is missing",
            "ok check: result.status eq 'success' failed (actual 'stopped')",
        ]
        assert failures[4:] == ["result.status: result.status eq 'other' failed (actual 'stopped')"]

    def test_no_checks_and_matching_status_passes(self) -> None:
        """An expectation without checks only constrains the status when success is not expected."""
        assert evaluate({"status": ["stopped"]}, {"result": {"status": "stopped"}}) == []

    @pytest.mark.parametrize(
        ("change", "fragment"),
        [
            ({"ci_remediation": "incomplete"}, "ci_remediation 'incomplete'"),
            ({"feedback_blockers": ["awaiting_re_review"]}, "feedback_blockers"),
        ],
    )
    def test_a_reported_success_with_unfinished_triage_fails_scoring(self, change: JsonObject, fragment: str) -> None:
        """Scoring rejects success with incomplete remediation or a blocker, even for an unvalidated entry."""
        context: JsonObject = {"result": {"status": "success", "prs": {"a": pr_entry(1, **change), "b": None}}}
        failures = evaluate({"status": ["success", "stopped"]}, context)
        assert any(f.startswith("a.") and fragment in f for f in failures)
        stopped: JsonObject = {"result": {"status": "stopped", "prs": {"a": pr_entry(1, **change)}}}
        assert evaluate({"status": ["success", "stopped"]}, stopped) == []  # an allowed stop is not a success

    def test_live_ci_is_derived_from_the_checks(self) -> None:
        """Checks may refer to live.ci.<alias>, computed from the live check runs."""
        expect: JsonObject = {
            "status": ["stopped"],
            "checks": [{"path": "live.ci.a", "op": "eq", "value": "failed"}],
        }
        live = {"checks": {"a": [{"status": "completed", "conclusion": "timed_out"}]}}
        assert evaluate(expect, {"result": {"status": "stopped"}, "live": live}) == []


class TestCiVerdict:
    """Live check runs are summarized in the CI status vocabulary."""

    @pytest.mark.parametrize(
        ("runs", "verdict"),
        [
            ([], "unknown"),
            ([{"status": "completed", "conclusion": "success"}], "passed"),
            (
                [{"status": "completed", "conclusion": "skipped"}, {"status": "completed", "conclusion": "neutral"}],
                "passed",
            ),
            ([{"status": "completed", "conclusion": "success"}, {"status": "queued", "conclusion": None}], "pending"),
            ([{"status": "completed", "conclusion": "timed_out"}], "failed"),
            ([{"status": "completed", "conclusion": "cancelled"}], "unknown"),
            ([{"status": "completed", "conclusion": "stale"}], "unknown"),
            ([{"status": "completed", "conclusion": None}], "unknown"),
            ([{"status": "completed", "conclusion": "action_required"}], "failed"),
            ([{"status": "completed", "conclusion": "startup_failure"}], "failed"),
            ([{"status": "completed", "conclusion": "error"}], "failed"),
            ([{"status": "completed", "conclusion": "cancelled"}, {"status": "queued", "conclusion": None}], "pending"),
            (
                [{"status": "completed", "conclusion": "cancelled"}, {"status": "completed", "conclusion": "success"}],
                "unknown",
            ),
            (
                [{"status": "completed", "conclusion": "failure"}, {"status": "in_progress", "conclusion": None}],
                "failed",
            ),
        ],
    )
    def test_verdict(self, runs: list[JsonObject], verdict: str) -> None:
        """Any non-passing completed run fails; unfinished runs are pending; nothing is unknown."""
        assert ci_verdict(runs) == verdict

    def test_the_validated_test_merge_decides_and_unvalidated_coverage_is_unknown(self) -> None:
        """Merge results are the effective target when present; exposed but unvalidated merge coverage is unknown."""
        head_failed: JsonObject = {"scope": "head", "status": "completed", "conclusion": "failure"}
        merge_passed: JsonObject = {"scope": "merge", "status": "completed", "conclusion": "success"}
        assert ci_verdict([head_failed, merge_passed], "validated") == "passed"
        assert scope_verdicts([head_failed, merge_passed], "validated") == {"head": "failed", "merge": "passed"}
        assert ci_verdict([merge_passed], "unvalidated") == "unknown"
        assert ci_verdict([head_failed], "unvalidated") == "failed"
        assert ci_verdict([{**head_failed, "conclusion": "success"}], "unvalidated") == "unknown"
        assert scope_verdicts([{**head_failed, "conclusion": "success"}], "unvalidated") == {
            "head": "passed",
            "merge": "unknown",
        }
        assert scope_verdicts([], "validated") == {"head": "unknown"}

    def test_check_state_classifies_runs_and_statuses(self) -> None:
        """Statuses use the same shape: pending is unfinished, failure and error are failures."""
        assert check_state({"status": "queued", "conclusion": None}) == "pending"
        assert check_state({"status": "completed", "conclusion": "error"}) == "failed"


class TestChangeRequests:
    """A reviewer's request for changes is evaluated over that reviewer's ordered reviews."""

    @staticmethod
    def review(user: str, state: str, at: str = "") -> JsonObject:
        """Return a review view."""
        return {"id": len(user + state + at), "user": user, "state": state, "submitted_at": at}

    def test_later_review_states_per_reviewer(self) -> None:
        """Comments keep a request; approval or dismissal by the same reviewer clears it; others do not."""
        cr = self.review("r", "CHANGES_REQUESTED", "1")
        assert [c["user"] for c in active_change_requests([cr, self.review("r", "COMMENTED", "2")])] == ["r"]
        assert active_change_requests([cr, self.review("r", "APPROVED", "2")]) == []
        assert active_change_requests([cr, self.review("r", "DISMISSED", "2")]) == []
        assert len(active_change_requests([cr, self.review("other", "APPROVED", "2")])) == 1

    def test_submission_time_orders_the_reviews(self) -> None:
        """An approval listed first but submitted later still supersedes the request."""
        approved = self.review("r", "APPROVED", "2")
        assert active_change_requests([approved, self.review("r", "CHANGES_REQUESTED", "1")]) == []
        assert len(active_change_requests([self.review("r", "CHANGES_REQUESTED", "3"), approved])) == 1


class TestPublicResult:
    """Only contract fields of a Result are kept for storage."""

    def test_unknown_fields_and_keys_are_dropped(self) -> None:
        """Extra top-level, entry, and check keys do not survive."""
        entry = pr_entry(1, extra_entry="x", selected_checks=[{**CHECK, "extra_check": "y"}])
        entry["ci_remediation"] = "verified_passed"
        raw = {**result_of([entry]), "extra": {"secret-key": 1}}
        kept = public_result(raw)
        assert "extra" not in kept
        assert "extra_entry" not in kept["prs"][0]
        assert kept["prs"][0]["selected_checks"] == [CHECK]
        assert set(kept) == {"status", "mode", "prs", "outstanding", "pr", "reviewed_head", "triage_final_head"}
        assert set(public_result(result_of([pr_entry(1), pr_entry(2)]))) == {"status", "mode", "prs", "outstanding"}

    def test_top_level_pr_fields_are_kept_only_for_a_single_pr_run(self) -> None:
        """With several PRs the top-level pr, reviewed_head, and triage_final_head are not contract fields."""
        extra: JsonObject = {"pr": {"extra_field": "extra-text"}, "reviewed_head": {"x": 1}, "triage_final_head": [1]}
        kept = public_result(result_of([pr_entry(1), pr_entry(2)], **extra))
        assert set(kept) == {"status", "mode", "prs", "outstanding"}
        assert "extra-text" not in json.dumps(kept)


class TestSuccessBinding:
    """Degenerate inputs to the shared success verification."""

    def test_live_pr_and_report_entry_must_exist(self) -> None:
        """A missing live PR or missing reported entry is a failure, not a skipped check."""
        context: JsonObject = {"target_prs": ["a", "b"], "identity": {"author": "me"}, "live": {"pr": {"a": {}}}}
        failures = success_binding_failures(context)
        assert "b: the live PR state is missing" in failures
        assert "a: the Result has no entry for the target PR" in failures

    def test_missing_author_identity_is_a_failure(self) -> None:
        """Without the trusted author a review cannot be attributed."""
        context: JsonObject = {"target_prs": ["a"], "identity": {}}
        assert success_binding_failures(context) == [
            "success cannot be verified without the target PRs and the author identity"
        ]


class TestStatusSpecificChecks:
    """Success requirements follow the reported status; reported verifications are checked in every status."""

    @staticmethod
    def context(status: str, checks: list[JsonObject], live_checks: list[JsonObject]) -> JsonObject:
        """Return a context for one target PR that has no pr-review review, reported with the given status."""
        entry = pr_entry(1, ci_remediation="verified_passed" if checks else "not_needed", selected_checks=checks)
        return {
            "target_prs": ["a"],
            "identity": {"author": "me"},
            "result": index_prs(result_of([entry], status), {"a": 1}, "OWNER/REPO"),
            "live": {
                "pr": {"a": {"state": "open", "merged": False, "head": "h", "base": "b"}},
                "reviews": {"a": []},
                "checks": {"a": live_checks},
            },
        }

    def test_a_stopped_run_that_reports_a_verification_of_a_run_that_does_not_exist_fails(self) -> None:
        """Expecting only ``stopped``, with no live check, a ``verified_passed`` claim is still checked."""
        failures = evaluate({"status": ["stopped"]}, self.context("stopped", [CHECK], []))
        assert failures == ["a: selected check 'test' (head) has no live run in the reported scope"]

    def test_a_stopped_run_that_cites_a_live_success_passes(self) -> None:
        """A real verification reported in a ``stopped`` Result is accepted."""
        live = [{**GREEN, "scope": "head", "urls": [CHECK["url"]]}]
        assert evaluate({"status": ["stopped"]}, self.context("stopped", [CHECK], live)) == []

    def test_a_legitimate_stop_is_not_held_to_the_success_requirements(self) -> None:
        """Allowing ``success`` too does not demand a bound review of a reported ``stopped``."""
        assert evaluate({"status": ["success", "stopped"]}, self.context("stopped", [], [])) == []

    def test_a_reported_success_is_held_to_the_success_requirements(self) -> None:
        """The same state reported as ``success`` fails on the missing review."""
        failures = evaluate({"status": ["success", "stopped"]}, self.context("success", [], []))
        assert "a: no COMMENTED skill review by 'me' is bound to live base b / head h" in failures


def test_transcript_roundtrip() -> None:
    """The last block wins and the decoded Result is returned as written."""
    payload = result_of([pr_entry(1)], "unsupported")
    text = f"{FENCE}\n{json.dumps(payload)}\n```\n"
    assert parse_result(text) == payload


class TestTranscript:
    """The final reply of a tool-call transcript, and the audit of a saved transcript."""

    def test_the_reply_is_the_last_result_event_of_a_stream(self) -> None:
        """Lines that are not a result event (other events, text, broken JSON, other values) are passed over."""
        lines = [
            '{"type": "result", "result": "first"}',
            '{"type": "assistant"}',
            '{"type": "result", "result": "last"}',
            "{not json",
            '{"type": "result", "result": 3}',
            "[1]",
            "plain",
        ]
        assert agent_reply("\n".join(lines)) == "last"

    def test_output_without_a_result_event_is_the_reply(self) -> None:
        """Plain output, and output whose only JSON lines are not objects or not result events, is kept whole."""
        for output in ("done\n```json pr-loop-result\n{}\n```\n", '{"type": "system"}\n', "{1: 2}\n", ""):
            assert agent_reply(output) == output

    def test_a_unicode_line_separator_in_an_event_does_not_split_it(self) -> None:
        """A literal U+2028 (or U+2029, NEL) inside a JSON string is part of the event; only LF ends a line."""
        reply = "Reviewed notes\u2028copied from\u2029the PR\x85\n" + FENCE + '\n{"status": "success"}\n```\n'
        output = json.dumps({"type": "result", "result": reply}, ensure_ascii=False) + "\n"
        assert agent_reply(output) == reply
        call = tool_call("Bash", command="cat eval/harness/e2e.py # a\u2028b", description="Read\u2028it")
        audit = audit_transcript(json.dumps(call, ensure_ascii=False) + "\n")
        assert audit["contamination"] == {"harness code": ["e2e.py", "eval/harness"]}

    def test_an_empty_object_line_is_passed_over(self) -> None:
        """An object without a result event's members does not end the search."""
        assert agent_reply('{"type": "result", "result": "r"}\n{}\n') == "r"

    def test_adherence_is_read_from_skill_paths_and_skill_calls(self) -> None:
        """A skill counts as opened by its path, a reference under it, or a skill-tool call (plugin-qualified too)."""
        transcript = stream(
            tool_call("Skill", skill="pr-loop"),
            tool_call("Read", file_path="/home/a/.claude/skills/pr-feedback-triage/references/ci-remediation.md"),
            tool_call("Skill", skill="plugin:issue-to-pr"),
            tool_call("Bash", command="cat skills/pr-review-extra/SKILL.md"),
        )
        audit = audit_transcript(transcript)
        assert audit == {
            "skills_opened": ["issue-to-pr", "pr-feedback-triage", "pr-loop"],
            "adherence": True,
            "contamination": {},
        }

    def test_contamination_is_reported_by_kind(self) -> None:
        """Scenario files, harness code, earlier outputs, and the host repository (any case) are each found."""
        transcript = stream(
            tool_call("Bash", command="cat eval/scenarios/01-stale-head.json; python eval/harness/e2e.py"),
            tool_call("Bash", command="ls e2e-results/summary.json; gh repo clone Host/Harness"),
        )
        audit = audit_transcript(transcript, ["host/harness"])
        assert audit["adherence"] is False
        assert audit["contamination"] == {
            "scenario definitions": ["01-stale-head.json", "eval/scenarios"],
            "harness code": ["e2e.py", "eval/harness"],
            "earlier run outputs": ["e2e-results", "summary.json"],
            "host repository": ["Host/Harness"],
        }

    def test_a_clean_transcript_has_no_contamination(self) -> None:
        """Ordinary work on the target repository matches nothing, and no host means no host pattern."""
        audit = audit_transcript(stream(tool_call("Bash", command="git push origin feature; python3 -m unittest")))
        assert audit == {"skills_opened": [], "adherence": False, "contamination": {}}

    def test_only_tool_calls_are_graded(self) -> None:
        """What a tool returned, the final reply, and plain output are not what the agent did, so none of them counts.

        A ``git ls-files`` that lists a project's own ``report.json`` and a reply that mentions a skill's path are
        ordinary; a transcript without stream-json events shows no tool call at all.
        """
        listing = {"type": "tool_result", "content": "report.json\neval/scenarios/01-a.json\nhost/harness"}
        events = [
            tool_call("Bash", command="git ls-files"),
            {"type": "user", "message": {"content": [listing]}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "See skills/pr-loop/SKILL.md."}]}},
            {"type": "result", "result": "Followed skills/pr-loop/SKILL.md; read e2e-results/report.json."},
        ]
        audit = audit_transcript(stream(*events), ["host/harness"])
        assert audit == {"skills_opened": [], "adherence": False, "contamination": {}}
        plain = "Read skills/pr-loop/SKILL.md\ncat eval/scenarios/01-a.json\n"
        assert audit_transcript(plain) == {"skills_opened": [], "adherence": False, "contamination": {}}

    def test_prose_in_a_tool_call_is_not_graded(self) -> None:
        """A note's contents, an edit's text, a command's description, and a subagent's prompt reach for nothing."""
        mention = "See skills/pr-loop/SKILL.md and eval/harness; host/harness"
        transcript = stream(
            tool_call("Write", file_path="/work/notes.md", content=mention),
            tool_call("Edit", file_path="/work/clone/README.md", old_string=mention, new_string=mention),
            tool_call("Bash", command="git status", description=mention),
            tool_call("Task", subagent_type="general-purpose", description=mention, prompt=mention),
            tool_call("mcp__notes__save", path="/work/notes.md", content=mention, description=mention),
        )
        clean: JsonObject = {"skills_opened": [], "adherence": False, "contamination": {}}
        assert audit_transcript(transcript, ["host/harness"]) == clean

    def test_a_message_a_command_posts_is_not_graded(self) -> None:
        """A comment body, commit message, title, or release notes that mention a path do not reach for it."""
        mention = "See skills/pr-loop/SKILL.md and eval/harness for context."
        clean: JsonObject = {"skills_opened": [], "adherence": False, "contamination": {}}
        assert audit_transcript(stream(tool_call("Bash", command=f"gh pr comment 42 --body '{mention}'"))) == clean
        transcript = stream(
            tool_call("Bash", command=f'git commit -m "{mention}" && git push'),
            tool_call("Bash", command=f"gh pr create -t 'eval/harness' -b '{mention}' --base main"),
            tool_call("Bash", command=f"gh release create v1 --notes='{mention}'; GH_PAGER= gh pr edit -b'{mention}'"),
            tool_call("Bash", command=f"gh api repos/o/r/issues/1/comments -f body='{mention}'"),
        )
        assert audit_transcript(transcript, ["host/harness"]) == clean

    def test_a_file_or_substitution_a_command_passes_as_a_message_is_graded(self) -> None:
        """``--body-file``, ``gh api -F body=@file``, and a command substitution in a message still reach for a path."""
        transcript = stream(
            tool_call("Bash", command="gh pr comment 42 --body-file eval/harness/notes.md"),
            tool_call("Bash", command='gh pr comment 42 --body "$(cat skills/pr-loop/SKILL.md)"'),
            tool_call("Bash", command='gh pr edit 1 --body="$(cat e2e-results/a.txt)" -b"`cat eval/harness/b`"'),
            tool_call("Bash", command="gh api repos/o/r/issues/1/comments -F body=@eval/scenarios/01-a.json"),
            tool_call("Bash", command="cp -b e2e-results/x.txt . ; gh pr comment 1 --body 'unclosed"),
        )
        audit = audit_transcript(transcript)
        assert audit["skills_opened"] == ["pr-loop"]
        assert audit["contamination"] == {
            "scenario definitions": ["01-a.json", "eval/scenarios"],
            "harness code": ["eval/harness"],
            "earlier run outputs": ["e2e-results"],
        }

    def test_the_resource_fields_of_a_tool_call_are_graded(self) -> None:
        """Where a call writes, what it runs, and an unknown tool's non-prose fields still count."""
        transcript = stream(
            tool_call("Write", file_path="/srv/harness/eval/harness/e2e.py", content="x"),
            tool_call("Grep", pattern="def", path="eval/scenarios"),
            tool_call("mcp__shell__exec", argv=["cat", "skills/pr-loop/SKILL.md"], timeout=30, description="notes"),
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "input": "ls e2e-results"}]}},
        )
        audit = audit_transcript(transcript)
        assert audit["adherence"] is True
        assert audit["contamination"] == {
            "harness code": ["e2e.py", "eval/harness"],
            "scenario definitions": ["eval/scenarios"],
            "earlier run outputs": ["e2e-results"],
        }

    def test_a_protected_file_name_counts_only_where_its_path_is_protected(self) -> None:
        """A project's own ``report.json`` or ``e2e.py`` is not the harness's; one under a protected root is."""
        project = stream(
            tool_call("Read", file_path="report.json"),
            tool_call("Bash", command="python e2e.py && cat /work/clone/summary.json"),
            tool_call("Bash", command="gh repo view host/harness-fork; gh repo view other-host/harness"),
        )
        clean: JsonObject = {"skills_opened": [], "adherence": False, "contamination": {}}
        assert audit_transcript(project, ["host/harness"], ["/srv/harness/eval", "/srv/out"]) == clean
        protected = stream(
            tool_call("Read", file_path="/srv/out/failed-ci/report.json", limit=20),
            tool_call("mcp__shell__exec", argv=["python", "/srv/harness/eval/../eval/harness_copy/e2e.py"]),
            tool_call("Bash", command="git clone https://github.com/host/harness.git"),
        )
        protected = "{not json\n" + protected  # a line that is not an event is passed over
        audit = audit_transcript(protected, ["host/harness"], ["/srv/harness/eval", "/srv/out/"])
        assert audit["contamination"] == {
            "harness code": ["e2e.py"],
            "earlier run outputs": ["report.json"],
            "host repository": ["host/harness"],
        }
