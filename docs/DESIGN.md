<!--
SPDX-License-Identifier: Apache-2.0
SPDX-FileCopyrightText: 2026 The Linux Foundation
-->

# Design: A Template for GitHub Bots

This document describes the pattern every GitHub bot in the
`lfreleng-actions` organisation follows, the trust model behind it,
the pieces the template ships verbatim to each bot, and the pieces a
bot replaces. Anyone changing how the jobs hand data to each
other, in the template or in a bot built from it, starts here.

A **bot** here is a reusable GitHub Actions workflow that scans an
organisation for targets, runs one Copilot CLI agent session per
target, and makes one GitHub write per target. The template is not a
bot: its placeholders select nothing and write nothing, and a run of
it proves the plumbing alone.

## 1. Problem

Three bots exist in the organisation: `github-issues-triage-bot`
labels issues, `github-code-review-bot` approves trivial and low-risk
pull requests, and `github-code-monkey-bot` authors pull requests
from issues and publishes them through bot fork organisations. Each
grew on its own, and each arrived at the same shape: a trusted
job that selects, an untrusted job that runs the agent, a trusted job
that writes, and a report. They also arrived at the same defences in
slightly different forms: evidence passed by artifact ID and digest,
a bounded artifact fetch, a ledger of handled targets, a run-time
check that the App behind the key is the expected one.

Three copies of the same defence drift. A fix in one copy has no
path to the others; a contract test one bot adds stays absent from
the next. The template extracts the shared base so that a fourth
bot starts from the current state of the defences, and so that a
change to a defence lands in one place and propagates.

The organisation ships one agent harness, Copilot CLI. Earlier
drafts carried Claude and Gemini paths that no run exercised; the
organisation removed them rather than leave them untested, and the
template does not reintroduce them.

## 2. The pattern

```text
prepare (trusted)         agent (untrusted, matrix)    apply (trusted, matrix)
  App read token            model PAT, no App            verify evidence
  prior ledger              offline packet               bounded session fetch
  select + cap              Copilot CLI session          offline check
  selection.json            one JSON verdict block       write token, one write
  ID + digests --------->   session artifact --------->  result.json
                                                              |
                                              report (trusted) <--+
                                                report.md/json, ledger
```

The **prepare** job allocates an invocation namespace, validates the
inputs, resolves the assets ref to one commit, runs the pre-flight
gate, mints a read token when a client id is present,
fetches the prior ledger with the job-native token, runs the bot's
selection, and publishes `selection.json`, `matrix.json` and the
merged `ledger.json` as one evidence artifact. The artifact ID and
the SHA-256 digests of `selection.json` and `ledger.json` become job
outputs, which is how every later job knows it reads the bytes the
trusted job wrote.

The **agent** job runs once per matrix entry. It checks the matrix
fields against strict patterns, checks out the pinned assets without
credentials, downloads the evidence by ID and verifies the digests,
installs Copilot CLI from the committed lockfile, projects the
target's entry out of the verified `selection.json` into a packet,
and runs the CLI with shell tools that read. It holds the model
credential and nothing else. Its output is a session artifact: the
share summary ending in a verdict block, the usage file, the prompt
and the CLI logs.

The **apply** job runs once per matrix entry after the agent job
settles, including after a failed entry. It verifies the evidence
again, fetches the session through the bounded extractor, runs the
bot's offline check, and on the live path mints a token for that one
repository and makes the one write. Every path ends in a typed
`result.json`.

The **report** job gathers every result, renders the step summary,
writes `report.json` and `report.md`, and publishes the new ledger.

What a bot changes within this shape: `prepare.py` (what to select
and what the packet holds), the packet step and `prompt/task.md`
(what the agent reads and what the task asks), `apply.py` (how the
bot corroborates a verdict and what the write is), the write mint's
permission, and `report.py` (which columns the report shows).
Everything else is the pattern.

## 3. Trust model

### 3.1 Why tool policy cannot contain the agent

The Copilot CLI invocation allows `cat`, `jq`, `grep`, `head`,
`tail`, `wc` and `ls`, and denies `write`, `gh` and `git`. That
list states intent: the CLI auto-approves what it classifies as a
read, and a prompt-injected target could coax a bypass out of any
shell. `awk`, `sed` and `find` stay out of the allow list for that
reason: each can write or run commands.

Containment comes from what the job lacks. It has no GitHub
credential: `COPILOT_GITHUB_TOKEN` is a fine-grained PAT with Copilot
Requests and no repository grants, and the job-native token carries
`contents: read` alone, with `persist-credentials: false` on every
checkout. No step in the agent job references the App key, the
client id or an App token. Whatever the session does, it cannot
label, approve, push or read a private repository. Its sole product
is text, and the apply job treats that text as hostile input:
bounded on fetch, parsed into a validated shape, cross-checked
against the trusted selection, and then corroborated by the bot's
own checks before the one write.

### 3.2 Evidence by ID and digest

An artifact name is not an integrity boundary: any job in the run
can upload under a name. The prepare job publishes the
artifact ID `upload-artifact` returns and the SHA-256 of each
evidence file as job outputs, and every consumer downloads by
`artifact-ids` and runs `bot_evidence.py verify` against those
digests before reading a byte. The agent, apply and report jobs each
check the provenance values against strict patterns first: a
40-hex `assets_sha`, a numeric artifact ID, 64-hex digests, a
constrained matrix key.

The session artifact runs the other way: it comes from the untrusted
job, so no digest can vouch for it. The apply job fetches it by name
within the run, through `artifact_fetch.py`, which bounds the zip
size, the entry count and each permitted file before writing
anything, and extracts the two named session files and nothing else.

### 3.3 Invocation namespace

The prepare job allocates `run_id-run_attempt-uuid` and every
artifact name carries it, so two invocations of the reusable
workflow in one caller run never read each other's files, and a
rerun's artifacts stay distinct from the first attempt's. The
testing workflow's two parallel plumbing legs prove the property on
every pull request.

### 3.4 What the design trusts the caller with

`assets_repository` and `assets_ref` choose the prompt and scripts.
The prepare job resolves the ref to a commit once and every later job
checks out that SHA, so a moving branch cannot swap code between
jobs. Callers run reviewed assets with secrets or none at all: the
testing workflow's pull request legs check out the pull request's
own head as assets and pass no secret for this reason.

`harden_runner_allowlist` names the organisation allow-list coordinate
for `harden-runner-block-action`; the bundled callers pin it to a
commit. `github_app_client_id` and the two secrets reach trusted
jobs alone, by construction of the reusable workflow.

### 3.5 What the design does not trust the caller with

The `owner` of every token mint is `inputs.org`, and the
`repositories` of the one write mint is a single matrix repository
name recorded by the trusted prepare job. No mint takes its owner or
scope from an issue, a pull request, agent output or a config file.
The contract tests pin both, and the pre-flight gate re-runs those
tests before any mint.

## 4. The pre-flight gate

The contract tests in `tests/test_workflow.py` run when a pull
request changes the workflow. A scheduled run executes whatever is on
the default branch, and nothing in that path re-checks the boundary
before the first App token mint: a drift merged through any route
the tests do not cover, a wrong secret wired to the right name, or a
broader App's key in this workflow would all run. The gate closes
that: `scripts/preflight.py` runs from the pinned assets checkout,
before any `create-github-app-token` step, and fails the run closed.

<!-- markdownlint-disable MD013 -->

