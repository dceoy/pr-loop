"""Tests for Result parsing, reference resolution, and expectation evaluation."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from result import ResultError, compare, evaluate, index_prs, lookup, parse_result, resolve, validate_result

from tests.test_harness import pr_entry

if TYPE_CHECKING:
    from result import JsonObject, JsonValue

FENCE = "```json pr-loop-result"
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
            validate_result({"status": "success", "prs": {}})
        with pytest.raises(ResultError, match=r"prs\[0\] must be an object"):
            validate_result({"status": "success", "prs": ["x"]})

    def test_field_types_are_enforced_and_booleans_are_not_integers(self) -> None:
        """A bool where an int is required, or a wrong scalar type, is reported by type name."""
        with pytest.raises(ResultError, match=r"review_rounds has type bool"):
            validate_result({"status": "success", "prs": [pr_entry(1, review_rounds=True)]})
        with pytest.raises(ResultError, match=r"pr has type int"):
            validate_result({"status": "success", "prs": [pr_entry(1, pr=3)]})

    def test_unknown_ci_vocabulary_is_rejected(self) -> None:
        """ci_remediation values outside the contract are reported."""
        with pytest.raises(ResultError, match="ci_remediation 'bogus' not in"):
            validate_result({"status": "success", "prs": [pr_entry(1, ci_remediation="bogus")]})

    def test_valid_result_passes(self) -> None:
        """A complete result validates without raising."""
        validate_result({"status": "success", "prs": [pr_entry(1, ci_status="passed", ci_remediation="mixed")]})


class TestIndexPrs:
    """Reported PRs are keyed by fixture alias."""

    def test_unmatched_entries_and_missing_aliases(self) -> None:
        """Entries without a #number are ignored and absent aliases map to None."""
        result: JsonObject = {"status": "success", "prs": [pr_entry(3), {"pr": "no-number"}, {}]}
        indexed = index_prs(result, {"one": 3, "two": 4})
        assert indexed["prs"] == {"one": pr_entry(3), "two": None}
        assert indexed["status"] == "success"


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
        assert failures == [
            "status 'stopped' not in expected ['success']",
            "path check: result.nope is missing",
            "result.status: reference fixture.absent is missing",
            "ok check: result.status eq 'success' failed (actual 'stopped')",
            "result.status: result.status eq 'other' failed (actual 'stopped')",
        ]

    def test_no_checks_and_matching_status_passes(self) -> None:
        """An expectation without checks only constrains the status."""
        assert evaluate({"status": ["success"]}, {"result": {"status": "success"}}) == []


def test_transcript_roundtrip() -> None:
    """The last block wins and the decoded Result is returned as written."""
    payload: JsonObject = {"status": "unsupported", "prs": []}
    text = f"{FENCE}\n{json.dumps(payload)}\n```\n"
    assert parse_result(text) == payload
