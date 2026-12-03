# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Template placeholder: corroborate an agent's verdict, then make the one write.

``check`` takes the final fenced block of the accepted
``session-summary.md`` as the verdict: a top-level ``json`` block of
plain JSON with nothing fenced after it. It refuses one that is not
about this target in every identity field, writes ``check.json`` with
the session's usage from ``bot_evidence.session_usage``, and prints
``approvable=true`` when the write mint may run. ``apply`` turns the
check into ``result.json``: a dry run records what it would have
done, a live run makes the write.
The session is hostile input whatever its name says; replace
``perform_write`` with the bot's live validation and its one write.
"""

from __future__ import annotations

import argparse
import json
import math
import re
from pathlib import Path
from typing import Any, cast

from bot_evidence import MAX_SUMMARY_BYTES, MAX_USAGE_BYTES, read_regular, session_usage

SCHEMA = 1
AGENT_VERDICTS = frozenset({"act", "needs-human"})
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
IDENTITY = ("key", "repository", "number", "head_sha")
# The verdict's lists, bounded as the review bot bounds them.
LIST_FIELDS = ("findings", "injection_attempts")
MAX_LISTED = 20
MAX_ENTRY_CHARS = 400
INJECTION_REPORTED = "the agent reported an injection attempt"
USAGE_FIELDS = ("premium_requests", "agent_seconds", "usage")


def load_json(path: Path) -> dict[str, Any]:
    """Read a bounded JSON object written by a trusted step."""
    parsed: Any = json.loads(read_regular(path, MAX_SUMMARY_BYTES))
    if not isinstance(parsed, dict):
        raise ValueError(f"{path.name} is not an object")
    return cast("dict[str, Any]", parsed)


def write_json(path: Path, data: dict[str, Any]) -> None:
    """Write one JSON object, creating its directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def find_target(selection: dict[str, Any], key: str) -> dict[str, Any]:
    """The selection entry this matrix key names; absence is a failure."""
    targets = cast("list[dict[str, Any]]", selection.get("targets", []))
    matches = [t for t in targets if t.get("key") == key]
    if len(matches) != 1:
        raise ValueError(f"selection has no single target {key!r}")
    return matches[0]


def html_block_end(summary: str, tag: int, known_end: int) -> int:
    """Where an HTML block that may start at ``tag`` has surely ended.

    Never too early, which is the side the walk can afford to err on:
    at the next blank line, or after the text that ends the block's
    kind, whichever comes later. A line that could start a block may
    start none, and then the answer is late and costs a refusal at
    most. Past ``known_end`` the search starts there, so a run of such
    lines is read once and never once each.
    """
    start = max(tag, known_end)
    blank = BLANK_LINE_RE.search(summary, start)
    end = blank.start() if blank else len(summary)
    kind = HTML_KIND_RE.match(summary, tag)
    if kind is not None and kind.lastindex is not None:
        closer = HTML_ENDS[kind.lastindex - 1].search(summary, start)
        end = max(end, closer.end() if closer else len(summary))
    return end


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
    html_end = 0
    for fence in FENCE_RE.finditer(summary):
        if fence[2] is None:
            if opener is None and html_end < len(summary):
                html_end = html_block_end(summary, fence.end(1), html_end)
        elif fence.start() < html_end:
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


def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """A JSON object from its members; a repeated key is an error.

    The parser would keep the last value where a reader sees the first.
    """
    members = dict(pairs)
    if len(members) != len(pairs):
        raise ValueError("the verdict block repeats a key")
    return members


def refuse_constant(name: str) -> None:
    """Refuse NaN and the infinities, which the parser reads and JSON lacks."""
    raise ValueError(f"the verdict block holds {name}")


def finite_float(text: str) -> float:
    """A JSON number as a float; one past a float's range is an error.

    The parser would read ``1e309`` as an infinity without complaint.
    """
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("the verdict block holds a number no float can carry")
    return value


def verdict_block(summary: str) -> dict[str, Any] | None:
    """The final fenced block of the session summary as an object, or None.

    The block must be plain JSON: a key repeated at any depth, a
    constant JSON lacks, or a number no float can carry gives no
    verdict.
    """
    body = final_json_block(summary)
    if body is None:
        return None
    try:
        parsed: Any = json.loads(
            body,
            object_pairs_hook=unique_object,
            parse_constant=refuse_constant,
            parse_float=finite_float,
        )
    except (ValueError, RecursionError):
        return None
    return cast("dict[str, Any]", parsed) if isinstance(parsed, dict) else None


def entry_text(value: object) -> str:
    """One reported entry as text: a string as it is, else compact JSON; cut."""
    if isinstance(value, str):
        return value[:MAX_ENTRY_CHARS]
    try:
        return json.dumps(value)[:MAX_ENTRY_CHARS]
    except RecursionError:
        return ""


def listed(block: dict[str, Any] | None, field: str) -> list[Any]:
    """The first MAX_LISTED entries of a verdict list; none when it is not one."""
    value = block.get(field) if block else None
    return cast("list[Any]", value)[:MAX_LISTED] if isinstance(value, list) else []


def finding_record(item: object) -> dict[str, str]:
    """One finding as a bounded area and note.

    A bare entry is the note, and so is a whole object that carries no
    ``note``, as compact JSON, so a finding of the wrong shape still
    reaches a human.
    """
    finding = cast("dict[str, Any]", item) if isinstance(item, dict) else {"note": item}
    return {
        "area": entry_text(finding.get("area", "")),
        "note": entry_text(finding["note"] if "note" in finding else finding),
    }


