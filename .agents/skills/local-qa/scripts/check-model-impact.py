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
or paragraph text are plain text. Raw HTML (HTML blocks and complete inline
tags) is tokenized as a browser does: tags with their attribute values (which
may hold "<!--", ">" or line breaks) are not text, and neither is the content
of a <pre> or <code> element opened in raw HTML, which is a code example. A
comment or tag that spans lines is removed with its line breaks, so the text
after it is joined to the visible text before it, as one line. Link reference
definitions at the start of a paragraph render nothing, so they are removed,
titles that span lines included.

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
import html
import io
import os
import pathlib
import re
import string
import subprocess  # ruff: ignore[suspicious-subprocess-import] -- runs git to list the changed files
import sys
import tempfile
import tracemalloc
import unicodedata
from fnmatch import fnmatchcase
from typing import NamedTuple, TextIO
from urllib.parse import quote

# The link reference definitions of a body: normalized label -> (destination, title).
LinkLabels = dict[str, tuple[str, str | None]]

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
# Link reference definitions, which render nothing, at a paragraph's start:
# a label, a destination and an optional title, which may span lines.
REFERENCE_LABEL_RE = re.compile(r"\[((?:[^\\\[\]]|\\[\s\S]){0,999})\]:")
REFERENCE_SPACE_RE = re.compile(r"[ \t]*(?:\n[ \t]*)?")
REFERENCE_ANGLE_DESTINATION_RE = re.compile(r"<(?:[^<>\n\\]|\\[\s\S])*>")
REFERENCE_TITLE_RE = re.compile(r""""(?:[^"\\]|\\[\s\S])*"|'(?:[^'\\]|\\[\s\S])*'|\((?:[^()\\]|\\[\s\S])*\)""")
# Elements whose content is a code example, when opened in raw HTML.
CODE_ELEMENTS = frozenset(("pre", "code"))
# The start of a tag as a browser tokenizes raw HTML: "<" or "</" and a
# letter; the name runs up to whitespace, "/" or ">".
RAW_TAG_START_RE = re.compile(r"<(/?)([A-Za-z][^ \t\n\f\r/>]*)")
# GFM's tagfilter escapes these tags in raw HTML, so they show as text. The
# name must end at a space, tab, line ending, ">" or "/>" (checked against
# GitHub: not at a form feed, a vertical tab or a Unicode space such as
# U+3000, which leave a tag that is not escaped). Names match ASCII-only, so
# U+017F (long s) is not "s" under IGNORECASE.
TAGFILTER_RE = re.compile(
    r"</?(?:title|textarea|style|xmp|iframe|noembed|noframes|script|plaintext)(?=[ \t\n\r>]|/>|$)",
    re.IGNORECASE | re.ASCII,
)
BACKTICKS_RE = re.compile(r"`+")
ASCII_PUNCTUATION = frozenset(string.punctuation)
# The newest Unicode version whose P-category additions the table below covers.
# A newer `unicodedata.unidata_version` may add more, so it fails the check.
NEWER_PUNCTUATION_UNICODE_VERSION = "16.0.0"
# The P-category characters that GitHub does not count as punctuation in the
# emphasis flanking rules (added to Unicode after its table), as code point ranges.
NEWER_PUNCTUATION = (
    (0x61D, 0x61D),
    (0x9FD, 0x9FD),
    (0xA76, 0xA76),
    (0xC77, 0xC77),
    (0xC84, 0xC84),
    (0x1B4E, 0x1B4F),
    (0x1B7D, 0x1B7F),
    (0x2E43, 0x2E4F),
    (0x2E52, 0x2E5D),
    (0xA8FC, 0xA8FC),
    (0x10D6E, 0x10D6E),
    (0x10EAD, 0x10EAD),
    (0x10F55, 0x10F59),
    (0x10F86, 0x10F89),
    (0x111DB, 0x111DB),
    (0x111DD, 0x111DF),
    (0x112A9, 0x112A9),
    (0x113D4, 0x113D5),
    (0x113D7, 0x113D8),
    (0x1144B, 0x1144F),
    (0x1145A, 0x1145B),
    (0x1145D, 0x1145D),
    (0x115CA, 0x115D7),
    (0x11660, 0x1166C),
    (0x116B9, 0x116B9),
    (0x1173C, 0x1173E),
    (0x1183B, 0x1183B),
    (0x11944, 0x11946),
    (0x119E2, 0x119E2),
    (0x11A3F, 0x11A46),
    (0x11A9A, 0x11A9C),
    (0x11A9E, 0x11AA2),
    (0x11B00, 0x11B09),
    (0x11BE1, 0x11BE1),
    (0x11C41, 0x11C45),
    (0x11C70, 0x11C71),
    (0x11EF7, 0x11EF8),
    (0x11F43, 0x11F4F),
    (0x11FFF, 0x11FFF),
    (0x12FF1, 0x12FF2),
    (0x16D6D, 0x16D6F),
    (0x16E97, 0x16E9A),
    (0x16FE2, 0x16FE2),
    (0x1DA87, 0x1DA8B),
    (0x1E5FF, 0x1E5FF),
    (0x1E95E, 0x1E95F),
)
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
# Line breaks made by raw tags, as in GitHub's rendered (parsed and
# sanitized) HTML. Not every tag that may start an HTML block breaks a line:
# GitHub drops tags such as <link> or <section>-like ones it does not allow
# and keeps the text on either side on one line. A line is broken by:
# - <br> (or </br>), and the opening tag of a block element GitHub keeps
#   (BLOCK_ELEMENTS, such as <li> or <div>);
# - in a paragraph (an open <p>), the opening tag of an element that closes
#   the <p> in the HTML parser (P_CLOSING_ELEMENTS), even if GitHub then
#   drops that tag, as the text after it is no longer in the paragraph;
# - "</p>", and the closing tag of a block element that is open (a closing
#   tag with no open element is ignored by the parser and breaks nothing).
BLOCK_ELEMENTS = frozenset((
    *["blockquote", "details", "div", "dl", "dd", "dt", "hr", "li", "ol", "p", "pre", "section", "summary", "ul"],
    *(f"h{n}" for n in range(1, 7)),
))
P_CLOSING_ELEMENTS = BLOCK_ELEMENTS | frozenset([
    "address",
    "article",
    "aside",
    "center",
    "dir",
    "fieldset",
    "figcaption",
    "figure",
    "footer",
    "form",
    "header",
    "hgroup",
    "main",
    "menu",
    "nav",
    "table",
])
# Elements without content (no closing tag), which are never left open.
VOID_ELEMENTS = frozenset([
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
])
# The elements whose end tag is tracked (RawHtml.stack); <pre> is a block.
# Elements GitHub removes (such as <article>) are tracked as well: their end
# tag still closes what is open inside them, such as a <pre>, in the parser.
TRACKED_ELEMENTS = P_CLOSING_ELEMENTS - VOID_ELEMENTS
# Raw HTML tags, as CommonMark scans them (an attribute value may not hold a
# line break here, as these are matched within one line).
TAG_ATTRIBUTE = (
    r"""[ \t]+[A-Za-z_:][A-Za-z0-9:._-]*"""
    r"""(?:[ \t]*=[ \t]*(?:[^ \t"'=<>`]+|'[^']*'|"[^"]*"))?"""
)
OPEN_TAG = rf"<[A-Za-z][A-Za-z0-9-]*(?:{TAG_ATTRIBUTE})*[ \t]*/?>"
CLOSE_TAG = r"</[A-Za-z][A-Za-z0-9-]*[ \t]*>"
# An inline raw tag in a paragraph, which may span lines: groups 1 and 2 are
# an open tag's "" and name, groups 3 and 4 a closing tag's "/" and name.
INLINE_TAG_RE = re.compile(
    r"""<(?:()([A-Za-z][A-Za-z0-9-]*)(?:[ \t\n]+[A-Za-z_:][A-Za-z0-9:._-]*"""
    r"""(?:[ \t\n]*=[ \t\n]*(?:[^ \t\n"'=<>`]+|'[^']*'|"[^"]*"))?)*[ \t\n]*/?"""
    r"""|(/)([A-Za-z][A-Za-z0-9-]*)[ \t\n]*)>"""
)
# An HTML block ends on the first line matching its end pattern (types 1-5),
# or before a blank line (types 6 and 7, BLANK_LINE_END), or with its
# containers. Its lines are raw HTML.
BLANK_LINE_END = re.compile(r"(?!)")
HTML_BLOCK_STARTS: tuple[tuple[re.Pattern[str], re.Pattern[str]], ...] = (
    (
        re.compile(r"[ ]{0,3}<(?:script|pre|style|textarea)(?:[ \t>]|$)", re.IGNORECASE | re.ASCII),
        re.compile(r"</(?:script|pre|style|textarea)>", re.IGNORECASE | re.ASCII),
    ),
    (re.compile(r"[ ]{0,3}<!--"), re.compile(r"-->")),
    (re.compile(r"[ ]{0,3}<\?"), re.compile(r"\?>")),
    # Type 4 in cmark-gfm (GitHub): "<!" and an uppercase ASCII letter.
    (re.compile(r"[ ]{0,3}<![A-Z]"), re.compile(r">")),
    (re.compile(r"[ ]{0,3}<!\[CDATA\["), re.compile(r"\]\]>")),
    (re.compile(rf"[ ]{{0,3}}</?(?:{HTML_BLOCK_TAGS})(?:[ \t>]|/>|$)", re.IGNORECASE | re.ASCII), BLANK_LINE_END),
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
DECL_RE = re.compile(r"^(updated|none)[ \t]*(—|\u2013|--|-)(?!-)[ \t]*(.*?)[ \t]*$")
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
    """Whether the path matches any of the patterns.

    fnmatchcase's "*" also matches "/", so "spec/*" covers spec/**.

    Args:
        path: The repository-relative path.
        patterns: The glob patterns to match it against.

    Returns:
        True if any pattern matches.
    """
    return any(fnmatchcase(path, pattern) for pattern in patterns)


# More spaces than this after a list marker make the item's content indented code.
INDENTED_CODE_SPACES = 4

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


def open_container(line: str, interrupt: bool = False) -> tuple[Container, str] | None:  # ruff: ignore[too-many-return-statements] -- one early return per CommonMark container case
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
    if spaces > INDENTED_CODE_SPACES:
        # The item's content is indented code; its indent is marker + 1.
        return ("item", end + 1), line[end + 1 :]
    return ("item", end + spaces), line[end + spaces :]


def html_block_start(rest: str, in_paragraph: bool) -> re.Pattern[str] | None:
    """Return the end pattern of an HTML block the line starts, or None.

    `in_paragraph` says the line would otherwise continue a paragraph, which
    a type 7 block (a lone complete tag such as <span>) cannot interrupt.

    Returns:
        The end pattern of the HTML block, or None if the line starts none.
    """
    for start, end in HTML_BLOCK_STARTS:
        if start.match(rest):
            return end
    if not in_paragraph and HTML_BLOCK_TYPE7_RE.match(rest):
        return BLANK_LINE_END
    return None


def starts_block(rest: str) -> bool:
    """Whether a line ends a lazy paragraph continuation.

    A lazy line does not continue the paragraph's containers, so (as in
    cmark-gfm, which GitHub uses) it is not read as continuing the paragraph
    when block starts are tried: a lone tag (type 7) starts an HTML block
    there too, and ends the quote or list item. Only a line inside all the
    paragraph's containers cannot start a type 7 block.

    Args:
        rest: The line after its containers.

    Returns:
        True if the line starts a block.
    """
    return (
        open_container(rest) is not None
        or FENCE_OPEN_RE.match(rest) is not None
        or THEMATIC_BREAK_RE.match(rest) is not None
        or html_block_start(rest, in_paragraph=False) is not None
        or ATX_HEADING_RE.match(rest) is not None
    )


# A known template placeholder that the rendered HTML drops (it parses as a
# tag) leaves this marker, with its text, in the line: the line is counted and
# matched as rendered (without it), and the reason of a declaration is still
# checked for the placeholder (declarations).
HOLE_OPEN, HOLE_CLOSE = "\ue000", "\ue001"


def input_marker_map(text: str) -> dict[int, str]:
    """Map input characters equal to a marker onto characters absent from text.

    The replacements are the first supplementary private-use characters the
    text does not contain, so no input character, whatever private-use code
    point it is, can collide with a marker or with a replacement.

    Returns:
        The replacement character of each marker character in the text.
    """
    used = set(text)
    free = (chr(c) for c in range(0xF0000, 0x10FFFE) if chr(c) not in used)
    return {ord(m): next(free) for m in (HOLE_OPEN, HOLE_CLOSE) if m in used}


HOLE_RE = re.compile(f"{HOLE_OPEN}([^{HOLE_CLOSE}]*){HOLE_CLOSE}")


def placeholder_end(text: str, i: int) -> int | None:
    """Return the end of a known template placeholder at text[i], or None."""
    angle = ANGLE_RE.match(text, i)
    return angle.end() if angle and normalize_placeholder(angle.group(1)) in KNOWN_PLACEHOLDERS else None


def lstrip_visible(text: str) -> str:
    """Strip the leading whitespace of a line and the placeholders before it.

    Returns:
        The text without its leading whitespace and placeholders.
    """
    while True:
        stripped = text.lstrip()
        hole = HOLE_RE.match(stripped)
        if not hole:
            return stripped
        text = stripped[hole.end() :]


class RawHtml:
    """The state of the HTML tokenizer, carried across the raw HTML of the body.

    Raw HTML is passed through to the rendered HTML, so a browser reads it as
    one stream: a comment, a tag (with its attribute values), or a <pre> or
    <code> element opened in one place may hide or format text elsewhere.
    `mode` is "data" (text), "comment" (up to "-->"), "bogus" (a "<!x" or
    "<?" bogus comment, up to ">"), "tag" (up to ">"), or "quoted" (a quoted
    attribute value, up to `quote`). `joined` says whether the hidden span
    that is open (a comment or a tag) opened after visible text on its line,
    and `code` counts the <pre> and <code> elements open in raw HTML.
    """

    def __init__(self, labels: LinkLabels | None = None) -> None:
        """Start in the "data" mode with no element open.

        Args:
            labels: The link reference labels defined in the body, if known.
        """
        # The link reference labels defined in the body (normalized) with their
        # destination and title, which make "[label]" a link, and those found
        # while reading it.
        self.labels = labels if labels is not None else {}
        self.found_labels: LinkLabels = {}
        self.mode = "data"
        self.quote = ""
        self.expect_value = False
        self.name = ""
        self.closing = False
        self.joined = False
        # The elements open in raw HTML or a paragraph (block elements and
        # <pre>), outermost first: a closing tag closes the nearest open
        # element of its name and so every one opened inside it.
        self.stack: list[str] = []
        # The <code> elements open. <code> is a formatting element, which the
        # parser reopens in the text after the end tag of an element that
        # held it (as in "<p><code>x</p>y"): only "</code>" closes it.
        self.open_code = 0
        # Whether the tag just closed ends a line (breaks_line).
        self.broke = False

    @property
    def code(self) -> int:
        """How many <pre> and <code> elements are open."""
        return self.stack.count("pre") + self.open_code

    def breaks_line(self, name: str, closing: bool, in_paragraph: bool = False) -> bool:
        """Track the elements a raw tag opens or closes.

        Args:
            name: The tag name.
            closing: Whether it is an end tag.
            in_paragraph: Whether the tag is inside a paragraph.

        Returns:
            Whether the tag ends a line in the rendered HTML (see BLOCK_ELEMENTS).
        """
        if name == "br":
            return True
        if name == "code":
            self.open_code = max(0, self.open_code - 1) if closing else self.open_code + 1
            return False
        if closing:
            if name in self.stack:
                # The parser closes the elements opened inside it as well.
                del self.stack[len(self.stack) - 1 - self.stack[::-1].index(name) :]
                return name in BLOCK_ELEMENTS
            return name == "p"
        in_paragraph = in_paragraph or "p" in self.stack
        if "p" in self.stack and name in P_CLOSING_ELEMENTS:
            # The parser closes the <p> (and what is open inside it) first.
            del self.stack[len(self.stack) - 1 - self.stack[::-1].index("p") :]
        if name in TRACKED_ELEMENTS:
            self.stack.append(name)
        return name in BLOCK_ELEMENTS or (in_paragraph and name in P_CLOSING_ELEMENTS)

    def open_tag(self, name: str, closing: bool) -> None:
        """Enter a tag.

        Args:
            name: The tag name.
            closing: Whether it is an end tag.
        """
        self.mode, self.name, self.closing, self.expect_value = "tag", name.lower(), closing, False

    def close_tag(self) -> None:
        """Leave the tag that was open and note whether it breaks the line."""
        self.mode = "data"
        self.broke = self.breaks_line(self.name, self.closing)

    def scan_tag(self, text: str, i: int) -> int:
        """Advance through a tag that is open at text[i]; return where it stops.

        Returns:
            The offset where the scan stops.
        """
        while i < len(text):
            if self.mode == "quoted":
                close = text.find(self.quote, i)
                if close < 0:
                    return len(text)
                i, self.mode, self.expect_value = close + 1, "tag", False
                continue
            char = text[i]
            i += 1
            if char == ">":
                self.close_tag()
                return i
            if char == "=":
                self.expect_value = True
            elif self.expect_value and char in "\"'":
                self.mode, self.quote = "quoted", char
            elif char not in " \t\n\f":
                self.expect_value = False
        return i

    def end_block(self) -> None:
        """End an HTML block.

        The ">" of the markup generated after it closes a tag or bogus comment
        left open (not a quoted value).
        """
        if self.mode in {"tag", "bogus"}:
            self.mode = "data"


def scan_raw_html(  # ruff: ignore[complex-structure, too-many-branches, too-many-statements] -- single-pass tokenizer over shared closure state; splitting would obscure it
    line: str, raw: RawHtml
) -> tuple[list[tuple[str, bool]] | None, bool]:
    """Scan one line of raw HTML as a browser tokenizes it.

    Comments, bogus comments ("<!x", "<?"), and tags with their attribute
    values are hidden; any of them may stay open onto the next lines (a
    quoted attribute value may hold "<!--" or a line break). Tags filtered by
    GFM (such as <script>) are escaped, so they are text. Return the text of
    the line outside hidden spans (None if the whole line is hidden), split
    into lines at the tags that break a line (such as <br> or <li>), each
    with whether it may hold a declaration (its first visible character is
    not inside a raw <pre> or <code>), and whether the first of them
    continues an earlier line: a span it closes opened after visible text on
    its line, and the span's line breaks are removed with it, so the text
    after the span joins that line (unless the span is a line-breaking tag).

    Args:
        line: The line of raw HTML.
        raw: The tokenizer state, updated by the scan.

    Returns:
        The visible lines and whether the first continues an earlier line.
    """
    # The visible lines: text, and whether it may hold a declaration (None
    # until its first visible character).
    out: list[list] = [["", None]]
    hidden = raw.mode != "data"
    continues = False
    i = 0

    def emit(chunk: str) -> None:
        if out[-1][1] is None and chunk.strip():
            out[-1][1] = raw.code == 0
        out[-1][0] += chunk

    def start_span() -> None:
        raw.joined = (continues and len(out) == 1) or bool(out[-1][0].strip())

    def tag_closed() -> None:
        nonlocal continues
        if raw.broke:
            raw.broke = False
            if len(out) == 1 and not out[0][0]:
                continues = False
            out.append(["", None])

    def end_span() -> None:
        nonlocal hidden, continues
        if hidden:
            hidden, continues = False, raw.joined

    while i < len(line):
        if raw.mode == "comment":
            close = line.find(COMMENT_CLOSE, i)
            if close < 0:
                break
            i, raw.mode = close + len(COMMENT_CLOSE), "data"
            end_span()
            continue
        if raw.mode == "bogus":
            close = line.find(">", i)
            if close < 0:
                break
            i, raw.mode = close + 1, "data"
            end_span()
            continue
        if raw.mode in {"tag", "quoted"}:
            i = raw.scan_tag(line, i)
            if raw.mode == "data":
                end_span()
                tag_closed()
            continue
        start = line.find("<", i)
        if start < 0:
            emit(line[i:])
            break
        emit(line[i:start])
        tag = RAW_TAG_START_RE.match(line, start)
        if line.startswith(COMMENT_OPEN, start):
            short = next((c for c in SHORT_COMMENTS if line.startswith(c, start)), None)
            if short:
                i = start + len(short)
                continue
            start_span()
            i, raw.mode = start + len(COMMENT_OPEN), "comment"
        elif TAGFILTER_RE.match(line, start):
            # Escaped by GFM's tagfilter, opening or closing: text, not a
            # tag or a "</" bogus comment.
            emit("<")
            i = start + 1
        elif tag:
            start_span()
            if (end := placeholder_end(line, start)) is not None:
                out[-1][0] += f"{HOLE_OPEN}{line[start:end]}{HOLE_CLOSE}"
            raw.open_tag(tag.group(2), closing=bool(tag.group(1)))
            i = tag.end()
        elif line.startswith(("<!", "<?"), start) or (
            line.startswith("</", start) and not line.startswith("</>", start) and start + 2 < len(line)
        ):
            start_span()
            i, raw.mode = start + 2, "bogus"
        else:
            emit("<")
            i = start + 1
    if hidden:
        return None, False
    return [(text, eligible is not False) for text, eligible in out], continues


def required(found: re.Match[str] | None) -> re.Match[str]:
    """Narrow a match that the surrounding pattern cannot fail to produce.

    Args:
        found: The match.

    Returns:
        The same match.

    Raises:
        AssertionError: If there is no match (a bug in the scanner).
    """
    if found is None:
        msg = "expected pattern did not match"
        raise AssertionError(msg)
    return found


def reference_definition_end(text: str, i: int) -> int | None:
    """Return the end of a link reference definition starting at text[i], or None.

    As in CommonMark: a label with a non-blank character, ":", a destination
    (in "<>" or without spaces and with balanced parentheses), and an
    optional title in quotes or parentheses after whitespace, which may span
    lines. Only spaces may follow on the last line; if they do not follow the
    title, the definition ends after the destination if only spaces follow it.
    """
    label = REFERENCE_LABEL_RE.match(text, i)
    if not label or not label.group(1).strip(" \t\r\n"):
        return None
    space = required(REFERENCE_SPACE_RE.match(text, label.end()))
    j = space.end()
    # Only a space, a tab or a line ending ends it (GitHub keeps controls such as
    # U+007F, and Unicode spaces such as U+3000, in it).
    k = link_destination_end(text, j)
    if k is None or (k == j and not text.startswith("<", j)):
        return None
    ends = []
    space = required(REFERENCE_SPACE_RE.match(text, k))
    title = REFERENCE_TITLE_RE.match(text, space.end()) if space.end() > k else None
    if title:
        ends.append(title.end())
    ends.append(k)
    for candidate in ends:
        end = candidate
        while end < len(text) and text[end] in " \t":
            end += 1
        if end == len(text) or text[end] == "\n":
            return min(end + 1, len(text))
    return None


def link_whitespace_end(text: str, i: int) -> int:
    """Skip spaces and tabs with at most one line ending, as in a link.

    Returns:
        The offset after the whitespace.
    """
    return required(REFERENCE_SPACE_RE.match(text, i)).end()


# GitHub (cmark) accepts nested parentheses to depth 32 in a destination and
# rejects the link at depth 33.
MAX_DESTINATION_PAREN_DEPTH = 32

# The width of an emphasis run that renders as <strong>.
STRONG_WIDTH = 2


def link_destination_end(text: str, i: int) -> int | None:
    """Return the end of a link destination at text[i] (possibly empty), or None.

    In "<>" (on one line), or a run without a space, tab or line ending and
    with balanced parentheses. As GitHub renders it, control characters such
    as U+007F and other Unicode spaces (such as U+3000) are part of it.
    """
    if text.startswith("<", i):
        angle = REFERENCE_ANGLE_DESTINATION_RE.match(text, i)
        return angle.end() if angle else None
    k, depth = i, 0
    while k < len(text):
        char = text[k]
        if char == "\\" and k + 1 < len(text) and text[k + 1] in ASCII_PUNCTUATION:
            k += 2
            continue
        if char in " \t\n":
            break
        if char == "(":
            depth += 1
            if depth > MAX_DESTINATION_PAREN_DEPTH:
                return None
        elif char == ")":
            if not depth:
                break
            depth -= 1
        k += 1
    return None if depth else k


def inline_link_parts(text: str, i: int) -> tuple[int, str, str | None] | None:
    """Parse an inline link's "(destination "title")" at text[i].

    Return its end, the destination and the title (None if it has none), or
    None if text[i:] is not one. The destination and the title (which may
    span lines) are attributes of the rendered link, not body text.

    Returns:
        The end, destination and title, or None if text[i:] is not an inline link.
    """
    if not text.startswith("(", i):
        return None
    k = link_whitespace_end(text, i + 1)
    end = link_destination_end(text, k)
    if end is None:
        return None
    dest, title = text[k:end].strip("<>"), None
    k = link_whitespace_end(text, end)
    if k > end:
        found = REFERENCE_TITLE_RE.match(text, k)
        if found:
            title = found.group()[1:-1]
            k = link_whitespace_end(text, found.end())
    return (k + 1, dest, title) if text.startswith(")", k) else None


def inline_link_tail_end(text: str, i: int) -> int | None:
    """Return the end of an inline link's "(destination "title")" at text[i]."""
    parts = inline_link_parts(text, i)
    return parts[0] if parts else None


# An autolink the renderer turns into <a href="...">: "<scheme:...>", an
# email in "<>", or a bare GFM one (http(s)://, www., an email address).
# The email domain is dot-separated labels of letters, digits and inner hyphens (up to 63 characters).
EMAIL_DOMAIN_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
ANGLE_AUTOLINK_RE = re.compile(
    r"<[A-Za-z][A-Za-z0-9+.-]{1,31}:[^\s<>]*>"
    rf"|<[A-Za-z0-9.!#$%&'*+/=?^_`{{|}}~-]+@{EMAIL_DOMAIN_LABEL}(?:\.{EMAIL_DOMAIN_LABEL})*>"
)
# The scheme matches ASCII-only (U+017F must not match "s"); the rest of the URL keeps Unicode.
BARE_URL_RE = re.compile(r"(?<![A-Za-z0-9])(?ai:(?:https?|ftp)://|www\.)[^\s<]+")
# As in cmark-gfm, the domain runs over letters, digits, "-", "_" and a "." followed by a letter or
# digit; it needs a "." and must end in a letter ("a@b.c1" is text, "a@b.c1d" a link).
BARE_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._+-])[A-Za-z0-9._+-]+@(?=[A-Za-z0-9_-]|\.[A-Za-z0-9])(?:[A-Za-z0-9_-]|\.(?=[A-Za-z0-9]))+"
)


