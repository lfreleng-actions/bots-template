# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Template placeholder: gather every target's result into one report and the ledger.

The report job runs this from the trusted assets checkout once the
apply matrix has finished. It reads the selection evidence, every
``result.json`` the apply entries uploaded, and the prior ledger, and
writes ``report.md`` for the step summary, ``report.json`` for the
run artifact, and the next run's ``ledger.json`` through ``ledger``.

A selected target with no result is reported as ``missing`` and not
recorded, so the next run looks at it again. The session spend and
token usage the results carry are summed through ``bot_evidence``,
which checks each figure again, and the report says how many
sessions recorded any and what the run requested of the model.
Extend ``row_for`` and ``describe`` with the columns the bot's
results carry; the shape of the ledger entries stays as ``ledger.py``
defines it.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, cast

import ledger
from bot_evidence import (
    MAX_SUMMARY_BYTES,
    dropped_models,
    read_regular,
    recorded_usage,
    spend_totals,
    usage_totals,
)

SCHEMA = 1
MAX_RESULT_BYTES = 1024 * 1024
# The verdicts that make a target a skip next run; a bot names its own.
RECORDED_VERDICTS = frozenset({"done", "would-do", "needs-human"})
# The usage table, in column order: a total's field and its heading.
USAGE_COLUMNS = (
    ("model", "Model"),
    ("sessions", "Sessions"),
    ("requests", "Requests"),
    ("premium_requests", "Premium requests"),
    ("input_tokens", "Input tokens"),
    ("cache_read_tokens", "Cache read"),
    ("cache_write_tokens", "Cache write"),
    ("output_tokens", "Output tokens"),
    ("reasoning_tokens", "Reasoning tokens"),
    ("nano_aiu", "Nano AIU"),
)


def load_object(path: Path, limit: int) -> dict[str, Any]:
    """Read one bounded JSON object."""
    parsed: Any = json.loads(read_regular(path, limit))
    if not isinstance(parsed, dict):
        raise ValueError(f"{path} is not an object")
    return cast("dict[str, Any]", parsed)


def gather_results(directory: Path) -> dict[str, dict[str, Any]]:
    """Every ``result.json`` under the results directory, by target key.

    One artifact per key and attempt is downloaded into its own
    folder; the highest run attempt wins when a retry uploaded twice.
    """
    found: dict[str, dict[str, Any]] = {}
    for path in sorted(directory.glob("*/result.json")):
        result = load_object(path, MAX_RESULT_BYTES)
        key = result.get("key")
        if not isinstance(key, str) or result.get("schema") != SCHEMA:
            continue
        held = found.get(key)
        if held is None or int(held.get("run_attempt") or 0) <= int(
            result.get("run_attempt") or 0
        ):
            found[key] = result
    return found


def row_for(target: dict[str, Any], result: dict[str, Any] | None) -> dict[str, Any]:
    """One report row: the target and what became of it."""
    verdict = str(result["verdict"]) if result else "missing"
    reasons = list(cast("list[Any]", result.get("reasons", []))) if result else []
    return {
        "key": target["key"],
        "repository": target["repository"],
        "number": target["number"],
        "head_sha": target["head_sha"],
        "verdict": verdict,
        "reasons": [str(reason) for reason in reasons],
        "write_url": result.get("write_url") if result else None,
    }


def describe(rows: list[dict[str, Any]], dry_run: bool) -> str:
    """The markdown step summary."""
    mode = "dry run" if dry_run else "live"
    lines = [f"## Run report ({mode})", "", f"{len(rows)} target(s).", ""]
    if rows:
        lines += ["| Target | Verdict | Notes |", "| --- | --- | --- |"]
    for row in rows:
        notes = "; ".join(row["reasons"]).replace("|", "\\|")
        lines.append(
            f"| `{row['repository']}#{row['number']}` | {row['verdict']} | {notes} |"
        )
    return "\n".join(lines) + "\n"


def run_settings(selection: dict[str, Any]) -> dict[str, Any]:
    """The model, reasoning effort and AI credit cap the run requested.

    Each is null when the selection lacks it or holds another type; a
    selection written before the last two existed carries neither.
    """
    model = selection.get("model")
    effort = selection.get("reasoning_effort")
    cap = selection.get("max_ai_credits")
    return {
        "model": model if isinstance(model, str) else None,
        "reasoning_effort": effort if isinstance(effort, str) else None,
        "max_ai_credits": cap if type(cap) is int else None,
    }


