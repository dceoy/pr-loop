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
(fenced or indented code blocks) and HTML comments. A fence opened inside a
list item or blockquote ends with that container, as in CommonMark. A thematic
break ("* * *") is not read as a list marker. An HTML comment that is not
closed hides the rest of its block (at the top level, the rest of the body);
"<!--" inside code is plain text. Code spans may span lines of a paragraph.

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

COMMENT_OPEN = "<!--"
COMMENT_CLOSE = "-->"
# The two comments that close inside their own opener.
SHORT_COMMENTS = ("<!-->", "<!--->")
BACKTICKS_RE = re.compile(r"`+")
ASCII_PUNCTUATION = frozenset("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")
# Container markers, matched against a line whose tabs are expanded: one
# blockquote marker (with its optional space), or one list-item marker
# followed by a space or the end of the line.
QUOTE_MARKER_RE = re.compile(r"[ ]{0,3}>[ ]?")
LIST_MARKER_RE = re.compile(r"[ ]{0,3}(?:[-*+]|([0-9]{1,9})[.)])(?=[ ]|$)")
# A setext heading underline, which ends the paragraph above it.
SETEXT_UNDERLINE_RE = re.compile(r"[ ]{0,3}(?:=+|-+)[ \t]*$")
# A thematic break takes precedence over a list item ("* * *", "- - -").
THEMATIC_BREAK_RE = re.compile(r"[ ]{0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")
# An HTML block that starts with a comment (CommonMark HTML block type 2).
HTML_COMMENT_BLOCK_RE = re.compile(r"[ ]{0,3}<!--")
# Fences, matched against the rest of a line after its containers.
# A backtick fence's info string cannot contain a backtick ("```a```" is a
# code span in a paragraph).
FENCE_OPEN_RE = re.compile(r"[ ]{0,3}(`{3,}(?!.*`)|~{3,})")
FENCE_CLOSE_RE = re.compile(r"[ ]{0,3}(`{3,}|~{3,})[ ]*$")
# A declaration line: at most 3 spaces of indentation (4 make it code), an
# optional list marker, then the key.
DECL_LINE_RE = re.compile(r"^[ ]{0,3}(?:[-*+][ \t]+)?Model-Impact:[ \t]*(.*?)[ \t]*$")
# The kind and the separator are fixed first; the separator must not be
# followed by another "-", so "none --" cannot backtrack to "-" and accept
# the second "-" as its reason. The reason is checked separately.
DECL_RE = re.compile(r"^(updated|none)[ \t]*(—|–|--|-)(?!-)[ \t]*(.*?)[ \t]*$")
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


# A container is ("quote", 0) or ("item", content indent of a list item).
Container = tuple[str, int]


def continue_container(line: str, container: Container) -> str | None:
    """Return the rest of the line inside an open container, or None."""
    kind, indent = container
    if kind == "quote":
        marker = QUOTE_MARKER_RE.match(line)
        return line[marker.end() :] if marker else None
    if not line.strip():
        return ""
    if len(line) - len(line.lstrip(" ")) >= indent:
        return line[indent:]
    return None


def open_container(line: str, interrupt: bool = False) -> tuple[Container, str] | None:
    """Return a container started at the beginning of the line and its rest.

    With `interrupt`, the line would otherwise continue a paragraph, which
    an empty list item or an ordered one not starting at 1 cannot interrupt.
    """
    marker = QUOTE_MARKER_RE.match(line)
    if marker:
        return ("quote", 0), line[marker.end() :]
    if THEMATIC_BREAK_RE.match(line):
        return None
    marker = LIST_MARKER_RE.match(line)
    if not marker:
        return None
    end = marker.end()
    after = line[end:]
    if interrupt and (not after.strip() or (marker.group(1) is not None and int(marker.group(1)) != 1)):
        return None
    spaces = len(after) - len(after.lstrip(" "))
    if not after.strip():
        return ("item", end + 1), ""
    if spaces > 4:
        # The item's content is indented code; its indent is marker + 1.
        return ("item", end + 1), line[end + 1 :]
    return ("item", end + spaces), line[end + spaces :]


def starts_block(rest: str) -> bool:
    return (
        open_container(rest) is not None
        or FENCE_OPEN_RE.match(rest) is not None
        or THEMATIC_BREAK_RE.match(rest) is not None
        or HTML_COMMENT_BLOCK_RE.match(rest) is not None
    )


