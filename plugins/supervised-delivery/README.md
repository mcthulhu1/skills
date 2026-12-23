# Supervised delivery

**A resumable, evidence-based controller/executor workflow for coding tasks.** A read-only controller plans and accepts checkpoints; a resumable executor performs each stage (up to two parallel lanes per wave); fresh independent reviewers verify every attempt. The launcher runs the definition of done, enforces durable budgets, and applies only accepted changes.

Discovery is supported for **Kimi Code** and **Claude Code**. Role CLIs are selectable per role — `kimi`, `codex`, and `pi` adapters, including the `pi-muse` wrapper — with no role hardcoded to one CLI.

## Default roles

| Role | Command | Model | Effort |
|---|---|---|---|
| Controller | `kimi` | `k3.2-flash` (alias `kimi-code/k3.2-flash`) | `high` |
| Executor | `pi-muse` | `muse-ember-1.1` via the provider declared in the contract | `max` |
| Reviewer | `kimi` | `k3.2-flash` (alias `kimi-code/k3.2-flash`) | `max` |

Reviewer alternative: a Codex reviewer (`command: ["codex", "exec"]`, `cli: "codex"`, `model: "gpt-6.3-astra"`, `provider: "openai"`, `effort: "max"`). `one_shot` review mode is supported for Codex and Pi reviewers and rejected for Kimi reviewers. `max_parallel_executors` defaults to 2 (allowed: 1 or 2).

## Guarantees and boundaries