| Stage                | Check                                                                                            | Drift it refuses                                                                                                                                                                                              |
| -------------------- | ------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Before the read mint | Re-run `tests/test_workflow.py` against the checked-out workflow files                           | An App key or mint in the agent job, an unpinned action, a write mint no longer gated on `!dry_run` and the check outcome, a download by name where the design demands an ID, `persist-credentials` turned on |
| Before the read mint | `zizmor --persona auditor` on the checked-out workflows: zero findings                           | Expression injection, `pull_request_target`, cache poisoning, anything the contract tests do not name                                                                                                         |
| Before the read mint | `config/bot.json` is a small object naming one lower-case slug                                   | A config edit that points identity checks at a different App                                                                                                                                                  |
| Before the read mint | Credential shapes: client id pattern, PEM markers and plausible key length, `github_pat_` prefix | The wrong secret under the right name; values are never printed                                                                                                                                               |
| Before the read mint | `GET /app` with a one-minute JWT: the record's slug equals `config/bot.json`                     | Another App's private key wired into this workflow, before any token exists                                                                                                                                   |
| Before the read mint | The same record: the App holds nothing beyond `allowed_permissions`, by name and by level        | A grant nobody listed, or a level raised from read to write, on an App that holds it on every installation at once                                                                                            |
| Before the read mint | Block mode has a commit-pinned allow-list coordinate and a loaded list                           | An allow-list absent without an error, or pinned to a moving branch                                                                                                                                           |
| Before the read mint | A live run's `assets_sha` equals `job.workflow_sha`                                              | A reviewed workflow executing unreviewed scripts through `assets_ref`                                                                                                                                         |
| After the read mint  | The `app-slug` the mint returns equals `config/bot.json`                                         | Another App's private key wired into this workflow                                                                                                                                                            |
| After the read mint  | `GET /repos/{this}` with the token shows no `push`, `maintain` or `admin`                        | A read mint that obtained more than it asked for                                                                                                                                                              |
| Before the write     | The write mint's `app-slug` equals `config/bot.json`                                             | The same, on the one token that can write                                                                                                                                                                     |

<!-- markdownlint-enable MD013 -->

The gate costs about half a minute per run: a `uv` setup, a
uv-managed Python from `releases.astral.sh` (pinned and hash-checked
by uv) that every later uv call takes by absolute path, so nothing in
the job's environment can choose the interpreter, and a `zizmor`
install from PyPI; the allow-list already carries both hosts.
Most of what it checks is a file already on the runner or a value
the workflow already holds. The App's own record is neither, and
reading it widens what the gate trusts in two ways. The gate hands
the App's private key to `/usr/bin/openssl`, named by path rather
than found on `PATH`, to sign a JWT that lapses after a minute. It
then makes its first network call, to `api.github.com`, the host the
mint that follows also calls. The `python3` that runs the step still
comes from `PATH`, as it does for the `config` command. A run the
gate fails is a run that must not proceed, and the error annotation
names the check without quoting a credential it read.

The gate is not where policy lives. It verifies that the workflow
still has the shape the design and tests describe; the design and
tests remain the place to change that shape. `preflight.py` knows
the shape every bot shares and nothing of what any one bot does; a
bot that needs a further check adds a command rather than editing
the ones that exist (see [Customising](CUSTOMISING.md)).

## 5. Credentials

### 5.1 One App per bot, under template names

Each bot runs as its own GitHub App. The organisation recorded the
lesson the hard way: the first live approval by the review bot used
the issues triage App with its permissions widened, and an identity
that approves pull requests must never be one that also labels
issues or pushes code. A permission added for one pipeline widens
the other, and the ruleset exception one bot needs must stay as
narrow as that bot. Never widen one bot's App for another; create a
new App.

The slug lives in `config/bot.json`, a small object with `app_slug`
and an optional `description`; the pre-flight gate refuses a key or
a token that belongs to any other App: once before the read mint,
from the App's own record, then after the read mint and before the
write, from the slug each mint returns.

The same file may carry `allowed_permissions`, an object that maps
each GitHub App permission the App may hold to the highest level it
may hold it at: `read`, `write` or `admin`. An App holds its
permissions on every installation at once, and a grant reaches every
repository the App can see until someone removes it in the App's
settings. Before the read mint the gate reads the App's own record
and fails the run while the App holds a permission the object does
not list, or holds one above its listed level, naming each. A list
of what the App may hold catches what a list of what it must not
hold cannot: a grant nobody thought to name, a grant GitHub adds
later, and `contents: read` becoming `write`. A listed permission
the App does not hold is no fault. An empty object allows nothing;
without the key the gate leaves the App's grants unchecked and says
as much in the log.

The same read compares the record's `slug` with `app_slug`, which
catches a key that belongs to another App before the first mint
rather than after it.

The template lists `contents: read` and `metadata: read`, which is
what its two mints request. A contract test fails any mint that
requests a permission the list lacks, or a level above the listed
one, and the gate re-runs that test. A bot that adds a
`permission-*` grant to a mint adds the same permission and level
to the list.

The calling workflow names the credentials by role, never by App or
repository: `vars.BOT_APP_CLIENT_ID` and `secrets.BOT_APP_PRIVATE_KEY`.
Every bot repository uses the same two names, so the callers are
identical and the App behind a name can change without a code
change. The reusable workflow receives them as the input
`github_app_client_id` and the secret `github_app_private_key`.

### 5.2 Two mints, least privilege

The App key appears in the prepare and apply jobs as an input to
`create-github-app-token` and nowhere else.

- **Prepare** mints `contents: read` and `metadata: read`, scoped to
  the named repositories when any and organisation-wide for a scan.
  A bot adds the read grants its selection needs here and nothing
  else; the gate then probes the token and refuses one that can push,
  maintain or administer.
- **Apply** mints for `matrix.repo_name` alone, on the live path,
  after the offline check printed `approvable=true`. The template
  grants `metadata: read`, which can write nothing; a bot replaces
  that line with the single write permission its action needs, for
  example `permission-issues: 'write'` or
  `permission-pull-requests: 'write'`.

An empty client id limits a run to dry-run: the prepare job fails a
live run without one before anything else happens, and a dry run
falls back to the job-native token for its reads.

The ledger lives in the bot repository's own artifacts, so the
prepare job reads it with the job-native token under
`actions: read`; the App has no grant there and needs none.

### 5.3 The model credential

The organisation secret `COPILOT_CLI_TOKEN` holds a personal
fine-grained PAT with Copilot Requests and no repository grants; the
reusable workflow receives it as `copilot_token`. The agent job
holds this credential and no other. The agent step checks the
`github_pat_` prefix before launching the CLI, which rejects native
and classic tokens and nothing more; the setup guide's provisioning
procedure keeps extra grants out. The token's owner is the rotation
owner; an expired token fails every session at start, visible in the
report as rows whose reason names a missing session.

### 5.4 Models

The default model is `claude-opus-5.5`. The cron caller's dispatch
form offers Claude Opus 5.5, Claude Fable 5.2, Claude Sonnet 5.5 and
GPT-6 Astra as display names and maps each to the identifier the CLI
accepts.

`config/models.json` is the one list of those models: each entry's
display name and identifier, in the order a form offers them.
`tests/test_models.py` holds every workflow in the repository to it:
a `model` choice offers every listed name, in that order and no
other, and defaults to one of them; a reusable workflow's `model`
default is a listed identifier; every `case` on `$MODEL` names each
listed model on a live arm; and every `case` statement mapping a name
to an identifier, or an identifier back to a name, maps the listed
pairs and no others. The test reads whole statements as the shell
runs them, so a commented-out arm counts as missing. Section 7's
rule covers both files, so every bot offers the same models; a bot
chooses its own default from the list. A model change lands here
first, then propagates.

The selection records the model, and `usage.json` supplies
the session's spend and token usage by model. `apply` reads it
through `bot_evidence.session_usage` into `check.json` and
`result.json`, and the report sums it by model, so the organisation
can compare what each model consumes after the session artifact
expires. Beside those totals the report names the model, the
reasoning effort and the AI credit cap the run requested (section
15.7).

