# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Find the final fenced block of a session summary, as CommonMark would.

``apply.py`` reads the verdict from the block ``final_json_block``
returns. The summary is hostile input: the whole session sits in it,
examples and tool output included, and the walk must never take a
block's content, or a fence that is no fence, for the verdict. It
follows fences as CommonMark does, gives no verdict where it cannot
tell, and reads the summary in one pass.
"""

from __future__ import annotations

import re

# The walk must agree with CommonMark on whether a block is open:
# where the two differ, a block's content passes for a block. So a
# fence has at most three spaces of indentation, and a backtick fence
# no backtick after its run. The same pattern finds a line that may
# start an HTML block, which holds fences as plain lines. The
# verdict's own two fence lines start at the first column. Every fence
# counts, not only completed json blocks: otherwise a truncated or
# mislabelled final answer falls back to an earlier block, such as the
# prompt's example. The quantifiers are possessive, so a failed match
# never gives characters back and no line is read more than twice.
FENCE_RE = re.compile(
    r"^( {0,3}+)(?:(`{3,}+(?=[^`\n]*+$)|~{3,}+)([^\n]*+)$|(?=<[A-Za-z/!?]))",
    re.MULTILINE,
)
# What may surround a fence's label, or follow a closing fence.
BLANKS = " \t"
# What any fence starts with, wherever on a line it sits.
FENCE_RUN_RE = re.compile(r"`{3}|~{3}")
# An indented opener may sit in a list item, which a line indented
# less would end, and the block with it. By the opener's indentation:
# such a line, blank ones aside.
SHALLOW_RES = {
    indent: re.compile(rf"^ {{0,{indent - 1}}}+(?=[^ \t\n])", re.MULTILINE)
    for indent in (1, 2, 3)
}
# An HTML block runs to a blank line or, for the five kinds below, to
# the line that ends its kind, blank lines or not.
BLANK_LINE_RE = re.compile(r"^[ \t]*+$", re.MULTILINE)
HTML_KIND_RE = re.compile(
    r"<(?:(!--)|(\?)|(!\[CDATA\[)|(![A-Za-z])|((?i:script|pre|style|textarea)))"
)
HTML_ENDS = (
    re.compile(r"-->"),
    re.compile(r"\?>"),
    re.compile(r"\]\]>"),
    re.compile(r">"),
    re.compile(r"(?i)</(?:script|pre|style|textarea)>"),
)


class HtmlBlocks:
    """How far the HTML blocks a summary may hold run, each search made once.

    A line that may start a block asks where that block ends: at the
    next blank line, or after the text that ends its kind, whichever
    comes later. The lines arrive in order, so the place a search
    matched answers for every later line before it. Keeping it means
    no stretch of the summary is searched twice for the same thing,
    however many such lines stand before one long blank line or one
    distant ending.
    """

    def __init__(self, summary: str) -> None:
        """Start with no block seen."""
        self.summary = summary
        self.end = 0
        self.found: dict[re.Pattern[str], tuple[int, int]] = {}

    def first(self, pattern: re.Pattern[str], at: int) -> tuple[int, int]:
        """The span of the first match at or after ``at``; the summary's end if none."""
        span = self.found.get(pattern)
        if span is None or span[0] < at:
            match = pattern.search(self.summary, at)
            span = match.span() if match else (len(self.summary), len(self.summary))
            self.found[pattern] = span
        return span

    def start(self, tag: int) -> None:
        """Take in a line that may start a block at ``tag``.

        ``end`` moves to where that block has surely ended, and never
        back: a line that starts no block makes the answer late, which
        costs a refusal at most.
        """
        end = self.first(BLANK_LINE_RE, tag)[0]
        kind = HTML_KIND_RE.match(self.summary, tag)
        if kind is not None and kind.lastindex is not None:
            end = max(end, self.first(HTML_ENDS[kind.lastindex - 1], tag)[1])
        self.end = max(self.end, end)


def closes(opener: re.Match[str], fence: re.Match[str]) -> bool:
    """Whether ``fence`` closes the block ``opener`` began.

    The same character, at least as long, with blanks alone after it.
    Lengths come from offsets, so a long opener is never copied again
    for each fence inside its block.
    """
    start, end = fence.span(2)
    return (
        fence.string[start] == opener.string[opener.start(2)]
        and end - start >= opener.end(2) - opener.start(2)
        and not fence[3].strip(BLANKS)
    )


def left_its_container(opener: re.Match[str], closer: re.Match[str]) -> bool:
    """Whether a list item holding an indented block may have ended inside it.

    A line indented less than the opener, the closer included, would
    end such an item. What looks like the block's closer may then open
    a block instead, and nothing after it can be trusted.
    """
    indent = len(opener[1])
    if not indent:
        return False
    shallow = SHALLOW_RES[indent].search(opener.string, opener.end(), closer.end())
    return shallow is not None


def final_json_block(summary: str) -> str | None:
    """The body of the summary's final fenced block, when it is closed json.

    One pass pairs each opener with its closer; fences inside a block
    are its content, whatever their indentation. The verdict is the
    final block, json, with both fence lines at the first column. An
    unterminated final fence, a final block of any other kind, or one
    with an indented fence line, which may be a list item's content,
    yields None.

    The walk follows blocks as CommonMark does, and where it cannot
    tell, there is no verdict: a fence inside what may be an HTML
    block, and an indented block with a line indented less than its
    opener, which may have ended a list item and the block with it.

    Nor is there one when a run of three backticks or tildes sits
    anywhere after the final block: no fence the walk follows can come
    after that block, so the run is a fence in a blockquote or behind
    a list marker, one indented as code, or stray text, and an answer
    written there must not fall back to this block. Lines end as
    CommonMark ends them, at a lone carriage return too, and a leading
    byte order mark is dropped, as a parser may drop it: an opener
    must not hide behind either.
    """
    summary = summary.removeprefix("\ufeff")
    summary = summary.replace("\r\n", "\n").replace("\r", "\n")
    opener: re.Match[str] | None = None
    body: str | None = None
    tail = 0
    html = HtmlBlocks(summary)
    for fence in FENCE_RE.finditer(summary):
        if fence[2] is None:
            if opener is None:
                html.start(fence.end(1))
        elif fence.start() < html.end:
            return None
        elif opener is None:
            opener, body = fence, None
        elif closes(opener, fence):
            if left_its_container(opener, fence):
                return None
            if opener[3].strip(BLANKS) == "json" and not (opener[1] or fence[1]):
                body, tail = summary[opener.end() : fence.start()], fence.end()
            opener = None
    if opener is not None or FENCE_RUN_RE.search(summary, tail):
        return None
    return body