def bare_domain_valid(text: str, start: int, need_period: bool) -> bool:
    """Whether the domain at text[start:] passes GFM's domain check.

    As in cmark-gfm's check_domain: the characters after the first, up to
    the second-to-last of the text, are read until one that is not a letter,
    digit, "-", "_" or "."; an "_" in the last two labels read rejects the
    domain, and a bare "www." form needs a period (the one of "www." counts).

    Returns:
        True if the domain is valid.
    """
    size = len(text) - start
    periods = under_last = under_prev = 0
    # The first character is skipped; if it is not ASCII, its next UTF-8 byte stops the reading.
    k = 1 if text[start].isascii() else size
    while k < size - 1:
        char = text[start + k]
        if char == "_":
            under_last += 1
        elif char == ".":
            under_prev, under_last = under_last, 0
            periods += 1
        elif not (char.isascii() and char.isalnum()) and char != "-":
            break
        k += 1
    return not under_prev and not under_last and (periods > 0 or not need_period)


def bare_autolink(text: str, i: int) -> int | None:
    """Return the end of the GFM bare autolink (a URL or an email) at text[i], or None.

    GitHub links an "http(s)://" URL whose domain starts with a letter, digit or non-ASCII character
    digit and passes bare_domain_valid, and "www." followed by a valid domain;
    otherwise the text stays text (and "https://." renders nothing of a link).
    """
    if found := BARE_EMAIL_RE.match(text, i):
        domain = found.group().rpartition("@")[2]
        return found.end() if "." in domain and domain[-1].isalpha() else None
    found = BARE_URL_RE.match(text, i)
    if not found:
        return None
    url = found.group()
    if url[:4].lower() == "www.":
        ok = bare_domain_valid(text, i, need_period=True)
    else:
        start = i + url.index("//") + 2
        ok = (
            start < len(text)
            and (not text[start].isascii() or text[start].isalnum())
            and bare_domain_valid(text, start, need_period=False)
        )
    return found.end() if ok else None


ENTITY_RE = re.compile(r"&(?:#[0-9]{1,7}|#[xX][0-9a-fA-F]{1,6}|[A-Za-z][A-Za-z0-9]{1,31});")
REFERENCE_BRACKET_RE = re.compile(r"\[((?:[^\\\[\]]|\\[\s\S]){0,999})\]")


