# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Structural contracts the workflows must keep.

The reusable workflow splits trust between jobs: the agent job holds
the model credential alone; the trusted jobs hold the App key and
make every write. These tests pin that boundary, the provenance chain
(pinned assets, evidence verified by digest before use) and the shape
the callers rely on. They read workflow structure, never comments.

``scripts/preflight.py workflow`` runs this module again inside the
prepare job, so a workflow edit that breaks a contract stops the
pipeline before any session starts.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from importlib import import_module
from pathlib import Path
from typing import Any, ClassVar, cast

import yaml  # pyright: ignore[reportMissingModuleSource]

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
prepare = import_module("prepare")

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
REUSABLE = WORKFLOWS / "bot.yaml"
CRON = WORKFLOWS / "bot-cron.yaml"
TESTING = WORKFLOWS / "testing.yaml"
CONFIG = Path(__file__).resolve().parents[1] / "config" / "bot.json"

# PyYAML reads the bare `on:` key as boolean true.
TRIGGERS = True

HARDEN_RUNNER = "step-security/harden-runner"
BLOCK_ACTION = "lfreleng-actions/harden-runner-block-action"
CHECKOUT = "actions/checkout"
APP_TOKEN = "actions/create-github-app-token"
SPLITTER = "lfreleng-actions/list-splitter-action"
DOWNLOAD = "actions/download-artifact"
UPLOAD = "actions/upload-artifact"
SETUP_UV = "astral-sh/setup-uv"
REUSABLE_CALL = "$/.github/workflows/bot.yaml"
TRUSTED_JOBS = ("prepare", "apply", "report")
CALLER_PERMISSIONS = {"contents": "read", "actions": "read"}
PREFLIGHT = "Pre-flight: workflow contracts and audit"
APP_PERMISSIONS = "Pre-flight: App permissions"
# The prepare job's uv steps, which the planted-workspace job runs verbatim.
UV_STEPS = ("Set up uv", "Install Python", "Install zizmor", PREFLIGHT)
# setup-uv's own "uv python find" must not reach any interpreter the
# job's environment names: an invalid preference refuses the lookup.
# setup-uv puts UV_PYTHON_INSTALL_DIR on PATH ahead of its uv and runs a
# bare "uv", so the step pins it to the directory Install Python uses.
GUARDED_SETUP_UV_WITH = {
    "working-directory": "${{ runner.temp }}",
    "tool-bin-dir": "${{ runner.temp }}/uv-tool-bin",
    "enable-cache": False,
}
GUARDED_SETUP_UV_ENV = {
    "UV_NO_CONFIG": "1",
    "UV_NO_PROJECT": "1",
    "UV_PYTHON_PREFERENCE": "lookup-disabled",
    "UV_PYTHON_ARCH": "",
    "UV_PYTHON_INSTALL_DIR": "${{ runner.temp }}/uv-python",
}
TRUSTED_UV_ENV = {
    "UV": "${{ steps.setup-uv.outputs.uv-path }}",
    "PYTHON": "${{ steps.python.outputs.path }}",
}
# Every setup-uv step, and the Install Python step that follows each.
SETUP_UV_STEPS = 5

COMMIT_PIN = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
SECRET_REFERENCE = re.compile(r"secrets\.[A-Za-z0-9_]+")
ALLOW_CONFIG = re.compile(r"^@[0-9a-f]{40}$")
# The levels a GitHub App permission is granted at, lowest first.
GRANT_LEVELS = ("read", "write", "admin")
TUNING_INPUTS = ("reasoning_effort", "max_ai_credits")
TUNING_ENV = {
    "REASONING_EFFORT": "${{ inputs.reasoning_effort }}",
    "MAX_AI_CREDITS": "${{ inputs.max_ai_credits }}",
}


def squash(text: str) -> str:
    """Collapse runs of whitespace so block scalars compare line-wrap free."""
    return re.sub(r"\s+", " ", text).strip()


def flatten(script: str) -> str:
    """Join backslash continuations, then squash, for shell substring checks."""
    return squash(re.sub(r"\\\n\s*", " ", script))


def uses_of(step: dict[str, Any]) -> str:
    """Return the action coordinate of a step, or an empty string."""
    return str(step.get("uses", ""))


def is_action(step: dict[str, Any], action: str) -> bool:
    """Match an action invocation independently of its commit pin."""
    return uses_of(step).startswith(action + "@")


def dumped(node: object) -> str:
    """Serialise a YAML subtree so a regex can scan every value in it."""
    return json.dumps(node, sort_keys=True)


def load_jobs(path: Path) -> dict[str, dict[str, Any]]:
    """Parse a workflow file and return its jobs."""
    loaded = cast(dict[str, Any], yaml.safe_load(path.read_text(encoding="utf-8")))
    return cast(dict[str, dict[str, Any]], loaded["jobs"])


def bash_five() -> str:
    """A Bash 5, as ubuntu-latest runs steps with, or skip the case."""
    bash = shutil.which("bash")
    if bash is None:
        raise unittest.SkipTest("running a step needs Bash 5+")
    result = subprocess.run(
        [bash, "--version"], capture_output=True, text=True, check=True, timeout=5
    )
    version = re.search(r"version (\d+)", result.stdout)
    if version is None or int(version[1]) < 5:
        raise unittest.SkipTest("Bash 5+ is required to match ubuntu-latest")
    return bash


def runnable(step: dict[str, Any]) -> dict[str, Any]:
    """Keep the keys that decide what a step does, dropping its name and id."""
    keys = ("uses", "with", "env", "shell", "working-directory", "run")
    return {key: step.get(key) for key in keys}


def selection_admits(credits: str) -> bool:
    """Whether ``prepare.py`` accepts a credit cap the workflow passed it."""
    try:
        prepare.session_tuning("", credits)
    except ValueError:
        return False
    return True


class WorkflowCase(unittest.TestCase):
    """Read workflow structure, never comments."""

    WORKFLOW: ClassVar[Path]

    def setUp(self) -> None:
        """Load a fresh document for each contract."""
        loaded = yaml.safe_load(self.WORKFLOW.read_text(encoding="utf-8"))
        self.workflow: dict[str | bool, Any] = cast(dict[str | bool, Any], loaded)
        self.jobs: dict[str, dict[str, Any]] = cast(
            dict[str, dict[str, Any]], self.workflow["jobs"]
        )
        self.triggers: dict[str, Any] = cast(dict[str, Any], self.workflow[TRIGGERS])

    def steps(self, job: str) -> list[dict[str, Any]]:
        """Return the step list of a job that runs on a runner."""
        return cast(list[dict[str, Any]], self.jobs[job]["steps"])

    def step(self, job: str, identity: str) -> dict[str, Any]:
        """Find exactly one step by id or name."""
        matches = [
            s for s in self.steps(job) if identity in (s.get("id"), s.get("name"))
        ]
        self.assertEqual(len(matches), 1, f"{job}: expected one {identity!r} step")
        return matches[0]

    def position(self, job: str, identity: str) -> int:
        """Return the index of a step so ordering contracts can compare."""
        return self.steps(job).index(self.step(job, identity))

    def actions(self, job: str, action: str) -> list[dict[str, Any]]:
        """Select action invocations independently of their commit pin."""
        return [s for s in self.steps(job) if is_action(s, action)]

    def action(self, job: str, action: str) -> dict[str, Any]:
        """Return the single invocation of an action within a job."""
        matches = self.actions(job, action)
        self.assertEqual(len(matches), 1, f"{job}: expected one {action} step")
        return matches[0]

    def assert_pinned_steps(self) -> None:
        """Every step-level `uses:` names a 40-hex commit, never a tag or branch."""
        for job in self.jobs:
            if "steps" not in self.jobs[job]:
                continue
            for step in self.steps(job):
                if "uses" not in step:
                    continue
                with self.subTest(job=job, uses=step["uses"]):
                    self.assertRegex(uses_of(step), COMMIT_PIN)


