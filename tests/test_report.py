# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""The placeholder report gathers results and carries the ledger forward."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from importlib import import_module
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

report = import_module("report")
ledger = import_module("ledger")
evidence = import_module("bot_evidence")

SHA = "a" * 40


def target(key: str, number: int) -> dict[str, Any]:
    """One selection target."""
    return {
        "key": key,
        "repository": "lfreleng-actions/repo",
        "repo_name": "repo",
        "number": number,
        "head_sha": SHA,
    }


def result(key: str, number: int, verdict: str, attempt: int = 1) -> dict[str, Any]:
    """One result.json as apply.py writes it."""
    return {
        **target(key, number),
        "schema": 1,
        "verdict": verdict,
        "reasons": ["why"],
        "summary": None,
        "write_url": None,
        "dry_run": True,
        "run_attempt": attempt,
        "run_url": "https://example.test/run/1",
    }


class ReportTest(unittest.TestCase):
    """Rows, retries, missing results and the ledger."""

    def setUp(self) -> None:
        """A scratch tree shaped like the report job's working directory."""
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)
        (self.root / "results").mkdir()
        (self.root / "ledger.json").write_text('{"schema": 1, "entries": []}\n')

    def write_selection(self, *targets: dict[str, Any], **settings: Any) -> None:
        """Store the selection evidence, with any run settings it records."""
        selection = {"schema": 1, "dry_run": True, "targets": list(targets)}
        selection.update(settings)
        (self.root / "selection.json").write_text(json.dumps(selection))

    def write_result(self, folder: str, data: dict[str, Any]) -> None:
        """Store one downloaded result artifact."""
        (self.root / "results" / folder).mkdir()
        (self.root / "results" / folder / "result.json").write_text(json.dumps(data))

    def run_main(self) -> dict[str, Any]:
        """Run the CLI and return report.json."""
        argv = [
            "--selection",
            str(self.root / "selection.json"),
            "--results",
            str(self.root / "results"),
            "--ledger",
            str(self.root / "ledger.json"),
            "--run-id",
            "42",
            "--output-md",
            str(self.root / "out" / "report.md"),
            "--output-json",
            str(self.root / "out" / "report.json"),
            "--output-ledger",
            str(self.root / "out" / "ledger.json"),
        ]
        with redirect_stdout(io.StringIO()):
            report.main(argv)
        return json.loads((self.root / "out" / "report.json").read_text())

    def test_empty_selection_writes_every_file(self) -> None:
        """The zero-target plumbing run still produces a report and a ledger."""
        self.write_selection()
        (self.root / "results").rmdir()
        built = self.run_main()
        self.assertEqual(built["targets"], [])
        self.assertEqual(built["recorded"], 0)
        self.assertIn("0 target(s)", (self.root / "out" / "report.md").read_text())
        self.assertEqual(
            json.loads((self.root / "out" / "ledger.json").read_text()),
            ledger.empty_ledger(),
        )

    def test_rows_record_verdicts_and_note_missing_results(self) -> None:
        """Recordable verdicts reach the ledger; failed and missing do not."""
        self.write_selection(target("a", 1), target("b", 2), target("c", 3))
        self.write_result("a-1", result("a", 1, "would-do"))
        self.write_result("b-1", result("b", 2, "failed"))
        built = self.run_main()
        self.assertEqual(
            [(row["key"], row["verdict"]) for row in built["targets"]],
            [("a", "would-do"), ("b", "failed"), ("c", "missing")],
        )
        self.assertEqual(built["recorded"], 1)
        written = json.loads((self.root / "out" / "ledger.json").read_text())
        self.assertEqual([e["number"] for e in written["entries"]], [1])
        self.assertEqual(written["entries"][0]["run_id"], 42)
        text = (self.root / "out" / "report.md").read_text()
        self.assertIn("| `lfreleng-actions/repo#3` | missing |  |", text)

    def test_highest_attempt_wins_and_odd_files_are_ignored(self) -> None:
        """A retry's result supersedes the first; unknown shapes are skipped."""
        self.write_selection(target("a", 1))
        self.write_result("a-1", result("a", 1, "needs-human", attempt=1))
        self.write_result("a-2", result("a", 1, "would-do", attempt=2))
        self.write_result("junk", {"schema": 9, "key": "a"})
        self.write_result("nokey", {"schema": 1})
        gathered = report.gather_results(self.root / "results")
        self.assertEqual(gathered["a"]["verdict"], "would-do")

    def test_spend_and_usage_reach_the_report(self) -> None:
        """Each result's usage is summed by model; a fallback adds nothing."""
        self.write_selection(target("a", 1), target("b", 2), target("c", 3))
        model = {"model": "gpt-6-astra", "requests": 7, "premium_requests": 1.0}
        spent = {"premium_requests": 1.0, "agent_seconds": 31}
        usage = {"usage": {"models": [model]}}
        self.write_result("a-1", {**result("a", 1, "would-do"), **spent, **usage})
        self.write_result("b-1", {**result("b", 2, "needs-human"), **spent, **usage})
        self.write_result("c-1", result("c", 3, "failed"))
        built = self.run_main()
        self.assertEqual(built["premium_requests"], 2.0)
        self.assertEqual(built["agent_seconds"], 62)
        self.assertEqual(len(built["usage"]), 1)
        total = built["usage"][0]
        self.assertEqual(
            (total["model"], total["sessions"], total["requests"]),
            ("gpt-6-astra", 2, 14),
        )
        self.assertEqual(total["premium_requests"], 2.0)
        text = (self.root / "out" / "report.md").read_text()
        self.assertIn("Premium requests: 2.0; agent seconds: 62.", text)
        self.assertIn("| Model | Sessions | Requests | Premium requests |", text)
        self.assertIn("| gpt-6-astra | 2 | 14 | 2.0 | 0 |", text)

    def test_no_usage_renders_no_table(self) -> None:
        """Without a usage record the report says so, and nothing breaks."""
        self.write_selection(target("a", 1))
        self.write_result("a-1", result("a", 1, "would-do"))
        built = self.run_main()
        self.assertEqual(
            (built["premium_requests"], built["agent_seconds"], built["usage"]),
            (0.0, 0, []),
        )
        text = (self.root / "out" / "report.md").read_text()
        self.assertIn("Token usage: none recorded.", text)
        self.assertNotIn("| Model |", text)

    def spent_run(self, **usage: Any) -> tuple[dict[str, Any], str]:
        """Three targets, two with spend and the given usage record; the built files."""
        self.write_selection(target("a", 1), target("b", 2), target("c", 3))
        spent = {"premium_requests": 1.0, "agent_seconds": 31, "usage": usage}
        self.write_result("a-1", {**result("a", 1, "would-do"), **spent})
        self.write_result("b-1", {**result("b", 2, "needs-human"), **spent})
        self.write_result("c-1", result("c", 3, "failed"))
        return self.run_main(), (self.root / "out" / "report.md").read_text()

    @unittest.expectedFailure
    def test_spend_counts_its_sessions_and_names_api_seconds(self) -> None:
        """The totals say how many sessions they cover and what the seconds are."""
        model = {"model": "gpt-6-astra", "requests": 7, "premium_requests": 1.0}
        built, text = self.spent_run(models=[model])
        self.assertEqual(built["sessions_with_usage"], 2)
        self.assertNotIn("usage", built)
        self.assertEqual(built["usage_by_model"][0]["requests"], 14)
        self.assertEqual(built["models_dropped"], 0)
        self.assertIn("Usage recorded for 2 of 3 session(s).", text)
        self.assertIn("Premium requests: 2.0; API seconds: 62.", text)
        self.assertNotIn("agent seconds", text)
        self.assertNotIn("Models left out", text)

    @unittest.expectedFailure
    def test_unrecorded_spend_is_not_zero(self) -> None:
        """A run that lost its usage says so and prints no figure."""
        self.write_selection(target("a", 1), target("b", 2))
        self.write_result("a-1", result("a", 1, "would-do"))
        built = self.run_main()
        self.assertEqual(built["sessions_with_usage"], 0)
        self.assertIsNone(built["premium_requests"])
        self.assertIsNone(built["agent_seconds"])
        self.assertEqual(built["usage_by_model"], [])
        text = (self.root / "out" / "report.md").read_text()
        self.assertIn("Usage recorded for 0 of 2 session(s).", text)
        self.assertIn("Spend not recorded.", text)
        self.assertNotIn("Premium requests", text)
        self.assertNotIn("API seconds", text)

    @unittest.expectedFailure
    def test_a_figure_no_session_recorded_is_named(self) -> None:
        """Recorded requests beside unrecorded seconds print one figure, not a zero."""
        self.write_selection(target("a", 1))
        self.write_result("a-1", {**result("a", 1, "would-do"), "premium_requests": 1})
        built = self.run_main()
        self.assertEqual(
            (built["premium_requests"], built["agent_seconds"]), (1.0, None)
        )
        text = (self.root / "out" / "report.md").read_text()
        self.assertIn("Premium requests: 1.0; API seconds: not recorded.", text)
        self.assertIn("Token usage: none recorded.", text)

    @unittest.expectedFailure
    def test_dropped_models_are_reported(self) -> None:
        """Models a session left out are summed and the report says so."""
        model = {"model": "gpt-6-astra", "requests": 7}
        built, text = self.spent_run(models=[model], models_dropped=3)
        self.assertEqual(built["models_dropped"], 6)
        self.assertIn("Models left out of the totals: 6", text)

    @unittest.expectedFailure
    def test_the_report_names_the_settings_the_run_requested(self) -> None:
        """Model, reasoning effort and credit cap come from the selection."""
        named = {"model": "claude-opus-5.5", "reasoning_effort": "high"}
        cases: list[tuple[dict[str, Any], tuple[Any, Any, Any], str]] = [
            (
                {**named, "max_ai_credits": 30},
                ("claude-opus-5.5", "high", 30),
                "Model: claude-opus-5.5; reasoning effort: high; AI credit cap: 30.",
            ),
            (
                {"model": "gpt-6-astra"},
                ("gpt-6-astra", None, None),
                "Model: gpt-6-astra; reasoning effort: default; AI credit cap: none.",
            ),
            (
                {**named, "reasoning_effort": None, "max_ai_credits": None},
                ("claude-opus-5.5", None, None),
                "Model: claude-opus-5.5; reasoning effort: default; AI credit cap: none.",
            ),
            (
                {"model": 5, "reasoning_effort": ["high"], "max_ai_credits": True},
                (None, None, None),
                "Model: not recorded; reasoning effort: default; AI credit cap: none.",
            ),
            (
                {**named, "max_ai_credits": 30.5},
                ("claude-opus-5.5", "high", None),
                "Model: claude-opus-5.5; reasoning effort: high; AI credit cap: none.",
            ),
        ]
        fields = ("model", "reasoning_effort", "max_ai_credits")
        for settings, expected, line in cases:
            with self.subTest(settings=settings):
                self.write_selection(target("a", 1), **settings)
                built = self.run_main()
                self.assertEqual(tuple(built[field] for field in fields), expected)
                self.assertEqual(list(built)[2:6], ["dry_run", *fields])
                text = (self.root / "out" / "report.md").read_text()
                self.assertIn(f"### Spend\n\n{line}\n", text)

    @unittest.expectedFailure
    def test_every_count_has_a_column(self) -> None:
        """The report lists its own columns, one for each count the totals hold."""
        columns = [field for field, _ in report.USAGE_COLUMNS]
        self.assertEqual(columns[:2], ["model", "sessions"])
        self.assertEqual(len(columns), len(set(columns)))
        self.assertEqual(set(columns[2:]), {"premium_requests", *evidence.USAGE_COUNTS})

    def test_unreadable_inputs_exit_one(self) -> None:
        """A bad selection or ledger is an operational failure."""
        (self.root / "selection.json").write_text("[]")
        with (
            redirect_stderr(io.StringIO()) as err,
            self.assertRaises(SystemExit) as caught,
        ):
            self.run_main()
        self.assertEqual(caught.exception.code, 1)
        self.assertIn("report: ", err.getvalue())


if __name__ == "__main__":
    unittest.main()