class Chunk(NamedTuple):
    """A piece of the HTML a paragraph is rendered to.

    `resume` is the source offset where the visible text continues if a tag
    left open before the paragraph ends inside this piece; `link` is the
    "[" of an inline link whose label then follows; `code` is the source
    range of a code span the text then continues in.
    """

    out: str
    resume: int
    link: int | None = None
    code: tuple[int, int] | None = None


def escape_html(value: str) -> str:
    """Escape text as the renderer does: "'" stays as it is.

    Args:
        value: The text.

    Returns:
        The escaped text.
    """
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def normalize_label(label: str) -> str:
    """Normalize a link label as GFM does.

    Only the whitespace GFM collapses in labels (space, tab, CR, LF) is
    collapsed; U+00A0, form feed, vertical tab and Unicode spaces stay distinct.

    Args:
        label: The label text.

    Returns:
        The normalized label.
    """
    return re.sub(r"[ \t\r\n]+", " ", label.strip(" \t\r\n")).casefold()


def reference_link_end(text: str, label_start: int, close: int, labels: LinkLabels) -> int | None:
    """Find the end of a reference link or image.

    The label is text[label_start:close] (the "]" at `close`): a full "[label]",
    collapsed "[]" or shortcut reference to a label defined in the body.

    Args:
        text: The paragraph text.
        label_start: The offset of the label.
        close: The offset of the "]" that closes the label.
        labels: The link reference labels defined in the body.

    Returns:
        The end of the reference link or image, or None if it is not one.
    """
    ref = REFERENCE_BRACKET_RE.match(text, close + 1) if text.startswith("[", close + 1) else None
    name = ref.group(1) if ref and ref.group(1).strip(" \t\r\n") else text[label_start:close]
    if normalize_label(name) in labels:
        return ref.end() if ref else close + 1
    return None


def inline_chunks(text: str, labels: LinkLabels) -> list[Chunk]:  # ruff: ignore[complex-structure, too-many-branches, too-many-locals, too-many-statements] -- single-pass inline parser sharing closure state; splitting would obscure it
    """Render a paragraph's inline markdown to the characters and tags of its HTML.

    Only what decides where an attribute value or tag left open before the
    paragraph ends matters: the quote characters and the ">" of the output.
    A soft line break is "<br>", text is escaped ('"' is "&quot;", "'" is
    not), a code span, link, image, autolink or emphasis is the tag it
    renders to, and raw HTML passes through as it is. A link's "[" is
    resolved as in CommonMark (an inline destination, or a reference
    defined in the body), not by looking for "](" in the text.

    Args:
        text: The paragraph text.
        labels: The link reference labels defined in the body.

    Returns:
        The chunks of the rendered HTML.
    """
    chunks: list[Chunk] = []
    openers: list[list] = []  # [chunk index, offset, image, active]
    closers: dict[int, int] = {}  # emphasis closers: offset -> run length
    n, i = len(text), 0

    def put(out: str, resume: int, **extra: int | tuple[int, int] | None) -> None:
        chunks.append(Chunk(out, resume, **extra))

    def chars(start: int, end: int, **extra: int | tuple[int, int] | None) -> None:
        for k in range(start, end):
            put(escape_html(text[k]), k + 1, **extra)

    def href(dest: str) -> str:
        return escape_html(quote(dest, safe="/:@?#[]!$&()*+,;=-._~%"))

    while i < n:
        char = text[i]
        if char == "\\" and i + 1 < n and text[i + 1] in ASCII_PUNCTUATION:
            put(escape_html(text[i + 1]), i + 2)
            i += 2
        elif char == "\n":
            put("<br>\n", i + 1)
            i += 1
        elif char == "&" and (entity := ENTITY_RE.match(text, i)):
            decoded = html.unescape(entity.group())
            put(
                escape_html(decoded) if decoded != entity.group() else "&amp;",
                entity.end() if decoded != entity.group() else i + 1,
            )
            i = entity.end() if decoded != entity.group() else i + 1
        elif char == "[" or text.startswith("![", i):
            image = char == "!"
            width = 2 if image else 1
            openers.append([len(chunks), i, image, True])
            put(text[i : i + width], i + width)
            i += width
        elif char == "]":
            opener = openers.pop() if openers else None
            formed = None
            if opener and opener[3]:
                index, start, image, _ = opener
                label_start = start + (2 if image else 1)
                inline = inline_link_parts(text, i + 1)
                if inline:
                    formed = inline
                else:
                    ref = REFERENCE_BRACKET_RE.match(text, i + 1) if text.startswith("[", i + 1) else None
                    name = ref.group(1) if ref and ref.group(1).strip(" \t\r\n") else text[label_start:i]
                    if normalize_label(name) in labels:
                        dest, title = labels[normalize_label(name)]
                        formed = (ref.end() if ref else i + 1, dest, title)
            if formed is None:
                put("]", i + 1)
                i += 1
                continue
            tail, dest, title = formed
            attrs = f' title="{escape_html(html.unescape(title))}"' if title is not None else ""
            if image:
                alt = escape_html(text[label_start:i])
                del chunks[index:]
                put(f'<img src="{href(dest)}" alt="{alt}"{attrs} />', tail)
            else:
                chunks[index] = Chunk(f'<a href="{href(dest)}"{attrs}>', start + 1, link=start)
                put("</a>", tail)
                for earlier in openers:
                    if not earlier[2]:
                        earlier[3] = False
            i = tail
        elif char == "`":
            run = required(BACKTICKS_RE.match(text, i))
            closer = next(
                (r for r in BACKTICKS_RE.finditer(text, run.end()) if len(r.group()) == len(run.group())), None
            )
            if closer is None:
                put(run.group(), run.end())
                i = run.end()
                continue
            put("<code>", run.end(), code=(run.end(), closer.end()))
            for k in range(run.end(), closer.start()):
                put(" " if text[k] == "\n" else escape_html(text[k]), k + 1, code=(k + 1, closer.end()))
            put("</code>", closer.end())
            i = closer.end()
        elif char == "<":
            if text.startswith(COMMENT_OPEN, i) and (close := text.find(COMMENT_CLOSE, i + len(COMMENT_OPEN))) >= 0:
                end = close + len(COMMENT_CLOSE)
            elif bogus := INLINE_BOGUS_RE.match(text, i):
                end = text.index(">", i) + 1 if not bogus.group().startswith("<![CDATA[") else bogus.end()
            elif (angle := ANGLE_AUTOLINK_RE.match(text, i)) is not None:
                inner = angle.group()[1:-1]
                put(f'<a href="{href(inner)}">', i + 1)
                chars(i + 1, angle.end() - 1)
                put("</a>", angle.end())
                i = angle.end()
                continue
            elif (tag := INLINE_TAG_RE.match(text, i)) and not TAGFILTER_RE.match(text, i):
                end = tag.end()
            else:
                put("&lt;", i + 1)
                i += 1
                continue
            for k in range(i, end):
                put(text[k], k + 1)
            i = end
        elif char in "*_~" and (run := re.compile(re.escape(char) + "+").match(text, i)):
            width = len(run.group())
            tag_name = "del" if char == "~" else ("strong" if width >= STRONG_WIDTH else "em")
            nxt = text[run.end()] if run.end() < n else " "
            prev = text[i - 1] if i else " "
            if i in closers:
                put(f"</{tag_name}>", run.end())
            elif width <= (2 if char == "~" else 3) and not nxt.isspace() and not (char == "_" and prev.isalnum()):
                later = next(
                    (
                        r
                        for r in re.finditer(
                            re.escape(char * width) + r"(?!" + re.escape(char) + ")", text[run.end() :]
                        )
                        if not text[run.end() + r.start() - 1].isspace()
                        and not (char == "_" and run.end() + r.end() < n and text[run.end() + r.end()].isalnum())
                    ),
                    None,
                )
                if later:
                    closers[run.end() + later.start()] = width
                    put(f"<{tag_name}>", run.end())
                else:
                    put(run.group(), run.end())
            else:
                put(run.group(), run.end())
            i = run.end()
        elif (bare_end := bare_autolink(text, i)) is not None and char != "&":
            put(f'<a href="{href(text[i:bare_end])}">', i)
            chars(i, bare_end)
            put("</a>", bare_end)
            i = bare_end
        else:
            put(escape_html(char), i + 1)
            i += 1
    return chunks


def quoted_value_resume(text: str, raw: RawHtml) -> Chunk | None:
    """Where an attribute value left open in raw HTML ends in a paragraph.

    The paragraph's HTML (inline_chunks) is read by the tag tokenizer: the
    value ends at its quote character in the output ('"' only in generated
    markup or raw HTML, as text is escaped; "'" also in text and code), and
    the tag then runs to the next ">" of the output (a link's, a "<br>",
    the end tag of the paragraph). Return the piece of output that closes
    the tag, which says where the text resumes, or None if the paragraph
    does not close the value (then it hides all of it).

    Returns:
        The piece of output that closes the tag, or None.
    """
    for chunk in inline_chunks(text, raw.labels):
        raw.scan_tag(chunk.out, 0)
        if raw.mode == "data":
            return chunk
    if raw.mode == "tag":
        raw.scan_tag("</p>", 0)
        return Chunk("", len(text))
    return None


# Inline raw HTML other than comments and tags, which a browser reads as a
# bogus comment up to the first ">": a processing instruction (if "?>"
# closes it in the paragraph), a declaration, or a CDATA section. As in
# cmark-gfm (GitHub), a declaration is "<!", uppercase ASCII letters and a
# ASCII whitespace character (not U+3000 and the like); any other "<!x" (such as "<!abc") is escaped text.
INLINE_BOGUS_RE = re.compile(r"<\?[\s\S]*?\?>|<![A-Z]+[ \t\n\v\f\r][^>]*>|<!\[CDATA\[[\s\S]*?\]\]>")


def reference_definition_value(text: str, i: int) -> tuple[str, str | None]:
    """Parse the value of a link reference definition.

    The definition is the one at text[i] (see reference_definition_end).

    Args:
        text: The paragraph text.
        i: The offset of the definition.

    Returns:
        The destination and the title (None if it has none).

    Raises:
        AssertionError: If the definition is malformed (a bug in the scanner).
    """
    label = required(REFERENCE_LABEL_RE.match(text, i))
    space = required(REFERENCE_SPACE_RE.match(text, label.end()))
    j = space.end()
    k = link_destination_end(text, j)
    if k is None:
        msg = "link destination expected in a reference definition"
        raise AssertionError(msg)
    dest = text[j:k].strip("<>")
    space = required(REFERENCE_SPACE_RE.match(text, k))
    title = REFERENCE_TITLE_RE.match(text, space.end()) if space.end() > k else None
    if title:
        rest = title.end()
        while rest < len(text) and text[rest] in " \t":
            rest += 1
        if rest == len(text) or text[rest] == "\n":
            return dest, title.group()[1:-1]
    return dest, None


def reference_definition_lines(lines: list[str]) -> tuple[int, LinkLabels]:
    """Read the link reference definitions at the start of a paragraph.

    Definitions render nothing, titles included. The first definition of a
    label wins.

    Args:
        lines: The paragraph's lines.

    Returns:
        How many of the first lines are definitions, and their labels
        (normalized) with their destinations and titles.
    """
    text = "\n".join(line.lstrip(" \t") for line in lines)
    i, labels = 0, {}
    while i < len(text) and (end := reference_definition_end(text, i)) is not None:
        label = required(REFERENCE_LABEL_RE.match(text, i))
        labels.setdefault(normalize_label(label.group(1)), reference_definition_value(text, i))
        i = end
    return (len(lines) if i >= len(text) else text.count("\n", 0, i)), labels