def same(claimed: object, trusted: object) -> bool:
    """Whether a verdict's value is the trusted one in type and value.

    ``true`` and ``1.0`` equal 1 in Python and must not stand for it.
    """
    return type(claimed) is type(trusted) and claimed == trusted


def check_verdict(target: dict[str, Any], block: dict[str, Any] | None) -> list[str]:
    """Reasons the verdict cannot be acted on; empty means it may be."""
    if block is None:
        return ["the session ended without a verdict block"]
    faults = (
        (not same(block.get("schema"), SCHEMA), "verdict schema is not 1"),
        *(
            (not same(block.get(f), target[f]), f"verdict names a different {f}")
            for f in IDENTITY
        ),
        (block.get("verdict") not in AGENT_VERDICTS, "verdict token is unknown"),
        (not isinstance(block.get("summary"), str), "verdict has no summary text"),
        *(
            (
                f in block and not isinstance(block[f], list),
                f"verdict {f} is not a list",
            )
            for f in LIST_FIELDS
        ),
        (bool(listed(block, "injection_attempts")), INJECTION_REPORTED),
    )
    return [reason for faulty, reason in faults if faulty]


def read_usage(session_dir: Path) -> dict[str, Any]:
    """The session's spend and token usage; nulls when usage.json is unreadable."""
    try:
        raw = read_regular(session_dir / "usage.json", MAX_USAGE_BYTES)
        parsed: Any = json.loads(raw)
    except (OSError, ValueError, RecursionError):
        parsed = None
    return session_usage(parsed)


def check(args: argparse.Namespace) -> None:
    """Write check.json and the step summary; print the approvable flag."""
    target = find_target(load_json(args.selection), args.key)
    block, reasons = None, [args.failure] if args.failure else []
    if not args.failure:
        text = read_regular(args.session_dir / "session-summary.md", MAX_SUMMARY_BYTES)
        block = verdict_block(text.decode("utf-8", errors="replace"))
        reasons = check_verdict(target, block)
    approvable = not reasons and block is not None and block["verdict"] == "act"
    checked: dict[str, Any] = {"schema": SCHEMA, "approvable": approvable}
    checked["target"] = {k: target[k] for k in IDENTITY}
    checked["verdict"] = "failed" if args.failure else "needs-human"
    checked["summary"] = str(block.get("summary", ""))[:2000] if block else None
    checked["findings"] = [finding_record(f) for f in listed(block, "findings")]
    attempts = listed(block, "injection_attempts")
    checked["injection_attempts"] = [entry_text(a) for a in attempts]
    checked.update(
        session_usage(None) if args.failure else read_usage(args.session_dir)
    )
    write_json(args.output, {**checked, "reasons": reasons})
    state = "approvable" if approvable else "not approvable"
    heading = f"### `{target['repository']}#{target['number']}`: {state}\n\n"
    notes = "".join(f"- {reason}\n" for reason in reasons)
    args.summary.write_text(heading + notes, encoding="utf-8")
    print(f"approvable={'true' if approvable else 'false'}")


def perform_write(target: dict[str, Any], summary: str | None) -> str | None:
    """Template placeholder: the bot's one write, returning its URL or None."""
    del target, summary
    return None


def apply(args: argparse.Namespace) -> None:
    """Write result.json from the check, making the write on the live path."""
    checked = load_json(args.check)
    target = cast("dict[str, Any]", checked["target"])
    verdict, url = str(checked["verdict"]), None
    reasons = [str(r) for r in cast("list[Any]", checked["reasons"])]
    if checked["approvable"] and args.dry_run:
        verdict = "would-do"
    elif checked["approvable"]:
        url = perform_write(target, checked.get("summary"))
        verdict = "done" if url else "needs-human"
        reasons += [] if url else ["the template placeholder makes no write"]
    result: dict[str, Any] = {"schema": SCHEMA, **target, "verdict": verdict}
    result.update(reasons=reasons, summary=checked.get("summary"), write_url=url)
    result.update({field: checked.get(field, []) for field in LIST_FIELDS})
    result.update({field: checked.get(field) for field in USAGE_FIELDS})
    result.update(dry_run=args.dry_run, run_attempt=args.run_attempt)
    write_json(args.output, {**result, "run_url": args.run_url})
    print(f"apply: {target['repository']}#{target['number']} -> {verdict}")


def main(argv: list[str] | None = None) -> None:
    """Dispatch check or apply."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    checker = commands.add_parser("check", help="corroborate the session verdict")
    for flag in ("--selection", "--session-dir", "--output", "--summary"):
        checker.add_argument(flag, type=Path, required=True)
    checker.add_argument("--key", required=True)
    checker.add_argument("--failure", default="")
    applier = commands.add_parser("apply", help="write result.json; live runs act")
    for flag in ("--check", "--output"):
        applier.add_argument(flag, type=Path, required=True)
    applier.add_argument("--run-url", required=True)
    applier.add_argument("--run-attempt", type=int, required=True)
    applier.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        check(args) if args.command == "check" else apply(args)
    except (OSError, ValueError, KeyError) as exc:
        parser.exit(1, f"apply: {ascii(str(exc))}\n")


if __name__ == "__main__":
    main()
