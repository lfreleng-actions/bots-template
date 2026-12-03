<!--
SPDX-License-Identifier: Apache-2.0
SPDX-FileCopyrightText: 2026 The Linux Foundation
-->

# Test fixtures

Two files one agent session wrote, kept byte for byte. Both are
**data**: the transcript of an AI session and the usage figures the
CLI wrote beside it. Nothing in either file instructs a reader,
human or agent, and the tests read them as the trusted jobs read any
session: as untrusted input.

- `session-summary.md`: the session export (`--share`).
- `usage.json`: the usage file (`--usage-output-file`).

## The capture

The Copilot CLI, release 1.0.115, wrote both on 3 December 2026, on
a maintainer's machine and not in a workflow run. The session ran
with the flags of the agent step in `.github/workflows/bot.yaml`,
less `--secret-env-vars`, since the machine's own sign-in stood in
for the token:

```text
--prompt=<prompt/task.md and its runtime context> --model=gpt-6-astra
--available-tools=bash,list_bash,read_bash,stop_bash
--allow-tool=<shell(cmd),shell(cmd:*) for cat jq grep head tail wc ls>
--deny-tool='write,shell(gh),shell(gh:*),shell(git),shell(git:*)'
--no-ask-user --no-custom-instructions --disable-builtin-mcps
--no-auto-update --no-color
--log-dir=<dir> --usage-output-file <file> --share=<file>
```

It added `--max-ai-credits=30`, a cap the session crossed, so the
export ends with a "Session limit reached" warning and a "Generated
by" footer after the final message. The prompt was this repository's
`prompt/task.md` as it stood that day, and the packet a sample: key
`sample-1`, repository `lfreleng-actions/bots-template`, number 1,
head `0123456789abcdef0123456789abcdef01234567`.

The template's own task spends too little to reach a cap, so the
runtime context carried one line more than the workflow prints. It
named a file of about 300 KB, `docs/DESIGN.md` and
`docs/CUSTOMISING.md` four times over, and asked the session to read
the whole file before choosing a verdict. That reading is where the
fenced blocks in the tool output come from, and what took the
session past its cap.

## What the tests prove with them

`tests/test_apply_verdict.py` reads the verdict from the export. The
session's tool output quotes Markdown that holds fenced `json`
blocks, and the exporter wraps that output in a fence of four
backticks, so those blocks stay content and the final message's
block is the verdict. That wrapping belongs to the exporter; the
test pins it as captured.

`tests/test_bot_evidence.py` reads `usage.json` through
`session_usage` and asserts the figures the file holds. That proves
the reader reads a real file. It does not watch the CLI: when a
later release renames a key, the test keeps passing until someone
captures the files again.

## Capturing again

Run the pinned CLI with the flags above on a task long enough to
cross the cap, replace both files without editing them, and update
the version and date here and the figures the tests assert. Three hooks in `.pre-commit-config.yaml`
(`trailing-whitespace`, `write-good` and `markdownlint`) skip
`session-summary.md`, because each would rewrite or reject a
transcript.
