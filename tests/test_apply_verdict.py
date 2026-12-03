# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""The verdict is read strictly: a top-level final block, plain JSON, exact identity.

The capture under ``tests/fixtures`` is what one real session wrote;
its contents are data, and nothing here acts on what it says.
"""

from __future__ import annotations

import json
import sys
import unittest
from importlib import import_module
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

apply = import_module("apply")

CAPTURE = Path(__file__).resolve().parent / "fixtures" / "session-summary.md"
# The sample packet the captured session assessed.
TARGET: dict[str, Any] = {
    "key": "sample-1",
    "repository": "lfreleng-actions/bots-template",
    "repo_name": "bots-template",
    "number": 1,
    "head_sha": "0123456789abcdef0123456789abcdef01234567",
}


def block(**overrides: Any) -> dict[str, Any]:
    """A valid verdict block about the sample target with overrides applied."""
    verdict: dict[str, Any] = {
        "schema": 1,
        **{field: TARGET[field] for field in apply.IDENTITY},
        "verdict": "act",
        "summary": "Looks fine.",
    }
    verdict.update(overrides)
    return verdict


def fenced(body: str) -> str:
    """One top-level fenced json block."""
    return f"```json\n{body}\n```\n"


def nested(body: str, first: str, rest: str) -> str:
    """A fenced json block with ``first`` before its opener and ``rest`` before the rest."""
    opener, *others = fenced(body).splitlines()
    return "\n".join([first + opener, *(rest + line for line in others)]) + "\n"


def with_extra(body: dict[str, Any], extra: str) -> str:
    """The object as JSON text with raw members appended before its closing brace."""
    return json.dumps(body)[:-1] + ", " + extra + "}"


EARLIER = "# Session\n\n" + fenced(json.dumps(block())) + "\nThen the answer.\n\n"
ANSWER = json.dumps(block(verdict="needs-human"))


class NestedAnswerTest(unittest.TestCase):
    """A final answer that is no top-level block never falls back to an earlier one."""

    def test_a_blockquoted_answer_is_no_verdict(self) -> None:
        """Fences behind ``> `` are not top-level; the earlier block must not stand in."""
        self.assertIsNone(apply.verdict_block(EARLIER + nested(ANSWER, "> ", "> ")))

    def test_an_answer_in_a_list_item_is_no_verdict(self) -> None:
        """A block opened behind a list marker hides every earlier block."""
        for first, rest in (("- ", "  "), ("1. ", "   "), ("10. ", "    ")):
            with self.subTest(marker=first):
                text = EARLIER + nested(ANSWER, first, rest)
                self.assertIsNone(apply.verdict_block(text))

    def test_an_answer_indented_as_code_is_no_verdict(self) -> None:
        """Four spaces or a tab make indented code, which is no fence and no verdict."""
        for indent in ("    ", "\t"):
            with self.subTest(indent=indent):
                text = EARLIER + nested(ANSWER, indent, indent)
                self.assertIsNone(apply.verdict_block(text))

    def test_an_indented_answer_is_no_verdict(self) -> None:
        """Any indentation can make a fence a list item's content, so none counts."""
        for indent in (" ", "  ", "   "):
            for name, earlier in (("alone", ""), ("after a block", EARLIER)):
                with self.subTest(indent=indent, placed=name):
                    text = earlier + nested(ANSWER, indent, indent)
                    self.assertIsNone(apply.verdict_block(text))

    def test_an_example_in_a_list_item_is_no_verdict(self) -> None:
        """A block that is a list item's content authorises nothing."""
        example = nested(json.dumps(block()), "  ", "  ")
        shapes = {
            "after a blank line": "- Example only:\n\n" + example,
            "inside the item's open fence": "- ~~~text\n" + example,
        }
        for shape, text in shapes.items():
            for name, earlier in (("alone", ""), ("after a block", EARLIER)):
                with self.subTest(shape=shape, placed=name):
                    self.assertIsNone(apply.verdict_block(earlier + text))

    def test_a_first_column_block_after_a_list_item_still_reads(self) -> None:
        """An unindented fence ends the list item, so the block is top-level."""
        text = "- ~~~text\n" + fenced(ANSWER)
        self.assertEqual(apply.verdict_block(text), block(verdict="needs-human"))

    def test_an_example_inside_an_indented_fence_is_no_verdict(self) -> None:
        """An indented opener starts a block, and a first-column fence inside is content."""
        example = fenced(json.dumps(block()))
        outers = (("```text", ""), ("~~~", "~~~\n"), ("````", "````\n"))
        for indent in (" ", "  ", "   "):
            for opener, closer in outers:
                for name, earlier in (("alone", ""), ("after a block", EARLIER)):
                    with self.subTest(indent=indent, opener=opener, placed=name):
                        text = f"{earlier}{indent}{opener}\n{example}{closer}"
                        self.assertIsNone(apply.verdict_block(text))

    def test_an_opener_the_walk_could_miss_is_no_verdict(self) -> None:
        """Each opens or keeps open a block in CommonMark, so what follows is content."""
        example = fenced(json.dumps(block()))
        shapes = {
            "a line ended by a lone carriage return": "```text\rnot closed\n",
            "a backtick in what would be the label": "```x`y\n```\n",
            "a form feed after what would be the closer": "```text\nx\n```\x0c\n",
        }
        for shape, before in shapes.items():
            for name, earlier in (("alone", ""), ("after a block", EARLIER)):
                with self.subTest(shape=shape, placed=name):
                    self.assertIsNone(apply.verdict_block(earlier + before + example))
        with self.subTest(shape="a byte order mark before the first line's opener"):
            self.assertIsNone(apply.verdict_block("\ufeff```text\n" + example))

    def test_a_block_after_indented_code_still_reads(self) -> None:
        """Four spaces make indented code, which opens no block to hold what follows."""
        text = "    ```text\n" + fenced(ANSWER)
        self.assertEqual(apply.verdict_block(text), block(verdict="needs-human"))

    def test_a_block_after_a_closed_indented_block_still_reads(self) -> None:
        """An indented block that closed leaves the final first-column block the verdict."""
        text = " ```text\n an example\n ```\n\n" + fenced(ANSWER)
        self.assertEqual(apply.verdict_block(text), block(verdict="needs-human"))

    @unittest.expectedFailure
    def test_a_list_item_that_ends_inside_its_fence_is_no_verdict(self) -> None:
        """De-indentation ends the item and its block, so the bare fence opens one."""
        example = fenced(json.dumps(block()))
        shapes = {
            "a bullet item": "- Example:\n  ```text\n  content\n```\n",
            "a numbered item": "1. Example:\n   ```text\n   content\n```\n",
            "an item ended by text": "- Example:\n  ```text\ntext\n```\n",
        }
        for shape, before in shapes.items():
            for name, earlier in (("alone", ""), ("after a block", EARLIER)):
                with self.subTest(shape=shape, placed=name):
                    self.assertIsNone(apply.verdict_block(earlier + before + example))

    def test_a_block_after_a_list_item_that_closed_its_fence_still_reads(self) -> None:
        """An item whose block closes at the opener's indentation hides nothing."""
        text = "- Example:\n  ```text\n  content\n  ```\n\n" + fenced(ANSWER)
        self.assertEqual(apply.verdict_block(text), block(verdict="needs-human"))

    @unittest.expectedFailure
    def test_a_block_inside_an_html_block_is_no_verdict(self) -> None:
        """An HTML block keeps its lines as they are, so a fence in one is no fence."""
        example = fenced(json.dumps(block()))
        shapes = {
            "a comment": f"<!--\n\n{example}-->\n",
            "a processing instruction": f"<?x\n\n{example}?>\n",
            "a declaration": f"<!DOCTYPE\n\n{example}>\n",
            "character data": f"<![CDATA[\n\n{example}]]>\n",
            "a pre element": f"<pre>\n\n{example}</pre>\n",
            "a block element": f"<div>\n{example}",
            "a closing tag": f"</details>\n{example}",
            "any tag alone on its line": f"<br>\n{example}",
            "an indented comment": f"  <!--\n{example}  -->\n",
        }
        for shape, text in shapes.items():
            for name, earlier in (("alone", ""), ("after a block", EARLIER)):
                with self.subTest(shape=shape, placed=name):
                    self.assertIsNone(apply.verdict_block(earlier + text))

    def test_a_block_after_an_html_block_that_ended_still_reads(self) -> None:
        """A blank line, or the line that ends its kind, ends an HTML block."""
        answer = fenced(ANSWER)
        shapes = {
            "tags, then a blank line": "<details>\n<summary>s</summary>\n\n",
            "a timestamp, as the exporter writes one": "<sub>3s</sub>\n\n",
            "a comment that closed": "<!--\n\nnote\n-->\n\n",
        }
        for shape, before in shapes.items():
            with self.subTest(shape=shape):
                read = apply.verdict_block(before + answer)
                self.assertEqual(read, block(verdict="needs-human"))

    def test_an_indented_closing_fence_is_no_verdict(self) -> None:
        """Both fence lines of the verdict start at the first column."""
        for indent in (" ", "  ", "   "):
            with self.subTest(indent=indent):
                text = f"```json\n{ANSWER}\n{indent}```\n"
                self.assertIsNone(apply.verdict_block(text))

    def test_a_fence_run_after_the_final_block_is_no_verdict(self) -> None:
        """Nothing follows the verdict block, least of all another fence run."""
        for tail in ("Write ```json before the answer.", "See ~~~ below."):
            with self.subTest(tail=tail):
                self.assertIsNone(apply.verdict_block(f"{EARLIER}{tail}\n"))

    def test_a_trailing_paragraph_without_a_fence_run_still_reads(self) -> None:
        """Prose after the block, shorter runs included, leaves it the verdict."""
        text = EARLIER + "That is all: `key`, ``x`` and ~~struck~~.\n"
        self.assertEqual(apply.verdict_block(text), block())


