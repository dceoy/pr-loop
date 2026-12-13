#!/usr/bin/env python3
"""Cross-check constants and vocabulary duplicated across the pr-loop docs.

The README, the four SKILL.md files, their references, and the reusable review
workflow restate the same loop bounds, result statuses, enumerations, and
review markers. Nothing else keeps those copies in sync, so a one-sided edit
silently desynchronizes the spec. This script pins the canonical values and
fails when any copy disagrees, when a required copy disappears, or when an
unregistered snake_case term appears. It also checks that the TLA+ model's
bounds (spec/PrLoop.cfg) and terminal states (spec/PrLoop.tla) match the prose,
and that the tracked .agents/skills links name exactly the distributed skills.

To change a canonical value, update every copy and the table below in the same
commit. To permit a legitimate one-off mention, add a narrow entry to
CONSTANT_ALLOWLIST or EXTERNAL_TERMS instead of loosening a pattern.

--self-test runs the built-in regression fixtures for the Terminal parser and
the skill-link check.

Exit status: 0 when consistent, 1 when any check fails, 2 on usage errors.
"""

from __future__ import annotations

import re
import subprocess  # ruff: ignore[suspicious-subprocess-import] -- runs git to read the tracked skill links
import sys
from dataclasses import dataclass
from pathlib import Path

README = "README.md"
TASK_TO_PR = "skills/task-to-pr/SKILL.md"
TASK_MULTI_PR = "skills/task-to-pr/references/multi-pr.md"
VALIDATION = "skills/pr-review/references/finding-validation.md"
PR_REVIEW = "skills/pr-review/SKILL.md"
POSTING = "skills/pr-review/references/github-posting.md"
TRIAGE = "skills/pr-feedback-triage/SKILL.md"
TRIAGE_FEEDBACK = "skills/pr-feedback-triage/references/feedback-replies.md"
TRIAGE_CI_EVIDENCE = "skills/pr-feedback-triage/references/ci-evidence.md"
TRIAGE_CI_REMEDIATION = "skills/pr-feedback-triage/references/ci-remediation.md"
PR_LOOP = "skills/pr-loop/SKILL.md"
REVIEW_WORKFLOW = ".github/workflows/claude-code-review.yml"
SPEC_CFG = "spec/PrLoop.cfg"
SPEC_TLA = "spec/PrLoop.tla"

SKILLS = ("task-to-pr", "pr-review", "pr-feedback-triage", "pr-loop")
AGENT_LINKS = ".agents/skills"
LOCAL_ONLY_SKILLS = {"local-qa"}  # a real directory, not a distributed skill link
SYMLINK_MODE = "120000"

NUMBER_WORDS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
}
SKILL_PATH_DEPTH = 2  # skills/<skill>/<file>: the skill name is the second part
NUM = r"([0-9]+|" + "|".join(NUMBER_WORDS) + r")"


@dataclass(frozen=True)
class Constant:
    """A numeric constant restated in several documents."""

    name: str
    value: int
    pattern: str
    required: tuple[str, ...]