class ReusableWorkflowCase(WorkflowCase):
    """Shared fixture for the reusable workflow contracts."""

    WORKFLOW = REUSABLE


class TopLevelContracts(ReusableWorkflowCase):
    """Permissions, concurrency, pinning and runner hardening."""

    def test_default_permissions_are_empty(self) -> None:
        """Every job declares its own grants from a zero baseline."""
        self.assertEqual(self.workflow["permissions"], {})

    def test_concurrency_separates_dry_runs_from_live_runs(self) -> None:
        """Dry runs lock within their own run; live runs share one group."""
        group = squash(str(self.workflow["concurrency"]["group"]))
        self.assertIn("inputs.dry_run", group)
        self.assertIn("github.run_id", group)
        self.assertIn("github.repository", group)
        self.assertFalse(self.workflow["concurrency"]["cancel-in-progress"])

    def test_every_action_is_pinned_to_a_commit(self) -> None:
        """No tag or branch reference anywhere in the reusable workflow."""
        self.assert_pinned_steps()

    def test_every_checkout_drops_credentials(self) -> None:
        """No job leaves the native token in a checked-out tree."""
        for job in self.jobs:
            for step in self.actions(job, CHECKOUT):
                with self.subTest(job=job, step=step.get("name")):
                    self.assertIs(step["with"]["persist-credentials"], False)

    def test_harden_runner_leads_every_job(self) -> None:
        """Trusted jobs load the allow-list, then harden; the agent job audits."""
        for job in TRUSTED_JOBS:
            steps = self.steps(job)
            self.assertTrue(is_action(steps[0], BLOCK_ACTION), job)
            self.assertEqual(steps[0]["if"], "inputs.harden_runner_egress == 'block'")
            self.assertTrue(is_action(steps[1], HARDEN_RUNNER), job)
            self.assertEqual(
                steps[1]["with"]["egress-policy"], "${{ inputs.harden_runner_egress }}"
            )
        agent = self.steps("agent")
        self.assertTrue(is_action(agent[0], HARDEN_RUNNER))
        self.assertEqual(agent[0]["with"]["egress-policy"], "audit")
        self.assertEqual(self.actions("agent", BLOCK_ACTION), [])

    def test_every_allow_list_loader_forwards_the_full_input_set(self) -> None:
        """Each loader passes all five keys, so no site silently drops one.

        The empty defaults must reach the action explicitly, and
        supplemental_required is derived rather than exposed: a caller
        naming a list depends on it.
        """
        expected = {
            "config": "${{ inputs.harden_runner_allowlist }}",
            "supplemental_config": "${{ inputs.harden_runner_supplemental_allowlist }}",
            "supplemental_required": (
                "${{ inputs.harden_runner_supplemental_allowlist != ''"
                " && 'true' || 'false' }}"
            ),
            "supplemental_unpinned": (
                "${{ inputs.harden_runner_supplemental_unpinned && 'true' || 'false' }}"
            ),
            "extra_endpoints": "${{ inputs.harden_runner_extra_endpoints }}",
        }
        for job in TRUSTED_JOBS:
            loaders = self.actions(job, BLOCK_ACTION)
            self.assertEqual(len(loaders), 1, job)
            forwarded = {k: v for k, v in loaders[0]["with"].items() if k in expected}
            self.assertEqual(forwarded, expected, job)