def paragraph_lines(  # ruff: ignore[complex-structure, too-many-branches, too-many-locals, too-many-statements] -- single-pass paragraph scanner; splitting would obscure the state machine
    parts: list[tuple[str, bool]], raw: RawHtml, heading: bool = False
) -> tuple[str | None, list[tuple[str, bool]]]:
    """Resolve the inline comments, raw tags and code spans of one paragraph.

    `parts` are the paragraph's lines (after their containers), each with
    whether it may hold a declaration. As in CommonMark, an inline comment
    or code span is recognized only when its closer ("-->", or a backtick run
    of the same length) occurs later in the same paragraph; an opener without
    one is plain text and hides nothing. A raw tag is recognized only when it
    is complete (it may span lines). The leftmost opener wins, and backslash
    escapes are honored outside code. A closed comment or a raw tag is removed
    with any line break in it, so text after it continues the line it started
    on. A closed code span is kept as text, and so is the content of a raw
    <pre> or <code> element (`raw.code`).

    `raw` is the state of the raw HTML before the paragraph. Paragraph text is
    escaped in the HTML, so if a comment opened in raw HTML is still open,
    only the "-->" of the paragraph's first inline comment closes it; until
    then the paragraph is hidden. The paragraph's own start is inside that
    comment too, so if the comment opened after visible text on its line
    (`raw.joined`), the text after "-->" continues that line: it is returned
    apart, to be joined to that line, and is not a line of its own. A quoted
    attribute value left open in raw HTML cannot be closed by escaped text,
    only by the quote character in the HTML the paragraph is rendered to
    (inline_chunks, quoted_value_resume); the tag then runs to the next ">"
    of that output. Until then it hides the paragraph, and all of it if
    nothing closes it. A
    closing </pre> or </code> closes only an open element of its own name.
    A paragraph never
    leaves a comment open, as an unclosed "<!--" in it is text.

    The link reference definitions a paragraph (not a `heading`) starts with
    are removed first, as they render nothing.

    Return the text that continues an earlier line (or None), and the visible
    lines (split at the line breaks outside hidden spans), each with whether
    it may hold a declaration: it starts on an eligible line and its first
    visible character is not in a code span or a raw <pre> or <code>.

    Returns:
        The line to join to the previous one (None if there is none), and the visible lines.

    Raises:
        AssertionError: If an image opener has no saved state (a bug in the scanner).
    """
    if not heading:
        count, labels = reference_definition_lines([line for line, _ in parts])
        for name, value in labels.items():
            raw.found_labels.setdefault(name, value)
        parts = parts[count:]
    if not parts:
        return None, []
    comment = raw.mode == "comment"
    text = "\n".join(line for line, _ in parts)
    hidden = bytearray(len(text))  # inside a comment or tag: removed from the text
    in_code = bytearray(len(text))  # past the opener of a code span or raw code
    breaks: set[int] = set()  # the ends of removed tags that end a line (breaks_line)
    holes: dict[int, str] = {}  # the placeholders removed as tags, by offset
    subs: dict[int, str] = {}  # the text a character reference in a link label displays
    # The "[" and "![" that may open a link or image, as in CommonMark's
    # delimiter stack: [start, image, active]. Once a link forms, the "["
    # before it are inactive (a link cannot contain a link).
    openers: list[list] = []
    # In-code writes made while an image label is open, as (start, old bytes):
    # closing the image undoes them, so only the changes are kept, never a
    # copy of the rest of the paragraph.
    journal: list[tuple[int, bytes]] = []
    open_images = 0

    def mark_code(lo: int, hi: int) -> None:
        if open_images and hi > lo:
            journal.append((lo, bytes(in_code[lo:hi])))
        in_code[lo:hi] = b"\1" * (hi - lo)

    i = 0
    continues_earlier_line = comment and raw.joined
    if raw.mode == "quoted":
        # An attribute value left open in raw HTML: hidden up to the markup
        # that closes it, and its tag (if it ends a line, so does the value).
        resume = quoted_value_resume(text, raw)
        if resume is None:
            return None, []
        i = resume.resume
        hidden[:i] = b"\1" * i
        if resume.link is not None:
            openers.append([resume.link, False, True, None])
        if resume.code:
            # The text resumes inside a code span, which it still is.
            in_code[i : resume.code[1]] = b"\1" * (resume.code[1] - i)
            i = resume.code[1]
        continues_earlier_line = raw.joined and not raw.broke
        if raw.broke and resume.resume:
            breaks.add(resume.resume - 1)
        raw.broke = False
    code_start = 0 if raw.code else None
    # Whether the implicit paragraph of this text is still open: the first
    # tag that closes it ends it, and later tags of the text do not do so
    # again (the text after it is no longer in a paragraph).
    in_paragraph = True
    while i < len(text):
        tag = INLINE_TAG_RE.match(text, i) if text[i] == "<" else None
        if text[i] == "\\" and i + 1 < len(text) and text[i + 1] in ASCII_PUNCTUATION:
            i += 2
        elif text[i] == "[" or text.startswith("![", i):
            image = text[i] == "!"
            # An image's label is an attribute, so its tags must not change
            # the raw code state: keep that state to restore it.
            saved = (raw.stack[:], raw.open_code, code_start, len(journal), in_paragraph) if image else None
            openers.append([i, image, True, saved])
            open_images += image
            i += 2 if image else 1
        elif text[i] == "]":
            # A link's destination, title and reference label are attributes,
            # not text, and the brackets around its label are markup: only
            # the label's characters are displayed. The label of an image is
            # its alt attribute, not text, either. A link is an inline one or
            # a reference to a label defined in the body.
            opener = openers.pop() if openers else None
            if opener and opener[1]:
                open_images -= 1
            tail = None
            if opener and opener[2]:
                tail = inline_link_tail_end(text, i + 1)
                if tail is None:
                    tail = reference_link_end(text, opener[0] + (2 if opener[1] else 1), i, raw.labels)
            if tail is None:
                if not open_images:
                    journal.clear()
                i += 1
                continue
            start, image, _, saved = opener
            if image:
                if saved is None:
                    msg = "image opener without saved state"
                    raise AssertionError(msg)
                raw.stack[:] = saved[0]
                raw.open_code = saved[1]
                code_start = saved[2]
                while len(journal) > saved[3]:
                    lo, old = journal.pop()
                    if lo + len(old) > start:
                        cut = max(start - lo, 0)
                        in_code[lo + cut : lo + len(old)] = old[cut:]
                if not open_images:
                    journal.clear()
                in_paragraph = saved[4]
                hidden[start:tail] = b"\1" * (tail - start)
                breaks.difference_update(range(start, tail))
                for k in range(start, tail):
                    holes.pop(k, None)
            else:
                hidden[start] = 1
                label_hide, label_subs = label_display(text, start + 1, i, hidden, in_code)
                for k in label_hide:
                    hidden[k] = 1
                subs.update(label_subs)
                hidden[i:tail] = b"\1" * (tail - i)
                for earlier in openers:
                    if not earlier[1]:
                        earlier[2] = False
            i = tail
        elif not comment and INLINE_BOGUS_RE.match(text, i):
            # Hidden up to its first ">", where a browser ends it.
            end = text.index(">", i) + 1
            hidden[i:end] = b"\1" * (end - i)
            i = end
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
        elif tag and not TAGFILTER_RE.match(text, i):
            # A tag inside a comment open from before is part of the comment.
            hidden[i : tag.end()] = b"\1" * (tag.end() - i)
            if not comment and placeholder_end(text, i) is not None:
                holes[i] = text[i : tag.end()]
            if not comment:
                was_code = raw.code
                tag_name = (tag.group(2) or tag.group(4)).lower()
                closing = bool(tag.group(3))
                if raw.breaks_line(tag_name, closing=closing, in_paragraph=in_paragraph):
                    breaks.add(tag.end() - 1)
                if (tag_name in P_CLOSING_ELEMENTS and not closing) or (tag_name == "p" and closing):
                    in_paragraph = False
                # Raw code opens, or closes (by its own end tag, or that of an
                # element that holds it), at this tag.
                if not was_code and raw.code:
                    code_start = tag.end()
                elif was_code and not raw.code and code_start is not None:
                    mark_code(code_start, i)
                    code_start = None
            i = tag.end()
        elif text[i] == "`":
            run = required(BACKTICKS_RE.match(text, i))
            closer = next(
                (r for r in BACKTICKS_RE.finditer(text, run.end()) if len(r.group()) == len(run.group())),
                None,
            )
            if closer is None:
                i = run.end()
                continue
            mark_code(i + 1, closer.end())
            i = closer.end()
        else:
            i += 1
    if comment:
        return None, []
    raw.mode = "data"
    if code_start is not None:
        in_code[code_start:] = b"\1" * (len(text) - code_start)
    # The source line each position is on.
    line_of = [index for index, (line, _) in enumerate(parts) for _ in range(len(line) + 1)]
    continuation: str | None = None
    visible: list[tuple[str, bool]] = []
    start, chars, first = 0, [], None
    # A character reference in a label can decode to a marker character: show
    # it as a character the text does not contain, as for the input ones.
    decoded_marks = input_marker_map(text + HOLE_OPEN + HOLE_CLOSE)
    for k, char in enumerate(text + "\n"):
        if k in holes:
            chars.append(f"{HOLE_OPEN}{holes[k]}{HOLE_CLOSE}")
        if k in subs and not hidden[k]:
            if first is None and not subs[k].isspace():
                first = k
            chars.append(subs[k].translate(decoded_marks))
            continue
        if k < len(text) and hidden[k] and k not in breaks:
            continue
        if char != "\n" and k not in breaks:
            if first is None and not char.isspace():
                first = k
            chars.append(char)
            continue
        if start == 0 and continues_earlier_line:
            continuation = "".join(chars)
        else:
            eligible = parts[line_of[start]][1] and not (first is not None and in_code[first])
            visible.append(("".join(chars), eligible))
        start, chars, first = k + 1, [], None
    return continuation, visible


def is_unicode_punctuation(char: str) -> bool:
    """Tell whether a character is punctuation for the emphasis flanking rules.

    GitHub's table is the Unicode P categories of an older Unicode version
    (checked by rendering every code point up to U+2FFFF) plus ASCII
    punctuation: not the S categories, apart from the ASCII symbols and
    U+166D, and not the P characters added after that version.

    Args:
        char: One character.

    Returns:
        True for a character GitHub counts as punctuation.
    """
    if char in ASCII_PUNCTUATION or char == "\u166d":
        return True
    code = ord(char)
    return unicodedata.category(char)[0] == "P" and not any(low <= code <= high for low, high in NEWER_PUNCTUATION)


def unicode_table_error() -> str | None:
    """Tell whether this Python's Unicode data is newer than `NEWER_PUNCTUATION`.

    Returns:
        A reason when `unicodedata.unidata_version` is newer than the version
        the table was checked against, else None.
    """

    def numbers(version: str) -> tuple[int, ...]:
        return tuple(int(part) for part in version.split("."))

    if numbers(unicodedata.unidata_version) > numbers(NEWER_PUNCTUATION_UNICODE_VERSION):
        return (
            f"Python's Unicode data is {unicodedata.unidata_version}, newer than "
            f"{NEWER_PUNCTUATION_UNICODE_VERSION}, the version NEWER_PUNCTUATION was checked against: "
            "extend the table (compare the P characters with GitHub's rendering) and raise the version"
        )
    return None


def is_flanking_space(char: str) -> bool:
    """Tell whether a character is whitespace for the emphasis flanking rules.

    GitHub counts tab, line feed, form feed, carriage return and the Unicode
    Zs spaces, but not U+000B or U+0085, which render as ordinary characters.

    Args:
        char: One character.

    Returns:
        True for a character GitHub counts as whitespace.
    """
    return char in "\t\n\f\r" or unicodedata.category(char) == "Zs"


def flank_neighbours(text: str, start: int, end: int, offset: int, width: int, mark: str) -> tuple[str, str]:
    """Find the characters that decide whether an emphasis run opens or closes.

    Next to a strikethrough mark GitHub looks at the character beyond it, so
    "_a_~b~" does not close at the second "_". The label's own brackets stand
    for the text before and after it.

    Args:
        text: The paragraph text.
        start: The offset where the label starts.
        end: The offset where the label ends.
        offset: The offset of the run.
        width: The width of the run.
        mark: The mark of the run.

    Returns:
        The character before the run and the character after it.
    """
    before_at, after_at = offset - 1, offset + width
    while mark != "~" and before_at >= start and text[before_at] == "~":
        before_at -= 1
    while mark != "~" and after_at < end and text[after_at] == "~":
        after_at += 1
    return (text[before_at] if before_at >= start else "[", text[after_at] if after_at < end else "]")


def closer_kind(closer: list) -> tuple[str, bool, int]:
    """Group the closers that match the same openers.

    Args:
        closer: A delimiter-stack entry (see `emphasis_hidden`).

    Returns:
        The mark, whether it can open, and the width left (for "~") or the
        original width modulo 3 (for the others, by the rule of three).
    """
    return (closer[1], closer[4], closer[3] if closer[1] == "~" else closer[2] % 3)


def delimiter_stack(text: str, start: int, end: int, runs: list[tuple[int, str, int]]) -> list[list]:
    """Build the delimiter stack of a link label from its emphasis runs.

    Args:
        text: The paragraph text.
        start: The offset where the label starts.
        end: The offset where the label ends.
        runs: The "*", "_" and "~" runs of the label as (offset, mark, width).

    Returns:
        One [offset, mark, original width, marks left, can open, can close]
        entry per run.
    """
    # [offset, mark, original width, marks left, can open, can close]
    stack: list[list] = []
    for offset, mark, width in runs:
        before, after = flank_neighbours(text, start, end, offset, width, mark)
        white_before, white_after = is_flanking_space(before), is_flanking_space(after)
        punct_before, punct_after = is_unicode_punctuation(before), is_unicode_punctuation(after)
        left = not white_after and (not punct_after or white_before or punct_before)
        right = not white_before and (not punct_before or white_after or punct_after)
        if mark == "_":
            can_open = left and (not right or punct_before)
            can_close = right and (not left or punct_after)
        else:
            can_open, can_close = left, right
        stack.append([offset, mark, width, width, can_open, can_close])
    return stack


def emphasis_hidden(  # ruff: ignore[complex-structure] -- the CommonMark delimiter-stack algorithm
    text: str, start: int, end: int, runs: list[tuple[int, str, int]], hide: set[int]
) -> set[int]:
    """Find the emphasis marks of a link label that GFM does not display.

    Follows the CommonMark delimiter rules: a run opens or closes by its
    flanking (the whitespace and punctuation around it), "_" also by the
    word it is in, and a matched pair uses up two marks (strong) or one.

    Args:
        text: The paragraph text.
        start: The offset where the label starts.
        end: The offset where the label ends.
        runs: The "*", "_" and "~" runs of the label as (offset, mark, width).
        hide: The offsets already hidden (an escape or a character reference).

    Returns:
        The offsets of the emphasis marks that are not displayed.
    """
    marks: set[int] = set()
    stack = delimiter_stack(text, start, end, runs)
    # As in CommonMark, a search that finds no opener for a kind of closer
    # sets the floor for the later closers of that kind, so no run of the
    # stack is scanned twice for the same kind of closer. The entries that
    # still have marks are kept in a linked list (previous and next index),
    # so a search skips the used up and the matched-over entries instead of
    # scanning them again.
    count = len(stack)
    previous = list(range(-1, count - 1))
    following = list(range(1, count + 1))

    def unlink(index: int) -> None:
        if previous[index] >= 0:
            following[previous[index]] = following[index]
        if following[index] < count:
            previous[following[index]] = previous[index]

    floors: dict[tuple[str, bool, int], int] = {}
    for closer_index, closer in enumerate(stack):
        if not closer[5] or closer[0] in hide:
            continue
        while closer[3] > 0:
            opener_index = previous[closer_index]
            floor = floors.get(closer_kind(closer), 0)
            while opener_index >= floor:
                opener = stack[opener_index]
                if opener[1] != closer[1] or not opener[4]:
                    opener_index = previous[opener_index]
                    continue
                if closer[1] == "~":
                    if opener[3] != closer[3] or closer[3] > STRONG_WIDTH:
                        opener_index = previous[opener_index]
                        continue
                elif (opener[5] or closer[4]) and (opener[2] + closer[2]) % 3 == 0 and (opener[2] % 3 or closer[2] % 3):
                    opener_index = previous[opener_index]
                    continue
                use = min(opener[3], closer[3], STRONG_WIDTH)
                marks.update(range(opener[0] + opener[3] - use, opener[0] + opener[3]))
                marks.update(range(closer[0] + closer[2] - closer[3], closer[0] + closer[2] - closer[3] + use))
                opener[3] -= use
                closer[3] -= use
                between = previous[closer_index]
                while between > opener_index:
                    stack[between][3] = 0
                    between = previous[between]
                following[opener_index] = closer_index
                previous[closer_index] = opener_index
                if opener[3] == 0:
                    unlink(opener_index)
                if closer[3] == 0:
                    unlink(closer_index)
                break
            else:
                floors[closer_kind(closer)] = closer_index
                break
    return marks


