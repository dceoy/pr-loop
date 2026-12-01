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
break ("* * *") is not read as a list marker, and an ATX heading ("# x") ends
the paragraph above it. HTML blocks are found first, as CommonMark types 1-7
(a lone complete tag such as <span> starts type 7, which cannot interrupt a
paragraph). HTML comments are tracked as in the rendered HTML: a
comment opened in raw HTML (an HTML block, including one reopened after "-->"
on the same line) stays open, across blocks and containers, until a raw "-->"
(in an HTML block or a closed inline comment), and hides everything until then
(if never, the rest of the body). Inside a paragraph, an inline comment or a
code span may span lines, but only if it is closed in the same paragraph;
otherwise its opener is plain text, as in CommonMark. "<!--" and "-->" in code
or paragraph text are plain text.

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
# The block-level tags of CommonMark HTML block type 6, such as <details>.
HTML_BLOCK_TAGS = (
    "address|article|aside|base|basefont|blockquote|body|caption|center|col|colgroup|dd|details|dialog|dir"
    "|div|dl|dt|fieldset|figcaption|figure|footer|form|frame|frameset|h[1-6]|head|header|hr|html|iframe"
    "|legend|li|link|main|menu|menuitem|nav|noframes|ol|optgroup|option|p|param|search|section|summary"
    "|table|tbody|td|tfoot|th|thead|title|tr|track|ul"
)
# Raw HTML tags, as CommonMark scans them (an attribute value may not hold a
# line break here, as these are matched within one line).
TAG_ATTRIBUTE = (
    r"""[ \t]+[A-Za-z_:][A-Za-z0-9:._-]*"""
    r"""(?:[ \t]*=[ \t]*(?:[^ \t"'=<>`]+|'[^']*'|"[^"]*"))?"""
)
OPEN_TAG = rf"<[A-Za-z][A-Za-z0-9-]*(?:{TAG_ATTRIBUTE})*[ \t]*/?>"
CLOSE_TAG = r"</[A-Za-z][A-Za-z0-9-]*[ \t]*>"
# An HTML block ends on the first line matching its end pattern (types 1-5),
# or before a blank line (types 6 and 7, BLANK_LINE_END), or with its
# containers. Its lines are raw HTML.
BLANK_LINE_END = re.compile(r"(?!)")
HTML_BLOCK_STARTS: tuple[tuple[re.Pattern[str], re.Pattern[str]], ...] = (
    (
        re.compile(r"[ ]{0,3}<(?:script|pre|style|textarea)(?:[ \t>]|$)", re.IGNORECASE),
        re.compile(r"</(?:script|pre|style|textarea)>", re.IGNORECASE),
    ),
    (re.compile(r"[ ]{0,3}<!--"), re.compile(r"-->")),
    (re.compile(r"[ ]{0,3}<\?"), re.compile(r"\?>")),
    (re.compile(r"[ ]{0,3}<![A-Za-z]"), re.compile(r">")),
    (re.compile(r"[ ]{0,3}<!\[CDATA\["), re.compile(r"\]\]>")),
    (re.compile(rf"[ ]{{0,3}}</?(?:{HTML_BLOCK_TAGS})(?:[ \t>]|/>|$)", re.IGNORECASE), BLANK_LINE_END),
)
# Type 7: a line holding only one complete open or closing tag of any other
# name, such as <span>. Unlike types 1-6, it cannot interrupt a paragraph.
HTML_BLOCK_TYPE7_RE = re.compile(rf"[ ]{{0,3}}(?:{OPEN_TAG}|{CLOSE_TAG})[ \t]*$")
# An ATX heading: a one-line block that also ends the paragraph above it.
ATX_HEADING_RE = re.compile(r"[ ]{0,3}#{1,6}(?:[ \t]|$)")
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


def html_block_start(rest: str, in_paragraph: bool) -> re.Pattern[str] | None:
    """Return the end pattern of an HTML block the line starts, or None.

    `in_paragraph` says the line would otherwise continue a paragraph, which
    a type 7 block (a lone complete tag such as <span>) cannot interrupt.
    """
    for start, end in HTML_BLOCK_STARTS:
        if start.match(rest):
            return end
    if not in_paragraph and HTML_BLOCK_TYPE7_RE.match(rest):
        return BLANK_LINE_END
    return None


