# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Every workflow offers and maps the models ``config/models.json`` lists.

The dispatch forms name models by display name, a step maps each name
to the identifier the Copilot CLI accepts, and a reusable workflow
defaults to an identifier. All of them are hand-written YAML, so a
model added, renamed or reordered in one place drifts from the others
unless a test holds them together. This module holds every workflow
in the repository to the one list in ``config/models.json``.

Each bot carries this file and ``config/models.json`` verbatim from
the template: a model change lands in the template first and then
propagates, so every bot's forms offer the same models in the same
order. A bot chooses its own default from the list.
"""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path
from typing import Any, cast

import yaml  # pyright: ignore[reportMissingModuleSource]

ROOT = Path(__file__).resolve().parents[1]
MODELS = ROOT / "config" / "models.json"
WORKFLOWS = ROOT / ".github" / "workflows"

# The shape the reusable workflows check a model identifier against.
IDENTIFIER = re.compile(r"^[a-z0-9.-]+$")
# One shell case statement: the variable it tests and its body. Model
# checks never nest a case inside an arm, so the first esac ends it.
CASE = re.compile(r'(?ms)^[ \t]*case[ \t]+"\$(\w+)"[ \t]+in[ \t]*$(.*?)^[ \t]*esac\b')
# A case arm's quoted patterns, before the closing parenthesis:
#   'Claude Opus 5.5'|'Claude Fable 5.2') ;;
ARM = re.compile(r"(?m)^\s*((?:'[^'\n]*'\s*\|\s*)*'[^'\n]*')\s*\)")
QUOTED = re.compile(r"'([^'\n]*)'")
# A case arm mapping a display name to an identifier:
#   'Claude Opus 5.5') id='claude-opus-5.5' ;;
TO_IDENTIFIER = re.compile(r"(?m)^\s*'([^'\n]+)'\)\s*id='([^'\n]+)'")
# A case arm mapping an identifier back to a display name:
#   claude-opus-5.5) MODEL='Claude Opus 5.5' ;;
TO_NAME = re.compile(r"(?m)^\s*([a-z0-9.-]+)\)\s*MODEL='([^'\n]+)'")


def canonical() -> list[tuple[str, str]]:
    """The (display name, identifier) pairs, in the order forms offer them."""
    data = cast("dict[str, Any]", json.loads(MODELS.read_text(encoding="utf-8")))
    return [
        (cast("str", entry["name"]), cast("str", entry["id"]))
        for entry in cast("list[dict[str, Any]]", data["models"])
    ]


def workflows() -> dict[str, dict[Any, Any]]:
    """Every workflow file in the repository, parsed, by file name."""
    paths = sorted([*WORKFLOWS.glob("*.yaml"), *WORKFLOWS.glob("*.yml")])
    return {
        path.name: cast("dict[Any, Any]", yaml.safe_load(path.read_text("utf-8")))
        for path in paths
    }


def inputs(workflow: dict[Any, Any], trigger: str) -> dict[str, Any]:
    """The declared inputs of one trigger; PyYAML reads ``on:`` as true."""
    triggers = workflow.get(True, workflow.get("on"))
    if not isinstance(triggers, dict):
        return {}
    spec = cast("dict[str, Any]", triggers).get(trigger)
    if not isinstance(spec, dict):
        return {}
    declared = cast("dict[str, Any]", spec).get("inputs")
    return cast("dict[str, Any]", declared) if isinstance(declared, dict) else {}


def scripts(workflow: dict[Any, Any]) -> list[str]:
    """The ``run:`` script of every step in every job."""
    found: list[str] = []
    jobs = cast("dict[str, Any]", workflow.get("jobs") or {})
    for job in jobs.values():
        steps = cast(
            "list[dict[str, Any]]", cast("dict[str, Any]", job).get("steps") or []
        )
        found.extend(str(step["run"]) for step in steps if "run" in step)
    return found


def case_statements(script: str) -> list[tuple[str, str]]:
    """Each case statement in a script: the variable and the raw body."""
    return [(match[1], match[2]) for match in CASE.finditer(script)]


def live(body: str) -> str:
    """A case body without its comment lines, as the shell runs it."""
    return "\n".join(
        line for line in body.splitlines() if not line.lstrip().startswith("#")
    )


def named(body: str) -> set[str]:
    """Every quoted pattern on a live arm of a case body."""
    return {name for arm in ARM.findall(live(body)) for name in QUOTED.findall(arm)}


def statements(parsed: dict[str, dict[Any, Any]]) -> list[tuple[str, str, str]]:
    """Every case statement in every workflow: file, variable, raw body."""
    return [
        (file, variable, body)
        for file, workflow in parsed.items()
        for script in scripts(workflow)
        for variable, body in case_statements(script)
    ]


class ModelListShape(unittest.TestCase):
    """``config/models.json`` is a list the workflows can be held to."""

    def test_entries_are_named_pairs(self) -> None:
        """Each entry is a display name and an identifier, nothing else."""
        data = cast("dict[str, Any]", json.loads(MODELS.read_text(encoding="utf-8")))
        self.assertLessEqual(set(data), {"models", "description"})
        entries = cast("list[Any]", data["models"])
        self.assertTrue(entries, "the list must name at least one model")
        for entry in entries:
            with self.subTest(entry=entry):
                self.assertIsInstance(entry, dict)
                self.assertEqual(set(cast("dict[str, Any]", entry)), {"name", "id"})

    def test_names_and_identifiers_are_unique_and_well_formed(self) -> None:
        """No name or identifier repeats, and each would survive a case arm."""
        pairs = canonical()
        names = [name for name, _ in pairs]
        identifiers = [identifier for _, identifier in pairs]
        self.assertEqual(len(set(names)), len(names))
        self.assertEqual(len(set(identifiers)), len(identifiers))
        for name, identifier in pairs:
            with self.subTest(name=name):
                self.assertRegex(identifier, IDENTIFIER)
                self.assertTrue(name.strip())
                self.assertEqual(name, name.strip())
                self.assertNotIn("'", name)


class CaseReading(unittest.TestCase):
    """Case statements are found whole and read as the shell runs them."""

    SCRIPT = (
        'case "$MODEL" in\n'
        "  'Claude Opus 5.5') id='claude-opus-5.5' ;;\n"
        "  # 'GPT-6 Astra') id='gpt-6-astra' ;;\n"
        "  *) exit 1 ;;\n"
        "esac\n"
        'case "$id" in\n'
        "  claude-opus-5.5) MODEL='Claude Opus 5.5' ;;\n"
        "  # gpt-6-astra) MODEL='GPT-6 Astra' ;;\n"
        "esac\n"
    )

    def test_commented_arms_do_not_count(self) -> None:
        """A ``#`` before an arm hides it, as the shell would."""
        (_, forward), (_, reverse) = case_statements(self.SCRIPT)
        self.assertEqual(
            TO_IDENTIFIER.findall(live(forward)),
            [("Claude Opus 5.5", "claude-opus-5.5")],
        )
        self.assertEqual(
            TO_NAME.findall(live(reverse)), [("claude-opus-5.5", "Claude Opus 5.5")]
        )
        self.assertEqual(named(forward), {"Claude Opus 5.5"})

    def test_a_map_with_every_arm_commented_is_still_found(self) -> None:
        """The statement remains, so its missing arms can fail the check."""
        script = (
            'case "$MODEL" in\n'
            "  # 'Claude Opus 5.5') id='claude-opus-5.5' ;;\n"
            "  *) exit 1 ;;\n"
            "esac\n"
        )
        [(variable, body)] = case_statements(script)
        self.assertEqual(variable, "MODEL")
        self.assertIn("id='", body)
        self.assertEqual(TO_IDENTIFIER.findall(live(body)), [])
        self.assertEqual(named(body), set())

    def test_alternatives_on_one_arm_are_all_named(self) -> None:
        """A check-only arm listing several names names each of them."""
        body = "\n  'Claude Opus 5.5'|'GPT-6 Astra') ;;\n  *) exit 1 ;;\n"
        self.assertEqual(named(body), {"Claude Opus 5.5", "GPT-6 Astra"})