# Every match of a pattern in any scanned document must equal the value, and
# each required document must contain at least one match.
CONSTANTS = (
    Constant(
        "pr-loop review rounds per PR",
        3,
        rf"\b{NUM}\s+(?:review\s+)?rounds\s+per\s+PR",
        (README, PR_LOOP),
    ),
    Constant(
        "pr-loop multi-PR graph passes",
        3,
        rf"\b{NUM}\s+(?:full-)?graph\s+passes",
        (README, PR_LOOP),
    ),
    Constant(
        "pr-feedback-triage state-change restarts per PR",
        9,
        rf"\b{NUM}\s+(?:actual\s+)?(?:state-change\s+)?restarts\b",
        (README, PR_LOOP, TRIAGE),
    ),
    Constant(
        "pr-feedback-triage CI-related fix/push cycles per PR",
        3,
        rf"\b{NUM}\s+CI-related\s+fix/push\s+cycles",
        (PR_LOOP, TRIAGE),
    ),
    Constant(
        "pr-feedback-triage conflict-resolution attempts per PR",
        3,
        rf"\b{NUM}\s+conflict-resolution\s+attempts",
        (README, PR_LOOP, TRIAGE),
    ),
    Constant(
        "selected-CI verification wait in minutes per published fix/head",
        15,
        rf"\b{NUM}\s+minutes\b",
        (README, PR_LOOP, TRIAGE),
    ),
    Constant(
        "selected-CI polling interval in seconds",
        30,
        rf"\b{NUM}\s+seconds\b",
        (TRIAGE_CI_REMEDIATION,),
    ),
    Constant(
        "PR creation default PR cap",
        5,
        rf"(?:cap\s+on\s+PR\s+count\s+\(default\s+{NUM}|at\s+most\s+{NUM}\s+PRs)",
        (TASK_TO_PR, TASK_MULTI_PR),
    ),
    Constant(
        "selected-CI infrastructure reruns per target per head",
        1,
        rf"\b{NUM}\s+reruns?\s+per\s+selected\s+target\s+per\s+head",
        (TRIAGE, TRIAGE_CI_REMEDIATION),
    ),
    Constant(
        "selected-CI infrastructure rerun resends per target per head",
        1,
        rf"\b{NUM}\s+resends?\s+per\s+(?:selected\s+)?target(?:/head|\s+per\s+head)",
        (TRIAGE_CI_REMEDIATION,),
    ),
)

# (constant name, document, substring of the matching line) for legitimate
# mentions of the same phrase with a different number.
CONSTANT_ALLOWLIST: set[tuple[str, str, str]] = set()

# TLA+ model constants in SPEC_CFG, mapped to the CONSTANTS entry whose
# canonical prose value they must equal. MaxEnvEvents is deliberately absent:
# it is a TLC exploration budget for environment events, not a prose bound.
MODEL_CONSTANTS = {
    "MaxRounds": "pr-loop review rounds per PR",
    "MaxRestarts": "pr-feedback-triage state-change restarts per PR",
    "MaxPasses": "pr-loop multi-PR graph passes",
}
MODEL_ONLY_CONSTANTS = {"MaxEnvEvents"}
CFG_CONSTANT_RE = re.compile(r"^[ \t]*([A-Za-z_][A-Za-z0-9_]*)[ \t]*=[ \t]*([0-9]+)[ \t]*(?:\\\*.*)?$", re.MULTILINE)
# The whole right-hand side of the Terminal definition: everything up to the
# next definition, a module separator, or a section keyword at column 0.
# Blank lines do not end a TLA+ definition, so they stay in the match, as
# does a continuation line at column 0 (say "\cup {...}"). It is matched
# against the module with its comments already blanked out (see
# blank_tla_comments), so text inside a comment never starts or ends it.
TLA_TERMINAL_RE = re.compile(
    r"^Terminal[ \t]*==(.*?)"
    r"(?=\n(?:[A-Za-z_][A-Za-z0-9_]*(?:\([^)\n]*\))?[ \t]*==|-{4,}|={4,}"
    r"|(?:CONSTANTS?|VARIABLES?|ASSUME|THEOREM|LOCAL|INSTANCE)\b)|\Z)",
    re.MULTILINE | re.DOTALL,
)
# The right-hand side must be exactly one set literal of
# plain strings. Any other expression, such as a union, a defined name, or a
# non-string element, cannot be interpreted and fails.
TLA_SET_LITERAL_RE = re.compile(r'\s*\{\s*((?:"[^"\\\n]*"\s*,\s*)*"[^"\\\n]*")?\s*\}\s*')
TLA_STRING_RE = re.compile(r'"([^"\\\n]*)"')

# Canonical terminal statuses returned by each skill.
STATUSES = {
    "task-to-pr": ("complete", "stopped", "unsupported", "blocked"),
    "pr-review": ("reviewed", "unsupported", "failed"),
    "pr-feedback-triage": ("complete", "stopped", "unsupported"),
    "pr-loop": ("success", "stopped", "unsupported"),
}

CI_STATUS = ("passed", "failed", "pending", "unknown")
CI_REMEDIATION = ("not_needed", "verified_passed", "abandoned", "mixed", "incomplete")
SELECTED_TARGET_OUTCOMES = ("verified_passed", "abandoned")
MERGE_CONFLICT = ("none", "resolved", "unresolved", "abandoned")
EVIDENCE_LEVELS = ("cited", "traced", "executed")