def scan_inline(line: str, span: str | None) -> tuple[str | None, str | None]:
    """Scan one paragraph line for inline HTML comments and code spans.

    `span` is the closer of a comment ("-->") or code span (its backtick run)
    left open by an earlier line of the same paragraph. Return the visible
    text, or None when the line starts inside a span (so it cannot be a
    declaration), and the closer still open at the end of the line. A closed
    comment is removed and a closed code span is kept as text; an open span
    hides the rest of the line. Backslash escapes are honored outside code.
    """
    out: list[str] = []
    starts_hidden = span is not None
    i = 0
    while i < len(line):
        if span == COMMENT_CLOSE:
            close = line.find(COMMENT_CLOSE, i)
            if close < 0:
                break
            i, span = close + len(COMMENT_CLOSE), None
            continue
        if span is not None:
            start = i
            for run in BACKTICKS_RE.finditer(line, i):
                if len(run.group()) == len(span):
                    i, span = run.end(), None
                    break
            else:
                break
            if not starts_hidden:
                out.append(line[start:i])
            continue
        char = line[i]
        if char == "\\" and i + 1 < len(line) and line[i + 1] in ASCII_PUNCTUATION:
            out.append(line[i : i + 2])
            i += 2
        elif line.startswith(COMMENT_OPEN, i):
            short = next((c for c in SHORT_COMMENTS if line.startswith(c, i)), None)
            if short:
                i += len(short)
            else:
                i, span = i + len(COMMENT_OPEN), COMMENT_CLOSE
        elif char == "`":
            run = BACKTICKS_RE.match(line, i)
            assert run is not None
            out.append(run.group())
            i, span = run.end(), run.group()
        else:
            out.append(char)
            i += 1
    if starts_hidden:
        return None, span
    text = "".join(out)
    if span is not None and span != COMMENT_CLOSE:
        # An unclosed code span's opener is the last text kept: drop it.
        text = text[: -len(span)]
    return text, span


def prose_lines(body: str) -> list[str]:
    """Return the body lines that are not HTML comments or code examples.

    Blockquotes and list items are tracked as CommonMark containers. A fence
    belongs to the containers open on its opening line: only a line that
    continues all of them (the same blockquote depth, and at least the list
    item's content indent) stays in the code example, and only such a line
    may close it. Any other line ends the containers and so the fence, as in
    CommonMark, where fenced code has no lazy continuation; a fence that is
    not inside a container runs to the end of the body. Indented code (4+
    columns past the containers) is skipped line by line, even where
    CommonMark would read it as a paragraph continuation: a declaration is
    only accepted from plain body text. A thematic break is checked before a
    list marker, as CommonMark gives it precedence.

    HTML comments are recognized only outside code, so "<!--" in a code
    example stays text. A line that starts with "<!--" opens an HTML block
    that, like a fence, belongs to its containers and ends after a line
    containing "-->"; the whole block is hidden. Inside a paragraph, an
    inline comment or a code span may continue onto later lines (scan_inline);
    a line that starts inside one is not body text. A span still open when its
    paragraph ends hides nothing more, as CommonMark then reads its opener as
    text; an open HTML block hides the rest of its containers, up to the end
    of the body.
    """
    text = body.replace("\r\n", "\n").replace("\r", "\n")
    lines: list[str] = []
    containers: list[Container] = []
    fence: str | None = None
    html_block = False
    paragraph = False
    inline: str | None = None
    # The index of a list item opened empty on the previous line.
    empty_item: int | None = None

    def paragraph_text(line: str) -> str | None:
        nonlocal inline
        visible, inline = scan_inline(line, inline)
        return visible

    for raw in text.split("\n"):
        rest = raw.expandtabs(4)
        matched = 0
        for index, container in enumerate(containers):
            inner = continue_container(rest, container)
            if inner is None or (index == empty_item and not inner.strip()):
                # A list item may start with at most one blank line: an empty
                # item followed by a blank line ends.
                break
            rest = inner
            matched += 1
        if fence is not None or html_block:
            if matched == len(containers):
                if fence is not None:
                    closer = FENCE_CLOSE_RE.match(rest)
                    if closer and closer.group(1)[0] == fence[0] and len(closer.group(1)) >= len(fence):
                        fence = None
                elif COMMENT_CLOSE in rest:
                    html_block = False
                continue
            # The block's container ended, which closes the block too.
            fence = None
            html_block = False
            paragraph, inline = False, None
        elif paragraph and matched == len(containers) and SETEXT_UNDERLINE_RE.match(rest):
            # The paragraph becomes a heading and ends.
            paragraph, inline = False, None
            continue
        elif matched < len(containers) and paragraph and rest.strip() and not starts_block(rest):
            # A lazy paragraph continuation line: the containers stay open.
            visible = paragraph_text(rest)
            if visible is not None and not rest.startswith("    "):
                lines.append(visible)
            continue
        # Only a line that would continue the paragraph itself interrupts it.
        interrupt = paragraph and matched == len(containers)
        del containers[matched:]
        empty_item = None
        while (opened := open_container(rest, interrupt=interrupt)) is not None:
            interrupt = False
            container, rest = opened
            containers.append(container)
            if container[0] == "item" and not rest.strip():
                empty_item = len(containers) - 1
            paragraph, inline = False, None
        if not rest.strip() or THEMATIC_BREAK_RE.match(rest):
            paragraph, inline = False, None
            continue
        opener = FENCE_OPEN_RE.match(rest)
        if opener:
            fence = opener.group(1)
            paragraph, inline = False, None
            continue
        if HTML_COMMENT_BLOCK_RE.match(rest):
            # CommonMark ends the block on any line containing "-->",
            # including its first line ("<!-->" counts).
            html_block = COMMENT_CLOSE not in rest
            paragraph, inline = False, None
            continue
        if rest.startswith("    ") and not paragraph:
            continue
        visible = paragraph_text(rest)
        if visible is not None and not rest.startswith("    "):
            lines.append(visible)
        paragraph = True
    return lines