def starts_block(rest: str) -> bool:
    """Whether a line ends a lazy paragraph continuation (types 1-6 do, 7 not)."""
    return (
        open_container(rest) is not None
        or FENCE_OPEN_RE.match(rest) is not None
        or THEMATIC_BREAK_RE.match(rest) is not None
        or html_block_start(rest, in_paragraph=True) is not None
        or ATX_HEADING_RE.match(rest) is not None
    )


def scan_raw_html(line: str, comment: bool, joined: bool) -> tuple[str | None, bool, bool]:
    """Scan one line of raw HTML for comments, as a browser does.

    `comment` says whether a comment is open where the line starts, and
    `joined` whether that comment opened after visible text on its line. The
    whole line is scanned, so a comment closed by "-->" may be followed by
    another "<!--" that stays open onto the next lines. Return the text of the
    line outside comments, the comment state at its end, and the new `joined`.
    The text is None when no new line starts here: the whole line is inside a
    comment, or the comment it closes had visible text before it, which the
    text after "-->" continues (the comment's line breaks are removed with it).
    """
    out: list[str] = []
    hidden = comment
    i = 0
    while True:
        if comment:
            close = line.find(COMMENT_CLOSE, i)
            if close < 0:
                break
            i, comment = close + len(COMMENT_CLOSE), False
            hidden = hidden and joined
            continue
        start = line.find(COMMENT_OPEN, i)
        if start < 0:
            out.append(line[i:])
            break
        out.append(line[i:start])
        short = next((c for c in SHORT_COMMENTS if line.startswith(c, start)), None)
        if short:
            i = start + len(short)
        else:
            i, comment = start + len(COMMENT_OPEN), True
            joined = hidden or bool("".join(out).strip())
    return (None if hidden else "".join(out)), comment, joined