# snake_case terms owned by pr-loop skills, mapped to the document that
# defines them. Any other snake_case term in a code span or text block fails.
VOCABULARY = {
    "awaiting_re_review": TRIAGE,
    "expected_head": TRIAGE,
    "limit_exhausted": TRIAGE,
    "not_needed": TRIAGE,
    "review_isolation": PR_LOOP,
    "verified_passed": TRIAGE,
}

# snake_case identifiers defined by GitHub, not by these skills.
EXTERNAL_TERMS = {
    "action_required",
    "merge_commit_sha",
    "pull_request",
    "startup_failure",
    "timed_out",
}

# Canonical comment markers, mapped to the files that must carry them. The
# reusable review workflow verifies the pr-review markers, so it must agree
# with the posting reference.
MARKERS = {
    "<!-- pr-review-skill -->": (POSTING, REVIEW_WORKFLOW),
    "<!-- pr-review-skill-run: ": (POSTING, REVIEW_WORKFLOW),
    "<!-- pr-review-skill-base: ": (POSTING, REVIEW_WORKFLOW),
    "<!-- pr-feedback-triage-skill -->": (TRIAGE_FEEDBACK,),
}
SIGNATURES = {
    "<sub>👾 Posted by <agent> · <model> · <skill></sub>": (POSTING, TRIAGE_FEEDBACK, TASK_TO_PR),
}
MARKER_RE = re.compile(r"<!-- [a-z-]*-skill[a-z-]*(?:: | -->)")

STATUS_TOKEN_RE = re.compile(r"(?<![A-Z_])STATUS: ([a-z_]+(?: \| [a-z_]+)*)")
RETURN_TOKEN_RE = re.compile(r"\b[Rr]eturns? (?:only )?`(?:STATUS: )?([a-z_]+(?: \| [a-z_]+)*)`")
SKILL_NAME_RE = re.compile(r"`(" + "|".join(SKILLS) + r")`")
SNAKE_RE = re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b")
CODE_SPAN_RE = re.compile(r"`([^`\n]+)`")
TEXT_FENCE_RE = re.compile(r"^```text\n(.*?)^```", re.MULTILINE | re.DOTALL)


def blank_tla_comments(tla: str) -> str:
    r"""Replace every TLA+ comment with spaces, keeping newlines and offsets.

    A lexical pass: block comments "(* ... *)" nest, "\*" comments run to
    the end of the line, and comment delimiters inside a string literal are
    string content. An unterminated block comment blanks the rest.

    Args:
        tla: The TLA+ source text.

    Returns:
        The source with every comment replaced by spaces.
    """
    out = list(tla)
    i, n, depth = 0, len(tla), 0
    while i < n:
        pair = tla[i : i + 2]
        if depth:
            if pair == "(*":
                depth += 1
                out[i] = out[i + 1] = " "
                i += 2
            elif pair == "*)":
                depth -= 1
                out[i] = out[i + 1] = " "
                i += 2
            else:
                if tla[i] != "\n":
                    out[i] = " "
                i += 1
        elif pair == "(*":
            depth = 1
            out[i] = out[i + 1] = " "
            i += 2
        elif pair == "\\*":
            end = tla.find("\n", i)
            end = n if end == -1 else end
            out[i:end] = " " * (end - i)
            i = end
        elif tla[i] == '"':
            i += 1
            while i < n and tla[i] not in '"\n':
                i += 2 if tla[i] == "\\" else 1
            i += 1
        else:
            i += 1
    return "".join(out)


def terminal_error(tla: str, canonical: tuple[str, ...]) -> tuple[int, str | None]:
    """Return (line, error) for the Terminal definition in a TLA+ module.

    Comments are removed lexically before the definition is located, so a
    commented-out Terminal or definition never counts. The error is None
    when there is exactly one definition and its whole right-hand side is
    one set literal of exactly the canonical strings.
    """
    code = blank_tla_comments(tla)
    matches = list(TLA_TERMINAL_RE.finditer(code))
    if not matches:
        return 0, "missing the 'Terminal == {...}' definition"
    match = matches[0]
    line = Checker.line_of(code, match.start())
    if len(matches) > 1:
        lines = ", ".join(str(Checker.line_of(code, m.start())) for m in matches)
        return line, f"found {len(matches)} 'Terminal ==' definitions (lines {lines}); keep exactly one"
    literal = TLA_SET_LITERAL_RE.fullmatch(match.group(1))
    if not literal:
        return line, (
            f"cannot interpret 'Terminal == {' '.join(match.group(1).split())}'; "
            'it must be a single set literal of strings such as {"success", "stopped"}'
        )
    terminal = TLA_STRING_RE.findall(literal.group(1) or "")
    if set(terminal) != set(canonical) or len(terminal) != len(canonical):
        return line, f"Terminal states {terminal} differ from pr-loop Result statuses {list(canonical)}"
    return line, None