class PrepareContracts(ReusableWorkflowCase):
    """The trusted selection job and its pre-flight gate."""

    def test_live_runs_require_the_app(self) -> None:
        """A live run without a client id fails before anything is minted."""
        gate = self.step("prepare", "Require App for live runs")
        self.assertIn("!inputs.dry_run", gate["if"])
        self.assertIn("inputs.github_app_client_id == ''", gate["if"])

    def test_read_token_is_read_only(self) -> None:
        """The prepare mint grants reads and nothing else."""
        mint = self.action("prepare", APP_TOKEN)
        self.assertEqual(mint["if"], "inputs.github_app_client_id != ''")
        grants = {k: v for k, v in mint["with"].items() if k.startswith("permission-")}
        self.assertEqual(set(grants.values()), {"read"})

    def test_gate_runs_after_pinning_and_before_the_read_mint(self) -> None:
        """Pin assets, audit the workflow, check config, mint, then verify identity."""
        order = [
            self.position("prepare", "Pin assets commit"),
            self.position("prepare", PREFLIGHT),
            self.position("prepare", "Pre-flight: configuration and credentials"),
            self.position("prepare", "app-token"),
            self.position("prepare", "Pre-flight: App identity and token grants"),
        ]
        self.assertEqual(order, sorted(order))

    def test_config_gate_sees_the_credentials_under_template_names(self) -> None:
        """The gate checks the same names every bot repository uses."""
        env = self.step("prepare", "Pre-flight: configuration and credentials")["env"]
        self.assertEqual(env["BOT_APP_CLIENT_ID"], "${{ inputs.github_app_client_id }}")
        self.assertEqual(
            env["BOT_APP_PRIVATE_KEY"], "${{ secrets.github_app_private_key }}"
        )
        self.assertEqual(env["COPILOT_GITHUB_TOKEN"], "${{ secrets.copilot_token }}")
        self.assertEqual(env["ASSETS_SHA"], "${{ steps.pinned.outputs.sha }}")

    def test_app_permissions_gate_runs_before_the_read_mint(self) -> None:
        """The App's own grants are checked after the config and before a mint."""
        order = [
            self.position("prepare", "Pre-flight: configuration and credentials"),
            self.position("prepare", APP_PERMISSIONS),
            self.position("prepare", "app-token"),
        ]
        self.assertEqual(order, sorted(order))
        gate = self.step("prepare", APP_PERMISSIONS)
        self.assertEqual(gate["if"], "inputs.github_app_client_id != ''")
        run = flatten(gate["run"])
        self.assertIn(
            "python3 bot-assets/scripts/preflight.py app-permissions"
            " --config bot-assets/config/bot.json",
            run,
        )
        self.assertNotIn("${{", run)

    def test_app_permissions_gate_holds_the_key_in_its_env_alone(self) -> None:
        """The key reaches the gate through env, and only the expected steps."""
        gate = self.step("prepare", APP_PERMISSIONS)
        self.assertEqual(
            gate["env"],
            {
                "BOT_APP_CLIENT_ID": "${{ inputs.github_app_client_id }}",
                "BOT_APP_PRIVATE_KEY": "${{ secrets.github_app_private_key }}",
            },
        )
        holders = {
            str(step.get("name"))
            for step in self.steps("prepare")
            if "secrets.github_app_private_key" in dumped(step)
        }
        self.assertEqual(
            holders,
            {
                "Pre-flight: configuration and credentials",
                APP_PERMISSIONS,
                "Mint read-only App token",
            },
        )

    def test_zizmor_is_pinned(self) -> None:
        """The audit tool installs at one exact version."""
        run = self.step("prepare", "Install zizmor")["run"]
        self.assertRegex(run, r"zizmor==\d+\.\d+\.\d+")

    def test_preflight_uv_run_sees_only_the_assets_checkout(self) -> None:
        """Nothing but the pinned assets lands in the workspace before uv runs.

        uv in the assets directory takes a pyproject.toml above it that
        declares a uv workspace as its workspace root, lock file
        included, so the job must not check out or download anything
        else first.
        """
        before = self.steps("prepare")[: self.position("prepare", PREFLIGHT)]
        checkouts = [s for s in before if is_action(s, CHECKOUT)]
        self.assertEqual(len(checkouts), 1)
        self.assertEqual(checkouts[0]["with"]["path"], "bot-assets")
        self.assertEqual(
            checkouts[0]["with"]["repository"], "${{ inputs.assets_repository }}"
        )
        self.assertEqual([s for s in before if is_action(s, DOWNLOAD)], [])
        run = str(self.step("prepare", PREFLIGHT)["run"])
        self.assertIn("\ncd bot-assets\n", run)

    def test_preflight_environment_is_built_outside_the_workspace(self) -> None:
        """uv run gets the trusted interpreter and an env in RUNNER_TEMP.

        uv run in a project runs the interpreter of the project's .venv
        even when given an absolute --python; only a project environment
        outside the checkout keeps it from doing so.
        """
        step = self.step("prepare", PREFLIGHT)
        self.assertEqual(step["env"], TRUSTED_UV_ENV)
        run = flatten(step["run"])
        gate = (
            'UV_PROJECT_ENVIRONMENT="$RUNNER_TEMP/preflight-venv"'
            ' "$UV" run --locked --python "$PYTHON" python -B scripts/preflight.py'
        )
        self.assertIn(gate, run)
        self.assertLess(run.index("cd bot-assets"), run.index(gate))
        self.assertEqual(run.count('"$UV" run --'), 1)

    def test_trusted_python_is_installed_under_an_emptied_environment(self) -> None:
        """The interpreter comes from uv's own install, found by --managed-python."""
        step = self.step("prepare", "Install Python")
        self.assertEqual(step["id"], "python")
        self.assertEqual(step["shell"], "bash")
        # uv python find inspects a .venv in its working directory.
        self.assertEqual(step["working-directory"], "${{ runner.temp }}")
        self.assertEqual(
            step["env"]["INSTALL_DIR"], GUARDED_SETUP_UV_ENV["UV_PYTHON_INSTALL_DIR"]
        )
        self.assertEqual(
            step["env"],
            {
                "UV": "${{ steps.setup-uv.outputs.uv-path }}",
                "INSTALL_DIR": "${{ runner.temp }}/uv-python",
            },
        )
        order = [self.position("prepare", name) for name in UV_STEPS]
        self.assertEqual(order, sorted(order))
        for name in ("Install zizmor", PREFLIGHT):
            with self.subTest(step=name):
                self.assertEqual(self.step("prepare", name)["env"], TRUSTED_UV_ENV)

    def test_ledger_comes_from_the_native_token_before_selection(self) -> None:
        """The ledger fetch reads this repository's artifacts with the native token."""
        fetch = self.step("prepare", "Fetch prior ledger")
        self.assertEqual(fetch["env"]["GH_TOKEN"], "${{ github.token }}")
        self.assertLess(
            self.position("prepare", "Fetch prior ledger"),
            self.position("prepare", "Prepare evidence"),
        )

    def test_skip_agent_and_empty_selection_stop_the_sessions(self) -> None:
        """run_agent is false when the plumbing test asks or nothing was chosen."""
        run = self.step("prepare", "chosen")["run"]
        self.assertIn('[ "$SKIP_AGENT" != true ] && [ "$count" != 0 ]', run)
        self.assertEqual(
            self.jobs["agent"]["if"], "needs.prepare.outputs.run_agent == 'true'"
        )

    def test_prepare_publishes_the_full_provenance_set(self) -> None:
        """Downstream jobs receive the digests, the evidence id and the pin."""
        outputs = self.jobs["prepare"]["outputs"]
        self.assertEqual(outputs["assets_sha"], "${{ steps.pinned.outputs.sha }}")
        self.assertEqual(
            outputs["evidence_id"], "${{ steps.evidence.outputs.artifact-id }}"
        )
        self.assertEqual(
            outputs["selection_sha256"], "${{ steps.digests.outputs.selection }}"
        )
        self.assertEqual(
            outputs["ledger_sha256"], "${{ steps.digests.outputs.ledger }}"
        )
        evidence = self.step("prepare", "evidence")
        self.assertTrue(is_action(evidence, UPLOAD))
        self.assertEqual(evidence["with"]["if-no-files-found"], "error")


class MintProvenanceContracts(ReusableWorkflowCase):
    """Every App token is minted for the trusted owner input."""

    def test_every_mint_owner_is_the_trusted_org_input(self) -> None:
        """No mint takes its owner from the matrix, the packet or the agent."""
        mints = [
            (job, step) for job in self.jobs for step in self.actions(job, APP_TOKEN)
        ]
        self.assertEqual({job for job, _ in mints}, {"prepare", "apply"})
        for job, mint in mints:
            with self.subTest(job=job):
                self.assertEqual(mint["with"]["owner"], "${{ inputs.org }}")
                self.assertEqual(
                    mint["with"]["client-id"], "${{ inputs.github_app_client_id }}"
                )
                self.assertEqual(
                    mint["with"]["private-key"], "${{ secrets.github_app_private_key }}"
                )

    def test_write_mint_scope_is_one_recorded_repository(self) -> None:
        """The write token covers the matrix entry's repository and no other."""
        mint = self.action("apply", APP_TOKEN)
        self.assertEqual(mint["with"]["repositories"], "${{ matrix.repo_name }}")

    def test_no_mint_asks_for_more_than_the_config_allows(self) -> None:
        """Each permission a mint requests is in allowed_permissions, within its level.

        The gate holds the App to that list, so a mint that asks for
        more would fail at run time; this fails the pull request first.
        """
        config = cast(dict[str, Any], json.loads(CONFIG.read_text(encoding="utf-8")))
        if "allowed_permissions" not in config:
            self.skipTest("config/bot.json lists no allowed permissions")
        allowed = cast(dict[str, str], config["allowed_permissions"])
        requested = [
            (job, str(key).removeprefix("permission-").replace("-", "_"), str(level))
            for job in self.jobs
            for mint in self.actions(job, APP_TOKEN)
            for key, level in mint["with"].items()
            if str(key).startswith("permission-")
        ]
        self.assertTrue(requested)
        for job, name, level in requested:
            with self.subTest(job=job, permission=name):
                self.assertIn(name, allowed)
                self.assertLessEqual(
                    GRANT_LEVELS.index(level), GRANT_LEVELS.index(allowed[name])
                )