def label_display(
    text: str, start: int, end: int, hidden: bytearray, in_code: bytearray
) -> tuple[set[int], dict[int, str]]:
    r"""Find the markup inside a link label text[start:end] that is not displayed.

    Args:
        text: The paragraph text.
        start: The offset where the label starts.
        end: The offset where the label ends.
        hidden: The offsets of the paragraph that are not displayed (a tag).
        in_code: The offsets of the paragraph that are in a code span.

    Returns:
        The offsets to hide (the "\" of an escape, an emphasis mark, the
        rest of a character reference) and the displayed text of each
        character reference by its first offset.
    """
    hide: set[int] = set()
    subs: dict[int, str] = {}
    runs: list[tuple[int, str, int]] = []  # emphasis marks: (offset, mark, run length)
    k = start
    while k < end:
        char = text[k]
        if hidden[k] or in_code[k]:
            k += 1
        elif char == "\\" and k + 1 < end and text[k + 1] in ASCII_PUNCTUATION:
            hide.add(k)
            k += 2
        elif char == "&" and (entity := ENTITY_RE.match(text, k)) and entity.end() <= end:
            decoded = html.unescape(entity.group())
            if decoded != entity.group():
                subs[k] = decoded
                hide.update(range(k + 1, entity.end()))
                k = entity.end()
            else:
                k += 1
        elif char in "*_~":
            width = len(re.compile(re.escape(char) + "+").match(text, k).group())  # type: ignore[union-attr]
            runs.append((k, char, width))
            k += width
        else:
            k += 1
    hide.update(emphasis_hidden(text, start, end, runs, hide))
    return hide, subs


def prose_lines(body: str) -> list[str]:
    """Find the body lines that are not HTML comments or code examples.

    See read_prose_lines. The link reference labels defined anywhere in the
    body decide what a paragraph renders to, so they are found by reading it
    again.

    Args:
        body: The PR description.

    Returns:
        The prose lines.
    """
    labels: LinkLabels = {}
    for _ in range(4):
        lines, found = read_prose_lines(body, labels)
        if found == labels:
            break
        labels.update(found)
    return lines


def read_prose_lines(  # ruff: ignore[complex-structure, too-many-branches, too-many-locals, too-many-statements] -- single-pass block scanner; splitting would obscure the container state
    body: str, labels: LinkLabels
) -> tuple[list[str], LinkLabels]:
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
    paragraph's inline content. Their lines are raw HTML, tokenized to the
    end of the line (scan_raw_html, with the state in RawHtml): comments,
    tags and attribute values are hidden, and a line that starts in a raw
    <pre> or <code> is a code example. Whether a comment is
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
    # A body character that equals an internal marker is kept, as another
    # ordinary private-use character, so it cannot be read as a placeholder hole.
    text = body.replace("\r\n", "\n").replace("\r", "\n")
    text = text.translate(input_marker_map(text))
    # The rendered lines, each with whether it may hold a declaration.
    lines: list[tuple[str, bool]] = []
    containers: list[Container] = []
    fence: str | None = None
    # The end pattern of the open HTML block (html_block_start).
    html_block: re.Pattern[str] | None = None
    # The state of the raw HTML read so far (RawHtml).
    html_state = RawHtml(labels)
    # The lines of the open paragraph, each with whether it may hold a
    # declaration (4+ columns of indentation make a line code-like).
    paragraph: list[tuple[str, bool]] = []
    # The index of a list item opened empty on the previous line.
    empty_item: int | None = None

    def continue_line(text: str) -> None:
        # Text after a span that opened after visible text on an earlier
        # line joins that line (the last one, as the span hid all after it).
        if lines:
            lines[-1] = (lines[-1][0] + text, lines[-1][1])

    def end_paragraph(heading: bool = False) -> None:
        continuation, visible = paragraph_lines(paragraph, html_state, heading)
        if continuation is not None:
            continue_line(continuation)
        if not heading:
            # A heading is never a declaration line.
            lines.extend(visible)
        paragraph.clear()

    def html_line(line: str) -> None:
        visible, continues = scan_raw_html(line, html_state)
        if visible is None:
            return
        for index, (text, eligible) in enumerate(visible):
            if index == 0 and continues:
                continue_line(text)
            else:
                # A browser drops the leading whitespace of raw HTML text.
                lines.append((lstrip_visible(text), eligible))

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
                    html_state.end_block()
                    continue
                html_line(rest)
                if html_block.search(rest):
                    html_block = None
                    html_state.end_block()
                continue
            # The block's container ended, which closes the block too (but
            # not a comment open in the rendered HTML).
            fence = None
            if html_block is not None:
                html_block = None
                html_state.end_block()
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
        # block (a lone tag such as <span>) cannot interrupt a paragraph it
        # would continue (inside all its containers, `interrupt`), but after
        # a lazy line's containers end it starts, and otherwise its lines are
        # raw HTML up to a blank line.
        block_end = html_block_start(rest, in_paragraph=interrupt)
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
                html_state.end_block()
            continue
        if ATX_HEADING_RE.match(rest):
            # A heading is never a declaration line, and no paragraph
            # continues after it. An inline comment in it may still close a
            # comment opened earlier.
            end_paragraph()
            paragraph.append((rest, False))
            end_paragraph(heading=True)
            continue
        if rest.startswith("    ") and not paragraph:
            continue
        paragraph.append((rest, not rest.startswith("    ")))
    end_paragraph()
    return [line for line, eligible in lines if eligible], html_state.found_labels


def declarations(body: str) -> list[str]:
    """The values of the declaration lines of the rendered body.

    A line is matched as rendered, without the placeholders the HTML drops;
    the placeholders in the value are put back, so validate() still finds an
    unfilled template in the reason. One before the key is not in the value.

    Returns:
        The declaration values.
    """
    values = []
    for line in prose_lines(body):
        plain, holes, last = "", [], 0
        for hole in HOLE_RE.finditer(line):
            plain += line[last : hole.start()]
            holes.append((len(plain), hole.group(1)))
            last = hole.end()
        plain += line[last:]
        if decl := DECL_LINE_RE.match(plain):
            value = decl.group(1)
            for offset, text in reversed(holes):
                if offset >= decl.start(1):
                    cut = min(offset - decl.start(1), len(value))
                    value = value[:cut] + text + value[cut:]
            values.append(value)
    return values


def normalize_placeholder(inner: str) -> str:
    """Normalize the text of a template placeholder.

    Args:
        inner: The text between the angle brackets.

    Returns:
        The text lowercased, with whitespace collapsed.
    """
    return re.sub(r"\s*/\s*", "/", re.sub(r"\s+", " ", inner.strip().lower()))


def has_explanation(reason: str) -> bool:
    r"""Whether the reason holds at least one letter or digit in any script.

    Not \w, which also matches "_": punctuation alone ("-", "___") is not an
    explanation.

    Args:
        reason: The reason of a declaration.

    Returns:
        True if the reason explains something.
    """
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
    """List the paths changed between two revisions.

    Args:
        base: The base revision.
        head: The head revision.
        cwd: The repository directory (the current one if None).

    Returns:
        The changed paths.
    """
    # -z prints real paths, NUL-separated: without it Git C-quotes non-ASCII
    # names (core.quotePath) and they would not match the watched patterns.
    out = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] -- fixed git arguments; revisions are passed as one argv item
        ["git", "diff", "--name-only", "--no-renames", "-z", f"{base}...{head}"],  # ruff: ignore[start-process-with-partial-path] -- git on PATH
        check=True,
        capture_output=True,
        cwd=cwd,
    ).stdout
    return [p for p in out.decode("utf-8", "surrogateescape").split("\0") if p]


def read_text(path: str) -> str:
    """Read a text file, or standard input for "-".

    Args:
        path: The file path, or "-".

    Returns:
        The text.
    """
    if path == "-":
        return sys.stdin.read()
    return pathlib.Path(path).read_text(encoding="utf-8")