def declarations(body: str) -> list[str]:
    return [m.group(1) for line in prose_lines(body) if (m := DECL_LINE_RE.match(line))]


def normalize_placeholder(inner: str) -> str:
    return re.sub(r"\s*/\s*", "/", re.sub(r"\s+", " ", inner.strip().lower()))


def has_explanation(reason: str) -> bool:
    # At least one letter or digit in any script. Not \w, which also matches
    # "_": punctuation alone ("-", "___") is not an explanation.
    return any(char.isalnum() for char in reason)


def validate(value: str) -> str | None:
    """Return an error message for one declaration value, or None if valid."""
    decl = DECL_RE.match(value.replace("<->", "↔"))
    if not decl or not has_explanation(decl.group(3)):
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
    # A list item or blockquote that ends closes the fence opened inside it.
    (
        "valid after a list item whose fence the item's end closes",
        "- ```text\n  example\nModel-Impact: none -- reason after the list\n",
        0,
    ),
    (
        "valid after a blank line ends a list-item fence's item",
        "- ```text\n  example\n\nModel-Impact: none -- reason after the list\n",
        0,
    ),
    (
        "valid after a list item whose continuation fence the item's end closes",
        "- item\n\n  ```\n  example\nModel-Impact: none -- reason after the list\n",
        0,
    ),
    (
        "valid after a blockquote whose fence the quote's end closes",
        "> ```\n> example\n\nModel-Impact: none -- reason after the quote\n",
        0,
    ),
    (
        "valid after a nested list item ends its fence",
        "- outer\n  - ```\n    example\n  Model-Impact: none -- reason in the outer item\n",
        0,
    ),
    (
        "valid in a list item after a thematic break",
        "- item\n\n  * * *\n\n  Model-Impact: none -- reason in the item\n",
        0,
    ),
    ("valid after a top-level thematic break", f"Summary\n\n* * *\n\n{VALID_NONE}\n", 0),
    # "<!--" inside code is text: it opens no comment that would hide later lines.
    ("valid after a fence containing an open comment", f"```\n<!--\n```\n\n{VALID_NONE}\n", 0),
    ("valid after indented code containing an open comment", f"Example:\n\n    <!--\n\n{VALID_NONE}\n", 0),
    ("valid after a closed multi-line comment", f"<!--\nModel-Impact: none -- hidden\n-->\n\n{VALID_NONE}\n", 0),
    ("valid after a one-line comment", f"<!-- note -->\n{VALID_NONE}\n", 0),
    ("valid after a short comment", f"<!-->\n{VALID_NONE}\n", 0),
    ("valid with a trailing inline comment", "Model-Impact: none -- typo fix <!-- detail -->", 0),
    ("valid after a quoted comment the quote's end closes", f"> <!-- note\n\n{VALID_NONE}\n", 0),
    (
        "valid after an inline comment closed in the paragraph",
        f"Summary <!-- a\nb -->\n\n{VALID_NONE}\n",
        0,
    ),
    ("valid with a code span in the reason", "Model-Impact: none -- renames `foo` only", 0),
    ("valid after a backtick left open in an earlier paragraph", f"a ` b\n\n{VALID_NONE}\n", 0),
    ("valid after a closed multi-line code span", f"Summary `a\nb`\n\n{VALID_NONE}\n", 0),
    ("valid in a list item that starts empty", "-\n  Model-Impact: none -- reason in the item\n", 0),
    # A setext underline ends the paragraph, so an empty item may follow it.
    (
        "valid in a nested item of an empty item after a setext heading",
        "Title\n===\n1.\n    1. Model-Impact: none -- reason in the item\n",
        0,
    ),
    ("valid digits-only reason", "Model-Impact: none — 123", 0),
    ("valid lazy blockquote continuation", f"> Summary\n{VALID_NONE}\n", 0),
    ("missing", "Summary only", 1),
    ("malformed kind", "Model-Impact: maybe — something", 1),
    ("empty reason", "Model-Impact: none —", 1),
    ("empty reason after ASCII double dash", "Model-Impact: none --", 1),
    ("empty reason after ASCII double dash, trailing space", "Model-Impact: none -- ", 1),
    ("empty reason after one dash", "Model-Impact: none -", 1),
    ("triple dash only", "Model-Impact: none ---", 1),
    ("dash as the only reason", "Model-Impact: none — -", 1),
    ("underscores as the only reason", "Model-Impact: none -- ___", 1),
    ("punctuation as the only reason", "Model-Impact: none — _-_・。", 1),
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
    # Inside a container's fence, a quote marker or extra indentation is code
    # content: it neither closes the fence nor exposes the next line.
    (
        "quoted fence-like line inside a list-item fence only",
        "- ```text\n  > ```\n  Model-Impact: none -- example\n  ```\n",
        1,
    ),
    (
        "nested quote fence-like line inside a quoted fence only",
        "> ```\n> > ```\n> Model-Impact: none -- example\n> ```\n",
        1,
    ),
    (
        "fence in a list item's continuation only",
        f"- item\n\n  ```\n  {VALID_NONE}\n  ```\n",
        1,
    ),
    (
        "fence in a quoted list item only",
        f"> - item\n>\n>   ```\n>   {VALID_NONE}\n>   ```\n",
        1,
    ),
    # A thematic break is not a nested list marker: a fence after it stays in
    # the real list item, so its content is code.
    (
        "fence after a thematic break in a list item only",
        "- item\n\n  * * *\n\n    ```text\n  Model-Impact: none -- example\n    ```\n",
        1,
    ),
    (
        "fence after a dash thematic break in a list item only",
        "- item\n\n  - - -\n\n    ```text\n  Model-Impact: none -- example\n    ```\n",
        1,
    ),
    # An HTML comment hides its lines until "-->" or the end of the body.
    ("unterminated HTML comment only", "<!-- note\nModel-Impact: none -- example\n", 1),
    ("unterminated indented HTML comment only", "   <!--\n\nModel-Impact: none -- example\n", 1),
    ("unterminated quoted HTML comment only", "> <!-- note\n> Model-Impact: none -- example\n", 1),
    ("multi-line HTML comment only", f"<!--\nnote\n{VALID_NONE}\n-->\n", 1),
    (
        "inline comment left open hides its paragraph (stricter than CommonMark)",
        "Summary <!-- note\nModel-Impact: none -- example\n",
        1,
    ),
    (
        "comment reopened mid-line hides its paragraph (stricter than CommonMark)",
        "Summary <!-- a --> b <!-- c\nModel-Impact: none -- example\n",
        1,
    ),
    # Other CommonMark block and inline rules that decide what is code.
    ("multi-line code span only", "Summary ```\nModel-Impact: none -- example```\n", 1),
    ("multi-line code span on an indented line only", "Summary\n    ``x\nModel-Impact: none -- example``\n", 1),
    ("fence after an empty list item and a blank line only", "-\n\n  ```\nModel-Impact: none -- example\n", 1),
    ("indented code after an empty list item and a blank line only", "-\n\n    Model-Impact: none -- example\n", 1),
    ("fence after a backtick line that is a code span only", "```a```\n```\nModel-Impact: none -- example\n", 1),
    ("indented code after a setext heading only", "Title\n-\n    Model-Impact: none -- example\n", 1),
    ("empty ordered item cannot interrupt a paragraph only", "Summary\n1.\n    1. Model-Impact: none -- example\n", 1),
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