class AgentContracts(ReusableWorkflowCase):
    """The untrusted session job holds the model credential and nothing else."""

    def test_agent_holds_no_app_key(self) -> None:
        """No mint, no key reference, and copilot_token is the one secret."""
        self.assertEqual(self.actions("agent", APP_TOKEN), [])
        text = dumped(self.jobs["agent"])
        self.assertNotIn("github_app_private_key", text)
        self.assertEqual(set(SECRET_REFERENCE.findall(text)), {"secrets.copilot_token"})

    def test_agent_permissions_are_read_only(self) -> None:
        """The agent job checks out the prompt and holds no other grant."""
        self.assertEqual(self.jobs["agent"]["permissions"], {"contents": "read"})

    def test_budget_and_fan_out_come_from_prepare(self) -> None:
        """Timeouts and parallelism are trusted outputs, never inputs read here."""
        agent = self.jobs["agent"]
        self.assertEqual(
            agent["timeout-minutes"],
            "${{ fromJSON(needs.prepare.outputs.job_timeout) }}",
        )
        self.assertEqual(
            agent["strategy"]["max-parallel"],
            "${{ fromJSON(needs.prepare.outputs.max_parallel) }}",
        )
        self.assertEqual(
            agent["strategy"]["matrix"], "${{ fromJSON(needs.prepare.outputs.matrix) }}"
        )
        self.assertFalse(agent["strategy"]["fail-fast"])

    def test_evidence_arrives_by_id_and_is_verified_before_use(self) -> None:
        """Every consumer downloads by artifact id and checks digests first."""
        for job in ("agent", "apply", "report"):
            with self.subTest(job=job):
                fetch = self.step(job, "Fetch selection evidence")
                self.assertTrue(is_action(fetch, DOWNLOAD))
                self.assertEqual(
                    fetch["with"]["artifact-ids"],
                    "${{ needs.prepare.outputs.evidence_id }}",
                )
                verify = self.step(job, "Verify evidence bytes")
                self.assertEqual(
                    verify["env"]["SELECTION_SHA"],
                    "${{ needs.prepare.outputs.selection_sha256 }}",
                )
                self.assertIn("bot_evidence.py verify", flatten(verify["run"]))
                self.assertEqual(
                    self.position(job, "Verify evidence bytes"),
                    self.position(job, "Fetch selection evidence") + 1,
                )

    def test_prompt_comes_from_the_pinned_assets(self) -> None:
        """The session prompt is the trusted prompt file plus the runtime context."""
        packet = self.step("agent", "packet")
        self.assertIn("cat bot-assets/prompt/task.md", packet["run"])
        self.assertIn("## Runtime context", packet["run"])

    def test_runtime_context_names_the_key_first(self) -> None:
        """The verdict copies ``key`` from the runtime context, so the block prints it."""
        run = self.step("agent", "packet")["run"]
        key_line = "printf -- '- key: `%s`\\n' \"$KEY\""
        self.assertIn(key_line, run)
        self.assertLess(run.index("## Runtime context"), run.index(key_line))
        self.assertLess(run.index(key_line), run.index("'- repository: "))

    def test_agent_invocation_is_confined(self) -> None:
        """The session takes a model PAT alone and times out from the budget."""
        run = self.step("agent", "agent")
        self.assertEqual(
            run["timeout-minutes"],
            "${{ fromJSON(needs.prepare.outputs.agent_timeout) }}",
        )
        self.assertEqual(
            run["env"]["COPILOT_GITHUB_TOKEN"], "${{ secrets.copilot_token }}"
        )
        self.assertIn("github_pat_*)", run["run"])

    def test_session_artifact_is_stable_per_key(self) -> None:
        """One name per target; a rerun overwrites its own earlier session."""
        upload = self.step("agent", "Preserve session output")
        self.assertTrue(is_action(upload, UPLOAD))
        self.assertEqual(
            squash(upload["with"]["name"]),
            "bot-session-${{ needs.prepare.outputs.namespace }}-${{ matrix.key }}",
        )
        self.assertTrue(upload["with"]["overwrite"])
        self.assertIn("always()", upload["if"])

    def test_cleanup_never_gates_apply(self) -> None:
        """Scratch deletion runs always and cannot fail the job."""
        cleanup = self.step("agent", "Clear session scratch files")
        self.assertEqual(cleanup["if"], "always()")
        self.assertTrue(cleanup["continue-on-error"])


class ApplyContracts(ReusableWorkflowCase):
    """The trusted job that corroborates a verdict and makes the one write."""

    def test_apply_runs_for_every_entry_after_the_agent(self) -> None:
        """Failed agent entries still get a verdict; cancellation stops it."""
        apply = self.jobs["apply"]
        self.assertEqual(apply["needs"], ["prepare", "agent"])
        condition = squash(apply["if"])
        self.assertIn("!cancelled()", condition)
        self.assertIn("needs.prepare.result == 'success'", condition)
        self.assertFalse(apply["strategy"]["fail-fast"])

    def test_evidence_is_verified_before_the_session_is_fetched(self) -> None:
        """Provenance, evidence, verification, session, offline check, mint."""
        order = [
            self.position("apply", "Require trusted provenance"),
            self.position("apply", "Fetch selection evidence"),
            self.position("apply", "Verify evidence bytes"),
            self.position("apply", "fetch"),
            self.position("apply", "check"),
            self.position("apply", "write-token"),
            self.position("apply", "Pre-flight: write token identity"),
            self.position("apply", "Apply verdict"),
        ]
        self.assertEqual(order, sorted(order))
        fetch = self.step("apply", "fetch")
        self.assertEqual(fetch["env"]["GH_TOKEN"], "${{ github.token }}")

    def test_write_token_is_minted_on_the_live_path_alone(self) -> None:
        """The mint needs a live run, an approvable verdict and a client id."""
        mint = self.step("apply", "write-token")
        condition = squash(mint["if"])
        self.assertIn("!inputs.dry_run", condition)
        self.assertIn("steps.check.outputs.approvable == 'true'", condition)
        self.assertIn("inputs.github_app_client_id != ''", condition)

    def test_every_entry_uploads_a_typed_result(self) -> None:
        """A result artifact per entry per attempt, kept for the ledger window."""
        self.assertEqual(self.step("apply", "Ensure a result exists")["if"], "always()")
        upload = self.step("apply", "Attach apply result")
        self.assertEqual(upload["if"], "always()")
        self.assertEqual(
            squash(upload["with"]["name"]),
            "bot-result-${{ needs.prepare.outputs.namespace }}"
            "-${{ matrix.key }}-${{ github.run_attempt }}",
        )
        self.assertEqual(upload["with"]["retention-days"], 90)


class ReportContracts(ReusableWorkflowCase):
    """The trusted job that gathers results and publishes the ledger."""

    def test_report_gathers_namespaced_results(self) -> None:
        """The report sees this invocation's results and no other's."""
        gather = self.step("report", "Gather results")
        self.assertTrue(is_action(gather, DOWNLOAD))
        self.assertEqual(
            gather["with"]["pattern"],
            "bot-result-${{ needs.prepare.outputs.namespace }}-*",
        )

    def test_ledger_artifact_has_a_fixed_name_and_long_retention(self) -> None:
        """The next run finds the ledger by name; it outlives the evidence."""
        ledger = self.step("report", "Publish ledger")
        self.assertEqual(ledger["with"]["name"], "bot-ledger")
        self.assertEqual(ledger["with"]["retention-days"], 90)
        self.assertEqual(ledger["with"]["if-no-files-found"], "error")


