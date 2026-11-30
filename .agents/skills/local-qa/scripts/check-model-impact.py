#!/usr/bin/env python3
"""Require a Model-Impact declaration when the prose spec or the TLA+ model changes.

spec/PrLoop.tla is a hand-written abstraction of the pr-loop prose. Nothing
mechanically ties the two together, so a one-sided edit keeps CI green while
the model silently stops describing the procedure. This check makes every PR
that touches either side state, in its description, whether the other side was
updated:

    Model-Impact: updated — <prose rule> ↔ <TLA+ action / property>
    Model-Impact: none — <concrete reason the other side is unaffected>

The description must contain exactly one such line outside code examples
(fenced or indented code blocks) and HTML comments.

Inputs:
    --base SHA --head SHA   compute changed files with `git diff base...head`
    --changed-files FILE    or read newline-separated paths from FILE ("-" = stdin)
    PR_BODY env var         the PR description (or --body-file FILE)
    --self-test             run the built-in regression fixtures and exit

Exit status: 0 when no watched path changed or a valid declaration is present,
1 when the declaration is missing, ambiguous, or malformed, 2 on usage errors.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
from fnmatch import fnmatchcase

PROSE_PATTERNS = (
    "README.md",
    "skills/pr-loop/SKILL.md",
    "skills/pr-review/*",
    "skills/pr-feedback-triage/*",
)
MODEL_PATTERNS = ("spec/*",)

HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
# Blockquote markers, each optionally followed by one space.
QUOTE_PREFIX_RE = re.compile(r"^(?:[ ]{0,3}>[ ]?)*")
# A fence opener at any indentation (list items may indent fences), also
# directly after one or more list markers ("- ```", "1. ~~~", "- 1. ```").
FENCE_OPEN_RE = re.compile(r"^[ \t]*(?:(?:[-*+]|[0-9]{1,9}[.)])[ \t]+)*(`{3,}|~{3,})")
# A closing fence carries no list marker: a list marker starts a new item,
# which may open another fence, so the code example is not over.
FENCE_CLOSE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})[ \t]*$")
# A declaration line: at most 3 spaces of indentation (4 make it code), an
# optional list marker, then the key.
DECL_LINE_RE = re.compile(r"^[ ]{0,3}(?:[-*+][ \t]+)?Model-Impact:[ \t]*(.*?)[ \t]*$")
# The kind and the separator are fixed first; the separator must not be
# followed by another "-", so "none --" cannot backtrack to "-" and accept
# the second "-" as its reason. The reason is checked separately.
DECL_RE = re.compile(r"^(updated|none)[ \t]*(—|–|--|-)(?!-)[ \t]*(.*?)[ \t]*$")
# A reason needs at least one letter or digit (any script); punctuation
# alone, such as a stray dash, is not an explanation.
REASON_RE = re.compile(r"\w")
MAPPING_RE = re.compile(r"^(.*\S)[ \t]*↔[ \t]*(\S.*)$")
ANGLE_RE = re.compile(r"<([^<>]*)>")
# The placeholders of the documented templates (this docstring, USAGE, and
# spec/README.md). Other <...> text, such as an autolink, is real content.
KNOWN_PLACEHOLDERS = {
    "prose rule",
    "tla+ action/property",
    "concrete reason the other side is unaffected",
}

USAGE = (
    "Add exactly one line to the PR description, outside code blocks:\n"
    "  Model-Impact: updated — <prose rule> ↔ <TLA+ action / property>\n"
    "  Model-Impact: none — <concrete reason the other side is unaffected>\n"
    "See spec/README.md for the prose/model correspondence table."
)


def matches(path: str, patterns: tuple[str, ...]) -> bool:
    # fnmatchcase's "*" also matches "/", so "spec/*" covers spec/**.
    return any(fnmatchcase(path, pattern) for pattern in patterns)


def prose_lines(body: str) -> list[str]:
    """Return the body lines that are not HTML comments or code examples.

    Fenced blocks are skipped at any indentation, including fences opened on
    a list item's marker line ("- ```"), and indented code blocks
    (4+ spaces or a tab, also inside blockquotes) are skipped line by line.
    Skipping more than CommonMark would is deliberate: a declaration is only
    accepted from plain body text.
    """
    text = HTML_COMMENT_RE.sub("", body.replace("\r\n", "\n").replace("\r", "\n"))
    lines: list[str] = []
    fence: str | None = None
    for raw in text.split("\n"):
        line = raw[QUOTE_PREFIX_RE.match(raw).end() :]
        if fence is not None:
            closer = FENCE_CLOSE_RE.match(line)
            if closer and closer.group(1)[0] == fence[0] and len(closer.group(1)) >= len(fence):
                fence = None
            continue
        opener = FENCE_OPEN_RE.match(line)
        if opener:
            fence = opener.group(1)
            continue
        if line.startswith(("    ", "\t")):
            continue
        lines.append(line)
    return lines


def declarations(body: str) -> list[str]:
    return [m.group(1) for line in prose_lines(body) if (m := DECL_LINE_RE.match(line))]


def normalize_placeholder(inner: str) -> str:
    return re.sub(r"\s*/\s*", "/", re.sub(r"\s+", " ", inner.strip().lower()))


def validate(value: str) -> str | None:
    """Return an error message for one declaration value, or None if valid."""
    decl = DECL_RE.match(value.replace("<->", "↔"))
    if not decl or not REASON_RE.search(decl.group(3)):
        return "expected 'updated — …' or 'none — …' followed by a non-empty explanation"
    kind, detail = decl.group(1), decl.group(3)
    for inner in ANGLE_RE.findall(detail):
        if normalize_placeholder(inner) in KNOWN_PLACEHOLDERS:
            return f"replace the template placeholder <{inner}> with real content"
    if kind == "updated" and not MAPPING_RE.match(detail):
        return "'updated' needs '<prose rule> ↔ <TLA+ action / property>'"
    return None


def changed_from_git(base: str, head: str, cwd: str | None = None) -> list[str]:
    # -z prints real paths, NUL-separated: without it Git C-quotes non-ASCII
    # names (core.quotePath) and they would not match the watched patterns.
    out = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", "-z", f"{base}...{head}"],
        check=True,
        capture_output=True,
        cwd=cwd,
    ).stdout
    return [p for p in out.decode("utf-8", "surrogateescape").split("\0") if p]


def read_text(path: str) -> str:
    if path == "-":
        return sys.stdin.read()
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def check(changed: list[str], body: str, out=sys.stdout, err=sys.stderr) -> int:
    prose = sorted(p for p in changed if matches(p, PROSE_PATTERNS))
    model = sorted(p for p in changed if matches(p, MODEL_PATTERNS))
    if not prose and not model:
        print("model-impact: OK (no watched prose or model path changed)", file=out)
        return 0

    print("model-impact: watched paths changed:", file=out)
    for path in prose:
        print(f"  prose: {path}", file=out)
    for path in model:
        print(f"  model: {path}", file=out)

    values = declarations(body)
    if not values:
        error = "no 'Model-Impact:' line in the PR description outside code blocks and comments"
    elif len(values) > 1:
        listed = "; ".join(f"'Model-Impact: {v}'" for v in values)
        error = f"found {len(values)} 'Model-Impact:' lines ({listed}); keep exactly one"
    else:
        error = validate(values[0])
        if error:
            error = f"'Model-Impact: {values[0]}': {error}"
    if error:
        print(f"model-impact: {error}", file=err)
        print(USAGE, file=err)
        return 1
    print(f"model-impact: OK (Model-Impact: {values[0]})", file=out)
    return 0


# Regression fixtures: (name, body, expected exit status) for a change that
# touches a watched path.
VALID_UPDATED = "Model-Impact: updated — Step 5 reconcile ↔ Reconcile"
VALID_NONE = "Model-Impact: none — typo fix only"
TEMPLATE_UPDATED = "Model-Impact: updated — <prose rule> ↔ <TLA+ action / property>"
FIXTURES: tuple[tuple[str, str, int], ...] = (
    ("valid updated", f"Summary\n\n{VALID_UPDATED}\n", 0),
    ("valid updated, ASCII arrow and dash", "Model-Impact: updated -- step 5 <-> Reconcile", 0),
    ("valid none", f"{VALID_NONE}\n", 0),
    ("valid short Japanese reason", "Model-Impact: none — 誤字のみ修正", 0),
    ("valid autolink in reason", "Model-Impact: none — wording only, see <https://example.com/x>", 0),
    ("valid list item", f"- {VALID_UPDATED}", 0),
    ("valid blockquote", f"> {VALID_NONE}", 0),
    ("valid beside a fenced example", f"```text\nModel-Impact: none — example\n```\n\n{VALID_UPDATED}", 0),
    ("valid short ASCII reason", "Model-Impact: none -- typo", 0),
    ("valid short reason after one dash", "Model-Impact: none - typo", 0),
    ("valid one-word Japanese reason", "Model-Impact: none — 誤字", 0),
    (
        "valid after a list-item fence example",
        f"- ```text\n  {TEMPLATE_UPDATED}\n  ```\n\n{VALID_NONE}\n",
        0,
    ),
    (
        "valid after an ordered-list tilde fence example",
        f"1. ~~~\n   {TEMPLATE_UPDATED}\n   ~~~\n\n{VALID_NONE}\n",
        0,
    ),
    ("missing", "Summary only", 1),
    ("malformed kind", "Model-Impact: maybe — something", 1),
    ("empty reason", "Model-Impact: none —", 1),
    ("empty reason after ASCII double dash", "Model-Impact: none --", 1),
    ("empty reason after ASCII double dash, trailing space", "Model-Impact: none -- ", 1),
    ("empty reason after one dash", "Model-Impact: none -", 1),
    ("triple dash only", "Model-Impact: none ---", 1),
    ("dash as the only reason", "Model-Impact: none — -", 1),
    ("empty updated after ASCII double dash", "Model-Impact: updated --", 1),
    ("updated without mapping", "Model-Impact: updated — Reconcile", 1),
    ("template placeholder", "Model-Impact: updated — <prose rule> ↔ <TLA+ action / property>", 1),
    ("template placeholder spacing", "Model-Impact: none — <Concrete  reason the other side is unaffected>", 1),
    ("HTML comment only", f"<!-- {VALID_NONE} -->", 1),
    ("fenced block only", f"```\n{VALID_NONE}\n```", 1),
    ("tilde fence only", f"~~~~\n{VALID_NONE}\n~~~~", 1),
    ("2-space indented fence only", f"Example:\n\n  ```text\n  {VALID_NONE}\n  ```\n", 1),
    ("fence in list item only", f"- example\n\n      ```\n      {VALID_NONE}\n      ```\n", 1),
    ("fence on a list marker line only", f"- ```text\n  {VALID_NONE}\n  ```\n", 1),
    ("fence on a nested list marker line only", f"- 1. ```\n     {VALID_NONE}\n     ```\n", 1),
    ("fence on a quoted list marker line only", f"> - ```\n>   {VALID_NONE}\n>   ```\n", 1),
    ("4-space indented code only", f"Example:\n\n    {VALID_NONE}\n", 1),
    ("tab indented code only", f"Example:\n\n\t{VALID_NONE}\n", 1),
    ("indented code in blockquote only", f">     {VALID_NONE}", 1),
    ("unterminated fence hides the rest", f"```\n\n{VALID_NONE}\n", 1),
    ("updated and none together", f"{VALID_UPDATED}\n{VALID_NONE}\n", 1),
    ("two updated lines", f"{VALID_UPDATED}\n{VALID_UPDATED}\n", 1),
    ("valid plus malformed", f"{VALID_UPDATED}\nModel-Impact: later\n", 1),
)
WATCHED_PATHS = (
    "README.md",
    "skills/pr-loop/SKILL.md",
    "skills/pr-review/references/x.md",
    "skills/pr-feedback-triage/SKILL.md",
    "spec/PrLoop.tla",
    "spec/日本語.md",
    "spec/with space.md",
)
UNWATCHED_PATHS = ("skills/issue-to-pr/SKILL.md", "spec.md", "docs/README.md")


def self_test() -> int:
    failures: list[str] = []
    sink = open(os.devnull, "w", encoding="utf-8")

    def expect(name: str, changed: list[str], body: str, expected: int) -> None:
        got = check(changed, body, out=sink, err=sink)
        if got != expected:
            failures.append(f"{name}: exit {got}, expected {expected}")

    for name, body, expected in FIXTURES:
        expect(name, ["spec/PrLoop.tla"], body, expected)
    for path in WATCHED_PATHS:
        expect(f"watched {path}", [path], "", 1)
    for path in UNWATCHED_PATHS:
        expect(f"unwatched {path}", [path], "", 0)

    # Real git output: non-ASCII and space-containing paths must not be
    # C-quoted, and a rename must report its watched source path.
    with tempfile.TemporaryDirectory() as repo:
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]

        def run(*args: str) -> str:
            return subprocess.run(
                [*git, *args], cwd=repo, check=True, capture_output=True, text=True
            ).stdout.strip()

        run("init", "-q")
        os.makedirs(os.path.join(repo, "spec"))
        os.makedirs(os.path.join(repo, "docs"))
        with open(os.path.join(repo, "spec", "old.md"), "w", encoding="utf-8") as handle:
            handle.write("model notes\n" * 20)
        run("add", "-A")
        run("commit", "-q", "-m", "base")
        base = run("rev-parse", "HEAD")
        for name in ("日本語.md", "with space.md"):
            with open(os.path.join(repo, "spec", name), "w", encoding="utf-8") as handle:
                handle.write("x\n")
        run("mv", "spec/old.md", "docs/old.md")
        run("add", "-A")
        run("commit", "-q", "-m", "head")
        head = run("rev-parse", "HEAD")
        changed = changed_from_git(base, head, cwd=repo)
        for path in ("spec/日本語.md", "spec/with space.md", "spec/old.md"):
            if path not in changed:
                failures.append(f"git diff: {path!r} missing from {changed!r}")
        expect("git paths need a declaration", changed, "", 1)

    sink.close()
    for failure in failures:
        print(f"model-impact self-test: FAIL {failure}", file=sys.stderr)
    if failures:
        return 1
    total = len(FIXTURES) + len(WATCHED_PATHS) + len(UNWATCHED_PATHS) + 1
    print(f"model-impact self-test: OK ({total} cases)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--base")
    parser.add_argument("--head")
    parser.add_argument("--changed-files")
    parser.add_argument("--body-file")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    sys.stdout.reconfigure(line_buffering=True)

    if args.self_test:
        return self_test()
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