def paragraph_lines(parts: list[tuple[str, bool]], comment: bool, joined: bool = False) -> tuple[list[str], bool]:
    """Resolve the inline comments and code spans of one whole paragraph.

    `parts` are the paragraph's lines (after their containers), each with
    whether it may hold a declaration. As in CommonMark, an inline comment
    or code span is recognized only when its closer ("-->", or a backtick run
    of the same length) occurs later in the same paragraph; an opener without
    one is plain text and hides nothing. The leftmost opener wins, and
    backslash escapes are honored outside code. A closed comment is removed
    with any line break in it, so text after its "-->" continues the line the
    comment started on. A closed code span is kept as text.

    `comment` says whether a comment opened in raw HTML before the paragraph
    is still open. Paragraph text is escaped in the HTML, so only the "-->"
    of the paragraph's first inline comment closes it; until then the
    paragraph is hidden. The paragraph's own start is inside that comment
    too, so if the comment opened after visible text on its line (`joined`),
    the text after "-->" continues that line and is not a line of its own. A
    paragraph never leaves a comment open, as an unclosed "<!--" in it is
    text.

    Return the visible lines (split at the line breaks outside comments)
    that start on an eligible line and not inside a code span, and whether
    the earlier comment is still open.
    """
    if not parts:
        return [], comment
    continues_earlier_line = comment and joined
    text = "\n".join(line for line, _ in parts)
    hidden = bytearray(len(text))  # inside a comment: removed from the text
    in_code = bytearray(len(text))  # past the opener of a code span
    i = 0
    while i < len(text):
        if text[i] == "\\" and i + 1 < len(text) and text[i + 1] in ASCII_PUNCTUATION:
            i += 2
        elif text.startswith(COMMENT_OPEN, i):
            short = next((c for c in SHORT_COMMENTS if text.startswith(c, i)), None)
            if short:
                end = i + len(short)
            else:
                close = text.find(COMMENT_CLOSE, i + len(COMMENT_OPEN))
                if close < 0:
                    i += len(COMMENT_OPEN)
                    continue
                end = close + len(COMMENT_CLOSE)
            # The first raw "-->" also closes a comment open before the
            # paragraph: everything up to it is inside that comment.
            begin = 0 if comment else i
            hidden[begin:end] = b"\1" * (end - begin)
            comment = False
            i = end
        elif text[i] == "`":
            run = BACKTICKS_RE.match(text, i)
            assert run is not None
            closer = next(
                (r for r in BACKTICKS_RE.finditer(text, run.end()) if len(r.group()) == len(run.group())),
                None,
            )
            if closer is None:
                i = run.end()
                continue
            in_code[i + 1 : closer.end()] = b"\1" * (closer.end() - i - 1)
            i = closer.end()
        else:
            i += 1
    if comment:
        return [], True
    # The source line each position is on.
    line_of = [index for index, (line, _) in enumerate(parts) for _ in range(len(line) + 1)]
    visible: list[str] = []
    start, chars = 0, []
    for k, char in enumerate(text + "\n"):
        if k < len(text) and hidden[k]:
            continue
        if char != "\n":
            chars.append(char)
            continue
        starts_line = not (start == 0 and continues_earlier_line)
        if starts_line and parts[line_of[start]][1] and not (start < len(text) and in_code[start]):
            visible.append("".join(chars))
        start, chars = k + 1, []
    return visible, False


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

    HTML blocks follow CommonMark (html_block_start): one of types 1-5 (such
    as "<!--", type 2) ends on the first line matching its end pattern, and
    one of type 6 (a block-level tag such as <details>) or type 7 (a line
    holding only one complete tag such as <span>) ends before a blank line;
    like a fence, each also ends with its containers. A type 7 block cannot
    interrupt a paragraph, so the block boundary is decided before the
    paragraph's inline content. Their lines are raw HTML, scanned to
    the end of the line for comments (scan_raw_html). Whether a comment is
    open in the rendered HTML is tracked apart from the blocks: once opened in
    raw HTML, it hides every later line, across blocks and containers, until a
    raw "-->" closes it. That is in an HTML block line or at the end of an
    inline comment; "-->" in a paragraph or in code is escaped text and does
    not close it. A line of either block is body text without its comments,
    so text after "-->" counts. "<!--" in code is text. An ATX heading is a
    one-line block that ends the paragraph above it, so a list item may
    follow it.

    A paragraph's lines are buffered and resolved together when it ends
    (paragraph_lines): an inline comment or a code span hides text only if it
    is closed in the same paragraph. A comment is removed with its line
    breaks, and a line that starts inside a code span is not body text.
    """
    text = body.replace("\r\n", "\n").replace("\r", "\n")
    lines: list[str] = []
    containers: list[Container] = []
    fence: str | None = None
    # The end pattern of the open HTML block (html_block_start).
    html_block: re.Pattern[str] | None = None
    # Whether an HTML comment is open in the rendered HTML, and whether it
    # opened in raw HTML after visible text on its line (scan_raw_html).
    comment = False
    joined = False
    # The lines of the open paragraph, each with whether it may hold a
    # declaration (4+ columns of indentation make a line code-like).
    paragraph: list[tuple[str, bool]] = []
    # The index of a list item opened empty on the previous line.
    empty_item: int | None = None

    def end_paragraph() -> None:
        nonlocal comment
        visible, comment = paragraph_lines(paragraph, comment, joined)
        lines.extend(visible)
        paragraph.clear()

    def html_line(line: str) -> None:
        nonlocal comment, joined
        visible, comment, joined = scan_raw_html(line, comment, joined)
        if visible is not None:
            # A browser drops the leading whitespace of raw HTML text.
            lines.append(visible.lstrip())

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
        if fence is not None or html_block is not None:
            if matched == len(containers):
                if fence is not None:
                    closer = FENCE_CLOSE_RE.match(rest)
                    if closer and closer.group(1)[0] == fence[0] and len(closer.group(1)) >= len(fence):
                        fence = None
                    continue
                if html_block is BLANK_LINE_END and not rest.strip():
                    html_block = None
                    continue
                html_line(rest)
                if html_block.search(rest):
                    html_block = None
                continue
            # The block's container ended, which closes the block too (but
            # not a comment open in the rendered HTML).
            fence = None
            html_block = None
            end_paragraph()
        elif paragraph and matched == len(containers) and SETEXT_UNDERLINE_RE.match(rest):
            # The paragraph becomes a heading and ends.
            end_paragraph()
            continue
        elif matched < len(containers) and paragraph and rest.strip() and not starts_block(rest):
            # A lazy paragraph continuation line: the containers stay open.
            paragraph.append((rest, not rest.startswith("    ")))
            continue
        # Only a line that would continue the paragraph itself interrupts it.
        interrupt = bool(paragraph) and matched == len(containers)
        del containers[matched:]
        empty_item = None
        while (opened := open_container(rest, interrupt=interrupt)) is not None:
            interrupt = False
            container, rest = opened
            containers.append(container)
            if container[0] == "item" and not rest.strip():
                empty_item = len(containers) - 1
            end_paragraph()
        if not rest.strip() or THEMATIC_BREAK_RE.match(rest):
            end_paragraph()
            continue
        opener = FENCE_OPEN_RE.match(rest)
        if opener:
            fence = opener.group(1)
            end_paragraph()
            continue
        # The block boundary is decided before any inline content: a type 7
        # block (a lone tag such as <span>) cannot interrupt a paragraph, but
        # otherwise its lines are raw HTML up to a blank line.
        block_end = html_block_start(rest, in_paragraph=bool(paragraph))
        if block_end is not None:
            end_paragraph()
            html_block = block_end
            html_line(rest)
            # CommonMark ends a block of types 1-5 on the first line matching
            # its end pattern, including its first line ("<!-->" counts),
            # even where a comment reopened after it stays open in the
            # rendered HTML.
            if html_block.search(rest):
                html_block = None
            continue
        if ATX_HEADING_RE.match(rest):
            # A heading is never a declaration line, and no paragraph
            # continues after it. An inline comment in it may still close a
            # comment opened earlier.
            end_paragraph()
            _, comment = paragraph_lines([(rest, False)], comment)
            continue
        if rest.startswith("    ") and not paragraph:
            continue
        paragraph.append((rest, not rest.startswith("    ")))
    end_paragraph()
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
    ("valid after an unclosed inline comment", "Summary <!-- note\nModel-Impact: updated -- step ↔ action\n", 0),
    ("valid after a comment reopened mid-line", "Summary <!-- a --> b <!-- c\nModel-Impact: none -- typo\n", 0),
    ("valid after an unclosed backtick", "Summary ` note\nModel-Impact: updated -- step ↔ action\n", 0),
    ("valid after an unclosed double backtick", "Summary `` a ` b\nModel-Impact: none -- typo\n", 0),
    ("valid ordered item 2 after a heading", "# Summary\n2. Model-Impact: none -- typo\n", 0),
    ("valid ordered item 2 after a level-3 heading", "### Summary\n2. Model-Impact: none -- typo\n", 0),
    ("valid after an HTML block whose comments all close", "<!-- a --> <!-- b -->\nModel-Impact: none -- typo\n", 0),
    # A comment reopened in raw HTML is closed only by a raw "-->".
    (
        "valid after a reopened comment closed by an HTML block",
        "<!-- a --> <!-- b\n<!-- c -->\n\nModel-Impact: none -- typo\n",
        0,
    ),
    (
        "valid after a reopened comment closed by an inline comment",
        "<!-- a --> <!-- b\nnote <!-- c -->\nModel-Impact: none -- typo\n",
        0,
    ),
    # A comment's line break is removed with it: the text after "-->"
    # continues the line "Summary" is on, so it is not a declaration line.
    (
        "valid when an inline comment joins a later line to the text before it",
        "Model-Impact: none -- x\nSummary <!-- a\n--> Model-Impact: none -- y\n",
        0,
    ),
    ("valid after a comment on an HTML block line", "<!-- note --> Model-Impact: none -- typo\n", 0),
    ("valid in a details block", "<details>\nModel-Impact: none -- typo\n</details>\n", 0),
    (
        "valid after a reopened comment closed in a details block",
        "<details>\n<!-- a --> <!-- b\n-->\nModel-Impact: none -- typo\n</details>\n",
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
    # A comment reopened after "-->" on an HTML block line stays open.
    (
        "second comment on an HTML block line only",
        "<details>\n<!-- note --> <!-- example\nModel-Impact: none -- typo\n-->\n</details>\n",
        1,
    ),
    ("comment reopened on an HTML block's last line only", "<!--\na\n--> <!-- b\nModel-Impact: none -- typo\n-->\n", 1),
    # "-->" in a paragraph is escaped text: it does not close that comment.
    (
        "reopened comment not closed by paragraph text only",
        "<!-- a --> <!-- b\n-->\nModel-Impact: none -- typo\n",
        1,
    ),
    ("escaped-looking reopener in raw HTML only", "<!-- a --> \\<!-- b\n-->\nModel-Impact: none -- typo\n", 1),
    # A comment open in the rendered HTML outlives the container it opened in.
    ("unterminated quoted comment before a blank line only", "> <!-- note\n\nModel-Impact: none -- typo\n", 1),
    ("comment reopened in a quote only", "> <!-- a --> <!-- b\n\nModel-Impact: none -- typo\n", 1),
    ("comment reopened in a list item only", "- <!-- a --> <!-- b\nModel-Impact: none -- typo\n", 1),
    # Text after "-->" on an HTML block line is shown.
    (
        "valid when a raw comment closed in a paragraph joins it to the text before it",
        "Model-Impact: none -- x\n\n<!-- a --> b <!-- c\n--> <!-- d --> Model-Impact: none -- y\n",
        0,
    ),
    (
        "duplicate after a raw comment closed in a paragraph",
        "Model-Impact: none -- x\n\n<!-- c\n\nnote <!-- d -->\nModel-Impact: none -- y\n",
        1,
    ),
    (
        "duplicate after a raw comment closed on a later line",
        "Model-Impact: none -- x\n\n<details>\n<!-- c\n--> Model-Impact: none -- y\n</details>\n",
        1,
    ),
    (
        "duplicate after a comment on an HTML block line",
        "<!-- a --> Model-Impact: none -- x\nModel-Impact: none -- y\n",
        1,
    ),
    (
        "valid when a raw comment joins a later line to the text before it",
        "Model-Impact: none -- x\n\n<details>\n<!-- a --> b <!-- c\n--> Model-Impact: none -- y\n</details>\n",
        0,
    ),
    (
        "duplicate after a multi-line comment's closer",
        "<!--\na\n--> Model-Impact: none -- x\n\nModel-Impact: none -- y\n",
        1,
    ),
    # A type 6 HTML block is raw HTML: Markdown markers in it are text.
    ("quote marker in a details block only", "<details>\n> Model-Impact: none -- typo\n</details>\n", 1),
    (
        "duplicate in a details block",
        "Model-Impact: none -- typo\n\n<details>\nModel-Impact: updated -- a ↔ b\n</details>\n",
        1,
    ),
    # An inline comment or code span hides lines only if it closes in its
    # paragraph; otherwise its opener is text and every line still counts.
    ("inline comment closed on a later line only", "Summary <!-- note\nModel-Impact: none -- example -->\n", 1),
    ("comment reopened mid-line and closed only", "Summary <!-- a --> b <!-- c\nModel-Impact: none -- x -->\n", 1),
    ("code span closed on a later line only", "Summary `note\nModel-Impact: none -- example`\n", 1),
    (
        "duplicate after an unclosed inline comment",
        "Model-Impact: none -- typo\nSummary <!-- note\nModel-Impact: updated -- step ↔ action\n",
        1,
    ),
    (
        "duplicate after a comment reopened mid-line",
        "Model-Impact: none -- typo\nSummary <!-- a --> b <!-- c\nModel-Impact: updated -- step ↔ action\n",
        1,
    ),
    (
        "duplicate after an unclosed backtick",
        "Model-Impact: none -- typo\nSummary ` note\nModel-Impact: updated -- step ↔ action\n",
        1,
    ),
    (
        "duplicate after an unclosed double backtick",
        "Model-Impact: none -- typo\nSummary `` a ` b\nModel-Impact: updated -- step ↔ action\n",
        1,
    ),
    # An ATX heading ends the paragraph, so a list item may interrupt nothing
    # and its fence is closed inside the item.
    (
        "code block after a fenced list item under a heading only",
        "# Examples\n2. ```text\n   example\n   ```\n\n```\nModel-Impact: none -- example\n```\n",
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
    # A lone complete tag (HTML block type 7) starts a raw HTML block, so a
    # comment in it hides everything up to "-->", even across a heading line.
    (
        "second comment in a lone-tag HTML block only",
        "<span>\nSummary <!-- a --> <!-- note\nModel-Impact: none -- typo\n# Example\n-->\n</span>\n",
        1,
    ),
    (
        "second comment in a details HTML block only",
        "<details>\nSummary <!-- a --> <!-- note\nModel-Impact: none -- typo\n# Example\n-->\n</details>\n",
        1,
    ),
    ("valid in a lone-tag HTML block", "<span>\nModel-Impact: none -- typo\n</span>\n", 0),
    ("valid after a lone-tag HTML block", "<span>\nSummary\n</span>\n\nModel-Impact: none -- typo\n", 0),
    ("valid when a lone tag cannot interrupt a paragraph", "Summary\n<span>\nModel-Impact: none -- typo\n", 0),
    (
        "lone tag is a lazy continuation, not a block",
        "> Summary <!-- a\n<span>\nModel-Impact: none -- typo\n> -->\n",
        1,
    ),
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