class ListInputContracts(ReusableWorkflowCase):
    """Operator lists are split and checked once, before any token exists."""

    # Step id of the splitter for each list input.
    LISTS: ClassVar[dict[str, str]] = {
        "repositories": "repositories",
        "exclude_repos": "exclusions",
    }

    def test_each_list_is_split_as_repository_names_of_the_org(self) -> None:
        """Bare names of the trusted owner, offline, with no token to hand."""
        self.assertEqual(len(self.actions("prepare", SPLITTER)), len(self.LISTS))
        for name, identity in self.LISTS.items():
            with self.subTest(input=name):
                split = self.step("prepare", identity)
                self.assertTrue(is_action(split, SPLITTER))
                self.assertEqual(split["with"]["list"], f"${{{{ inputs.{name} }}}}")
                self.assertEqual(split["with"]["validate"], "repository")
                self.assertEqual(split["with"]["owner"], "${{ inputs.org }}")
                self.assertEqual(split["with"]["token"], "")
                self.assertNotIn("verify", split["with"])

    def test_lists_are_split_before_the_read_mint(self) -> None:
        """A bad name fails the run before the App key is used."""
        mint = self.position("prepare", "app-token")
        for identity in self.LISTS.values():
            with self.subTest(step=identity):
                self.assertLess(self.position("prepare", identity), mint)

    def test_read_mint_scope_is_the_split_repositories(self) -> None:
        """Blank stays organisation-wide; named repositories narrow it."""
        mint = self.action("prepare", APP_TOKEN)
        self.assertEqual(
            mint["with"]["repositories"],
            "${{ steps.repositories.outputs.repositories }}",
        )

    def test_selection_reads_the_split_lists(self) -> None:
        """The raw inputs reach the splitters and nothing else."""
        env = self.step("prepare", "Prepare evidence")["env"]
        self.assertEqual(env["REPOSITORIES"], "${{ steps.repositories.outputs.csv }}")
        self.assertEqual(env["EXCLUDE_REPOS"], "${{ steps.exclusions.outputs.csv }}")
        splitters = {id(s) for s in self.actions("prepare", SPLITTER)}
        for job in self.jobs:
            for step in self.steps(job):
                if id(step) in splitters:
                    continue
                with self.subTest(job=job, step=step.get("name")):
                    text = dumped(step)
                    for name in self.LISTS:
                        self.assertNotIn(f"inputs.{name}", text)


class InputContracts(ReusableWorkflowCase):
    """The declared interface the callers depend on."""

    def test_declared_inputs_and_secrets(self) -> None:
        """The input and secret names are the set the callers pass."""
        call = self.triggers["workflow_call"]
        self.assertEqual(
            set(call["inputs"]),
            {
                "org",
                "dry_run",
                "model",
                "reasoning_effort",
                "max_ai_credits",
                "repositories",
                "exclude_repos",
                "max_targets",
                "max_concurrent_agents",
                "max_runtime_minutes",
                "skip_agent",
                "harden_runner_egress",
                "harden_runner_allowlist",
                "harden_runner_supplemental_allowlist",
                "harden_runner_supplemental_unpinned",
                "harden_runner_extra_endpoints",
                "github_app_client_id",
                "assets_repository",
                "assets_ref",
            },
        )
        self.assertEqual(
            set(call["secrets"]), {"copilot_token", "github_app_private_key"}
        )
        for secret in call["secrets"].values():
            self.assertFalse(secret["required"])

    def test_input_defaults(self) -> None:
        """Safe defaults: dry, blocked egress, no App, the agent runs."""
        inputs = self.triggers["workflow_call"]["inputs"]
        self.assertTrue(inputs["org"]["required"])
        self.assertTrue(inputs["dry_run"]["default"])
        self.assertFalse(inputs["skip_agent"]["default"])
        self.assertEqual(inputs["harden_runner_egress"]["default"], "block")
        self.assertEqual(inputs["harden_runner_supplemental_allowlist"]["default"], "")
        self.assertIs(inputs["harden_runner_supplemental_unpinned"]["default"], False)
        self.assertEqual(inputs["harden_runner_extra_endpoints"]["default"], "")
        self.assertEqual(inputs["github_app_client_id"]["default"], "")
        self.assertEqual(inputs["max_targets"]["default"], "20")
        self.assertEqual(inputs["assets_ref"]["default"], "")

    def test_session_tuning_inputs_default_to_nothing(self) -> None:
        """Both are strings, and empty passes neither flag."""
        inputs = self.triggers["workflow_call"]["inputs"]
        for name in TUNING_INPUTS:
            with self.subTest(input=name):
                self.assertEqual(inputs[name]["type"], "string")
                self.assertEqual(inputs[name]["default"], "")

    def test_session_tuning_travels_by_env_alone(self) -> None:
        """Check inputs, the selection and the session read env, not expressions."""
        for job, identity in (
            ("prepare", "budget"),
            ("prepare", "Prepare evidence"),
            ("agent", "agent"),
        ):
            step = self.step(job, identity)
            with self.subTest(step=identity):
                for name, value in TUNING_ENV.items():
                    self.assertEqual(step["env"][name], value)
                self.assertNotIn("inputs.reasoning_effort", step["run"])
                self.assertNotIn("inputs.max_ai_credits", step["run"])
        selection = flatten(self.step("prepare", "Prepare evidence")["run"])
        self.assertIn('--reasoning-effort "$REASONING_EFFORT"', selection)
        self.assertIn('--max-ai-credits "$MAX_AI_CREDITS"', selection)

    def test_check_inputs_lists_the_levels_the_selection_knows(self) -> None:
        """The step's case arm is ``prepare``'s level list, plus empty."""
        run = str(self.step("prepare", "budget")["run"])
        arm = re.search(r'case "\$REASONING_EFFORT" in\s+(\S+)\) ;;', run)
        self.assertIsNotNone(arm)
        levels = arm[1].split("|") if arm else []
        self.assertEqual(levels, ["''", *prepare.REASONING_EFFORTS])