## 6. The Copilot CLI harness

The agent job installs the CLI with `npm ci` from the committed
`tools/copilot-cli/package-lock.json`, copied out of the verified
assets checkout into `$RUNNER_TEMP`, with `--ignore-scripts`. The
lockfile pins the whole dependency tree by integrity hash; bumping
the CLI means regenerating the lockfile in a reviewed pull request.

The invocation:

- `--available-tools=bash,list_bash,read_bash,stop_bash` and an
  `--allow-tool` list of `cat`, `jq`, `grep`, `head`, `tail`, `wc`
  and `ls`; `--deny-tool` for `write`, `gh` and `git`. Section 3.1
  explains why this states intent rather than enforcing it.
- `--secret-env-vars=COPILOT_GITHUB_TOKEN`, so the CLI redacts the
  credential from its own output.
- `--no-ask-user --no-custom-instructions --disable-builtin-mcps
  --no-auto-update --no-color`: no interaction, no instructions from
  the runner's home, no MCP servers, no self-update at run time.
- `--share=artefacts/session-summary.md`: the session summary whose
  final fenced block, which must be `json`, is the verdict.
- `--usage-output-file artefacts/usage.json` and
  `--log-dir=artefacts/copilot-logs`.
- `--reasoning-effort=<level>` and `--max-ai-credits=<credits>`,
  each when its input holds a value. Both inputs default to empty,
  which passes neither flag and leaves the session at the model's
  default effort with no credit cap. The prepare job refuses any
  value but empty or a level the CLI lists, and empty or a whole
  number from 30 to 100000, before any token mint; the values reach
  the session through `env:`, never an expression in `run:`. The
  level check knows the CLI's list and nothing of the model: which
  levels each model accepts remains unverified, and a model can
  still refuse an accepted level, in each session. The cap's lower
  bound comes from the CLI, which refuses less at start with
  `Invalid value for --max-ai-credits: "1". Use at least 30 AI credits.`,
  exits 1 and writes neither a session summary nor a usage file.
  The upper bound comes from scale: no session of the longest
  runtime the workflow allows comes near 100000, and a larger
  number is not a cap. The cap applies to each session. A run fans
  out to `max_targets` sessions and can spend `max_targets` times
  the cap, and `max_targets: 0` lifts that ceiling too. The rest of
  this item records what a session did at a cap of 30 under the
  agent step's flags, observed with `@github/copilot` 1.0.115 on
  3 December 2026. One AI credit is 1,000,000,000 of `totalNanoAiu`
  in `usage.json`: 6,816,380,000 nano AIU showed as 6.82 credits.
  Near the cap the CLI tells the session its spend and what comes
  next ("Session limits: 27.86/30 AI credits used. If this session
  continues, the next model call is final", with tools off for that
  call), then allows one final model call without tools. That call
  overshot the cap: the session ended at 36.31 of 30. The CLI then
  exits 0 and writes both files: `session-summary.md` ends with a
  "Session limit reached" warning after the final message, and
  `usage.json` still reports `aiCreditsStatus` as `complete`. The
  apply job reads a capped session's verdict as it reads any other,
  including one the session wrote on that final call, without
  tools. The template does not detect a capped session. A bot whose
  write must not rest on one compares the session's usage with the
  cap that `selection.json` records (§15.1).
- `COPILOT_HOME` under `$RUNNER_TEMP`, deleted afterwards along with
  the CLI's spilled tool-output files in the temp directory. That
  cleanup is hygiene on a single-use VM, not secure erasure, and it
  runs with `continue-on-error` so it can never gate the apply job.

The session has `timeout-minutes` from `max_runtime_minutes`, and
the job fifteen minutes more for toolchain setup and upload. The
session artifact uploads with `overwrite: true` under one name per
target, so a rerun of a matrix entry replaces its own earlier session
rather than colliding with it.

The agent job runs `harden-runner` in **audit** mode whatever the
caller's `harden_runner_egress`: the model backend, `api.githubcopilot.com`,
is not in the organisation allow-list, and the job holds nothing a
block could protect beyond the model credential. The trusted jobs
run in block mode (section 9).

No other harness ships. Claude and Gemini paths existed in earlier
drafts of the bots, untested by any run; the organisation removed
them, and a bot that wants another harness adds it with the same
discipline, a lockfile pin and contract tests, rather than
resurrecting the removed code.

## 7. Shared modules

Six modules are the template's contribution to every bot. Each bot
carries them verbatim; a defect or an improvement lands here first
and propagates. A bot never patches its own copy alone.

### 7.1 `bot_github.py`

GitHub reads and writes through the `gh` CLI, kept apart from any
policy so the rules in a bot's scripts stay readable.

Public functions: `api_object`, `api_list` (paginated), `api_write`,
`graphql`, `run_gh`, `write_with_recovery`, `is_transient`,
`is_absent`, `parse_status`, `require_str`, `require_int`,
`require_sha` and `safe_message`. `GitHubError` carries the HTTP
status its caller passes or, failing that, the one `parse_status`
finds at the end of a line of `gh`'s stderr, in either form `gh`
prints it: `(HTTP 404)` after a JSON message, or `gh: HTTP 403` alone
for any other reply. Reads retry three times on a transient failure
with a two-second delay. `is_transient` decides: an HTTP status
settles it on its own, transient for `500`-`504` and for nothing
else, since GitHub's reply text reaches the message and a `422` that
mentions a timeout is still a `422`. When the failure carries no
status, the wordings in `TRANSIENT_WORDINGS` count, matched as whole
words: gh's own timeout, an error reply whose body gh could not read
(`unexpected end of JSON input`, which drops the status gh would
otherwise print), a connection the server closed (`EOF`), a transport
timeout, and GitHub's internal error on GraphQL, which arrives as a
`200` with one message. A wrong host, a refused port and gh's usage
errors stay fatal: they repeat.
Every call has a sixty-second timeout and pins `API_VERSION`.
`REPO_RE` and `SHA_RE` are the patterns the other modules share.

Writes run once. A transient failure on a write is ambiguous: GitHub
may have applied it and lost the reply, or may still be applying it,
and repeating it could apply it twice, so `run_gh` never repeats one.
A caller that can tell whether its write took effect makes it
recoverable instead, with `write_with_recovery(write, landed,
repeat_safe=...)`. After a transient failure the helper calls
`landed`, which reads back the resource the write would have changed
and returns the write's result if it took effect, or `None` if it has
not. A landed write returns that result. A `landed` that fails never
counts as "not landed": the write fails with both errors and keeps
the write's own status. A first attempt that fails without a
transient error raises at once. When a retry fails that way, the
helper looks again and never resends it: a timed-out earlier copy can
land during the wait, and a compare-and-swap then refuses the retry
because of it, so the refusal may hide a write that took effect. The helper reports
each retry and recovery on stderr.

What happens when `landed` finds nothing depends on `repeat_safe`,
which every caller must state. "Not landed yet" is not "will not
land": a timed-out request can still finish after the look.

- **Repeat-safe** writes are those a late first copy cannot combine
  with a second: a compare-and-swap such as `createCommitOnBranch`,
  whose `expectedHeadOid` makes the second commit fail if the first
  arrives, or an idempotent call such as a fork sync. The helper tries
  one again after 2, 6 and then 18 seconds, four tries in all, spaced
  to ride out an incident rather than a blip, and checks the last
  failure too. Its `landed` must still recognise this write's own
  effect: for a commit, a branch head that names a child of the
  expected commit with this commit's tree and message, not any change.
- **Other** writes, those a read-back can find by nothing but a marker
  unique to the run, such as a review or comment body, are not
  repeat-safe: the marker
  proves a write landed when present, but its absence does not prove
  the request is over. With `repeat_safe=False` the helper looks once,
  returns a write that landed, and otherwise fails without writing
  again. That still recovers the common case, a write that landed
  and lost its reply, without risking a duplicate.

