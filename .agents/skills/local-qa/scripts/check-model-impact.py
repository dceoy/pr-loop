#!/usr/bin/env python3
"""Require a Model-Impact declaration when the prose spec or the TLA+ model changes.

spec/PrLoop.tla is a hand-written abstraction of the pr-loop prose. Nothing
mechanically ties the two together, so a one-sided edit keeps CI green while
the model silently stops describing the procedure. This check makes every PR
that touches either side state, in its description, whether the other side was
updated:

    Model-Impact: updated — <prose rule> ↔ <TLA+ action / property>
    Model-Impact: none — <concrete reason the other side is unaffected>

Inputs:
    --base SHA --head SHA   compute changed files with `git diff base...head`
    --changed-files FILE    or read newline-separated paths from FILE ("-" = stdin)
    PR_BODY env var         the PR description (or --body-file FILE)

Exit status: 0 when no watched path changed or a valid declaration is present,
1 when the declaration is missing or malformed, 2 on usage errors.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from fnmatch import fnmatchcase

PROSE_PATTERNS = (
    "README.md",
    "skills/pr-loop/SKILL.md",
    "skills/pr-review/*",
    "skills/pr-feedback-triage/*",
)
MODEL_PATTERNS = ("spec/*",)

LINE_RE = re.compile(r"^[ \t>*-]*Model-Impact:[ \t]*(.*?)[ \t]*$", re.M)
DECL_RE = re.compile(r"^(updated|none)[ \t]*(?:—|–|--|-)[ \t]*(.+)$")
MAPPING_RE = re.compile(r"^(.*\S)[ \t]*(?:↔|<->)[ \t]*(\S.*)$")
PLACEHOLDER_RE = re.compile(r"<[^<>]*>")
HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
FENCE_RE = re.compile(r"^(`{3,}|~{3,}).*?^\1[ \t]*$", re.M | re.S)
MIN_REASON_CHARS = 10

USAGE = (
    "Add one line to the PR description:\n"
    "  Model-Impact: updated — <prose rule> ↔ <TLA+ action / property>\n"
    "  Model-Impact: none — <concrete reason the other side is unaffected>\n"
    "See spec/README.md for the prose/model correspondence table."
)


def matches(path: str, patterns: tuple[str, ...]) -> bool:
    # fnmatchcase's "*" also matches "/", so "spec/*" covers spec/**.
    return any(fnmatchcase(path, pattern) for pattern in patterns)


def strip_non_prose(body: str) -> str:
    """Drop HTML comments and fenced code blocks (template examples)."""
    return FENCE_RE.sub("", HTML_COMMENT_RE.sub("", body.replace("\r\n", "\n")))


def validate(value: str) -> str | None:
    """Return an error message for one declaration value, or None if valid."""
    decl = DECL_RE.match(value)
    if not decl:
        return "expected 'updated — …' or 'none — …'"
    kind, detail = decl.group(1), decl.group(2).strip().replace("<->", "↔")
    if PLACEHOLDER_RE.search(detail):
        return "replace the <placeholder> with real content"
    if kind == "updated":
        mapping = MAPPING_RE.match(detail)
        if not mapping:
            return "'updated' needs '<prose rule> ↔ <TLA+ action / property>'"
        return None
    if len(detail) < MIN_REASON_CHARS:
        return f"'none' needs a concrete reason (at least {MIN_REASON_CHARS} characters)"
    return None


def changed_from_git(base: str, head: str) -> list[str]:
    out = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", f"{base}...{head}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [line for line in out.splitlines() if line]


def read_text(path: str) -> str:
    if path == "-":
        return sys.stdin.read()
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def check(changed: list[str], body: str) -> int:
    prose = sorted(p for p in changed if matches(p, PROSE_PATTERNS))
    model = sorted(p for p in changed if matches(p, MODEL_PATTERNS))
    if not prose and not model:
        print("model-impact: OK (no watched prose or model path changed)")
        return 0

    print("model-impact: watched paths changed:")
    for path in prose:
        print(f"  prose: {path}")
    for path in model:
        print(f"  model: {path}")

    values = LINE_RE.findall(strip_non_prose(body))
    errors = [f"'Model-Impact: {v}': {e}" for v in values if (e := validate(v))]
    if not values:
        errors.append("no 'Model-Impact:' line in the PR description")
    if errors:
        for error in errors:
            print(f"model-impact: {error}", file=sys.stderr)
        print(USAGE, file=sys.stderr)
        return 1
    for value in values:
        print(f"model-impact: OK (Model-Impact: {value})")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--base")
    parser.add_argument("--head")
    parser.add_argument("--changed-files")
    parser.add_argument("--body-file")
    args = parser.parse_args()
    sys.stdout.reconfigure(line_buffering=True)

    if args.changed_files:
        changed = [p.strip() for p in read_text(args.changed_files).splitlines() if p.strip()]
    elif args.base and args.head:
        changed = changed_from_git(args.base, args.head)
    else:
        parser.error("pass --changed-files, or both --base and --head")
    body = read_text(args.body_file) if args.body_file else os.environ.get("PR_BODY", "")
    return check(changed, body)


if __name__ == "__main__":
    sys.exit(main())