class CronContracts(WorkflowCase):
    """The scheduled and dispatched caller."""

    WORKFLOW = CRON

    def test_dispatch_stays_dry_run_unless_the_operator_says_otherwise(self) -> None:
        """Scheduled runs pass dry_run true; a dispatch takes the operator's choice."""
        call = self.jobs["bot"]
        self.assertEqual(call["uses"], REUSABLE_CALL)
        self.assertEqual(call["with"]["org"], "${{ github.repository_owner }}")
        self.assertEqual(
            squash(str(call["with"]["dry_run"])),
            "${{ github.event_name != 'workflow_dispatch' || inputs.dry_run }}",
        )

    def test_dispatch_form(self) -> None:
        """The form offers the operator the template's tunables."""
        inputs = self.triggers["workflow_dispatch"]["inputs"]
        self.assertEqual(
            set(inputs),
            {
                "dry_run",
                "model",
                "reasoning_effort",
                "max_ai_credits",
                "repositories",
                "max_targets",
            },
        )
        self.assertTrue(inputs["dry_run"]["default"])
        self.assertEqual(inputs["model"]["default"], "Claude Opus 5.5")

    def test_model_display_names_map_to_identifiers(self) -> None:
        """Every choice in the form has a case arm mapping it to a CLI identifier."""
        options = self.triggers["workflow_dispatch"]["inputs"]["model"]["options"]
        run = self.step("options", "Map display name to identifier")["run"]
        for name in options:
            self.assertIn(f"'{name}') id='", run)
        self.assertEqual(
            self.jobs["bot"]["with"]["model"], "${{ needs.options.outputs.model }}"
        )

    def test_dispatch_offers_session_tuning(self) -> None:
        """The form offers both as strings, empty by default."""
        inputs = self.triggers["workflow_dispatch"]["inputs"]
        for name in TUNING_INPUTS:
            with self.subTest(input=name):
                self.assertEqual(inputs[name]["type"], "string")
                self.assertEqual(inputs[name]["default"], "")

    def test_scheduled_run_takes_session_tuning_from_variables(self) -> None:
        """A dispatch value wins; a schedule falls back to a repository variable."""
        forwarded = self.jobs["bot"]["with"]
        self.assertEqual(
            forwarded["reasoning_effort"],
            "${{ inputs.reasoning_effort || vars.BOT_REASONING_EFFORT || '' }}",
        )
        self.assertEqual(
            forwarded["max_ai_credits"],
            "${{ inputs.max_ai_credits || vars.BOT_MAX_AI_CREDITS || '' }}",
        )

    def test_caller_forwards_credentials_and_pins_assets(self) -> None:
        """The template-named credentials reach the workflow; assets pin to the run."""
        call = self.jobs["bot"]
        self.assertEqual(
            call["with"]["github_app_client_id"], "${{ vars.BOT_APP_CLIENT_ID || '' }}"
        )
        self.assertEqual(
            call["secrets"],
            {
                "copilot_token": "${{ secrets.COPILOT_CLI_TOKEN }}",
                "github_app_private_key": "${{ secrets.BOT_APP_PRIVATE_KEY }}",
            },
        )
        self.assertEqual(call["with"]["assets_repository"], "${{ github.repository }}")
        self.assertEqual(call["with"]["assets_ref"], "${{ github.sha }}")
        self.assertEqual(call["with"]["harden_runner_egress"], "block")
        self.assertRegex(call["with"]["harden_runner_allowlist"], ALLOW_CONFIG)
        self.assertEqual(call["permissions"], CALLER_PERMISSIONS)

    def test_concurrency_keeps_dry_dispatches_out_of_the_live_group(self) -> None:
        """A dry dispatch never queues behind or cancels the schedule."""
        self.assertEqual(self.workflow["permissions"], {})
        group = squash(str(self.workflow["concurrency"]["group"]))
        self.assertIn("inputs.dry_run", group)
        self.assertIn("'bot'", group)
        self.assertFalse(self.workflow["concurrency"]["cancel-in-progress"])

    def test_caller_steps_are_pinned(self) -> None:
        """The options job's actions name commits and the job hardens first."""
        self.assert_pinned_steps()
        self.assertTrue(is_action(self.steps("options")[0], HARDEN_RUNNER))


class TestingContracts(WorkflowCase):
    """The pull request plumbing, the manual dry-run and the regression job."""

    WORKFLOW = TESTING

    def test_plumbing_is_secretless_selection_of_the_pr_head(self) -> None:
        """PR runs skip the agent, pass no secrets, and run the PR head's assets."""
        plumbing = self.jobs["plumbing"]
        self.assertEqual(plumbing["uses"], REUSABLE_CALL)
        self.assertEqual(plumbing["if"], "github.event_name == 'pull_request'")
        self.assertNotIn("secrets", plumbing)
        self.assertTrue(plumbing["with"]["dry_run"])
        self.assertTrue(plumbing["with"]["skip_agent"])
        self.assertEqual(plumbing["permissions"], CALLER_PERMISSIONS)
        self.assertEqual(
            squash(str(plumbing["with"]["assets_repository"])),
            "${{ github.event.pull_request.head.repo.full_name }}",
        )
        self.assertEqual(
            plumbing["with"]["assets_ref"], "${{ github.event.pull_request.head.sha }}"
        )
        self.assertEqual(
            plumbing["strategy"]["matrix"]["invocation"], ["first", "second"]
        )

    def test_manual_dry_run_holds_the_model_credential_alone(self) -> None:
        """The dispatch path runs the agent dry with no App key."""
        dry = self.jobs["dry-run"]
        self.assertEqual(dry["uses"], REUSABLE_CALL)
        self.assertEqual(dry["if"], "github.event_name == 'workflow_dispatch'")
        self.assertTrue(dry["with"]["dry_run"])
        self.assertEqual(
            dry["secrets"], {"copilot_token": "${{ secrets.COPILOT_CLI_TOKEN }}"}
        )
        self.assertNotIn("github_app_client_id", dry["with"])
        self.assertEqual(
            dry["with"]["repositories"], "${{ inputs.repositories || '' }}"
        )
        self.assertEqual(dry["with"]["max_targets"], "${{ inputs.max_targets || '2' }}")

    def test_manual_dry_run_forwards_session_tuning(self) -> None:
        """The manual dry run takes both; the secretless legs take neither."""
        inputs = self.triggers["workflow_dispatch"]["inputs"]
        for name in TUNING_INPUTS:
            with self.subTest(input=name):
                self.assertEqual(inputs[name]["default"], "")
                self.assertEqual(
                    self.jobs["dry-run"]["with"][name],
                    f"${{{{ inputs.{name} || '' }}}}",
                )
                self.assertNotIn(name, self.jobs["plumbing"]["with"])

    def test_regression_runs_the_locked_unittest_suite(self) -> None:
        """The offline suite runs from the lockfile with read-only permissions."""
        regression = self.jobs["regression"]
        self.assertEqual(regression["permissions"], {"contents": "read"})
        step = self.step("regression", "Run offline regression suite")
        self.assertEqual(step["env"], TRUSTED_UV_ENV)
        self.assertIn(
            '"$UV" run --locked --python "$PYTHON"'
            " python -B -m unittest discover -s tests",
            flatten(step["run"]),
        )

    def test_caller_steps_are_pinned(self) -> None:
        """Runner steps name commits and every checkout drops credentials."""
        self.assert_pinned_steps()
        for job in ("regression", "docs", "uv-workdir"):
            for step in self.actions(job, CHECKOUT):
                self.assertIs(step["with"]["persist-credentials"], False)

    def test_uv_workdir_job_runs_the_prepare_uv_steps(self) -> None:
        """Plants go in first, bot.yaml's uv steps run verbatim, the check last."""
        prepare = load_jobs(REUSABLE)["prepare"]["steps"]
        for name in UV_STEPS:
            with self.subTest(step=name):
                (original,) = [s for s in prepare if s.get("name") == name]
                self.assertEqual(
                    runnable(self.step("uv-workdir", name)), runnable(original)
                )
        plant = "Plant Python and uv settings"
        control = "Control: PATH reaches the bait"
        order = [
            self.position("uv-workdir", "Checkout assets"),
            self.position("uv-workdir", plant),
            self.position("uv-workdir", control),
            *(self.position("uv-workdir", name) for name in UV_STEPS),
            self.position("uv-workdir", "Check outputs and marker"),
        ]
        self.assertEqual(order, sorted(order))
        self.assertEqual(order[-1], len(self.steps("uv-workdir")) - 1)
        checkout = self.step("uv-workdir", "Checkout assets")
        self.assertEqual(checkout["with"]["path"], "bot-assets")
        planted = str(self.step("uv-workdir", plant)["run"])
        self.assertIn('plant "$GITHUB_WORKSPACE"\n', planted)
        self.assertIn('plant "$GITHUB_WORKSPACE/bot-assets"\n', planted)
        check = str(self.step("uv-workdir", "Check outputs and marker")["run"])
        self.assertIn('"$RUNNER_TEMP/preflight-venv/bin/python" --version', check)
        # setup-uv reports "unknown" when uv refuses its own lookup.
        self.assertIn('[ "$PYTHON_VERSION" = unknown ]', check)
        self.assertEqual(self.jobs["uv-workdir"]["permissions"], {"contents": "read"})

    def test_uv_workdir_plants_the_caller_variable_routes(self) -> None:
        """Each leg points PATH and its variables at bait through the job env."""
        job = self.jobs["uv-workdir"]
        self.assertEqual(
            job["strategy"]["matrix"]["route"], ["uv-python", "virtual-env"]
        )
        run = str(self.step("uv-workdir", "Plant Python and uv settings")["run"])
        for exe in ("python3", "python", "python3.13", "uv"):
            with self.subTest(bait=exe):
                self.assertIn(f'exe "$1/.venv/bin/{exe}"\n', run)
        for fragment in (
            'exe "$1/planted-install/uv"\n',
            '"$1/.venv/conda-meta"',
            'echo "$bait/bin" >> "$GITHUB_PATH"',
            "echo 'UV_PYTHON_ARCH=x86_64'",
            "echo 'UV_NO_CACHE=1'",
            'echo "UV_PYTHON_INSTALL_DIR=$GITHUB_WORKSPACE/planted-install"',
            'echo "UV_PYTHON=$bait/bin/python3"',
            'echo "UV_PYTHON_SEARCH_PATH=$bait/bin"',
            'echo "VIRTUAL_ENV=$bait"',
            'echo "CONDA_PREFIX=$bait"',
            'echo "UV_INTERNAL__PARENT_INTERPRETER=$bait/bin/python3"',
            '} >> "$GITHUB_ENV"',
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, run)
        control = str(self.step("uv-workdir", "Control: PATH reaches the bait")["run"])
        self.assertIn("/usr/bin/python3 -I -c", control)
        self.assertIn('PATH="$UV_PYTHON_INSTALL_DIR:$PATH" /usr/bin/python3', control)
        self.assertIn('"ran: $GITHUB_WORKSPACE/planted-install/uv" "$marker"', control)
        self.assertIn('rm "$marker"', control)
        check = str(self.step("uv-workdir", "Check outputs and marker")["run"])
        self.assertLess(
            check.index('if [ -e "$marker" ]'),
            check.index("run --no-config --no-project"),
        )