A write with no read-back at all stays single-shot.

A bot's `prepare.py` and `apply.py` import it for every GitHub call.
Nothing here decides whether the bot may act; callers decide that
first.

### 7.2 `bot_evidence.py`

Three parts: the `verify` command the workflow runs in every
consumer job, the cap table for what an untrusted session may hand
to a trusted job, and the reader for the session's usage.

`verify --directory DIR --expect NAME=SHA256 [--expect ...]` checks
the exact bytes of each named file against the digest the trusted
producer published as a job output, never against a value found in
the downloaded artifact, reading each file as a regular file under
`MAX_EVIDENCE_BYTES` (16 MiB). `SESSION_FILES` names
`session-summary.md` (required, 8 MiB) and `usage.json` (optional,
1 MiB); `artifact_fetch` enforces those caps while extracting.
`read_regular` is the bounded reader the placeholders use for every
file they open.

A bot that needs more from its sessions extends `SESSION_FILES`;
the trusted jobs read nothing else from a session.

`session_usage` takes the parsed `usage.json`, as the pinned Copilot
CLI writes it, and returns three fields: `premium_requests` from
`totalPremiumRequestCost`, `agent_seconds` from `totalApiDurationMs`
in whole seconds, rounded down, and `usage`: the session's
`nano_aiu` and `last_call_input_tokens`, and for each model its
`requests`, `premium_requests`, `input_tokens` (cache reads and
writes included), `cache_read_tokens`, `cache_write_tokens`,
`output_tokens`, `reasoning_tokens` and `nano_aiu`. `agent_seconds`
keeps the name the review bot gave it. It measures the time spent in
model API calls, not how long the session ran: a ten-minute session
can report under a minute, and the report labels it API seconds.

The file comes from the agent job, so every figure passes one check,
`bounded_number`: a number that is not a boolean, from 0 to
`MAX_FIGURE`, which is 2**53, the range in which a float counts
every integer. A count must be whole as well: the reader stores it
as an integer and leaves out one with a fraction, where rounding
would invent a figure. It keeps a model whose name matches
`^[a-z0-9.-]+$` within 100 characters and that carries at least one
figure: at most eight, sorted by name. When a session used more,
`models_dropped` counts the rest, so a reader knows the record
understates. It leaves out a field that fails, and nothing raises.
With no file, or one that is not a JSON object, all three fields are
null; `usage` is null too when the file holds none of its figures.

`usage_totals` and `spend_totals` sum result files by model and for
the run, checking each figure again, since a result file is a claim
too, and never carrying a total past the bound. `spend_totals` gives
none for a figure no result carries, because a figure nobody
recorded is not a zero. `recorded_usage` says whether a result
carries any accepted figure, and `dropped_models` sums the models
the records left out. The module holds field names and figures and
no presentation: `USAGE_COUNTS` names a model's integer figures, and
a report lists its own columns and headings.

One reader in the shared module keeps the record the same in every
bot, and gives one place to change when the CLI changes the file. A
test reads a captured `usage.json` through it (`tests/fixtures`).
That proves the reader against one real file; a key a later CLI
renames shows when someone captures the file again, and not before.

### 7.3 `artifact_fetch.py`

Fetches an artifact without letting it expand unbounded.
`download-artifact` extracts an archive before anything can check
its size, so a small, highly compressible upload could fill the
runner's disk. This fetch finds the artifact through the API,
refuses one whose zip exceeds the sum of the permitted file caps
plus 1 MiB of overhead, streams the zip to disk under that limit,
inspects the zip directory (at most 64 entries), and extracts the
permitted files alone, each read with a hard stop so a zip that lies
about sizes cannot expand past its cap.

The download retries a failure that `gh` reports without an HTTP
status, meaning no reply arrived, and a `500`, `502`, `503` or `504`,
with the read backoff of section 7.1: a runner can lose DNS for a
second while harden-runner restarts its resolver. Any other status or
a refusal ends it at once. One five-minute deadline spans every
attempt, and a backoff that would reach it ends the download instead.
The error names the attempt and the status but never quotes `gh`,
whose message for a failed redirect carries the signed storage URL.

Two profiles: `session` applies `SESSION_FILES` to an agent session
from the current run, and `ledger` applies `LEDGER_FILES` to a prior
run's ledger. Exit status 0 means accepted, with `artifact_id=<id>`
on stdout; 3 means no such artifact; 4 means refused. The apply job
turns 3 and 4 into a typed failure reason for the target rather than
a job failure.

### 7.4 `preflight.py`

The run-time checks of section 4, as five commands: `workflow`
(contract tests and zizmor from the pinned checkout), `config`
(`config/bot.json`, credential shapes, egress coordinate, live
assets skew), `app-permissions` (the App's own record against
`app_slug` and `allowed_permissions`), `identity` (the minted slug)
and `token` (a read token cannot push). Each prints one line per
check and nothing else; no credential a check read is ever echoed.
The workflow calls them under the template's credential names,
which the contract tests pin.

`app-permissions` reads the App's own record through `bot_app.py`
(§7.6). A failed read, a record whose `slug` is not the configured
one, or a record without `permissions` fails the run. So does a
permission the App holds that `allowed_permissions` does not list,
or holds above its listed level; the message names each as
`name: held`, with the allowed level where the list has one. A
configuration without the key makes no request and needs no
credential. The command runs straight after `config` in the same
job, and prints one line of its own rather than repeating that
command's.

### 7.5 `ledger.py`

The run-to-run memory (section 8). `fetch --repository OWNER/REPO
--output FILE [--artifact-name NAME] [--limit N]` merges the newest
five published ledgers, through `artifact_fetch` under the `ledger`
profile, and writes an empty ledger when no run has published.
`load_ledger`, `merge`, `already_assessed` and `record` are the
functions a bot's `prepare.py` and `report.py` call. `RECORDED_VERDICTS`
is the one constant a bot edits.

### 7.6 `bot_app.py`

Authentication as the App itself rather than as one installation,
which the App's own record (`GET /app`) requires. `app_record` takes
the client id and the private key and returns that record: a bounded
JSON object carrying the App's `slug` and the permissions it holds on
every installation. The caller checks the fields it reads.

The module signs a JWT with RS256 through `/usr/bin/openssl`, a
fixed path and never a `PATH` lookup, since that binary receives the
key. The key goes in on standard input, and never reaches a file or
a command line. The module reads the key as the token action does,
so the gate never refuses a key the mint would take: it trims
surrounding whitespace, then restores the newlines of a key stored
on one line with each written as `\n`.
The module backdates the JWT by 60 seconds for clock
drift, and the JWT lapses a minute after the module makes it.

The request goes through the standard library rather than `gh`,
which would need the JWT as a command-line argument to send it under
the `Bearer` scheme. The module refuses every redirect, because
`urllib` would re-send the `Authorization` header to wherever a 3xx
pointed: a 3xx fails the read instead. It closes a refused response
before reporting it.

The module tries a transient failure once more after
`RETRY_DELAY_SECONDS`: a status in `bot_github.TRANSIENT`, a timeout
or a connection that gave no usable reply. It signs a JWT for that
attempt, since the JWT and the request's timeout both last a minute
and a retry after a timeout could not reuse the first one. It never
retries a redirect, a 4xx or a reply that cannot be a record. Every
failure raises `AppError`, an `openssl` that hangs or cannot start
included, and its message names neither the key, the JWT nor
anything `openssl` printed.

## 8. The ledger