class WorkflowModels(unittest.TestCase):
    """Every workflow offers, maps and defaults to listed models alone."""

    pairs: list[tuple[str, str]]
    parsed: dict[str, dict[Any, Any]]

    @classmethod
    def setUpClass(cls) -> None:
        """Read the list and every workflow once."""
        cls.pairs = canonical()
        cls.parsed = workflows()

    def test_dispatch_forms_offer_the_list_in_order(self) -> None:
        """A model choice offers every listed name, in order, and defaults to one."""
        names = [name for name, _ in self.pairs]
        forms = 0
        for file, workflow in self.parsed.items():
            model = inputs(workflow, "workflow_dispatch").get("model")
            if not isinstance(model, dict):
                continue
            spec = cast("dict[str, Any]", model)
            forms += 1
            with self.subTest(workflow=file):
                self.assertEqual(spec.get("type"), "choice")
                self.assertEqual(spec.get("options"), names)
                self.assertIn(spec.get("default"), names)
        self.assertGreater(forms, 0, "no dispatch form offers a model choice")

    def test_reusable_defaults_are_listed_identifiers(self) -> None:
        """A reusable workflow's model default is an identifier the list holds."""
        identifiers = {identifier for _, identifier in self.pairs}
        for file, workflow in self.parsed.items():
            model = inputs(workflow, "workflow_call").get("model")
            if not isinstance(model, dict) or "default" not in model:
                continue
            with self.subTest(workflow=file):
                self.assertIn(cast("dict[str, Any]", model)["default"], identifiers)

    def test_model_checks_name_every_listed_model(self) -> None:
        """Each case on ``$MODEL`` names every listed model on a live arm.

        A form that offers a model must have a check for it, so a
        commented-out or deleted arm fails here even when no arm of
        its statement remains live.
        """
        names = {name for name, _ in self.pairs}
        checks = [
            (file, body)
            for file, variable, body in statements(self.parsed)
            if variable == "MODEL"
        ]
        forms = any(
            isinstance(inputs(workflow, "workflow_dispatch").get("model"), dict)
            for workflow in self.parsed.values()
        )
        if forms:
            self.assertTrue(checks, "forms offer a model, but no step checks it")
        for file, body in checks:
            with self.subTest(workflow=file):
                self.assertEqual(named(body), names)

    def test_name_to_identifier_maps_match_the_list(self) -> None:
        """A statement mapping names to identifiers maps the listed pairs alone.

        The statement counts as a map from its raw text, comments
        included, and its pairs come from its live arms alone, so a
        map whose arms are all commented out still fails.
        """
        for file, _, body in statements(self.parsed):
            if "id='" not in body:
                continue
            with self.subTest(workflow=file):
                self.assertEqual(
                    sorted(TO_IDENTIFIER.findall(live(body))), sorted(self.pairs)
                )

    def test_identifier_to_name_maps_match_the_list(self) -> None:
        """A statement mapping identifiers back to names maps the listed pairs alone."""
        expected = sorted((identifier, name) for name, identifier in self.pairs)
        for file, _, body in statements(self.parsed):
            if "MODEL='" not in body:
                continue
            with self.subTest(workflow=file):
                self.assertEqual(sorted(TO_NAME.findall(live(body))), expected)


if __name__ == "__main__":
    unittest.main()