class SetupUvContracts(unittest.TestCase):
    """setup-uv works outside the workspace in every workflow."""

    def test_every_setup_uv_step_works_in_runner_temp(self) -> None:
        """Every setup-uv step runs outside the workspace with its lookup refused.

        setup-uv reads uv settings in its working directory with its own
        code, so the env alone would not do; python-version would
        export UV_PYTHON to every later step, so it is not used instead.
        """
        found = 0
        for path in sorted(WORKFLOWS.glob("*.yaml")):
            for job, body in load_jobs(path).items():
                for step in cast(list[dict[str, Any]], body.get("steps", [])):
                    if not is_action(step, SETUP_UV):
                        continue
                    found += 1
                    with self.subTest(workflow=path.name, job=job):
                        self.assertEqual(step["id"], "setup-uv")
                        self.assertEqual(step["with"], GUARDED_SETUP_UV_WITH)
                        self.assertEqual(step["env"], GUARDED_SETUP_UV_ENV)
        self.assertEqual(found, SETUP_UV_STEPS)

    def test_uv_never_chooses_its_own_interpreter(self) -> None:
        """Every uv call runs by path and takes an absolute, trusted --python."""
        for path in sorted(WORKFLOWS.glob("*.yaml")):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("UV_SYSTEM_PYTHON", text, path.name)
            # --system only where nothing but a managed install remains.
            self.assertEqual(
                text.count("--system"),
                text.count(
                    '"$UV" python find --managed-python \\\n            --system 3.13)'
                ),
                path.name,
            )
            for body in load_jobs(path).values():
                for step in cast(list[dict[str, Any]], body.get("steps", [])):
                    lines = str(step.get("run", "")).splitlines()
                    code = "\n".join(x for x in lines if not x.lstrip().startswith("#"))
                    run = flatten(code)
                    with self.subTest(workflow=path.name, step=step.get("name")):
                        self.assertNotRegex(run, r"(^|[;&|(]\s*|\s)uv\s")
                        for call in re.findall(
                            r'"\$UV" (?:run|venv|pip|sync|export|tool)\b[^;&|]*', run
                        ):
                            self.assertRegex(
                                call,
                                r'--python "\$(PYTHON|PWD/\.venv/bin/python)"'
                                r"|^\"\$UV\" run --no-config --no-project python -c ''",
                            )

    def test_every_trusted_python_step_matches_the_prepare_job(self) -> None:
        """Other workflows install the interpreter exactly as the gate does."""
        prepare = load_jobs(REUSABLE)["prepare"]["steps"]
        (expected,) = [s for s in prepare if s.get("name") == "Install Python"]
        found = 0
        for path in sorted(WORKFLOWS.glob("*.yaml")):
            for body in load_jobs(path).values():
                for step in cast(list[dict[str, Any]], body.get("steps", [])):
                    if step.get("name") == "Install Python":
                        found += 1
                        with self.subTest(workflow=path.name):
                            self.assertEqual(step, expected)
        self.assertEqual(found, SETUP_UV_STEPS)