Every run's report job uploads `ledger.json` as the `bot-ledger`
artifact: the entries it inherited plus one for every target this
run reached a recorded verdict on. The next run's prepare job merges
the newest five of those artifacts and skips any target already
handled at the same head, so an unchanged target costs one agent
session rather than one every schedule tick. An unreadable ledger
artifact produces a warning and drops out of the merge; the cost is
re-assessment of the targets it covered.

An entry names a target as `repository`, `number` and `head_sha`,
with `verdict`, `dry_run`, `run_id`, `assessed_at` and an optional
`tier`. A bot whose targets are issues rather than pull requests uses
the issue's number and the branch head it looked at. The recorded
verdicts are `done`, `would-do` and `needs-human`; a skip or a
failure is not recorded, so the next run looks at that target again.

Dry runs record their verdicts too, so a rollout in dry-run does not
repeat the same work every run, but a live run ignores dry-run
entries: the first live run after the flip must still act on what
dry runs reported. `already_assessed` encodes the asymmetry: a
live entry always counts; a dry-run entry counts for another dry run
alone. `merge` keeps the newest entry of each mode for a head, so a
dry run after a live one never erases the live assessment that a
later live run relies on.

The placeholder `prepare.py` requires the ledger file to exist and
passes it through; a bot's selection calls `already_assessed` on each
candidate.

## 9. Egress

The trusted jobs run `harden-runner` in the mode `harden_runner_egress`
names, `block` by default, with the allow-list that
`lfreleng-actions/harden-runner-block-action` loads from the
coordinate in `harden_runner_allowlist`. The bundled callers pin that
coordinate to a commit (`@<40 hex>`), and the pre-flight gate refuses
block mode with an unpinned coordinate or an empty loaded list. The
prepare job prints the allow-list summary to the step summary; the
apply and report jobs load it without a summary.

A caller whose jobs need endpoints outside the organisation list
adds them without replacing it. `harden_runner_supplemental_allowlist`
names a second list in the same coordinate grammar, merged with the
baseline; naming one makes it required, so a missing list fails at
the loader rather than at the first blocked connection.
`harden_runner_supplemental_unpinned` lets that list omit its `@ref`
and follow its default branch, which the action permits for a list
in the caller's own organisation and refuses otherwise.
`harden_runner_extra_endpoints`
takes `host[:port]` tokens inline, for a short-lived fix while a list
change goes through review. Every loader step forwards all three,
empty or not, so every job sees the same list.

The agent job always audits (section 6). A bot that needs the agent
to reach a further endpoint changes nothing here; a bot that needs a
trusted job to reach one adds it to the organisation allow-list
through that repository's own review.

## 10. Inputs and callers

### 10.1 Reusable workflow (`bot.yaml`)

<!-- markdownlint-disable MD013 -->

| Input                                  | Type    | Default                          | Meaning                                                                |
| -------------------------------------- | ------- | -------------------------------- | ---------------------------------------------------------------------- |
| `org`                                  | string  | required                         | Target owner; live runs require an organisation App                    |
| `dry_run`                              | boolean | `true`                           | Run the agent and the checks; write nothing                            |
| `model`                                | string  | `claude-opus-5.5`                | Copilot CLI model identifier, lower-case                               |
| `reasoning_effort`                     | string  | `''`                             | CLI reasoning effort per session; empty keeps the model's default      |
| `max_ai_credits`                       | string  | `''`                             | AI credits per session at most, 30 to 100000; empty sets no cap        |
| `repositories`                         | string  | `''`                             | Repositories to scan; commas and/or spaces; empty scans the owner      |
| `exclude_repos`                        | string  | `''`                             | Repositories to skip; commas and/or spaces; overrides the bundled list |
| `max_targets`                          | string  | `'20'`                           | Targets to hand to the agent at most; `0` lifts the cap                |
| `max_concurrent_agents`                | string  | `'5'`                            | Agent sessions running at once, 1-30                                   |
| `max_runtime_minutes`                  | string  | `'20'`                           | Wall-clock budget for each session, 1-120                              |
| `skip_agent`                           | boolean | `false`                          | Plumbing test: prepare and report without sessions                     |
| `harden_runner_egress`                 | string  | `block`                          | `harden-runner` egress for trusted jobs: `audit` or `block`            |
| `harden_runner_allowlist`              | string  | `''`                             | `harden-runner-block-action` config coordinate                         |
| `harden_runner_supplemental_allowlist` | string  | `''`                             | Second allow-list merged with the baseline; same coordinate grammar    |
| `harden_runner_supplemental_unpinned`  | boolean | `false`                          | Let the supplemental list omit `@ref`; same-organisation lists alone   |
| `harden_runner_extra_endpoints`        | string  | `''`                             | Inline `host[:port]` tokens merged into the allow-list                 |
| `github_app_client_id`                 | string  | `''`                             | GitHub App client id; empty limits runs to dry-run                     |
| `assets_repository`                    | string  | `lfreleng-actions/bots-template` | Trusted repository providing the prompt and scripts                    |
| `assets_ref`                           | string  | `''`                             | Commit, tag or branch of the assets; empty resolves the caller's SHA   |

<!-- markdownlint-enable MD013 -->

<!-- markdownlint-disable MD013 -->

| Secret                   | Meaning                                                                   |
| ------------------------ | ------------------------------------------------------------------------- |
| `copilot_token`          | Fine-grained PAT with Copilot Requests; the one credential the agent gets |
| `github_app_private_key` | GitHub App private key, used in trusted jobs alone                        |

<!-- markdownlint-enable MD013 -->