# Regression fixtures for terminal_error: (name, module text, expect a pass).
TERMINAL_OK = 'Terminal == {"success", "stopped", "unsupported"}'
TERMINAL_FIXTURES: tuple[tuple[str, str, bool], ...] = (
    ("canonical literal", f"{TERMINAL_OK}\nActive == {{}}\n", True),
    ("canonical literal at end of module", f"{TERMINAL_OK}\n====\n", True),
    ("blank line before the next definition", f"{TERMINAL_OK}\n\nActive == {{}}\n", True),
    (
        "comment after a blank line",
        f"{TERMINAL_OK}\n\n(* terminal statuses *)\n\\* note\nActive == {{}}\n",
        True,
    ),
    ("multi-line literal", 'Terminal ==\n    {"success",\n\n     "stopped", "unsupported"}\nX == 1\n', True),
    ("union on the next line", f'{TERMINAL_OK}\n    \\cup {{"blocked"}}\nX == 1\n', False),
    ("union at column 0", f'{TERMINAL_OK}\n\\cup {{"blocked"}}\nX == 1\n', False),
    ("union after a blank line", f'{TERMINAL_OK}\n\n    \\cup {{"blocked"}}\nX == 1\n', False),
    ("union after two blank lines", f'{TERMINAL_OK}\n\n\n\\cup {{"blocked"}}\nX == 1\n', False),
    ("union after a blank line at end of module", f'{TERMINAL_OK}\n\n    \\cup {{"blocked"}}\n', False),
    ("missing status", 'Terminal == {"success", "stopped"}\nX == 1\n', False),
    ("duplicate status", 'Terminal == {"success", "stopped", "stopped", "unsupported"}\nX == 1\n', False),
    ("defined name", "Terminal == Statuses\nX == 1\n", False),
    ("missing definition", "Active == {}\n", False),
    # Comments are removed before the definition is located.
    (
        "commented-out old definitions before a wrong one",
        f'(*\n{TERMINAL_OK}\nActive == {{}}\n*)\nTerminal == {{"blocked"}}\nX == 1\n',
        False,
    ),
    (
        "column-0 definition inside a comment after the literal",
        f"{TERMINAL_OK}\n(* note:\nActive == {{}}\nis defined below *)\nActive == {{}}\n",
        True,
    ),
    (
        "column-0 union after a comment containing a definition",
        f'{TERMINAL_OK}\n(*\nActive == {{}}\n*)\n\\cup {{"blocked"}}\nX == 1\n',
        False,
    ),
    (
        "nested block comment",
        f'(* outer (* inner *)\nTerminal == {{"blocked"}}\n*)\n{TERMINAL_OK}\nX == 1\n',
        True,
    ),
    ("only a commented-out definition", f"(* {TERMINAL_OK} *)\nX == 1\n", False),
    ("only a line-commented definition", f"\\* {TERMINAL_OK}\nX == 1\n", False),
    ("comment opener inside a string", f'Note == "(* \\" \\\\*"\n{TERMINAL_OK}\nX == 1\n', True),
    ("comment banner before the literal", f"(*****)\n(* x *)\n{TERMINAL_OK}\nX == 1\n", True),
    ("two definitions", f"{TERMINAL_OK}\nX == 1\n{TERMINAL_OK}\n", False),
)