class InstallPythonScriptTests(ReusableWorkflowCase):
    """Run the real Install Python step against a stub uv."""

    bash: ClassVar[str]

    @classmethod
    def setUpClass(cls) -> None:
        """Find a Bash 5, as ubuntu-latest runs the step with, or skip."""
        cls.bash = bash_five()

    def setUp(self) -> None:
        """Give each run its own scratch directory and output file."""
        super().setUp()
        temporary = tempfile.TemporaryDirectory(prefix="bot-workflow-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.output = self.root / "github-output"

    def run_install_python(
        self, found: str
    ) -> tuple[subprocess.CompletedProcess[str], list[str], Path]:
        """Run the step as Actions would; a stub uv logs args and env."""
        step = self.step("prepare", "Install Python")
        self.assertEqual(step["shell"], "bash")
        install_dir = self.root / "runner-temp" / "uv-python"
        log = self.root / "uv-log"
        uv = self.root / "trusted-uv"
        # env -i drops every variable the stub could read its log path
        # or answer from, so both are written into it.
        uv.write_text(
            "#!/bin/sh\n"
            'printf \'%s|%s|%s|%s|%s\\n\' "$*" "${UV_PYTHON-unset}"'
            ' "${VIRTUAL_ENV-unset}"'
            ' "${UV_PYTHON_INSTALL_DIR-}" "${HTTPS_PROXY-unset}"'
            f" >> '{log}'\n"
            f'if [ "$2" = find ]; then printf "%s\\n" \'{found}\'; fi\n',
            encoding="utf-8",
        )
        uv.chmod(0o755)
        result = subprocess.run(
            [self.bash, "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],
            cwd=self.root,
            env={
                "PATH": os.defpath,
                "GITHUB_OUTPUT": str(self.output),
                "RUNNER_TEMP": str(self.root / "runner-temp"),
                "UV": str(uv),
                "INSTALL_DIR": str(install_dir),
                "UV_PYTHON": "/planted/python3",
                "VIRTUAL_ENV": "/planted",
                "HTTPS_PROXY": "http://proxy.invalid:3128",
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        lines = log.read_text(encoding="utf-8").splitlines()
        return result, lines, install_dir

    def test_uv_runs_under_an_emptied_environment(self) -> None:
        """Only the allow-list reaches uv; the managed path is the output."""
        found = str(self.root / "runner-temp" / "uv-python" / "cp313" / "python3")
        result, lines, install_dir = self.run_install_python(found)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            lines,
            [
                f"python install --quiet --no-bin 3.13|unset|unset|{install_dir}"
                "|http://proxy.invalid:3128",
                f"python find --managed-python --system 3.13|unset|unset|{install_dir}"
                "|http://proxy.invalid:3128",
            ],
        )
        self.assertEqual(self.output.read_text(encoding="utf-8"), f"path={found}\n")

    def test_an_interpreter_outside_the_install_directory_fails(self) -> None:
        """A lookup that leaves the install directory fails the step."""
        result, _, _ = self.run_install_python("/usr/bin/python3")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("::error::uv found Python outside", result.stdout)
        self.assertFalse(
            self.output.exists() and self.output.read_text(encoding="utf-8")
        )


class SessionTuningScriptTests(ReusableWorkflowCase):
    """Run the real Check inputs and agent steps for the tuning inputs."""

    bash: ClassVar[str]

    @classmethod
    def setUpClass(cls) -> None:
        """Find a Bash 5, as ubuntu-latest runs the steps with, or skip."""
        cls.bash = bash_five()

    def setUp(self) -> None:
        """Give each run its own scratch directory."""
        super().setUp()
        temporary = tempfile.TemporaryDirectory(prefix="bot-workflow-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def run_step(
        self, job: str, identity: str, env: dict[str, str]
    ) -> subprocess.CompletedProcess[str]:
        """Run a step's script as Actions runs it, in the scratch directory."""
        return subprocess.run(
            [
                self.bash,
                "--noprofile",
                "--norc",
                "-eo",
                "pipefail",
                "-c",
                self.step(job, identity)["run"],
            ],
            cwd=self.root,
            env={
                "PATH": os.defpath,
                "GITHUB_OUTPUT": str(self.root / "github-output"),
                **env,
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )

    def check_inputs(self, effort: str, credits: str) -> int:
        """The Check inputs step's exit status for one pair of values."""
        env = {
            "MAX_TARGETS": "20",
            "MAX_RUNTIME": "20",
            "MAX_AGENTS": "5",
            "MODEL": "claude-opus-5.5",
            "REASONING_EFFORT": effort,
            "MAX_AI_CREDITS": credits,
        }
        return self.run_step("prepare", "budget", env).returncode

    def test_check_inputs_refuses_anything_but_a_level_or_a_count(self) -> None:
        """Empty or a level ``prepare`` lists; empty or a whole number of credits."""
        for effort in ("", *prepare.REASONING_EFFORTS):
            with self.subTest(effort=effort):
                self.assertEqual(self.check_inputs(effort, ""), 0)
        for credits in ("", "40", "250"):
            with self.subTest(credits=credits):
                self.assertEqual(self.check_inputs("", credits), 0)
        for effort in ("High", "extreme", " low", "low ", "low,high"):
            with self.subTest(bad_effort=effort):
                self.assertNotEqual(self.check_inputs(effort, ""), 0)
        for credits in ("0", "-1", "01", "1.5", " 5", "5 ", "ten"):
            with self.subTest(bad_credits=credits):
                self.assertNotEqual(self.check_inputs("", credits), 0)

    def test_credit_cap_has_the_same_bounds_in_the_step_and_the_selection(
        self,
    ) -> None:
        """Check inputs and ``prepare.py`` admit one range, the one prepare states."""
        low, high = prepare.MIN_AI_CREDITS, prepare.MAX_AI_CREDITS
        cases = (
            (str(low - 1), False),
            (str(low), True),
            (str(high), True),
            (str(high + 1), False),
            ("999999999999", False),
            ("9" * 40, False),
        )
        for credits, admitted in cases:
            with self.subTest(credits=credits):
                self.assertEqual(self.check_inputs("", credits) == 0, admitted)
                self.assertEqual(selection_admits(credits), admitted)

    def run_agent(self, effort: str, credits: str) -> list[str]:
        """The arguments the agent step passes to a stub copilot."""
        stub = self.root / "bin"
        stub.mkdir()
        log = self.root / "copilot-args"
        (stub / "copilot").write_text(
            f"#!/bin/sh\nfor arg in \"$@\"; do printf '%s\\n' \"$arg\"; done > '{log}'\n",
            encoding="utf-8",
        )
        (stub / "copilot").chmod(0o755)
        (self.root / "artefacts").mkdir()
        (self.root / "artefacts" / "prompt.md").write_text("task\n", encoding="utf-8")
        result = self.run_step(
            "agent",
            "agent",
            {
                "PATH": f"{stub}:{os.defpath}",
                "COPILOT_GITHUB_TOKEN": "github_pat_stub",
                "COPILOT_HOME": str(self.root / "copilot-home"),
                "MODEL": "claude-opus-5.5",
                "REASONING_EFFORT": effort,
                "MAX_AI_CREDITS": credits,
            },
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return log.read_text(encoding="utf-8").splitlines()

    def test_empty_inputs_pass_neither_flag(self) -> None:
        """The defaults leave the session as it was."""
        args = self.run_agent("", "")
        self.assertIn("--model=claude-opus-5.5", args)
        self.assertFalse(
            [a for a in args if a.startswith(("--reasoning-effort", "--max-ai"))]
        )
        self.assertNotIn("", args)

    def test_each_set_input_passes_its_flag(self) -> None:
        """A level and a cap reach the CLI as one argument each."""
        args = self.run_agent("high", "40")
        self.assertIn("--reasoning-effort=high", args)
        self.assertIn("--max-ai-credits=40", args)

    def test_one_input_alone_passes_its_flag_alone(self) -> None:
        """Setting the cap without a level adds the cap and nothing else."""
        args = self.run_agent("", "40")
        self.assertIn("--max-ai-credits=40", args)
        self.assertFalse([a for a in args if a.startswith("--reasoning-effort")])
        self.assertNotIn("", args)


class TuningDescriptionContracts(unittest.TestCase):
    """What each form tells an operator about the cap matches the check."""

    def test_every_cap_description_states_the_bounds_and_the_fan_out(self) -> None:
        """The range comes from ``prepare``; a run spends it once per target."""
        bounds = (str(prepare.MIN_AI_CREDITS), str(prepare.MAX_AI_CREDITS))
        for path, trigger in (
            (REUSABLE, "workflow_call"),
            (CRON, "workflow_dispatch"),
            (TESTING, "workflow_dispatch"),
        ):
            loaded = cast(
                dict[str | bool, Any], yaml.safe_load(path.read_text(encoding="utf-8"))
            )
            inputs = loaded[TRIGGERS][trigger]["inputs"]
            description = squash(str(inputs["max_ai_credits"]["description"]))
            with self.subTest(workflow=path.name):
                for bound in bounds:
                    self.assertIn(bound, description)
                self.assertIn("max_targets", description)


if __name__ == "__main__":
    unittest.main()