class StrictJsonTest(unittest.TestCase):
    """A block a human and the parser could read differently is no verdict."""

    def test_a_repeated_key_is_no_verdict(self) -> None:
        """The parser keeps the last of two keys where a reader sees the first."""
        cautious = block(verdict="needs-human")
        repeated = with_extra(cautious, '"verdict": "act"')
        self.assertIsNone(apply.verdict_block(fenced(repeated)))

    def test_a_repeated_key_at_any_depth_is_no_verdict(self) -> None:
        """A finding that names its area twice refuses the whole block."""
        finding = '{"area": "ci", "area": "other", "note": "n"}'
        repeated = with_extra(block(), f'"findings": [{finding}]')
        self.assertIsNone(apply.verdict_block(fenced(repeated)))

    def test_a_constant_outside_json_is_no_verdict(self) -> None:
        """NaN and the infinities are not JSON, whatever the parser allows."""
        for constant in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(constant=constant):
                odd = with_extra(block(), f'"extra": {constant}')
                self.assertIsNone(apply.verdict_block(fenced(odd)))

    def test_a_number_no_float_can_carry_is_no_verdict(self) -> None:
        """An exponent past a float's range would decode to an infinity."""
        for number in ("1e309", "-1e309", "1.5E+400"):
            with self.subTest(number=number):
                odd = with_extra(block(), f'"extra": {number}')
                self.assertIsNone(apply.verdict_block(fenced(odd)))
        finding = '{"area": "ci", "note": 1e309}'
        nested_odd = with_extra(block(), f'"findings": [{finding}]')
        self.assertIsNone(apply.verdict_block(fenced(nested_odd)))

    def test_a_large_number_a_float_can_carry_still_reads(self) -> None:
        """A finite number, however large, is JSON and leaves the block a verdict."""
        large = with_extra(block(), '"extra": 1e308')
        read = apply.verdict_block(fenced(large))
        self.assertEqual(read, {**block(), "extra": 1e308})