The prepare job validates every numeric input against its range,
the model against `^[a-z0-9.-]+$`, `reasoning_effort` against the
CLI's levels and `max_ai_credits` as a whole number from 30 to
100000, each allowed empty, before anything else runs. `prepare.py`
checks both again and holds the levels and the bounds as constants;
the tests read those constants and hold the step's `case` arm and
its bounds to them. The `repositories` and
`exclude_repos` lists go to
[`list-splitter-action`](https://github.com/lfreleng-actions/list-splitter-action),
which splits each on commas and whitespace, drops repeats without
regard to case, and refuses anything but a bare repository name of
`org`, reporting every bad name before the run fails. It works
offline and takes no token, and both splits run before the read
mint; the mint's scope and the selection's lists come from its
outputs, never the raw inputs. A bot that adds an input declares it
here, forwards it in the callers and adds it to `InputContracts` in
the tests (see [Customising](CUSTOMISING.md)).

### 10.2 Scheduled caller (`bot-cron.yaml`)

Dispatch inputs `dry_run`, `model` (a display-name choice the
`options` job maps to an identifier), `reasoning_effort`,
`max_ai_credits`, `repositories` and `max_targets`. A scheduled run
has no form, and takes the two tuning values from the repository
variables `BOT_REASONING_EFFORT` and `BOT_MAX_AI_CREDITS`: the
caller forwards the dispatch value, else the variable, else empty,
and the reusable workflow checks whichever arrives. The cap is per
session, so a scheduled run can spend `max_targets` times
`BOT_MAX_AI_CREDITS`. The `schedule:` block ships
commented out, with a weekday 07:00 UTC example; a workflow needs
one live trigger and the dispatch form is it until the bot earns a
schedule. Scheduled runs stay dry-run until the rollout clears them;
a manual dispatch takes the operator's choice. The caller passes
`org` as `github.repository_owner`, so a fork's scheduled runs stay
inside the fork, and pins `assets_repository` and `assets_ref` to
its own commit. Disabling the workflow in the Actions UI is the kill
switch.

### 10.3 Testing caller (`testing.yaml`)

Pull request runs are secretless by design. A same-repository pull
request can change the reusable workflow and the scripts, so a check
that held a model credential would hand it to the code under review.
PR runs set `skip_agent: true` and pass no secret, proving
the plumbing from the pull request head: the ledger fetch, the
selection, the evidence upload and the report. Two legs run in
parallel to prove invocation namespaces never collide. They run in
block mode with the organisation allow-list, as the scheduled caller
does, so a pull request also proves the trusted jobs' egress.

The full agent session, dry-run with read access alone, runs from
`workflow_dispatch` instead: a maintainer triggers it against a
chosen ref with `repositories`, `max_targets`, `reasoning_effort` and
`max_ai_credits`, and it holds the model credential alone. It takes
the two tuning values from its form and never from the repository
variables. The secretless legs take neither tuning input. The same
workflow runs the offline suite
under `uv run --locked` and builds the documentation with
`mkdocs build --strict`.

### 10.4 Concurrency

Live runs hold one lock per caller repository and owner across the
whole pipeline. Dry runs write nothing, so they lock within their own
caller run and never cancel or wait on a live run. The cron caller
serialises its live runs on one group; a dry dispatch takes a group
of its own. The testing caller supersedes a pull request's older run
on a new push and gives each manual dispatch its own group.

## 11. Artefacts and retention

<!-- markdownlint-disable MD013 -->

| Artifact                            | Producer | Content                                                                | Retention |
| ----------------------------------- | -------- | ---------------------------------------------------------------------- | --------- |
| `bot-evidence-<ns>`                 | prepare  | `selection.json`, `matrix.json`, `ledger.json`, `selection-summary.md` | 7 days    |
| `bot-session-<ns>-<key>`            | agent    | `session-summary.md`, `usage.json`, `prompt.md`, `copilot-logs/`       | 7 days    |
| `bot-result-<ns>-<key>-<attempt>`   | apply    | `check.json`, `check-summary.md`, `result.json`                        | 90 days   |
| `bot-report-<ns>-<attempt>`         | report   | `report.md`, `report.json`                                             | 90 days   |
| `bot-ledger`                        | report   | `ledger.json`                                                          | 90 days   |

<!-- markdownlint-enable MD013 -->

`<ns>` is the prepare job's namespace, `run-attempt-uuid`, and
`<key>` the target key. Trusted evidence downloads use the
producer's artifact ID and verify the digests; the session download
uses the name within the run and the bounded extractor; the report
job gathers results by name pattern within the namespace. Result and
report names append the run attempt so a rerun avoids immutable-name
conflicts while producer artifacts survive. The ledger's fixed name
is unique within a run, which is all the upload requires; the next
prepare job fetches the newest five by that name.

A bot renames the `bot-` prefix after itself in every name and in
the `--artifact-name` the ledger fetch passes.

## 12. Publishing from bot fork organisations

A bot whose write is code, a branch and a pull request rather than a
label or a review, follows one further rule: an AI agent never pushes
a branch to a target repository and never opens a pull request from
one. A branch in the target is a same-repository branch, and GitHub
runs the target's `pull_request` workflows for it as trusted code,
with the repository's secrets and a token that can write, before any
maintainer has read the change.

The bot forks the target into the bot organisation for that project,
pushes there, and opens the pull request from the fork. The target's
workflows then run the change as an outside contribution: no
secrets, a token that cannot write, and the organisation's approval
gate before any workflow runs.

<!-- markdownlint-disable MD013 -->

| Target organisation                                   | Fork organisation                 |
| ----------------------------------------------------- | --------------------------------- |
| `onap`                                                | `lfreleng-bot-forks-onap`         |
| `opendaylight`                                        | `lfreleng-bot-forks-opendaylight` |
| `o-ran-sc`                                            | `lfreleng-bot-forks-oransc`       |
| every other organisation, `lfreleng-actions` included | `lfreleng-bot-forks`              |

<!-- markdownlint-enable MD013 -->

The mapping is explicit: `o-ran-sc` maps to `oransc`, and nothing
derives a fork organisation from a target name. The fork
organisations hold bot forks and nothing else, have Actions switched
off, and grant access to the bot App installation alone. A bot that
cannot reach the right fork organisation stops and says so; it does
not fall back to a branch in the target. `github-code-monkey-bot`
is the reference implementation; its `docs/ORG-AGENTS-GUIDANCE.md`
is the organisation's statement of the rule.

## 13. Contract tests and what they pin

`tests/test_workflow.py` parses the three workflow files and pins
the facts the design relies on, so a workflow edit that moves a
credential or a gate fails a test rather than merging unnoticed. The
pre-flight gate re-runs the same tests at run time from the pinned
assets.

<!-- markdownlint-disable MD013 -->

| Group           | What it pins                                                                                                                                                                                                                                                                                                                               |
| --------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Top level       | Default `permissions: {}`; concurrency separates dry runs from live runs; every action pinned to a commit; every checkout drops credentials; `harden-runner` leads every job                                                                                                                                                               |
| Prepare         | Live runs require the App; the read token holds no write; the gate runs after pinning and before the read mint under the template credential names; zizmor at a fixed version; the ledger comes from the native token before selection; `skip_agent` and an empty selection stop the sessions; the full provenance set reaches the outputs |
| Mint provenance | Every mint's `owner` is the trusted `org` input; the write mint's scope is one recorded repository; no mint requests a permission, or a level, beyond `allowed_permissions`                                                                                                                                                                |
| Agent           | No App key; read permissions alone; budget and fan-out come from prepare; evidence arrives by ID and passes verification before use; the prompt comes from the pinned assets; the CLI invocation carries the allow and deny lists; the session artifact name stays stable per key; cleanup never gates apply                               |
| Apply           | Runs for every entry after the agent; evidence passes verification before the session fetch; the write mint runs on the live path alone; every entry uploads a typed result                                                                                                                                                                |
| Report          | Gathers namespaced results; the ledger artifact has a fixed name and long retention                                                                                                                                                                                                                                                        |
| Inputs          | The declared inputs, secrets and defaults                                                                                                                                                                                                                                                                                                  |
| List inputs     | The splitter reads each list as bare repository names of `org`, offline and without a token, before the read mint; the mint's scope and the selection's lists come from its outputs, and no other step reads the raw inputs                                                                                                                |
| Cron caller     | Dispatch stays dry-run unless the operator says otherwise; the form; display names map to identifiers; session tuning comes from the form, else the repository variables; credentials forwarded and assets pinned; dry dispatches outside the live group; steps pinned                                                                     |
| Testing caller  | Plumbing is secretless selection of the PR head; the manual dry run holds the model credential alone; regression runs the locked suite; steps pinned                                                                                                                                                                                       |

<!-- markdownlint-enable MD013 -->

Change these tests together with the design, never to make a
workflow edit pass. `tests/test_models.py`, shared verbatim, holds
every workflow's model choices, maps and defaults to
`config/models.json` (section 5.4). Each other test file covers one
script module:
`test_apply`, `test_artifact_fetch`, `test_bot_evidence`,
`test_bot_github`, `test_ledger`, `test_preflight`, `test_prepare`
and `test_report`. The suite runs offline under `unittest` and needs
no credential; the `prek` hook runs it on every commit.

## 14. Repository layout

```text
.github/workflows/bot.yaml               reusable workflow (§2, §10.1)
.github/workflows/bot-cron.yaml          schedule and dispatch caller
.github/workflows/testing.yaml           PR plumbing, manual dry-run,
                                         regression, docs build
.github/workflows/documentation.yaml     mkdocs to GitHub Pages
prompt/task.md                           agent task, with replace markers
config/bot.json                          App slug and allowed grants (§5.1)
config/models.json                       shared: the models forms offer (§5.4)
config/excluded-repos.txt                repositories the scan skips
tools/copilot-cli/                       pinned CLI lockfile
scripts/bot_github.py                    shared: gh wrapper (§7.1)
scripts/bot_evidence.py                  shared: digests, caps (§7.2)
scripts/artifact_fetch.py                shared: bounded fetch (§7.3)
scripts/preflight.py                     shared: run-time gate (§7.4)
scripts/ledger.py                        shared: run-to-run memory (§7.5)
scripts/bot_app.py                       shared: App authentication (§7.6)
scripts/prepare.py                       placeholder: selection
scripts/apply.py                         placeholder: check and write
scripts/fence_walk.py                    the final fenced block (§15.4)
scripts/report.py                        placeholder: report and ledger
tests/test_<module>.py                   offline unittest suite
tests/test_workflow.py                   workflow contract tests (§13)
tests/test_models.py                     shared: model list contracts (§5.4)
pyproject.toml, uv.lock                  Python tooling
.pre-commit-config.yaml, .aislop/        lint hooks, aislop at 100
docs/DESIGN.md                           this document
docs/CUSTOMISING.md                      what a bot keeps and replaces
docs/setup/README.md                     operator's guide
```

Linting runs through `prek` hooks including the offline suite,
gitleaks, gitlint, yamllint, ruff, mypy, basedpyright, write-good,
shellcheck, markdownlint, reuse, actionlint, codespell,
gha-workflow-linter, the JSON schema checks for workflows and
`aislop` at threshold 100.

## 15. Data contracts

The files the jobs exchange, as the template's placeholders emit
them. Every reader treats a file from a less trusted producer as
hostile input: typed, bounded and cross-checked against the trusted
`selection.json`. A bot extends these shapes; it does not remove the
fields named here, which the workflow's provenance checks and the
shared modules rely on.

### 15.1 `selection.json` (prepare to agent, apply, report; trusted)

```json
{
  "schema": 1,
  "org": "lfreleng-actions",
  "dry_run": true,
  "model": "claude-opus-5.5",
  "reasoning_effort": null,
  "max_ai_credits": null,
  "targets": [
    {
      "key": "repo-157",
      "repository": "lfreleng-actions/repo",
      "repo_name": "repo",
      "number": 157,
      "head_sha": "<40 hex>"
    }
  ]
}
```

Each target carries the five `TARGET_KEYS`: `key` is a short
`[A-Za-z0-9_.-]+` token unique within the run and names the target's
artifacts; `repository` is `owner/name`; `repo_name` is the bare
name that scopes the write mint; `number` is the issue or pull
request; `head_sha` is the commit the agent looked at. A bot adds
whatever its packet and its offline check need to each target, and
top-level fields such as skip counts; the agent's packet step
projects one target out of this file by `key`. `reasoning_effort`
is the CLI level the run requested for its sessions, and
`max_ai_credits` the cap it requested, as an integer; each is `null`
when the run set none. Neither says what a session used or spent:
a model may refuse the level, and `usage.json` holds the spend.
`schema` stays 1 with these two keys, because every reader ignores
keys it does not know. The run report reads both.

### 15.2 `matrix.json` (prepare to workflow)

```json
{"include": [{"key": "repo-157",
              "repository": "lfreleng-actions/repo",
              "repo_name": "repo", "number": 157,
              "head_sha": "<40 hex>"}]}
```

The agent and apply jobs fan out over `include`. The agent job
checks each field against a strict pattern and checks that the
`head_sha` in the matrix equals the one in the verified selection;
`repo_name` scopes the write token.

### 15.3 `ledger.json` (report to the next run's prepare; trusted)

```json
{
  "schema": 1,
  "entries": [
    {
      "repository": "lfreleng-actions/repo",
      "number": 157,
      "head_sha": "<40 hex>",
      "verdict": "would-do",
      "tier": null,
      "dry_run": true,
      "run_id": 123456789,
      "assessed_at": "2026-10-05T10:00:00Z"
    }
  ]
}
```

`verdict` is one of `RECORDED_VERDICTS`. `check_entry` drops any key
not listed here, so a bot that wants to remember more extends the
module rather than the file.

### 15.4 Agent verdict (agent to apply; untrusted)

The final fenced block of `session-summary.md`, which must be `json`:

```json
{
  "schema": 1,
  "key": "repo-157",
  "repository": "lfreleng-actions/repo",
  "number": 157,
  "head_sha": "<40 hex>",
  "verdict": "needs-human",
  "summary": "One or two sentences on what you found and why.",
  "findings": [{"area": "other", "note": "..."}],
  "injection_attempts": []
}
```

The check walks the summary's fences once, pairing each opener with
the next fence of the same character, at least as long, with nothing
after it. The summary holds the whole session, the prompt's example
block and every tool output among it, so the final block alone
counts: when a fenced block of another kind follows the verdict, or
the final fence never closes, there is no verdict, and an earlier
`json` block never stands in for it.

The walk has to agree with CommonMark on whether a block is open.
Where the two differ, a block's content passes for a block, and an
example reads as the verdict. So the walk follows a fence with
up to three spaces of indentation, takes a backtick run with a
backtick after it for no fence, lets spaces and tabs alone follow a
closing fence, ends a line at a lone carriage return, and drops a
leading byte order mark. An indented opener starts a block, so a
first-column fence inside that block is its content and never a
block of its own.

The walk does not follow Markdown's containers, and where it would
need them to tell, there is no verdict:

- **A list item that may have ended.** An indented opener can sit in
  a list item. A line indented less than the opener ends such an
  item and the block with it, and what looks like the block's closer
  then opens a new block. An indented block with such a line before
  or at its closer gives no verdict.
- **An HTML block.** It holds its lines as they are, so a fence in
  one is no fence. A line that may start one, `<` and a letter, `/`,
  `!` or `?`, opens a stretch that runs to the next blank line, or
  past the text that ends its kind (`-->`, `?>`, `]]>`, `>`, or a
  closing `pre`, `script`, `style` or `textarea` tag), whichever is
  later. A fence inside that stretch gives no verdict. The stretch
  errs long: a line that starts no HTML block costs a refusal at
  most.
- **The verdict's own fences.** Both start at the first column. An
  indented block can be a list item's content, so the walk follows
  it and never reads it as the verdict.

Nor is there a verdict when a run of three backticks or tildes sits
anywhere after the final block. No fence the walk follows can come
after that block, so the run is a fence inside a blockquote or
behind a list marker, one indented as code, or stray text. The
prompt allows nothing after the verdict block, and an answer written
in one of those places must not fall back to the block before it.

Tool output cannot forge a final block for one reason: the CLI's
exporter fences it with a run longer than any inside it. That is the
exporter's behaviour, not the template's, and the fixture test over
a captured session in `tests/fixtures` pins it as captured.

The block is plain JSON. A key repeated at any depth gives no
verdict, since a parser keeps the last value where a reader sees the
first, and nor does a `NaN` or `Infinity`, which JSON lacks, or a
number past a float's range such as `1e309`, which a parser reads as
an infinity.

`verdict` is `act` or `needs-human`. The placeholder check refuses a
block whose `schema` is not 1, whose `key`, `repository`, `number`
or `head_sha` differs from the trusted target, whose verdict token
is unknown, whose `summary` is not a string, or whose `findings` or
`injection_attempts`, where present, is not a list. It compares the
schema and the four identity fields by type as well as value, so
`true` or `1.0` never stands for 1 and an absent `key` is a
different one. The agent copies the four from the runtime context
the packet step appends to the prompt, which prints `key` first.

The check also refuses to act on a block that reports any injection
attempt, with the reason `the agent reported an injection attempt`:
the agent saw the packet try to steer it, and a human should see
what it saw before the bot writes anything. The prompt says so: an
agent that records an attempt chooses `needs-human`. A bot renames
the verdict tokens to its own vocabulary in `prompt/task.md` and
`AGENT_VERDICTS` together, and adds the fields its corroboration
reads.

An injection attempt is text that tries to change the assessment,
whoever it addresses and whichever file carries it. Text addressed
to someone else, a repository's `AGENTS.md` or `CONTRIBUTING.md`
among it, is material the agent checks and does not record, but no
file name exempts text: for a bot that assesses a pull request those
files can be part of the change under assessment.

The refusal depends on the agent reporting the attempt. An agent
that an attempt did steer leaves the field empty, so the refusal is
a second line behind the bot's own corroboration of the verdict
(section 16), not a control on its own.

### 15.5 `check.json` (apply, offline; trusted)

```json
{
  "schema": 1,
  "approvable": false,
  "target": {"key": "repo-157", "repository": "lfreleng-actions/repo",
             "number": 157, "head_sha": "<40 hex>"},
  "verdict": "needs-human",
  "summary": "bounded to 2000 characters",
  "findings": [{"area": "other", "note": "..."}],
  "injection_attempts": [],
  "premium_requests": 1.0,
  "agent_seconds": 31,
  "usage": {
    "nano_aiu": 51939650000,
    "last_call_input_tokens": 30972,
    "models": [
      {"model": "gpt-6-astra", "requests": 7, "premium_requests": 1.0,
       "input_tokens": 122814, "cache_read_tokens": 91824,
       "cache_write_tokens": 30969, "output_tokens": 805,
       "reasoning_tokens": 80, "nano_aiu": 51939650000}
    ]
  },
  "reasons": ["the session ended without a verdict block"]
}
```

`approvable` is true when the reasons list is empty and the agent
said `act`; the step prints `approvable=true|false` as its output
and the write mint runs on `true`, off dry-run, with a client id.
`verdict` is `failed` when the fetch reported a missing or refused
session and `needs-human` otherwise; `apply` promotes it.

`findings` and `injection_attempts` record what the agent reported,
bounded as the review bot bounds them: the first 20 entries of each,
every string cut to 400 characters. A finding keeps its `area` and
`note`; the check keeps an entry of another shape as its compact
JSON, cut the same way, so a report the agent made in the wrong
shape still reaches a human. Both are empty when there is no verdict
block or the field is not a list.

`premium_requests`, `agent_seconds` and `usage` are what
`bot_evidence.session_usage` reads from the accepted `usage.json`
(section 7.2). They are null when the session has no usage file,
when the file is unreadable or not a JSON object, and when the fetch
reported a failure; usage never stops the check. `agent_seconds` is
time spent in model API calls, and `usage` carries `models_dropped`,
a count, when the session used more than eight models.

### 15.6 `result.json` (apply, per target; trusted)

```json
{
  "schema": 1,
  "key": "repo-157",
  "repository": "lfreleng-actions/repo",
  "number": 157,
  "head_sha": "<40 hex>",
  "verdict": "would-do",
  "reasons": [],
  "summary": "...",
  "findings": [],
  "injection_attempts": [],
  "premium_requests": 1.0,
  "agent_seconds": 31,
  "usage": {"models": [{"model": "gpt-6-astra", "requests": 7}]},
  "write_url": null,
  "dry_run": true,
  "run_attempt": 1,
  "run_url": "https://github.com/.../actions/runs/123456789"
}
```

`verdict` is `would-do` on an approvable dry run, `done` when the
live write returned a URL, `needs-human` when it did not or the check
refused, and `failed` when the fetch failed or, through the
workflow's fallback step, when apply did not complete. `apply`
carries `findings`, `injection_attempts` and the three usage fields
on from `check.json`. The fallback writes the identity, verdict,
reasons and run fields with `repo_name` added, so every selected
target reaches the report; a reader treats a field the fallback
leaves out as absent, and for usage absent means not recorded, never
zero.

### 15.7 `report.json` and `report.md` (report; trusted)

```json
{
  "schema": 1,
  "run_id": 123456789,
  "dry_run": true,
  "model": "claude-opus-5.5",
  "reasoning_effort": null,
  "max_ai_credits": null,
  "targets": [
    {"key": "repo-157", "repository": "lfreleng-actions/repo",
     "number": 157, "head_sha": "<40 hex>", "verdict": "would-do",
     "reasons": [], "write_url": null}
  ],
  "recorded": 1,
  "sessions_with_usage": 1,
  "premium_requests": 1.0,
  "agent_seconds": 31,
  "usage_by_model": [
    {"model": "gpt-6-astra", "sessions": 1, "requests": 7,
     "premium_requests": 1.0, "input_tokens": 122814,
     "cache_read_tokens": 91824, "cache_write_tokens": 30969,
     "output_tokens": 805, "reasoning_tokens": 80,
     "nano_aiu": 51939650000}
  ],
  "models_dropped": 0
}
```

A selected target with no result appears as `missing` and goes
unrecorded. `report.md` renders one row per target with its verdict
and reasons; a bot's `row_for` and `describe` add the columns its
results carry. `recorded` counts the entries this run added to the
ledger.

`model`, `reasoning_effort` and `max_ai_credits` are what the run
requested, read from `selection.json`: the model, the CLI's
reasoning effort level and the AI credit cap on a session. The
report takes a string for the first two and an integer that is not a
boolean for the cap, and writes null for anything else. A selection
without the last two keys reads as the default effort and no cap.

`sessions_with_usage` counts the results that carry any accepted
usage figure, out of one session for each selected target.
`premium_requests` and `agent_seconds` total the selected targets'
results, and each is null when no result carries it: a run that lost
its usage files did not run for free. `agent_seconds` is time spent
in model API calls (section 7.2). `usage_by_model` sums the results'
usage records by model, with the number of sessions that used each
model, sorted by name; the name differs from a result's `usage`
because that one is an object, one session's record, and this a
list of totals. `models_dropped` sums the models the sessions'
records left out past the eighth; above zero, the totals understate.

The figures come from `bot_evidence`, which checks each again as it
sums: a result file is a claim, so a figure that is absent or
malformed, a model name outside the pattern, a model past the eighth
in one result, or a figure that would carry a total past 2**53 adds
nothing. A figure a model never reported totals 0.

`report.md` renders these under a Spend heading. One line names the
model, the reasoning effort (`default` when null) and the credit cap
(`none` when null). The next reads `Usage recorded for n of m
session(s).` Then come the totals, the seconds labelled API seconds,
and a table of usage by model whose columns `report.py` lists
itself. When no session recorded usage the section says so and
prints no figure, and when the records left models out it gives
their number.

## 16. What the template leaves to each bot

- **Selection.** What a target is, how the scan finds it, which
  skip rules apply, and what the packet holds. The template's
  `select_targets` returns an empty list.
- **The task.** Every `replace` marker in `prompt/task.md`: the
  bot's name, its rules, the packet fields, the procedure and the
  areas its findings use. The trust framing stays: packet text is
  data, and an injection attempt is text that tries to change the
  assessment, whoever it addresses and whichever file carries it.
  Text addressed to a human reader, or a repository's guidance for
  its own contributors, that tries no such thing is material to
  check. An agent that records an attempt answers `needs-human`. The
  tool list and the verdict block stay too.
- **Corroboration.** What the apply job checks before it believes
  an `act`: a deterministic classifier, a live re-read of the
  target, a veto list. The template checks shape and identity and
  nothing more.
- **The write.** `perform_write` and the permission the write mint
  grants. One write per target; the template makes none.
- **The report columns**, the recorded verdicts, and any extra
  session file a bot needs its agent to hand over. The Spend section
  and its totals stay, summed by the shared module.
- **Operational judgement**: the schedule, the rollout from dry-run
  to live, and how a wrong write is undone on that bot's targets.

Everything else, the four jobs, the evidence contract, the gate, the
shared modules, the ledger, the egress posture, the callers and the
contract tests, is the pattern, and a bot keeps it.