- **Explicit schema 2 contract:** repository, task, done commands, artifacts, allowed/forbidden actions, reviewer requirements, isolated CLI homes, model/provider/effort identities, budgets, wall deadline and exact external authorizations. Every role declares `cli` or leaves it inferred from `command` (`kimi`→kimi, `codex`→codex, `pi`/`pi-muse`→pi).
- **Protected preflight:** HEAD, branch, index/config and worktree state are recorded. Common secret files are neither read nor hashed. Content-free size/timestamp/inode metadata detects later changes, and independently persisted ledger digests prevent rebasing those records after a write. The private workspace contains empty placeholders for them. Existing dirty/untracked/ignored/symlinked paths cannot overlap allowed writes; validation applies the same complete inspection and disjointness checks.
- **Accepted-only application:** acceptance is persisted before `applying`. Journaled backups, no-overwrite renames and existing-file exchanges protect concurrent owner edits and interrupted recovery. The launcher performs no original-worktree Git mutation.
- **Verified identities:** Kimi session wire/log (model, alias, `thinkingEffort`), Codex rollout (session metadata, latest turn context, model/provider/effort, cwd, originator, thread) and Pi session files (header id/cwd, model/provider/thinking level) are checked against the contract. Reviewer sessions/threads are always fresh; verdicts bind checkpoint, attempt, immutable evidence digest, thread/session and identity digest. Identity is rechecked at acceptance and apply.
- **Separated Kimi wire and service identity:** Kimi roles declare wire `provider` separately from `service_type`, `service_vendor`, HTTPS `service_endpoint` and `model_alias` (these service fields are Kimi-only). The launcher checks the isolated Kimi model/provider configuration, requires positive `max_context_size` in the selected model section, sets `[thinking] effort` in the Kimi home `config.toml` before spawn, and verifies model, alias and `thinkingEffort` in the saved session. An OpenAI-compatible provider label is not proof of the Moonshot/Kimi service. An optional spend attestation follows the declared service vendor.
- **Enforced role configuration:** generated profiles/flags bound each role — Kimi controller and interactive reviewer `Read,Grep,Glob`; Kimi executor `Read,Grep,Glob,Edit,Write,Bash` inside the isolated copy; Codex reviewer `read-only`, Codex executor `workspace-write` with network disabled; Pi tool allowlists (`read,grep,find,ls` for controller/interactive reviewer, plus `bash,edit,write` for executor, none for one-shot) with `--no-mcp`. Session, bypass, trust, remote/cloud and other weakening user flags fail before spawn. Pi has no built-in OS filesystem sandbox: its boundary is the tool allowlist plus launcher tree/Git/secret snapshot checks. The pi-muse wrapper keeps its own agent directory (the launcher never passes `--agent-dir` to it and never overrides `HOME` for Pi processes); per-role Pi session directories live under the run state. Tree, Git, original and protected-state checks remain defense in depth.
- **Bounded execution with admission-only budgets:** call limits (`controller_turns` 80, `executor_turns` 80, `reviewer_calls` 40, `check_invocations` 400, `wall_seconds` 14400 by default; reviewer `max_calls` defaults to 10, check `max_calls` to 1000) include retries and recovery. Optional token/cost ceilings are enforced **at admission between calls**, not as a hard mid-turn cutoff — one turn can exceed a cap before actual usage is known. Validation never rejects a cap below estimate/p95 forecasts; it exposes `estimate_cap_exceeded` / `historical_cap_exceeded` warnings. Unknown actual usage blocks admission only when a token/cost ceiling is configured or before a metered check; subscription roles without token caps never stop on unknown usage. Raw input/total includes cached input; cached and uncached input are also reported separately. Stdout/stderr capture is 32 MiB per process; session/wire/rollout logs are read up to 64 MiB with streaming/filename-first Codex rollout lookup. The wall deadline covers initialization through apply, and process groups are terminated and reaped.
- **Measured forecasts:** non-secret usage profiles keyed by exact role action power minimum-chain and historical p95 forecasts in `owner_summary`, always exposing `admission_only` semantics. Missing history is explicit uncertainty, not zero.
- **Post-approval session summary and cross-run lessons:** on final completion the launcher writes `session-summary.json` and a `report.md` section with tokens by role (`controller`, `executor`, each `reviewer:<id>`) and per executor lane, rework/corrections and wall time, and appends one deduplicated metric row to `runs-history.json`. Curated lessons stored in `lessons.json` are automatically injected (bounded, read-only) into `context.lessons` of later controller turns, never overriding verbatim spec. See [Post-approval summary and lessons](#post-approval-summary-and-lessons).
- **Efficient independent evidence:** a deterministic hash-bound review bundle carries the tracked diff, changed text-file contents and raw checks. Fresh reviewers focus on semantic requirements rather than re-auditing launcher-owned invariants. Bundle schema 2 adds every required artifact and declared context sources. Repair review uses previous findings and bounded artifact deltas instead of re-auditing unchanged content. `one_shot` (Codex/Pi) inlines the complete packet with tools disabled; interactive mode remains available when a complete packet is insufficient. Role-specific UTF-8 prompt projections show `required_changes` directly to the executor and avoid unrelated configuration in resumed-controller inputs.
- **Planning quality (Author Pre-Flight + Slice-first):** before the first code-producing stage the controller embeds a spec-anchored mapping table (`field | spec anchor | product/case | null/missing/empty | units/rounding | error/exception | expected test`) in the stage instruction, grounded in verbatim spec and inspected real entry/callers — never prod/legacy defaults. Each stage is one narrow end-to-end vertical slice (boundary guide: ~50–150 product lines plus tests derived from requirement values) that passes checks, review and acceptance before the next slice. Executor verifies mapping rows before editing and derives tests from requirements; controller and reviewers audit mapping rows against code and tests. Parallel waves use two stages only when both are independent vertical slices with disjoint `writes`, in one shared isolated workspace (not separate git worktrees); a post-wave scope check rejects any changed path outside all declared lane writes. Rejection returns ONE batched root-cause correction covering all findings. Reviewers report at most 5 blocking findings, ranked, each a reachable defect with `file:line`/log evidence, consequence and fix — no style nits or speculative hardening. Inter-role free text (`instruction`, `correction`, `summary`, `findings`, final report) is pinned to English in all role templates (verbatim spec quotes and code strings may keep their source language); owner-facing summaries stay in the owner's language.
- **Durable recovery:** common intent records, atomic state, append-only events, role logs and revisioned evidence survive interruption and compaction. A known completed result recovers without repetition. An unknown controller, executor, reviewer or external-check outcome requires explicit owner reconciliation.
- **Secret minimization:** child environments use an allowlist and CLI homes are isolated from repository/state (non-Pi homes pairwise distinct; Pi homes may be shared). Output, prompts, corrections and reports are redacted as defense in depth. No credentials belong in contracts, prompts, source or tests.

The launcher is not a general OS security sandbox. Kimi profiles, Codex sandbox modes and Pi tool allowlists provide the enforced role boundaries; generated tools still execute local code. Codex `read-only` restricts writes but not reads to the workspace, `workspace-write` can permit writes in shared temporary directories outside the repository, and Pi has no OS sandbox at all. Authentication files, original/state write protection outside the CLI's writable roots and unusually named secret-bearing source files therefore require an owner-approved external OS sandbox. It must preserve trusted CLI authentication while denying generated tools credential access. Use trusted CLIs, repositories and contracts; run the entire launcher inside that sandbox for hostile workloads.

## What it runs and sends

The launcher runs the configured controller, executor lane(s), fresh reviewers and definition-of-done commands locally. Role prompts contain the task contract projection, repository/workspace paths, checkpoint instructions and relevant evidence. Reviewer and evaluation inputs can contain the diff, changed-path metadata and bounded changed-file contents, raw logs, required artifacts, owner-declared `review_context.paths`, check results, artifacts, bounded process logs and prior verdicts. Optional `executor_context.paths` sends owner-declared bounded UTF-8 source contents. When prior-run lessons exist, controller prompts also carry bounded `context.lessons` text from `lessons.json` to the controller provider. Those prompts and inputs are sent to the model providers explicitly identified in the contract; local checks are not model calls, and a check is externally authorized separately when `external_call` is true. Non-secret numeric usage profiles are stored locally without repository/task text. `lessons.json` stores operator-curated, redacted lesson text (no secrets/customer data) locally under `$XDG_STATE_HOME/supervised-delivery`; `runs-history.json` stores per-run token/rework metrics and the repository path locally.

Common secret files are not opened, copied with content or hashed. Only their paths and non-content metadata are retained for change detection, and workspace placeholders are empty. Child environments use an allowlist and role homes are separate. This does not make repository source, task text, paths or process output non-sensitive: inspect the contract and evidence before authorizing a provider call. Redaction is defense in depth, not a substitute for the external sandbox boundary described above.

## Requirements

- macOS or Linux, Python 3.9–3.13, Git and POSIX `flock`/process groups. CI covers Python 3.9, 3.10, 3.11, 3.12 and 3.13 on Ubuntu and macOS; every declared combination needs actual CI evidence.
- Kimi Code with `-p`, `-S`, `--agent-file` and `stream-json`. Local command-shape baseline: Kimi 2.10.0; see the [command reference](https://www.kimi.com/code/docs/en/kimi-code-cli/reference/kimi-command.html). The isolated config must define a positive `max_context_size` in the actual `[models."<model>"]` section selected by `--model`; preflight checks it before a role starts.
- Codex CLI with `exec`, `exec resume`, `--model`, `model_reasoning_effort`, both sandbox modes, `-C`, JSONL and `--output-last-message`. One-shot reviewers additionally require `--disable`, `--output-schema` and stable `shell_tool` capability. Local command-shape baseline: Codex 0.177.3; initial and resume capabilities are probed separately, and one-shot capabilities are probed before spawn.
- Pi CLI (`pi` or `pi-muse`) probed via `--help` for `--mode json`, `--print`, `--model`, `--thinking`, `--session-dir`, `--session-id` and `--tools`. Plain `pi` accepts `--agent-dir`; the `pi-muse` wrapper fixes its own agent directory, so the launcher never passes that flag to it and never overrides `HOME` for Pi processes.
- A standard repository with a local `.git` directory and no repository-local `core.worktree`. Linked worktrees and repositories containing symlinks are rejected. Every case variant of a nested `.git` segment is forbidden in declarations and actual changes; `.github` and `.gitignore` remain legitimate paths.
- Existing owner-only, nonempty real CLI homes outside and disjoint from repository/state (non-Pi homes pairwise distinct; Pi roles may share a home such as the pi-muse default `~/.pi-muse/agent`). Every real role declares `access_mode: "subscription"` or `"metered_api"`. Subscription roles must not contain `provider_spend_limit`. Metered-API roles may contain a non-secret attestation with provider, positive cap, currency and confirmation time; it is optional and is not billing API verification. Legacy schema 2 contracts with an attestation but no mode remain valid as `metered_api`.
- For subscription access, clone the complete native authentication setup into each isolated home rather than creating placeholders. Kimi needs its `config.toml`, `credentials/` and `oauth/`; Codex needs `auth.json` and `config.toml` (if Codex uses macOS Keychain via `cli_auth_credentials_store = "auto"` with no `auth.json`, provide `auth.json` or verified keyring access for that isolated home — isolated Codex Keychain homes are unverified). Preserve owner-only permissions, copy secrets without printing them, and never put them in the contract, prompt, logs or tests. A config-only home is not sufficient when the native CLI stores subscription credentials separately.

No Python packages are needed. The launcher never installs a missing CLI or dependency.

## Isolated loading

Kimi Code can load the skill directory for one invocation without global installation:

```bash
kimi --skills-dir /absolute/path/mcthulhu1-skills/plugins/supervised-delivery/skills
```

Claude Code can load the plugin for one session:

```bash
claude --plugin-dir /absolute/path/mcthulhu1-skills/plugins/supervised-delivery
```

For a normal Claude Code installation, use `claude plugin install supervised-delivery --marketplace mcthulhu1/skills`. Choose one installation route per host to avoid name conflicts. Runtime conflict probes showed that Kimi and Claude both resolve a duplicate `supervised-delivery` name to the first supplied entry; Claude still lists both session plugins. Discovery claims do not include other clients.

## Validate and run

Prepare [`contract.example.json`](skills/supervised-delivery/contract.example.json) outside the product repository. Validate its exact bytes and review the machine-readable plan with the owner:

```bash
python3 plugins/supervised-delivery/skills/supervised-delivery/supervised_delivery.py \
  validate /absolute/path/delivery-contract.json --state-dir /absolute/path/delivery-state --json
```

The result includes `owner_summary`, resolved paths, CLI capabilities, planned calls, maximum counts and `contract_sha256`. Validation starts no role/check and performs no product/state write; an optional token cap below the estimate/p95 forecast is a warning there, not a rejection. Render `owner_summary` for the owner in their language, including the exact writes/actions, model roles and access modes, checks, budgets (including `max_parallel_executors`) and external authorizations. Ask «Запускаем этот контракт?» or its equivalent; the owner confirms the readable summary, not the hash. After explicit confirmation, the agent passes the emitted digest to bind the run to those exact validated bytes. Never ask the owner to compare or retype it:

```bash
python3 plugins/supervised-delivery/skills/supervised-delivery/supervised_delivery.py \
  run /absolute/path/delivery-contract.json --state-dir /absolute/path/delivery-state \
  --confirm-contract-sha256 <digest-from-validate>
```

Resume with the unchanged contract and state directory; no new confirmation is needed for an existing run. To inspect it after compaction:

```bash
python3 plugins/supervised-delivery/skills/supervised-delivery/supervised_delivery.py \
  status --state-dir /absolute/path/delivery-state --json
```

`status` reads only persisted state (never writes). `report.md`, `events.jsonl`, `contract.json`, `turns/` and `checkpoints/` are the recovery handoff. `status --json` includes `usage_summary` (with `by_role` and `by_executor`) and live-computed `session_summary`; plain `status` also prints `SESSION_SUMMARY=<path>` when a completed run wrote it.

### Post-approval summary and lessons

After controller approval (`done=true`) and apply, the completed run contains `session-summary.json` and `## Session summary` in `report.md`:
- `tokens.total` and `tokens.by_role` / `tokens.by_executor` sum raw provider usage of launcher-paid role intents (cached input included in input/total). Outer operator session tokens are disjoint and must be measured separately — on Kimi with `~/.local/bin/kimi-tokens <outer-session-uuid>` — then reported alongside, not silently merged. If `unknown_actual_intents > 0`, sums are a lower bound with unmeasured intents named.
- `quality` reports accepted/rejected attempts, `rework_ratio` and the actual correction notes for self-reflection on what went badly.

The operator session turns reflection into cross-task learning without extra launcher model calls:
- Add 1–8 generalizable lessons per call (≤600 chars after redaction, max 100 stored; duplicate text merges tags):
  ```bash
  python3 plugins/supervised-delivery/skills/supervised-delivery/supervised_delivery.py \
    lessons --text "Pin units and rounding per product in the pre-flight table" \
            --text "Keep required_changes paths inside the lane writes glob" \
            --source-run-id <run-id> --json
  ```
  Also accepts `--add lessons.json` (list of strings or `{"text": ..., "tags": [...]}`). Running `lessons` without `--text`/`--add` lists stored lessons. Later runs inject up to 12 recent lessons (≤4000 chars total) into controller `context.lessons` and record their IDs in `state.lessons_injected`. A corrupt or unreadable lessons file fails open to no injection so it never blocks a paid delivery.
- Every completed run appends a deduplicated row to `runs-history.json` (last 100 runs, in `$XDG_STATE_HOME/supervised-delivery`, default `~/.local/state/supervised-delivery`): `total_tokens`, per-role/per-lane totals, accepted/rejected attempts, `rework_ratio`, `lessons_injected`. Track `rework_ratio` and token trends across tasks to verify learning; propose retiring unhelpful lessons to the owner.
- Proposals to edit `SKILL.md`, templates, global configs or hooks are presented as concrete patches and applied only with owner approval. Preventable process incidents are appended to `~/.claude/incidents.md` in its one-line format.

### Exact external authorization

Role actions include command, model, provider and effort as compact JSON; Kimi service type, vendor, endpoint and model alias are included when declared (`cli` itself is not part of the action string). The example contract authorizes these canonical role actions (plus the executor action noted below):

```text
controller:{"command":["kimi"],"model":"k3.2-flash","provider":"openai","effort":"high","service_type":"kimi","service_vendor":"moonshot","service_endpoint":"https://api.kimi.ai/coding/v1","model_alias":"kimi-code/k3.2-flash"}
reviewer:kimi:{"command":["kimi"],"model":"k3.2-flash","provider":"openai","effort":"max","service_type":"kimi","service_vendor":"moonshot","service_endpoint":"https://api.kimi.ai/coding/v1","model_alias":"kimi-code/k3.2-flash"}
```

The executor action uses the same compact format with the `pi-muse` command, `muse-ember-1.1` model and `max` effort; its exact provider value is the one declared in `contract.example.json` (see `authorized_external_actions` there and in `owner_summary`).

Put the complete string in `authorized_external_actions`. Every role requires one. Checks require one unless explicitly `external_call:false` (a check action is `check:<id>:` followed by compact JSON of its exact argv). The launcher generates model, sandbox, session, mode, tool and verdict arguments; reviewer commands do not contain `{output}`.

A check with `estimated_tokens` or `estimated_cost_usd` is metered. It must write exactly one JSON object to stdout and no other stdout text, with a `usage` object such as:

```json
{"usage":{"input_tokens":1,"output_tokens":0,"total_tokens":1,"cost_usd":"0.01"}}
```

The usage is persisted in the check's `process.json` and reconciled before another paid role/check is admitted. Missing or malformed usage is unknown, not zero; it blocks the next paid call only when a token/cost ceiling is configured (or before a metered check). Token/cost estimates and configured ceilings must be positive finite values. Cached input remains part of raw input/total; uncached input is a separate informational metric, not an automatic subscription-price conversion.

Optional executor fields are `executor_check_policy: "launcher_only"` (default) or `"run_before_launcher"`, and `executor_context.paths` for bounded local UTF-8 source files. The default per-file/total context limits are 64 KiB/256 KiB; validated maxima are 1 MiB/4 MiB. Context guidance does not create a new OS read sandbox. Executor effort remains task-selectable (`max` in the example); reviewer freshness and identity requirements are unchanged.

Optional per-reviewer `review_mode` is `interactive` (default) or `one_shot` (Codex/Pi reviewers only). One-shot changes the exact reviewer action by adding `review_mode`, inlines the complete packet and disables tools (for Codex it also validates `--disable`/`--output-schema` and stable `shell_tool`). The one-shot reviewer judges a hash-bound snapshot and rejects insufficient evidence rather than exploring the workspace. Top-level `review_context.paths` declares explicit repository-relative or absolute UTF-8 source files with the same default/max byte limits as executor context; every path is shown in owner summary. Existing interactive contracts and canonical actions are unchanged.

Optional `controller_acceptance_mode` is `resume` (default) or `fresh`; fresh acceptance starts a new controller session with compact evidence and adds `acceptance_mode` to the controller action. Optional `deterministic_review` checks required/forbidden strings, TSV schemas/unique keys and TSV foreign-key links before semantic review. `declared_evidence_gaps` records known missing verification. Evidence includes normalized `artifact_refs`, repair-review basis/delta and `evidence_gaps`; report adds model/tool calls, per-call sums and `turn.completed` reconciliation.

`doctor --state-dir DIR [--json]` reports launcher/build identity and saved/current transitions with zero role/check/product writes. `retry-controller-decision --state-dir DIR --intent-id ID [--json]` clears only an invalid pending controller decision after owner review and never repeats executor/reviewer or changes budgets.

### Reconcile an unknown outcome

Find the unresolved `intent_id` in `status --json` and inspect its durable directory. Record the owner-observed outcome without making another call. Example `observation.json` for a proven unstarted action:

```json
{"observed_outcome":"not_started"}
```

Then permit its retry explicitly:

```bash
python3 plugins/supervised-delivery/skills/supervised-delivery/supervised_delivery.py \
  reconcile --state-dir /absolute/path/delivery-state --intent-id 2 \
  --observation /absolute/path/observation.json --decision allow_retry --json
```

A completed observation includes the full `process` result and uses `accept_result` only at exit zero. A known nonzero result uses `record_failure`. Accepted controller/executor/reviewer results pass the same parser, identity, log-hash and semantic checks as live results.

For `{"observed_outcome":"ambiguous"}`, use `keep_stopped`. The run remains stopped and a cross-run intent index prevents an equivalent external action from silently starting in another state directory. Reconciliation is journaled and idempotent; conflicting observations fail. No role/check starts during reconciliation.

### Amend a blocked budget

Token/cost exhaustion creates `blocked_budget` and exit 5 rather than an unrecoverable generic failure. Edit only existing numeric budgets upward, then validate the amended bytes using a separate **empty** validation state. Use that validation digest for the journaled amendment:

```bash
python3 plugins/supervised-delivery/skills/supervised-delivery/supervised_delivery.py \
  validate /absolute/path/contract-more-budget.json --state-dir /absolute/path/empty/amend-validation --json
python3 plugins/supervised-delivery/skills/supervised-delivery/supervised_delivery.py \
  amend-budgets /absolute/path/contract-more-budget.json --state-dir /absolute/path/existing-state \
  --confirm-contract-sha256 <digest-from-validate> --json
```

Amendment rejects decreases, added/removed budget fields and every non-budget change. It verifies original/workspace/Git/evidence state, unresolved intents and owner-confirmed bytes; it starts no role/check and writes no product file. Journal replay covers interruption between state and contract writes. `wall_seconds` can extend but never shorten the deadline. Legacy 0.2.7 budget-failed runs are eligible. Completed controllers/executors are not repeated, unreviewed old evidence receives a bundled revision without another model call, and existing old verdicts are not rebound. Resume with the amended contract and existing state. A hard mid-turn provider token cutoff remains unclaimed.

Completed schema 1 state remains readable through `status`. For an unfinished schema 1 run, validate a complete v2 contract with a **separate empty validation state directory**, then use that validation digest to migrate the actual saved state:

```bash
python3 plugins/supervised-delivery/skills/supervised-delivery/supervised_delivery.py \
  validate /absolute/path/delivery-contract-v2.json \
  --state-dir /absolute/path/empty-migration-validation-state --json
python3 plugins/supervised-delivery/skills/supervised-delivery/supervised_delivery.py \
  migrate /absolute/path/delivery-contract-v2.json --state-dir /absolute/path/delivery-state \
  --confirm-contract-sha256 <digest-from-that-validate> --json
```

Validation does not create the validation state directory. The migration state directory is nonempty by definition and must not be passed to new-run `validate`. Migration preserves evidence and unresolved actions and never reverse-applies an original change. It recovers available legacy usage from hash-bound Kimi session/Codex JSONL records without another provider call; unrecoverable usage remains unknown and blocks only under the configured-ceiling/metered-check admission rule. Because v1 stored no secret-content metadata, migration verifies the current original/workspace/Git state and establishes a new non-content secret baseline with trusted digests. It cannot retrospectively detect a same-mode secret edit made before that migration baseline. New invariants apply before another paid call.

## Exit codes

- `0`: all checkpoints accepted and completion declared.
- `2`: invalid contract, unsafe state or failed precondition.
- `3`: runtime/verification failure or exhausted budget.
- `4`: another launcher holds a required lock.
- `5`: exact owner authorization is required.
- `130`: interruption after process-group cleanup and state persistence.

## Development and tests

From the repository root (parallel stdlib runner — default `min(8, cpu_count)` workers, one test per atomic claim, verifies exact discovery count):

```bash
PYTHONDONTWRITEBYTECODE=1 python3 tests/supervised-delivery/run_parallel.py
```

Serial stdlib fallback (unchanged, also supported) and strict plugin validation:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover \
  -s tests/supervised-delivery -p 'test_*.py' -v
claude plugin validate plugins/supervised-delivery --strict
```

Fixtures use temporary Git repositories and local fake CLIs with an executable guard against real agents. They cover rejected attempts, same-session correction, fresh verified review, accepted-only application, resource limits, parallel waves, reconciliation and status-only recovery. They perform no paid/model call and do not substitute for real CLI, discovery, OS/Python matrix or independent-review evidence.

Changes: [CHANGELOG.md](CHANGELOG.md). License: [MIT](LICENSE).