def check(changed: list[str], body: str, out: TextIO = sys.stdout, err: TextIO = sys.stderr) -> int:
    """Check the PR description against the changed paths.

    Args:
        changed: The changed paths.
        body: The PR description.
        out: Where the success message goes.
        err: Where the failure messages go.

    Returns:
        The exit status.
    """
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
    # A placeholder that parses as a tag is still found, though not shown.
    (
        "template placeholder that parses as a tag",
        "Model-Impact: none -- <concrete reason the other side is unaffected> (TODO)\n",
        1,
    ),
    (
        "template placeholder that parses as a tag in an HTML block",
        "<details>\nModel-Impact: none -- <concrete reason the other side is unaffected> (TODO)\n</details>\n",
        1,
    ),
    ("valid with a non-placeholder tag in the reason", 'Model-Impact: none -- typo <span class="x">only</span>\n', 0),
    (
        "valid with a non-placeholder tag in an HTML block",
        "<details>\nModel-Impact: none -- typo <kbd>only</kbd>\n</details>\n",
        0,
    ),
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
    # A lone tag on a lazy line (outside the quote) starts a type 7 block,
    # which ends the quote: the declaration is shown, outside the quote.
    (
        "valid in a lone-tag block that ends a quote's lazy paragraph",
        "> Summary <!-- a\n<span>\nModel-Impact: none -- typo\n> -->\n",
        0,
    ),
    (
        "duplicate in a lone-tag block that ends a quote's lazy paragraph",
        "Model-Impact: updated -- step ↔ action\n\n> Summary <!-- a\n<span>\nModel-Impact: none -- typo\n> -->\n",
        1,
    ),
    (
        "valid indented line in a lone-tag block that ends a quote",
        "> Summary\n<span>\n    Model-Impact: none -- typo\n",
        0,
    ),
    (
        "lone tag inside the quote cannot interrupt its paragraph only",
        "> Summary <!-- a\n> <span>\n> Model-Impact: none -- typo\n> -->\n",
        1,
    ),
    # Raw HTML is tokenized as a browser does: attribute values, tags and
    # <pre>/<code> content are not body text, in HTML blocks and paragraphs.
    (
        "valid after a comment opener in an attribute",
        '<div title="<!--">Summary</div>\n\nModel-Impact: none -- typo\n',
        0,
    ),
    (
        "duplicate around a comment opener in an attribute",
        'Model-Impact: updated -- a ↔ b\n\n<div title="<!--">Summary</div>\n\nModel-Impact: none -- typo\n',
        1,
    ),
    (
        "declaration in a raw pre/code example only",
        "<details>\n<pre><code>\n    Model-Impact: none -- typo\n</code></pre>\n</details>\n",
        1,
    ),
    (
        "valid beside a raw pre/code example",
        (
            "<details>\n<pre><code>\n    Model-Impact: none -- typo\n"
            "</code></pre>\n</details>\n\nModel-Impact: none -- typo\n"
        ),
        0,
    ),
    (
        "valid after '>' and a comment opener in an attribute",
        '<div title="a>b <!--">Summary</div>\n\nModel-Impact: none -- typo\n',
        0,
    ),
    (
        "duplicate around '>' and a comment opener in an attribute",
        'Model-Impact: updated -- a ↔ b\n\n<div title="a>b <!--">Summary</div>\n\nModel-Impact: none -- typo\n',
        1,
    ),
    (
        "duplicate after an empty inline element",
        "Model-Impact: none -- typo\n\n<span></span>Model-Impact: updated -- a ↔ b\n",
        1,
    ),
    ("valid after an empty inline element", "<span></span>Model-Impact: none -- typo\n", 0),
    ("text before an inline element is not a line start only", "Summary <span></span>Model-Impact: none -- typo\n", 1),
    ("declaration in a multi-line attribute value only", '<div title="\nModel-Impact: none -- typo\n">x</div>\n', 1),
    ("declaration in an attribute left open only", '<div title="x\n\nModel-Impact: none -- typo\n', 1),
    ("valid with an attribute left open at the end", 'Model-Impact: none -- typo\n\n<div title="x\n', 0),
    ("valid after an unquoted tag left open at a block end", "<div title=x\n\nModel-Impact: none -- typo\n", 0),
    ("pre HTML block across a blank line only", "<pre>\n\nModel-Impact: none -- typo\n</pre>\n", 1),
    ("valid after an image alt with a code tag", "Summary ![a<code>](diagram.png)\nModel-Impact: none -- typo\n", 0),
    (
        "duplicate after an image alt with a code tag",
        "Model-Impact: updated -- step \u2194 action\n\nSummary ![a<code>](diagram.png)\nModel-Impact: none -- typo\n",
        1,
    ),
    (
        "valid beside an image alt that is a placeholder",
        "Model-Impact: none -- typo ![<concrete reason the other side is unaffected>](diagram.png)\n",
        0,
    ),
    (
        "duplicate beside an image alt that is a placeholder",
        (
            "Model-Impact: updated -- step \u2194 action\n\n"
            "Model-Impact: none -- typo ![<concrete reason the other side is unaffected>](diagram.png)\n"
        ),
        1,
    ),
    ("inline raw code in a paragraph only", "<code>Model-Impact: none -- typo</code>\n", 1),
    ("valid after inline raw code closes", "Summary <code>x\n</code>\nModel-Impact: none -- typo\n", 0),
    # A filtered closing tag is text too, so the declaration after it is not
    # at the start of a line.
    ("declaration after a filtered closing tag only", "<script>x\n</script>Model-Impact: none -- typo\n", 1),
    ("valid after a filtered closing tag on its own line", "<script>x\n</script>\nModel-Impact: none -- typo\n", 0),
    (
        "declaration after a filtered closing tag in a details block only",
        "<details>\n</textarea>Model-Impact: none -- typo\n</details>\n",
        1,
    ),
    (
        "valid after an unclosed filtered closing tag",
        "<details>\n</script\nModel-Impact: none -- typo\n</details>\n",
        0,
    ),
    ("valid after a filtered tag, which is text", "<script>x</script>\n\nModel-Impact: none -- typo\n", 0),
    # A comment or tag spanning lines is removed with its line breaks: the
    # text after it joins the line it opened on, kept whole.
    (
        "valid declaration split by a multi-line comment",
        "<details>\nModel-Impact: updated -- step <!-- note\n--> ↔ action\n</details>\n",
        0,
    ),
    # A removed <br> or block tag (such as <li>) still ends a line.
    ("declaration split by a br tag only", "Model-<br>Impact: none -- typo\n", 1),
    ("valid after a br tag", "Summary<br>Model-Impact: none -- typo\n", 0),
    ("duplicate split by a br tag", "Model-Impact: none -- typo<br>Model-Impact: updated -- a ↔ b\n", 1),
    (
        "duplicate in list items on one HTML line",
        "<ul><li>Model-Impact: none -- typo</li><li>Model-Impact: updated -- a ↔ b</li></ul>\n",
        1,
    ),
    ("valid in a list item on one HTML line", "<ul><li>Model-Impact: none -- typo</li><li>note</li></ul>\n", 0),
    # Only a tag that breaks a line in GitHub's rendered HTML does: <link>
    # is dropped and joins the text around it, "</li>" with no open <li> is
    # ignored, and <address> closes a paragraph but is dropped in a <div>.
    ("declaration joined to text by a dropped tag only", "Summary<link>Model-Impact: none -- typo\n", 1),
    ("valid declaration split by a dropped tag", "Model-<link>Impact: none -- typo\n", 0),
    (
        "valid beside a declaration joined by a dropped tag",
        "Model-Impact: updated -- step ↔ action\n\nSummary<link>Model-Impact: none -- typo\n",
        0,
    ),
    (
        "declaration joined by a dropped tag in an HTML block only",
        "<div>Summary<link>Model-Impact: none -- typo</div>\n",
        1,
    ),
    ("declaration after a closing tag with no open element only", "Summary</li>Model-Impact: none -- typo\n", 1),
    ("valid after a tag that closes the paragraph", "Summary<address>Model-Impact: none -- typo\n", 0),
    (
        "declaration after two tags that close the paragraph only",
        "Summary<address>x<address>Model-Impact: none -- typo\n",
        1,
    ),
    (
        "valid declaration split by a second tag that closes the paragraph",
        "Summary<address>Model-<address>Impact: none -- typo\n",
        0,
    ),
    (
        "declaration after a dropped tag in an HTML block only",
        "<div>Summary<address>Model-Impact: none -- typo</div>\n",
        1,
    ),
    ("valid after the closing tag of an open block", "<div>\n\nSummary</div>Model-Impact: none -- typo\n", 0),
    ("valid after a br tag in an HTML block", "<div>Summary<br>Model-Impact: none -- typo</div>\n", 0),
    ("declaration split by a br tag in an HTML block only", "<div>Model-<br>Impact: none -- typo</div>\n", 1),
    (
        "duplicate split by a multi-line br tag in an HTML block",
        '<div>Model-Impact: none -- typo<br\ntitle="x">Model-Impact: updated -- a ↔ b</div>\n',
        1,
    ),
    (
        "valid declaration split by a multi-line tag",
        '<details>\nModel-Impact: updated -- step <span\ntitle="x"> ↔ action\n</details>\n',
        0,
    ),
    (
        "valid declaration closed by a paragraph's inline comment",
        "<div>Model-Impact: updated -- step <!-- x\n\nnote <!-- y --> ↔ action\n",
        0,
    ),
    (
        "duplicate with a declaration split by a comment",
        "<details>\nModel-Impact: updated -- step <!-- note\n--> ↔ action\n</details>\n\nModel-Impact: none -- typo\n",
        1,
    ),
    (
        "text before a comment joins the declaration after it only",
        "<details>\nSummary <!-- note\n--> Model-Impact: none -- typo\n</details>\n",
        1,
    ),
    (
        "declaration inside a comment that joins lines only",
        "<details>\nSummary <!-- note\nModel-Impact: none -- typo\n--> end\n</details>\n",
        1,
    ),
    # A closing tag closes only an open element of its name: "</pre>" leaves
    # a <code> open.
    (
        "declaration in raw code after an unmatched closing tag only",
        "<code>\n</pre>\nModel-Impact: none -- typo\n</code>\n",
        1,
    ),
    (
        "valid beside raw code after an unmatched closing tag",
        "<code>\n</pre>\nModel-Impact: none -- typo\n</code>\n\nModel-Impact: updated -- a ↔ b\n",
        0,
    ),
    ("inline raw code after an unmatched closing tag only", "<code>x</pre>\nModel-Impact: none -- typo</code>\n", 1),
    # The '"' of a generated link closes an attribute value left open in raw
    # HTML: the link text and the lines after it are shown.
    (
        "valid after a link closes an open attribute",
        '<div title="unfinished\n\n[guide](url)\nModel-Impact: updated -- step ↔ action\n',
        0,
    ),
    (
        "duplicate after a link closes an open attribute",
        (
            'Model-Impact: none -- typo\n\n<div title="unfinished\n'
            "\n[guide](url)\nModel-Impact: updated -- step ↔ action\n"
        ),
        1,
    ),
    (
        "valid after an autolink closes an open attribute",
        '<div title="unfinished\n\nsee <https://example.org>\nModel-Impact: none -- typo\n',
        0,
    ),
    # An inline link's destination and title are attributes, not text, and
    # a processing instruction in a paragraph is hidden.
    (
        "valid after a tag in a link title",
        'Summary [guide](guide "<code>")\nModel-Impact: updated -- step ↔ action\n',
        0,
    ),
    (
        "duplicate after a tag in a link title",
        'Model-Impact: none -- typo\n\nSummary [guide](guide "<code>")\nModel-Impact: updated -- step ↔ action\n',
        1,
    ),
    (
        "declaration in a multi-line link title only",
        'Summary [guide](guide "notes\nModel-Impact: none -- typo\n")\n',
        1,
    ),
    (
        "valid beside a declaration in a multi-line link title",
        'Model-Impact: updated -- a ↔ b\n\nSummary [guide](guide "notes\nModel-Impact: none -- typo\n")\n',
        0,
    ),
    (
        "valid after a link title left open, which is text",
        'Summary [guide](guide "notes\nModel-Impact: none -- typo\n',
        0,
    ),
    # A link cannot contain a link: once "[guide](g)" forms, the outer "["
    # is text and so is the "(...)" after it. An image's label is its alt
    # attribute, not text.
    (
        "valid after a link nested in brackets",
        'Summary [outer [guide](g)](x "note\nModel-Impact: none -- typo\n")\n',
        0,
    ),
    # A link label shows its text without emphasis marks, escapes or
    # character references: the declaration inside it is displayed.
    ("declaration in a bold inline link label only", "[**Model-Impact: none -- typo**](doc)\n", 0),
    (
        "duplicate of a declaration in a bold inline link label",
        "Model-Impact: updated -- step ↔ action\n\n[**Model-Impact: none -- typo**](doc)\n",
        1,
    ),
    ("no declaration in a link label with an unmatched emphasis mark", "[*Model-Impact: none -- typo *](doc)\n", 1),
    (
        "declaration beside a link label with an unmatched emphasis mark",
        "Model-Impact: updated -- step ↔ action\n\n[*Model-Impact: none -- typo *](doc)\n",
        0,
    ),
    ("declaration in a four-mark strong link label only", "[****Model-Impact: none -- typo****](doc)\n", 0),
    (
        "duplicate of a declaration in a four-mark strong link label",
        "Model-Impact: updated -- step ↔ action\n\n[****Model-Impact: none -- typo****](doc)\n",
        1,
    ),
    (
        "declaration before a reference with a no-break-space label",
        "[Model-Impact: none -- typo]: doc\n\n[Model-Impact: none -- typo][\u00a0]\n",
        1,
    ),
    (
        "declaration beside a reference with a no-break-space label",
        (
            "Model-Impact: updated -- step ↔ action\n\n"
            "[Model-Impact: none -- typo]: doc\n\n[Model-Impact: none -- typo][\u00a0]\n"
        ),
        0,
    ),
    # Emphasis flanking uses GitHub's own whitespace and punctuation sets.
    ("emphasis closes after a symbol character", "[*Model-Impact: none -- typo\u2665*a](doc)\n", 0),
    ("emphasis closes after U+0085, which is not whitespace", "[*Model-Impact: none -- typo\u0085*](doc)\n", 0),
    ("emphasis closes after a vertical tab, which is not whitespace", "[*Model-Impact: none -- typo\v*](doc)\n", 0),
    ("emphasis closes after newer punctuation GitHub does not know", "[*Model-Impact: none -- typo\u2e43*a](doc)\n", 0),
    ("emphasis closes after U+1B4E, added in Unicode 16.0", "[*Model-Impact: none -- typo\u1b4e*a](doc)\n", 0),
    (
        "duplicate of a declaration in a label closing after U+1B4E",
        "Model-Impact: updated -- step ↔ action\n\n[*Model-Impact: none -- typo\u1b4e*a](doc)\n",
        1,
    ),
    ("emphasis closes after U+10D6E, added in Unicode 16.0", "[*Model-Impact: none -- typo\U00010d6e*a](doc)\n", 0),
    (
        "duplicate of a declaration in a label closing after U+10D6E",
        "Model-Impact: updated -- step ↔ action\n\n[*Model-Impact: none -- typo\U00010d6e*a](doc)\n",
        1,
    ),
    ("emphasis stays open after punctuation GitHub knows", "[*Model-Impact: none -- typo\u2e41*a](doc)\n", 1),
    (
        "emphasis stays open after U+166D, which GitHub counts as punctuation",
        "[*Model-Impact: none -- typo\u166d*a](doc)\n",
        1,
    ),
    ("emphasis stays open after a no-break space", "[*Model-Impact: none -- typo\u00a0*](doc)\n", 1),
    (
        "duplicate declaration in an emphasis label after a symbol character",
        "Model-Impact: updated -- step ↔ action\n\n[*Model-Impact: none -- typo\u2665*a](doc)\n",
        1,
    ),
    # A "~" beside an emphasis run is looked through, not taken as the neighbouring character.
    ("emphasis stays open before a strikethrough mark after the closer", "[_Model-Impact: none -- typo_~a~](doc)\n", 1),
    ("emphasis stays open before a lone tilde after the closer", "[_Model-Impact: none -- typo_~a](doc)\n", 1),
    ("emphasis closes after a tilde at the label end", "[*Model-Impact: none -- typo~**](doc)\n", 0),
    ("emphasis closes after a tilde before a letter", "[*Model-Impact: none -- typo~*a](doc)\n", 0),
    (
        "duplicate declaration in an emphasis label that closes after a tilde",
        "Model-Impact: updated -- step ↔ action\n\n[*Model-Impact: none -- typo~**](doc)\n",
        1,
    ),
    # A label of only U+00A0 (or a vertical tab) is a label GFM defines.
    (
        "declaration in a link to a no-break-space definition",
        "[\u00a0]: doc\n\n[Model-Impact: none -- typo][\u00a0]\n",
        0,
    ),
    (
        "duplicate declaration in a link to a no-break-space definition",
        "Model-Impact: updated -- step ↔ action\n\n[\u00a0]: doc\n\n[Model-Impact: none -- typo][\u00a0]\n",
        1,
    ),
    ("declaration in a link to a vertical-tab definition", "[\v]: doc\n\n[Model-Impact: none -- typo][\v]\n", 0),
    (
        "declaration beside a space-only definition that is not one",
        "Model-Impact: updated -- step ↔ action\n\n[ ]: doc\n\n[Model-Impact: none -- typo][ ]\n",
        0,
    ),
    (
        "declaration in a reference with a space label only",
        "[Model-Impact: none -- typo]: doc\n\n[Model-Impact: none -- typo][ ]\n",
        0,
    ),
    (
        "duplicate of a declaration in a reference with a space label",
        (
            "Model-Impact: updated -- step ↔ action\n\n"
            "[Model-Impact: none -- typo]: doc\n\n[Model-Impact: none -- typo][ ]\n"
        ),
        1,
    ),
    (
        "declaration after a long-s URL scheme in an open attribute",
        '<div title="unfinished\n\nhttp\u017f://example.com\nModel-Impact: none -- typo\n',
        1,
    ),
    (
        "declaration beside a long-s URL scheme in an open attribute",
        (
            "Model-Impact: updated -- step ↔ action\n\n"
            '<div title="unfinished\n\nhttp\u017f://example.com\nModel-Impact: none -- typo\n'
        ),
        0,
    ),
    (
        "declaration after an uppercase URL in an open attribute",
        '<div title="unfinished\n\nHTTP://example.com\nModel-Impact: none -- typo\n',
        0,
    ),
    (
        "duplicate of a declaration after an uppercase URL in an open attribute",
        (
            "Model-Impact: updated -- step ↔ action\n\n"
            '<div title="unfinished\n\nHTTP://example.com\nModel-Impact: none -- typo\n'
        ),
        1,
    ),
    (
        "declaration after a dot-only angle email domain in an open attribute",
        '<div title="unfinished\n\n<a@.>\nModel-Impact: none -- typo\n',
        1,
    ),
    (
        "declaration beside a dot-only angle email domain in an open attribute",
        ('Model-Impact: updated -- step ↔ action\n\n<div title="unfinished\n\n<a@.>\nModel-Impact: none -- typo\n'),
        0,
    ),
    (
        "declaration after a hyphen-only angle email domain in an open attribute",
        '<div title="unfinished\n\n<a@->\nModel-Impact: none -- typo\n',
        1,
    ),
    (
        "declaration beside a hyphen-only angle email domain in an open attribute",
        ('Model-Impact: updated -- step ↔ action\n\n<div title="unfinished\n\n<a@->\nModel-Impact: none -- typo\n'),
        0,
    ),
    (
        "declaration after a valid angle email in an open attribute",
        '<div title="unfinished\n\n<a@b.c>\nModel-Impact: none -- typo\n',
        0,
    ),
    (
        "duplicate of a declaration after a valid angle email in an open attribute",
        ('Model-Impact: updated -- step ↔ action\n\n<div title="unfinished\n\n<a@b.c>\nModel-Impact: none -- typo\n'),
        1,
    ),
    (
        "no declaration after marker character references in a link label",
        "[&#xE000;x&#xE001;Model-Impact: none -- typo](doc)\n",
        1,
    ),
    (
        "declaration beside marker character references in a link label",
        "Model-Impact: updated -- step ↔ action\n\n[&#xE000;x&#xE001;Model-Impact: none -- typo](doc)\n",
        0,
    ),
    ("declaration after a plain character reference in a link label", "[&#x41;Model-Impact: none -- typo](doc)\n", 1),
    (
        "declaration beside a character reference of a letter in a link label",
        "Model-Impact: updated -- step ↔ action\n\n[&#x41;Model-Impact: none -- typo](doc)\n",
        0,
    ),
    ("valid after many short links in one paragraph", "[x](doc) " * 200 + "\nModel-Impact: none -- typo\n", 0),
    ("declaration in an escaped hyphen in a link label only", "[Model\\-Impact: none -- typo](doc)\n", 0),
    (
        "duplicate of a declaration in an escaped hyphen in a link label",
        "Model-Impact: updated -- step ↔ action\n\n[Model\\-Impact: none -- typo](doc)\n",
        1,
    ),
    ("declaration in a character reference in a link label only", "[Model&#45;Impact: none -- typo](doc)\n", 0),
    (
        "duplicate of a declaration in a character reference in a link label",
        "Model-Impact: updated -- step ↔ action\n\n[Model&#45;Impact: none -- typo](doc)\n",
        1,
    ),
    (
        "declaration in a bold reference link label only",
        "[**Model-Impact: none -- typo**]: doc\n\n[**Model-Impact: none -- typo**]\n",
        0,
    ),
    (
        "duplicate of a declaration in a bold reference link label",
        (
            "Model-Impact: updated -- step ↔ action\n\n"
            "[**Model-Impact: none -- typo**]: doc\n\n[**Model-Impact: none -- typo**]\n"
        ),
        1,
    ),
    (
        "duplicate after a link nested in brackets",
        (
            "Model-Impact: updated -- step ↔ action\n\n"
            'Summary [outer [guide](g)](x "note\nModel-Impact: none -- typo\n")\n'
        ),
        1,
    ),
    ("declaration in an image's alt text only", "Summary ![a<br>Model-Impact: none -- typo](diagram.png)\n", 1),
    ("declaration in a multi-line alt text only", "Summary ![a\nModel-Impact: none -- typo](d.png)\n", 1),
    (
        "valid beside a declaration in an image's alt text",
        "Model-Impact: updated -- step ↔ action\n\nSummary ![a<br>Model-Impact: none -- typo](diagram.png)\n",
        0,
    ),
    ("valid after an image", "Summary ![a](d.png)<br>Model-Impact: none -- typo\n", 0),
    # An image's alt text is an attribute: a paragraph-closing tag in it does
    # not close the implicit paragraph, so the body tag still does.
    (
        "declaration after a body tag that follows an image alt tag",
        "Summary ![x<address>](img)<address>Model-Impact: none -- typo\n",
        0,
    ),
    (
        "duplicate after a body tag that follows an image alt tag",
        "Model-Impact: updated -- step ↔ action\n\nSummary ![x<address>](img)<address>Model-Impact: none -- typo\n",
        1,
    ),
    (
        "declaration in the title of a link around an image only",
        'Summary [![logo](a.png)](https://x.org "t\nModel-Impact: none -- typo\n")\n',
        1,
    ),
    ("declaration in a processing instruction only", "Summary <?example\nModel-Impact: none -- typo\n?>\n", 1),
    (
        "valid beside a declaration in a processing instruction",
        "Model-Impact: updated -- a ↔ b\n\nSummary <?example\nModel-Impact: none -- typo\n?>\n",
        0,
    ),
    (
        "valid after an unclosed processing instruction, which is text",
        "Summary <?example\nModel-Impact: none -- typo\n",
        0,
    ),
    # Only "<!" with uppercase letters and a space is a declaration in GFM:
    # "<!abc" is escaped text, in a paragraph or at a block's start.
    ("valid after a lowercase declaration, which is text", "Summary <!abc note\nModel-Impact: none -- typo\nend>\n", 0),
    (
        "duplicate after a lowercase declaration, which is text",
        "Model-Impact: updated -- step ↔ action\n\nSummary <!abc note\nModel-Impact: none -- typo\nend>\n",
        1,
    ),
    (
        "valid after a declaration-like word, which is text",
        "Summary <!ABCx note\nModel-Impact: none -- typo\nend>\n",
        0,
    ),
    (
        "declaration name then ideographic space is text",
        "Summary <!ABC\u3000note\nModel-Impact: none -- typo\nend>\n",
        0,
    ),
    ("declaration name then no-break space is text", "Summary <!ABC\u00a0note\nModel-Impact: none -- typo\nend>\n", 0),
    ("declaration name then tab hides", "Summary <!ABC\tnote\nModel-Impact: none -- typo\nend>\n", 1),
    ("declaration in a declaration only", "Summary <!ABC note\nModel-Impact: none -- typo\nend>\n", 1),
    ("declaration in a declaration at a line break only", "Summary <!ABC\nModel-Impact: none -- typo\nend>\n", 1),
    ("valid after a lowercase declaration line, which is text", "<!abc note\nModel-Impact: none -- typo\nend>\n", 0),
    ("declaration in a declaration block only", "<!ABC note\nModel-Impact: none -- typo\nend>\n", 1),
    ("declaration in a CDATA section only", "Summary <![CDATA[x\nModel-Impact: none -- typo\n]]>\n", 1),
    # Link reference definitions render nothing, multi-line titles included.
    (
        "declaration in a multi-line reference title only",
        '[guide]: https://example.org "The ` character:\nModel-Impact: none -- typo\n"\n',
        1,
    ),
    (
        "valid beside a declaration in a multi-line reference title",
        '[guide]: https://example.org "x\nModel-Impact: updated -- a ↔ b\n"\n\nModel-Impact: none -- typo\n',
        0,
    ),
    # A reference title's character references are decoded in the attribute,
    # so a decoded quote closes an open attribute (as on GitHub).
    (
        "valid after a decoded quote in a reference title closes an attribute",
        '[g]: doc "it&apos;s"\n\n<div title=\'unfinished\n\n[g]\nModel-Impact: none -- typo\n',
        0,
    ),
    (
        "duplicate after a decoded quote in a reference title closes an attribute",
        (
            'Model-Impact: updated -- step ↔ action\n\n[g]: doc "it&apos;s"\n'
            "\n<div title='unfinished\n\n[g]\nModel-Impact: none -- typo\n"
        ),
        1,
    ),
    (
        "valid after a reference with a one-line title",
        '[guide]: https://example.org "title"\nModel-Impact: none -- typo\n',
        0,
    ),
    ("valid after a reference without a title", "[guide]: https://example.org\nModel-Impact: none -- typo\n", 0),
    (
        "valid after a reference and a blank line",
        "[guide]: <https://example.org> 'title'\n\nModel-Impact: none -- typo\n",
        0,
    ),
    (
        "valid after an unclosed reference title, which is text",
        '[guide]: https://example.org "x\nModel-Impact: none -- typo\n',
        0,
    ),
    # A destination ends only at an ASCII space or control character, so a
    # Unicode space (U+3000 here) is part of it and the title after it counts.
    (
        "declaration in a reference title after a non-ASCII path only",
        '[guide]: docs/日本語　版 "notes\nModel-Impact: none -- typo\n"\n',
        1,
    ),
    (
        "valid beside a reference title after a non-ASCII path",
        'Model-Impact: updated -- a ↔ b\n\n[guide]: docs/日本語　版 "notes\nModel-Impact: none -- typo\n"\n',
        0,
    ),
    (
        "valid after a reference with a non-ASCII path",
        '[guide]: docs/日本語　版 "notes"\nModel-Impact: none -- typo\n',
        0,
    ),
    # A destination nests parentheses at most 32 deep, as on GitHub: at 33 the
    # reference (or inline link) is not one and the declaration is visible.
    (
        "declaration visible after a reference destination nested 33 deep",
        "[guide]: a" + "(" * 33 + "b" + ")" * 33 + ' "notes\nModel-Impact: none -- typo\n"\n',
        0,
    ),
    (
        "declaration hidden in a reference title after a destination nested 32 deep",
        "[guide]: a" + "(" * 32 + "b" + ")" * 32 + ' "notes\nModel-Impact: none -- typo\n"\n',
        1,
    ),
    (
        "declaration visible beside a valid one after a destination nested 33 deep",
        "Model-Impact: updated -- step ↔ action\n\n[guide]: a"
        + "(" * 33
        + "b"
        + ")" * 33
        + ' "notes\nModel-Impact: none -- typo\n"\n',
        1,
    ),
    (
        "declaration visible after an inline destination nested 33 deep",
        "[guide](a" + "(" * 33 + "b" + ")" * 33 + ' "notes\nModel-Impact: none -- typo\n")\n',
        0,
    ),
    (
        "declaration hidden in an inline title after a destination nested 32 deep",
        "[guide](a" + "(" * 32 + "b" + ")" * 32 + ' "notes\nModel-Impact: none -- typo\n")\n',
        1,
    ),
    ("valid after a label that is not a reference", "[note]:\nModel-Impact: none -- typo\n", 0),
    (
        "declaration only in a reference image alt",
        "[fig]: diagram.png\n\nSummary ![a<br>Model-Impact: none -- typo][fig]\n",
        1,
    ),
    (
        "declaration in a reference image alt beside a valid one",
        (
            "Model-Impact: updated -- step ↔ action\n\n[fig]: diagram.png\n"
            "\nSummary ![a<br>Model-Impact: none -- typo][fig]\n"
        ),
        0,
    ),
    (
        "declaration in a label with a reference link inside",
        '[guide]: g\n\nSummary [outer [guide]](x "note\nModel-Impact: none -- typo\n")\n',
        0,
    ),
    (
        "declaration beside a valid one in a label with a reference link inside",
        (
            "Model-Impact: updated -- step ↔ action\n\n[guide]: g\n\n"
            'Summary [outer [guide]](x "note\nModel-Impact: none -- typo\n")\n'
        ),
        1,
    ),
    ("declaration as ordinary link text", "[Model-Impact: none -- typo](doc)\n", 0),
    (
        "declaration as link text beside a valid one",
        "Model-Impact: updated -- step ↔ action\n\n[Model-Impact: none -- typo](doc)\n",
        1,
    ),
    ("declaration as reference link text", "[guide]: g\n\n[Model-Impact: none -- typo][guide]\n", 0),
    (
        "open double-quoted value not closed by a link example in a code span",
        '<div title="unfinished\n\n`[guide](url)`\nModel-Impact: none -- typo\n',
        1,
    ),
    (
        "open double-quoted value closed by a real inline link",
        '<div title="unfinished\n\n[guide](url)\nModel-Impact: none -- typo\n',
        0,
    ),
    (
        "open double-quoted value closed by a real reference link",
        '[guide]: doc\n\n<div title="unfinished\n\n[guide]\nModel-Impact: none -- typo\n',
        0,
    ),
    (
        "reference label with no-break space does not match a spaced definition",
        "[a b]: doc\n\n[Model-Impact: none -- typo][a\u00a0b]",
        1,
    ),
    (
        "reference label with no-break space does not match a spaced definition, another declaration",
        "Model-Impact: updated -- step ↔ action\n\n[a b]: doc\n\n[Model-Impact: none -- typo][a\u00a0b]",
        0,
    ),
    (
        "unfinished inline link falls back to a shortcut reference declaration",
        "[Model-Impact: none -- typo]: doc\n\n[Model-Impact: none -- typo](unfinished",
        0,
    ),
    (
        "unfinished inline link falls back to a shortcut reference declaration with another declaration",
        (
            "Model-Impact: updated -- step ↔ action\n\n"
            "[Model-Impact: none -- typo]: doc\n\n[Model-Impact: none -- typo](unfinished"
        ),
        1,
    ),
    (
        "open double-quoted value closed by a shortcut reference with an unfinished inline link",
        '[guide]: doc\n\n<div title="unfinished\n\n[guide](x\nModel-Impact: none -- typo\n',
        0,
    ),
    (
        "open double-quoted value closed by a shortcut reference with an unfinished inline link, another declaration",
        (
            "Model-Impact: updated -- step ↔ action\n\n[guide]: doc\n\n"
            '<div title="unfinished\n\n[guide](x\nModel-Impact: none -- typo\n'
        ),
        1,
    ),
    (
        "open double-quoted value not closed by an undefined reference",
        '<div title="unfinished\n\n[guide]\nModel-Impact: none -- typo\n',
        1,
    ),
    (
        "open double-quoted value not closed by a reference example in a code span",
        '[guide]: doc\n\n<div title="unfinished\n\n`[guide]`\nModel-Impact: none -- typo\n',
        1,
    ),
    (
        "open single-quoted value closed by an apostrophe in the text",
        "<div title='unfinished\n\nit's fine\nModel-Impact: none -- typo\n",
        0,
    ),
    (
        "open single-quoted value with no apostrophe stays open",
        "<div title='unfinished\n\nit is fine\nModel-Impact: none -- typo\n",
        1,
    ),
    (
        "open single-quoted value closed by an apostrophe in a code span",
        "<div title='unfinished\n\n`it's`\nModel-Impact: none -- typo\n",
        0,
    ),
    (
        "open value not closed by a bare URL without a domain",
        '<div title="unfinished\n\nhttps://.\nModel-Impact: none -- typo\n',
        1,
    ),
    (
        "open value closed by a bare URL with a domain",
        '<div title="unfinished\n\nhttps://a.b\nModel-Impact: none -- typo\n',
        0,
    ),
    (
        "open value not closed by a bare URL whose domain has an underscore",
        '<div title="unfinished\n\nhttps://a_b.c x\nModel-Impact: none -- typo\n',
        1,
    ),
    (
        "open value closed by an uppercase-scheme URL",
        '<div title="unfinished\n\nHTTP://example.com\nModel-Impact: none -- typo\n',
        0,
    ),
    (
        "open value closed by an uppercase-scheme URL, U-prefixed",
        (
            "Model-Impact: updated -- step ↔ action\n\n"
            '<div title="unfinished\n'
            "\nHTTP://example.com\nModel-Impact: none -- typo\n"
        ),
        1,
    ),
    (
        "open value closed by an ftp URL",
        '<div title="unfinished\n\nftp://example.com\nModel-Impact: none -- typo\n',
        0,
    ),
    (
        "open value closed by an ftp URL, U-prefixed",
        (
            "Model-Impact: updated -- step ↔ action\n\n"
            '<div title="unfinished\n'
            "\nftp://example.com\nModel-Impact: none -- typo\n"
        ),
        1,
    ),
    (
        "open value not closed by an email ending in a digit",
        '<div title="unfinished\n\na@b.c1\nModel-Impact: none -- typo\n',
        1,
    ),
    (
        "open value not closed by an email ending in a digit, U-prefixed",
        'Model-Impact: updated -- step ↔ action\n\n<div title="unfinished\n\na@b.c1\nModel-Impact: none -- typo\n',
        0,
    ),
    (
        "open value closed by an email with a digit inside the last label",
        '<div title="unfinished\n\na@b.c1d\nModel-Impact: none -- typo\n',
        0,
    ),
    (
        "open value closed by an email with a digit inside the last label, U-prefixed",
        'Model-Impact: updated -- step ↔ action\n\n<div title="unfinished\n\na@b.c1d\nModel-Impact: none -- typo\n',
        1,
    ),
    (
        "open value closed by an email with an underscore in the domain",
        '<div title="unfinished\n\na@b_c.d\nModel-Impact: none -- typo\n',
        0,
    ),
    (
        "open value closed by an email with an underscore in the domain, U-prefixed",
        'Model-Impact: updated -- step ↔ action\n\n<div title="unfinished\n\na@b_c.d\nModel-Impact: none -- typo\n',
        1,
    ),
    (
        'open value not closed by "www." alone',
        '<div title="unfinished\n\nwww.\nModel-Impact: none -- typo\n',
        1,
    ),
    (
        'open value closed by "www." and a domain',
        '<div title="unfinished\n\nwww.a\nModel-Impact: none -- typo\n',
        0,
    ),
    (
        "open single-quoted value closed by an apostrophe in a reference link title",
        "[guide]: doc \"it's fine\"\n\n<div title='unfinished\n\n[guide]\nModel-Impact: none -- typo\n",
        0,
    ),
    (
        "open double-quoted value closed by a double quote in a reference link title",
        '[guide]: doc \'say "hi"\'\n\n<div title="unfinished\n\n[guide]\nModel-Impact: none -- typo\n',
        0,
    ),
    (
        "open single-quoted value stays open over a reference link with a plain title",
        '[guide]: doc "fine"\n\n<div title=\'unfinished\n\n[guide]\nModel-Impact: none -- typo\n',
        1,
    ),
    (
        "pre closed by the end tag of its ancestor, declaration after it",
        "<div><pre>example</div>\n\nModel-Impact: none -- typo\n",
        0,
    ),
    (
        "pre closed by the end tag of its ancestor, duplicate declaration",
        "Model-Impact: updated -- a ↔ b\n\n<div><pre>example</div>\n\nModel-Impact: none -- typo\n",
        1,
    ),
    (
        "pre closed by the end tag of a removed ancestor, declaration after it",
        "<article><pre>example</article>\n\nModel-Impact: none -- typo\n",
        0,
    ),
    (
        "pre closed by the end tag of a removed ancestor, duplicate declaration",
        "Model-Impact: updated -- a ↔ b\n\n<article><pre>example</article>\n\nModel-Impact: none -- typo\n",
        1,
    ),
    (
        "pre closed by the end tag of a removed hgroup ancestor, declaration after it",
        "<hgroup><pre>example</hgroup>\n\nModel-Impact: none -- typo\n",
        0,
    ),
    (
        "pre closed by the end tag of a removed hgroup ancestor, duplicate declaration",
        "Model-Impact: updated -- step \u2194 action\n\n<hgroup><pre>example</hgroup>\n\nModel-Impact: none -- typo\n",
        1,
    ),
    (
        "declarations inside a pre that an unrelated end tag does not close",
        "<article><pre>\nModel-Impact: none -- typo\n</section>\n\nModel-Impact: updated -- a ↔ b\n",
        1,
    ),
    (
        "pre closed by its own end tag, declaration after it",
        "<div><pre>example</pre></div>\n\nModel-Impact: none -- typo\n",
        0,
    ),
    (
        "declaration inside a pre that an ancestor end tag does not close",
        "<div><pre>\nModel-Impact: none -- typo\n</div>\n\nModel-Impact: updated -- a ↔ b\n",
        0,
    ),
    (
        "pre closed by the end tag of the p that its start tag closed",
        "<div><p><pre>x</p>\nModel-Impact: none -- typo\n",
        1,
    ),
    (
        "code reopened after the end tag of its ancestor stays code",
        "<p><code>x</p>\nModel-Impact: none -- typo\n",
        1,
    ),
    (
        "code closed by its own end tag after an ancestor end tag",
        "<div><code>x</div></code>\nModel-Impact: none -- typo\n",
        0,
    ),
    (
        "closing tag name with U+017F is not a filtered tag, so the declaration shows",
        "<details>\n</\u017fcript>Model-Impact: none -- typo\n</details>\n",
        0,
    ),
    (
        "closing tag name with U+017F, duplicate declaration",
        "Model-Impact: updated -- a ↔ b\n\n<details>\n</\u017fcript>Model-Impact: none -- typo\n</details>\n",
        1,
    ),
    (
        "U+017F in a type 1 start tag is not an HTML block, so the fenced declaration shows",
        "<\u017fcript>\n```\nModel-Impact: none -- typo\n```\n",
        1,
    ),
    (
        "U+017F in a type 1 start tag, duplicate declaration",
        "Model-Impact: updated -- step ↔ action\n\n<\u017fcript>\n```\nModel-Impact: none -- typo\n```\n",
        0,
    ),
    (
        "U+212A in a type 6 start tag is not an HTML block, so the fenced declaration shows",
        "<bloc\u212aquote>\n```\nModel-Impact: none -- typo\n```\n",
        1,
    ),
    (
        "U+212A in a type 6 start tag, duplicate declaration",
        "Model-Impact: updated -- step ↔ action\n\n<bloc\u212aquote>\n```\nModel-Impact: none -- typo\n```\n",
        0,
    ),
    (
        "closing script tag with a Unicode space is not escaped, so the declaration shows",
        "<details>\n</script\u3000>Model-Impact: none -- typo\n</details>\n",
        0,
    ),
    (
        "closing script tag with a Unicode space, duplicate declaration",
        "Model-Impact: updated -- a ↔ b\n\n<details>\n</script\u3000>Model-Impact: none -- typo\n</details>\n",
        1,
    ),
    (
        "closing script tag with an ASCII space is escaped, so the declaration is hidden",
        "<details>\n</script >Model-Impact: none -- typo\n</details>\n",
        1,
    ),
    (
        "closing script tag with an ASCII space is escaped, a declaration beside it counts once",
        "Model-Impact: updated -- a ↔ b\n\n<details>\n</script >Model-Impact: none -- typo\n</details>\n",
        0,
    ),
    (
        "closing script tag with a form feed is not escaped",
        "<details>\n</script\x0c>Model-Impact: none -- typo\n</details>\n",
        0,
    ),
    (
        "self-closing script tag is escaped",
        "<details>\n<script/>Model-Impact: none -- typo\n</details>\n",
        1,
    ),
    (
        "a tag whose name is followed by a slash and more is not escaped",
        "<details>\n<textarea/x>Model-Impact: none -- typo\n</details>\n",
        0,
    ),
    (
        "a tag name runs past a Unicode space, so it does not break the line",
        "<details>\nIntro <div\u3000x>Model-Impact: none -- typo\n</details>\n",
        1,
    ),
    (
        "marker character inside the key is kept and breaks the declaration",
        "Model-\ue000Impact: none -- typo\n",
        1,
    ),
    (
        "marker character inside the key does not fabricate a second declaration",
        "Model-Impact: updated -- a ↔ b\n\nModel-\ue000Impact: none -- typo\n",
        0,
    ),
    (
        "reference label with U+E002 does not match a use label with U+E000",
        "[\ue002]: g\n\n[Model-Impact: none -- typo][\ue000]\n",
        1,
    ),
    (
        "reference label with U+E002 does not match a use label with U+E000, U-prefixed",
        "Model-Impact: updated -- step ↔ action\n\n[\ue002]: g\n\n[Model-Impact: none -- typo][\ue000]\n",
        0,
    ),
    (
        "reference label with U+E003 does not match a use label with U+E001",
        "[\ue003]: g\n\n[Model-Impact: none -- typo][\ue001]\n",
        1,
    ),
    (
        "reference label with U+E003 does not match a use label with U+E001, U-prefixed",
        "Model-Impact: updated -- step ↔ action\n\n[\ue003]: g\n\n[Model-Impact: none -- typo][\ue001]\n",
        0,
    ),
    (
        "reference label with U+E000 matches a use label with U+E000",
        "[\ue000]: g\n\n[Model-Impact: none -- typo][\ue000]\n",
        0,
    ),
    (
        "reference label with U+E000 matches a use label with U+E000, U-prefixed",
        "Model-Impact: updated -- step ↔ action\n\n[\ue000]: g\n\n[Model-Impact: none -- typo][\ue000]\n",
        1,
    ),
    (
        "closing marker character inside the key is kept and breaks the declaration",
        "Model-\ue001Impact: none -- typo\n",
        1,
    ),
    (
        "placeholder glued before a second declaration does not hide it",
        "Model-Impact: updated -- a ↔ b\n\n<concrete reason the other side is unaffected>Model-Impact: none -- typo\n",
        1,
    ),
    (
        "placeholder glued before a second declaration in an HTML block does not hide it",
        (
            "<div>\nModel-Impact: updated -- a ↔ b\n\n"
            "<concrete reason the other side is unaffected>Model-Impact: none -- typo\n</div>\n"
        ),
        1,
    ),
    (
        "placeholder before the only declaration in an HTML block is not part of it",
        "<div>\n<concrete reason the other side is unaffected>Model-Impact: none -- typo\n</div>\n",
        0,
    ),
    (
        "placeholder before the only declaration in a paragraph is not part of it",
        "<concrete reason the other side is unaffected>Model-Impact: none -- typo\n",
        0,
    ),
    (
        "known placeholder inside the reason is rejected",
        "Model-Impact: none -- <concrete reason the other side is unaffected> typo\n",
        1,
    ),
    (
        "known placeholder inside the reason of a declaration in an HTML block is rejected",
        "<div>\nModel-Impact: none -- <concrete reason the other side is unaffected> typo\n</div>\n",
        1,
    ),
    (
        "placeholder glued before a declaration in code is not counted",
        (
            "Model-Impact: updated -- a ↔ b\n\n```\n"
            "<concrete reason the other side is unaffected>Model-Impact: none -- typo\n```\n"
        ),
        0,
    ),
    (
        "placeholder glued before a declaration in a comment is not counted",
        (
            "Model-Impact: updated -- a ↔ b\n\n<!--\n"
            "<concrete reason the other side is unaffected>Model-Impact: none -- typo\n-->\n"
        ),
        0,
    ),
    (
        "placeholder glued before a declaration in a reference title is not counted",
        (
            'Model-Impact: updated -- a ↔ b\n\n[g]: d "t\n'
            '<concrete reason the other side is unaffected>Model-Impact: none -- typo\n"\n'
        ),
        0,
    ),
    (
        "declaration in a reference title after a path with DEL only",
        '[guide]: docs/a\x7fb "notes\nModel-Impact: none -- typo\n"\n',
        1,
    ),
    (
        "valid beside a reference title after a path with DEL",
        'Model-Impact: updated -- a ↔ b\n\n[guide]: docs/a\x7fb "notes\nModel-Impact: none -- typo\n"\n',
        0,
    ),
    (
        "valid after a reference with a path with DEL",
        "[guide]: docs/a\x7fb\nModel-Impact: none -- typo\n",
        0,
    ),
    (
        "declaration in an inline link title after a path with DEL only",
        '[guide](docs/a\x7fb "notes\nModel-Impact: none -- typo\n")\n',
        1,
    ),
    (
        "valid beside an inline link title after a path with DEL",
        'Model-Impact: updated -- a ↔ b\n\n[guide](docs/a\x7fb "notes\nModel-Impact: none -- typo\n")\n',
        0,
    ),
    (
        "declaration in a reference title after a path with a control character only",
        '[guide]: docs/a\x01b "notes\nModel-Impact: none -- typo\n"\n',
        1,
    ),
    (
        "valid after a reference whose path ends at a tab",
        '[guide]: docs/a\t"notes"\nModel-Impact: none -- typo\n',
        0,
    ),
    ("valid after many unclosed image openers", "Summary " + "![" * 50 + "\nModel-Impact: none -- typo\n", 0),
    (
        "declaration after many unclosed U-prefixed image openers",
        "Summary " + "U![" * 50 + "\nModel-Impact: none -- typo\n",
        0,
    ),
    (
        "declaration in an alt text after many unclosed image openers",
        "Summary " + "![" * 50 + " ![a](d.png)\nModel-Impact: none -- typo\n",
        0,
    ),
    (
        "declaration only in an alt text after unclosed image openers",
        "Summary " + "![" * 20 + "![a<br>Model-Impact: none -- typo](d.png)\n",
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
# The most memory the unclosed-image-opener check may peak at.
IMAGE_OPENER_PEAK_BYTES = 180_000
UNWATCHED_PATHS = ("skills/issue-to-pr/SKILL.md", "spec.md", "docs/README.md")


def self_test() -> int:  # ruff: ignore[complex-structure] -- a flat sequence of independent checks
    """Run the fixtures and the git and memory checks.

    Returns:
        The exit status: 0 when every case passes.
    """
    failures: list[str] = []
    sink = io.StringIO()
    table_error = unicode_table_error()
    if table_error:
        failures.append(f"unicode table: {table_error}")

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

    # Image-label state saving must not copy the rest of the paragraph for
    # every opener: unclosed "![" openers may only cost memory linear in n.
    tracemalloc.start()
    tracemalloc.reset_peak()
    prose_lines("![" * 400)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    if peak > IMAGE_OPENER_PEAK_BYTES:
        failures.append(f"unclosed image openers: peak {peak} bytes, expected under {IMAGE_OPENER_PEAK_BYTES}")

    # Real git output: non-ASCII and space-containing paths must not be
    # C-quoted, and a rename must report its watched source path.
    with tempfile.TemporaryDirectory() as repo:
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]

        def run(*args: str) -> str:
            return subprocess.run([*git, *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()  # ruff: ignore[subprocess-without-shell-equals-true] -- fixed git arguments

        run("init", "-q")
        (pathlib.Path(repo) / "spec").mkdir(parents=True)
        (pathlib.Path(repo) / "docs").mkdir(parents=True)
        (pathlib.Path(repo) / "spec" / "old.md").write_text("model notes\n" * 20, encoding="utf-8")
        run("add", "-A")
        run("commit", "-q", "-m", "base")
        base = run("rev-parse", "HEAD")
        for name in ("日本語.md", "with space.md"):
            (pathlib.Path(repo) / "spec" / name).write_text("x\n", encoding="utf-8")
        run("mv", "spec/old.md", "docs/old.md")
        run("add", "-A")
        run("commit", "-q", "-m", "head")
        head = run("rev-parse", "HEAD")
        changed = changed_from_git(base, head, cwd=repo)
        failures.extend(
            f"git diff: {path!r} missing from {changed!r}"
            for path in ("spec/日本語.md", "spec/with space.md", "spec/old.md")
            if path not in changed
        )
        expect("git paths need a declaration", changed, "", 1)

    sink.close()
    for failure in failures:
        sys.stderr.write(f"model-impact self-test: FAIL {failure}\n")
    if failures:
        return 1
    total = len(FIXTURES) + len(WATCHED_PATHS) + len(UNWATCHED_PATHS) + 1
    sys.stdout.write(f"model-impact self-test: OK ({total} cases)\n")
    return 0


def main() -> int:
    """Run the check or the self-test from the command line.

    Returns:
        The exit status.
    """
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--base")
    parser.add_argument("--head")
    parser.add_argument("--changed-files")
    parser.add_argument("--body-file")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    sys.stdout.reconfigure(line_buffering=True)

    table_error = unicode_table_error()
    if table_error:
        sys.stderr.write(f"model-impact: {table_error}\n")
        return 1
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