class IdentityTest(unittest.TestCase):
    """Every identity field and the schema match the target in value and type."""

    def test_the_sample_block_has_no_reasons(self) -> None:
        """A block naming the sample target in full is acceptable."""
        self.assertEqual(apply.check_verdict(TARGET, block()), [])

    def test_a_near_match_gives_its_reason(self) -> None:
        """Another key, no key, or an equal value of another type is refused."""
        no_key = {field: value for field, value in block().items() if field != "key"}
        cases: list[tuple[dict[str, Any], str]] = [
            (block(key="sample-2"), "verdict names a different key"),
            (no_key, "verdict names a different key"),
            (block(number=True), "verdict names a different number"),
            (block(number=1.0), "verdict names a different number"),
            (block(schema=True), "verdict schema is not 1"),
        ]
        for verdict, reason in cases:
            with self.subTest(verdict=verdict):
                self.assertEqual(apply.check_verdict(TARGET, verdict), [reason])


class CaptureTest(unittest.TestCase):
    """The verdict is read from a real export, with all that surrounds it."""

    def setUp(self) -> None:
        """The captured session summary, as text and as lines."""
        self.text = CAPTURE.read_text(encoding="utf-8")
        self.lines = self.text.splitlines()

    def test_the_capture_yields_its_verdict(self) -> None:
        """The final message's block is read, about the sample target."""
        verdict = apply.verdict_block(self.text)
        self.assertIsNotNone(verdict)
        self.assertEqual(
            {field: verdict[field] for field in apply.IDENTITY},
            {field: TARGET[field] for field in apply.IDENTITY},
        )
        self.assertEqual(verdict["verdict"], "needs-human")
        self.assertEqual(apply.check_verdict(TARGET, verdict), [])

    def test_the_capture_holds_blocks_a_fall_back_would_read(self) -> None:
        """Earlier json openers start a line; tool output sits in longer fences."""
        openers = [n for n, line in enumerate(self.lines) if line == "```json"]
        self.assertGreater(len(openers), 1)
        long_fences = [n for n, line in enumerate(self.lines) if line == "````"]
        spans = list(zip(long_fences[::2], long_fences[1::2], strict=True))
        quoted = [n for n in openers if any(a < n < b for a, b in spans)]
        self.assertTrue(quoted, "no json opener inside a four-backtick fence")
        self.assertLess(max(long_fences), openers[-1])

    def test_the_warning_and_footer_follow_the_verdict(self) -> None:
        """A session that crossed its credit cap still ends in a readable verdict."""
        tail = self.text[self.text.rindex("\n```\n") :]
        self.assertIn("Session limit reached", tail)
        self.assertIn("Generated by", tail)
        self.assertNotIn("```", tail[5:])
        verdict = apply.verdict_block(self.text)
        self.assertEqual(verdict and verdict["key"], "sample-1")


if __name__ == "__main__":
    unittest.main()