def link_errors(entries: dict[str, tuple[str, str]], skills: set[str]) -> list[str]:
    """Return problems with the tracked .agents/skills/<name> entries.

    Args:
        entries: Each top-level entry name mapped to its Git mode and, for a
            symlink, its target ("" otherwise).
        skills: The distributed skill names (skills/<name>/SKILL.md).
    """
    errors = []
    for name in sorted(skills | (set(entries) - LOCAL_ONLY_SKILLS)):
        mode, target = entries.get(name, ("", ""))
        if name not in skills:
            errors.append(f"{name}: leftover entry for a skill that is not distributed (target {target!r})")
        elif mode != SYMLINK_MODE:
            errors.append(f"{name}: missing symlink to ../../skills/{name}")
        elif target != f"../../skills/{name}":
            errors.append(f"{name}: links to {target!r}, expected '../../skills/{name}'")
    return errors


# Regression fixtures for link_errors: (name, entries, expect a pass).
LINK_SKILLS = {"a", "b"}
LINKS_OK = {"a": (SYMLINK_MODE, "../../skills/a"), "b": (SYMLINK_MODE, "../../skills/b"), "local-qa": ("tree", "")}
LINK_FIXTURES: tuple[tuple[str, dict[str, tuple[str, str]], bool], ...] = (
    ("normal links", LINKS_OK, True),
    ("missing link", {k: v for k, v in LINKS_OK.items() if k != "b"}, False),
    ("regular file instead of a link", {**LINKS_OK, "b": ("100644", "")}, False),
    ("wrong target", {**LINKS_OK, "b": (SYMLINK_MODE, "../../skills/a")}, False),
    ("dangling link for a deleted skill", {**LINKS_OK, "old": (SYMLINK_MODE, "../../skills/old")}, False),
    ("leftover link outside the distributed set", {**LINKS_OK, "x": (SYMLINK_MODE, "../../elsewhere")}, False),
)


def self_test() -> int:
    """Run the terminal-literal and agent-link fixtures.

    Returns:
        The exit status: 0 when every fixture behaves as expected.
    """
    results = [(n, terminal_error(tla, STATUSES["pr-loop"])[1], ok) for n, tla, ok in TERMINAL_FIXTURES]
    results += [(n, "; ".join(link_errors(e, LINK_SKILLS)) or None, ok) for n, e, ok in LINK_FIXTURES]
    failures = [
        f"{name}: {'passed' if error is None else error}, expected {'pass' if ok else 'fail'}"
        for name, error, ok in results
        if (error is None) != ok
    ]
    for failure in failures:
        sys.stderr.write(f"consistency self-test: FAIL {failure}\n")
    if failures:
        return 1
    sys.stdout.write(f"consistency self-test: OK ({len(results)} cases)\n")
    return 0