def shown(value: object, absent: str = "not recorded") -> str:
    """A figure as text, or ``absent`` when there is none."""
    return absent if value is None else str(value)


def usage_table(totals: list[dict[str, Any]]) -> list[str]:
    """The markdown lines of token usage by model, or one saying there is none."""
    if not totals:
        return ["Token usage: none recorded."]
    headings = [heading for _, heading in USAGE_COLUMNS]
    lines = ["Token usage by model:", "", "| " + " | ".join(headings) + " |"]
    lines.append("|" + " --- |" * len(headings))
    for total in totals:
        cells = [str(total[field]) for field, _ in USAGE_COLUMNS]
        lines.append("| " + " | ".join(cells) + " |")
    return lines


def describe_spend(report: dict[str, Any]) -> str:
    """The markdown spend section: the run's settings, totals and usage by model.

    ``agent_seconds`` is time spent in model API calls, so the line
    says API seconds. A figure no session recorded is named as such
    and never printed as a zero.
    """
    used = report["sessions_with_usage"]
    lines = [
        "### Spend",
        "",
        f"Model: {shown(report['model'])}; "
        f"reasoning effort: {report['reasoning_effort'] or 'default'}; "
        f"AI credit cap: {shown(report['max_ai_credits'], 'none')}.",
        "",
        f"Usage recorded for {used} of {len(report['targets'])} session(s).",
        "",
    ]
    if not used:
        return "\n".join([*lines, "Spend not recorded."]) + "\n"
    lines += [
        f"Premium requests: {shown(report['premium_requests'])}; "
        f"API seconds: {shown(report['agent_seconds'])}.",
        "",
        *usage_table(cast("list[dict[str, Any]]", report["usage_by_model"])),
    ]
    if report["models_dropped"]:
        dropped = f"Models left out of the totals: {report['models_dropped']}."
        lines += ["", f"{dropped} A session's record keeps eight."]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> None:
    """Write the report files and the next ledger."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--selection", type=Path, required=True)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--output-md", type=Path, required=True)
    parser.add_argument("--output-json", type=Path, required=True)
    parser.add_argument("--output-ledger", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        selection = load_object(args.selection, MAX_SUMMARY_BYTES)
        prior = ledger.load_ledger(args.ledger)
        results = gather_results(args.results) if args.results.is_dir() else {}
    except (OSError, ValueError, ledger.LedgerError) as exc:
        parser.exit(1, f"report: {ascii(str(exc))}\n")
    targets = cast("list[dict[str, Any]]", selection.get("targets", []))
    dry_run = bool(selection.get("dry_run", True))
    rows = [row_for(target, results.get(str(target["key"]))) for target in targets]
    summed = [results[str(t["key"])] for t in targets if str(t["key"]) in results]
    premium_requests, agent_seconds = spend_totals(summed)
    recorded = sum(
        ledger.record(
            prior,
            results[str(t["key"])],
            run_id=args.run_id,
            recorded=RECORDED_VERDICTS,
        )
        for t in targets
        if str(t["key"]) in results
    )
    report: dict[str, Any] = {
        "schema": SCHEMA,
        "run_id": args.run_id,
        "dry_run": dry_run,
        **run_settings(selection),
        "targets": rows,
        "recorded": recorded,
        "sessions_with_usage": sum(recorded_usage(result) for result in summed),
        "premium_requests": premium_requests,
        "agent_seconds": agent_seconds,
        "usage_by_model": usage_totals(summed),
        "models_dropped": dropped_models(summed),
    }
    for path in (args.output_md, args.output_json, args.output_ledger):
        path.parent.mkdir(parents=True, exist_ok=True)
    markdown = describe(rows, dry_run).rstrip("\n") + "\n\n" + describe_spend(report)
    args.output_md.write_text(markdown, encoding="utf-8")
    args.output_json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    args.output_ledger.write_text(
        json.dumps(ledger.merge([prior]), indent=2) + "\n", encoding="utf-8"
    )
    print(f"report: {len(rows)} row(s), {recorded} recorded")


if __name__ == "__main__":
    main()