class Checker:
    """Scans the docs under a repository root and collects every inconsistency."""

    def __init__(self, root: Path) -> None:
        """Collect the document list for the repository at ``root``."""
        self.root = root
        self.errors: list[str] = []
        self.docs = [
            README,
            *sorted(
                str(p.relative_to(root))
                for pattern in ("skills/*/SKILL.md", "skills/*/references/*.md")
                for p in root.glob(pattern)
            ),
        ]
        self._text: dict[str, str] = {}

    def text(self, path: str) -> str:
        """Return a document's text without bold markers, recording an error when it is missing."""
        if path not in self._text:
            file = self.root / path
            if not file.is_file():
                self.fail(path, 0, "required file is missing")
                self._text[path] = ""
            else:
                # Strip bold markers so `**3 rounds**` and `3 rounds` match alike.
                self._text[path] = file.read_text(encoding="utf-8").replace("**", "")
        return self._text[path]

    def fail(self, path: str, line: int, message: str) -> None:
        """Record one problem at ``path`` (and ``line`` when non-zero)."""
        where = f"{path}:{line}" if line else path
        self.errors.append(f"{where}: {message}")

    @staticmethod
    def line_of(text: str, offset: int) -> int:
        """Return the 1-based line number of a character offset."""
        return text.count("\n", 0, offset) + 1

    @staticmethod
    def line_text(text: str, offset: int) -> str:
        """Return the full line containing a character offset."""
        start = text.rfind("\n", 0, offset) + 1
        end = text.find("\n", offset)
        return text[start : end if end != -1 else len(text)]

    @staticmethod
    def skill_of(path: str) -> str | None:
        """Return the skill that owns a document path, or ``None`` outside ``skills/``."""
        parts = Path(path).parts
        return parts[1] if len(parts) > SKILL_PATH_DEPTH and parts[0] == "skills" else None

    # Constants -------------------------------------------------------------

    def check_constants(self) -> None:
        """Check every numeric constant against its canonical value and required documents."""
        for const in CONSTANTS:
            regex = re.compile(const.pattern)
            seen: set[str] = set()
            for path in self.docs:
                text = self.text(path)
                for match in regex.finditer(text):
                    line = self.line_text(text, match.start())
                    if any(
                        name == const.name and doc == path and needle in line
                        for name, doc, needle in CONSTANT_ALLOWLIST
                    ):
                        continue
                    seen.add(path)
                    raw = next(g for g in match.groups() if g is not None)
                    value = int(raw) if raw.isdigit() else NUMBER_WORDS[raw]
                    if value != const.value:
                        self.fail(
                            path,
                            self.line_of(text, match.start()),
                            f"{const.name} is {value} in {match.group(0)!r}; canonical value is {const.value}",
                        )
            for path in const.required:
                if path not in seen:
                    self.fail(path, 0, f"missing a statement of {const.name} ({const.value})")

    # Result statuses -------------------------------------------------------

    def declared_statuses(self, skill: str) -> set[str]:
        """Return the statuses a skill's Result section declares."""
        text = self.text(f"skills/{skill}/SKILL.md")
        _, found, result = text.partition("\n## Result\n")
        if not found:
            self.fail(f"skills/{skill}/SKILL.md", 0, "missing a '## Result' section")
            return set()
        section = result.split("\n## ", 1)[0]
        values: set[str] = set()
        for regex in (STATUS_TOKEN_RE, RETURN_TOKEN_RE):
            for match in regex.finditer(section):
                values.update(match.group(1).split(" | "))
        return values

    def check_statuses(self) -> None:
        """Check declared and quoted statuses against the canonical set of each skill."""
        for skill, canonical in STATUSES.items():
            declared = self.declared_statuses(skill)
            if declared != set(canonical):
                self.fail(
                    f"skills/{skill}/SKILL.md",
                    0,
                    f"Result statuses {sorted(declared)} differ from canonical {sorted(canonical)}",
                )

        everything = set().union(*map(set, STATUSES.values()))
        for path in self.docs:
            owner = self.skill_of(path)
            text = self.text(path)
            for regex in (STATUS_TOKEN_RE, RETURN_TOKEN_RE):
                for match in regex.finditer(text):
                    line = self.line_text(text, match.start())
                    named = set(SKILL_NAME_RE.findall(line)) - {owner}
                    if owner == "pr-loop" and named:
                        # A composite step quoting a child skill's status.
                        allowed = set().union(*(set(STATUSES[s]) for s in named))
                        context = f"{', '.join(sorted(named))} statuses"
                    elif owner:
                        allowed = set(STATUSES[owner])
                        context = f"{owner} statuses"
                    else:
                        allowed = everything
                        context = "any skill status"
                    for value in match.group(1).split(" | "):
                        if value not in allowed:
                            self.fail(
                                path,
                                self.line_of(text, match.start()),
                                f"status {value!r} is not one of the {context} {sorted(allowed)}",
                            )

    # Enumerations ----------------------------------------------------------

    def expect_set(
        self,
        path: str,
        pattern: str,
        canonical: tuple[str, ...],
        label: str,
        sep: str,
        values_re: str = r"`([a-z_]+)`",
    ) -> None:
        """Check that every enumeration matched by ``pattern`` equals the canonical values."""
        text = self.text(path)
        matches = list(re.finditer(pattern, text, re.MULTILINE))
        if not matches:
            self.fail(path, 0, f"missing the {label} enumeration")
        for match in matches:
            group = match.group(1)
            values = re.findall(values_re, group) if "`" in group else [v.strip() for v in group.split(sep)]
            if set(values) != set(canonical) or len(values) != len(canonical):
                self.fail(
                    path,
                    self.line_of(text, match.start()),
                    f"{label} values {values} differ from canonical {list(canonical)}",
                )

    def check_enumerations(self) -> None:
        """Check the CI status, remediation, outcome, and evidence enumerations."""
        self.expect_set(TRIAGE, r"^CI_STATUS: (.+)$", CI_STATUS, "CI_STATUS", "|")
        self.expect_set(TRIAGE_CI_EVIDENCE, r"Aggregate `([a-z >]+)`", CI_STATUS, "CI_STATUS aggregation", ">")
        self.expect_set(README, r"CI status \(([a-z/]+)\)", CI_STATUS, "CI status", "/")
        self.expect_set(TRIAGE, r"^CI_REMEDIATION: (.+)$", CI_REMEDIATION, "CI_REMEDIATION", "|")
        self.expect_set(TRIAGE, r"^MERGE_CONFLICT: (.+)$", MERGE_CONFLICT, "MERGE_CONFLICT", "|")
        for path in (TRIAGE_CI_REMEDIATION, PR_LOOP):
            self.expect_set(
                path,
                r"terminal (?:outcome \()?(`[a-z_]+` or (?:explicitly )?`[a-z_]+`)",
                SELECTED_TARGET_OUTCOMES,
                "selected-CI terminal outcome",
                " or ",
            )
        self.expect_set(VALIDATION, r"`evidence: ([a-z |]+)`", EVIDENCE_LEVELS, "evidence level", "|")
        self.expect_set(
            POSTING,
            r"((?:`Evidence: [a-z]+`(?:,? or |, ))+`Evidence: [a-z]+`)",
            EVIDENCE_LEVELS,
            "evidence level",
            ",",
            r"`Evidence: ([a-z]+)`",
        )

    # Vocabulary ------------------------------------------------------------

    def check_vocabulary(self) -> None:
        """Check that every snake_case term in code spans and text blocks is registered."""
        for path in self.docs:
            text = self.text(path)
            spans = [(m.start(1), m.group(1)) for m in CODE_SPAN_RE.finditer(text)]
            spans += [(m.start(1), m.group(1)) for m in TEXT_FENCE_RE.finditer(text)]
            for offset, span in spans:
                for match in SNAKE_RE.finditer(span):
                    term = match.group(0)
                    if term in VOCABULARY or term in EXTERNAL_TERMS:
                        continue
                    self.fail(
                        path,
                        self.line_of(text, offset + match.start()),
                        f"unregistered term {term!r}; fix the spelling or register it "
                        "in VOCABULARY (pr-loop term) or EXTERNAL_TERMS (GitHub term)",
                    )
        for term, owner in VOCABULARY.items():
            if not re.search(rf"\b{re.escape(term)}\b", self.text(owner)):
                self.fail(owner, 0, f"does not define registered term {term!r}")

    # Markers ---------------------------------------------------------------

    def check_markers(self) -> None:
        """Check that review markers are canonical and present where required."""
        for path in [*self.docs, REVIEW_WORKFLOW]:
            text = self.text(path)
            for match in MARKER_RE.finditer(text):
                if match.group(0) not in MARKERS:
                    self.fail(
                        path,
                        self.line_of(text, match.start()),
                        f"unknown review marker {match.group(0)!r}; canonical markers are {sorted(MARKERS)}",
                    )
        for marker, paths in MARKERS.items():
            for path in paths:
                if marker not in self.text(path):
                    self.fail(path, 0, f"missing review marker {marker!r}")

    def check_signatures(self) -> None:
        """Check that signature templates are present and their Signature sections match."""
        for signature, paths in SIGNATURES.items():
            canonical: bytes | None = None
            canonical_path = ""
            for path in paths:
                if signature not in self.text(path):
                    self.fail(path, 0, f"missing signature template {signature!r}")
                file = self.root / path
                if not file.is_file():
                    continue
                text = file.read_bytes()
                sections = list(
                    re.finditer(
                        rb"^## Signature[ \t]*(?:\r?\n|\Z).*?(?=^#{1,2}(?:[ \t]+|\r?$)|\Z)",
                        text,
                        re.MULTILINE | re.DOTALL,
                    )
                )
                if len(sections) != 1:
                    self.fail(path, 0, f"expected exactly one Signature section; found {len(sections)}")
                    continue
                section = sections[0].group(0)
                if canonical is None:
                    canonical, canonical_path = section, path
                elif section != canonical:
                    self.fail(path, 0, f"Signature section differs from {canonical_path}")

    # TLA+ model -----------------------------------------------------------

    def check_model(self) -> None:
        """Check the TLA+ model's config constants against the docs."""
        cfg = self.text(SPEC_CFG)
        section = re.search(r"^CONSTANTS\b(.*?)(?=^[A-Z]+\b|\Z)", cfg, re.MULTILINE | re.DOTALL)
        found = {
            m.group(1): (int(m.group(2)), self.line_of(cfg, section.start(1) + m.start()))
            for m in CFG_CONSTANT_RE.finditer(section.group(1) if section else "")
        }
        prose = {const.name: const.value for const in CONSTANTS}
        for name, prose_name in MODEL_CONSTANTS.items():
            if name not in found:
                self.fail(SPEC_CFG, 0, f"missing model constant {name} (prose: {prose_name})")
                continue
            value, line = found[name]
            if value != prose[prose_name]:
                self.fail(
                    SPEC_CFG,
                    line,
                    f"{name} = {value}; prose canonical value of {prose_name} is {prose[prose_name]}",
                )
        for name in sorted(set(found) - set(MODEL_CONSTANTS) - MODEL_ONLY_CONSTANTS):
            self.fail(
                SPEC_CFG,
                found[name][1],
                f"unmapped model constant {name}; map it to a prose bound in MODEL_CONSTANTS "
                "or declare it model-only in MODEL_ONLY_CONSTANTS",
            )

        # The raw module: self.text() strips "**", which would turn a
        # "(*****)" comment banner into an unterminated "(*)".
        self.text(SPEC_TLA)  # reports a missing file
        file = self.root / SPEC_TLA
        tla = file.read_text(encoding="utf-8") if file.is_file() else ""
        line, error = terminal_error(tla, STATUSES["pr-loop"])
        if error:
            self.fail(SPEC_TLA, line, error)

    # Agent skill links ------------------------------------------------------

    def check_agent_links(self) -> None:
        """Check the tracked .agents/skills entries, so no filesystem symlink support is needed."""

        def git(*args: str) -> str:
            return subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] -- fixed git arguments
                ["git", "-C", str(self.root), *args],  # ruff: ignore[start-process-with-partial-path] -- git on PATH
                check=True,
                capture_output=True,
                text=True,
            ).stdout

        entries: dict[str, tuple[str, str]] = {}
        skills: set[str] = set()
        index = git("ls-files", "-s", "-z", "--", AGENT_LINKS, ":(glob)skills/*/SKILL.md")
        for row in filter(None, index.split("\0")):
            mode, blob, _, path = row.split(maxsplit=3)
            if path.startswith("skills/"):
                skills.add(path.split("/")[1])
                continue
            name, *rest = path.removeprefix(f"{AGENT_LINKS}/").split("/")
            if rest:
                entries[name] = ("tree", "")
            else:
                entries[name] = (mode, git("cat-file", "blob", blob) if mode == SYMLINK_MODE else "")
        for error in link_errors(entries, skills):
            self.fail(AGENT_LINKS, 0, error)

    def run(self) -> int:
        """Run every check and report the result.

        Returns:
            0 when consistent, 1 when any check failed.
        """
        self.check_constants()
        self.check_statuses()
        self.check_enumerations()
        self.check_vocabulary()
        self.check_markers()
        self.check_signatures()
        self.check_model()
        self.check_agent_links()
        for error in self.errors:
            sys.stderr.write(f"consistency: {error}\n")
        if self.errors:
            sys.stderr.write(f"consistency: {len(self.errors)} problem(s) found\n")
            return 1
        sys.stdout.write(f"consistency: OK ({len(self.docs) + 3} files checked)\n")
        return 0


def main() -> int:
    """Check the repository that contains this script.

    Returns:
        The exit status of the checks.
    """
    if sys.argv[1:] == ["--self-test"]:
        return self_test()
    if sys.argv[1:]:
        sys.stderr.write("usage: check-consistency.py [--self-test]\n")
        return 2
    # .agents/skills/local-qa/scripts/check-consistency.py sits four levels below the repository root.
    return Checker(Path(__file__).resolve().parents[4]).run()


if __name__ == "__main__":
    sys.exit(main())
