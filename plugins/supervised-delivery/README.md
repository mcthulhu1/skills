# Supervised delivery

**A resumable, evidence-based controller/executor workflow for coding tasks.** A fresh Kimi controller plans and accepts checkpoints; one Codex CLI executor resumes for a concrete stage. The launcher runs the definition of done, starts fresh Codex reviewers with verified rollout identities, enforces durable budgets and applies only accepted changes.

Discovery is supported for **Kimi Code** and **Claude Code**. Role support is deliberately limited to a Kimi controller, Codex executor and Codex reviewers; other harness and reviewer claims are deferred until identity and sandbox adapters have runtime evidence.

## Guarantees and boundaries

- **Explicit schema 2 contract:** repository, task, done commands, artifacts, allowed/forbidden actions, reviewer requirements, isolated CLI homes, model/provider/effort identities, total and per-call budgets, wall deadline and exact external authorizations.
- **Protected preflight:** HEAD, branch, index/config and worktree state are recorded. Common secret files are neither read nor hashed. Content-free size/timestamp/inode metadata detects later changes, and independently persisted ledger digests prevent rebasing those records after a write. The private workspace contains empty placeholders for them. Existing dirty/untracked/ignored/symlinked paths cannot overlap allowed writes; validation applies the same complete inspection and CLI-home/repository/state disjointness checks.
- **Accepted-only application:** acceptance is persisted before `applying`. Journaled backups, no-overwrite renames and existing-file exchanges protect concurrent owner edits and interrupted recovery. The launcher performs no original-worktree Git mutation.
- **Verified executor and reviewer identity:** Codex rollout `session_meta`, latest turn context, model/provider/effort, cwd, originator and thread are checked. Reviewer threads are fresh and verdicts bind checkpoint, attempt, immutable evidence digest, thread and identity digest. Identity is rechecked at acceptance and apply.
- **Separated Kimi wire and service identity:** the controller declares the wire `provider` separately from `service_type`, `service_vendor`, HTTPS `service_endpoint` and `model_alias`. The launcher checks the isolated Kimi model/provider configuration and verifies the saved session's model, alias and `thinkingEffort`; an OpenAI-compatible provider label is not treated as proof of the Moonshot/Kimi service. An optional spend attestation follows the declared service vendor.
- **Enforced role configuration:** a generated Kimi profile permits Read/Grep/Glob only. Codex reviewers use `read-only`; the executor uses `workspace-write` with network disabled. Session, bypass, trust, remote/cloud, workspace-write and other weakening user flags fail before spawn. Tree, Git, original and protected-state checks remain defense in depth.
- **Bounded execution:** controller/executor/reviewer/check limits include retries and recovery. Optional token/cost ceilings distinguish reserved, estimated and actual usage and are enforced **at admission between calls**, not as a hard mid-turn cutoff. Raw input/total includes cached input; cached and uncached input are also reported separately. Unknown usage is not zero and blocks the next relevant paid call. Git helpers, stdout/stderr, verdict FIFOs and evidence have limits. The wall deadline covers initialization through apply and process groups are terminated and reaped.
- **Measured forecasts:** non-secret usage profiles keyed by exact role action power minimum-chain and historical p95 forecasts in `owner_summary`. Validation rejects a cap below the estimate-based minimum or a complete historical forecast and always exposes `admission_only` semantics. Missing history is explicit uncertainty, not zero.
- **Efficient independent evidence:** a deterministic hash-bound review bundle carries the tracked diff, changed text-file contents and raw checks. Fresh reviewers focus on semantic requirements rather than re-auditing launcher-owned invariants. Bundle schema 2 adds every required artifact and declared context sources. Repair review uses previous findings and bounded artifact deltas instead of re-auditing unchanged content. Optional `review_mode: one_shot` inlines the complete packet, disables `shell_tool` and emits a JSON-Schema verdict without repository exploration; interactive mode remains the default for tasks requiring it. Role-specific UTF-8 prompt projections and compact resumed-controller inputs avoid unrelated configuration and repeated contract context.
- **Durable recovery:** common intent records, atomic state, append-only events, role logs and revisioned evidence survive interruption and compaction. A known completed result recovers without repetition. An unknown controller, executor, reviewer or external-check outcome requires explicit owner reconciliation.
- **Secret minimization:** child environments use an allowlist and CLI homes are isolated from repository/state. Output, prompts, corrections and reports are redacted as defense in depth. No credentials belong in contracts, prompts, source or tests.

The launcher is not a general OS security sandbox. Kimi and Codex provide the enforced role boundaries; generated tools still execute local code. Codex `read-only` restricts writes but not reads to the workspace, and `workspace-write` can permit writes in shared temporary directories outside the repository. Authentication files, original/state write protection outside the CLI's writable roots and unusually named secret-bearing source files therefore require an owner-approved external OS sandbox. It must preserve trusted CLI authentication while denying generated tools credential access. Use trusted CLIs, repositories and contracts; run the entire launcher inside that sandbox for hostile workloads.

## What it runs and sends

The launcher runs the configured Kimi controller, Codex executor, fresh Codex reviewers and definition-of-done commands locally. Role prompts contain the task contract projection, repository/workspace paths, checkpoint instructions and relevant evidence. Reviewer and evaluation inputs can contain the diff, changed-path metadata and bounded changed-file contents, raw logs, required artifacts, owner-declared `review_context.paths`, check results, artifacts, bounded process logs and prior verdicts. Optional `executor_context.paths` sends owner-declared bounded UTF-8 source contents. Those prompts and inputs are sent to the model providers explicitly identified in the contract; local checks are not model calls, and a check is externally authorized separately when `external_call` is true. Non-secret numeric usage profiles are stored locally without repository/task text.

Common secret files are not opened, copied with content or hashed. Only their paths and non-content metadata are retained for change detection, and workspace placeholders are empty. Child environments use an allowlist and role homes are separate. This does not make repository source, task text, paths or process output non-sensitive: inspect the contract and evidence before authorizing a provider call. Redaction is defense in depth, not a substitute for the external sandbox boundary described above.

## Requirements

- macOS or Linux, Python 3.9–3.13, Git and POSIX `flock`/process groups. CI covers Python 3.9, 3.10, 3.11, 3.12 and 3.13 on Ubuntu and macOS; every declared combination needs actual CI evidence.
- Kimi Code with `-p`, `-S`, `--agent-file` and `stream-json`. Local command-shape baseline: Kimi 2.10.0; see the [command reference](https://www.kimi.com/code/docs/en/kimi-code-cli/reference/kimi-command.html). The isolated config must define a positive `max_context_size` in the actual `[models."<model>"]` section selected by `--model`; preflight checks it before a role starts.
- Codex CLI with `exec`, `exec resume`, `--model`, `model_reasoning_effort`, both sandbox modes, `-C`, JSONL and `--output-last-message`. One-shot reviewers additionally require `--disable`, `--output-schema` and stable `shell_tool` capability. Local command-shape baseline: Codex 0.177.3; initial and resume capabilities are probed separately, and one-shot capabilities are probed before spawn.
- A standard repository with a local `.git` directory and no repository-local `core.worktree`. Linked worktrees and repositories containing symlinks are rejected. Every case variant of a nested `.git` segment is forbidden in declarations and actual changes; `.github` and `.gitignore` remain legitimate paths.
- Existing owner-only, nonempty real CLI homes outside and disjoint from repository/state. Every real role declares `access_mode: "subscription"` or `"metered_api"`. Subscription roles must not contain `provider_spend_limit`. Metered-API roles may contain a non-secret attestation with provider, positive cap, currency and confirmation time; it is optional and is not billing API verification. Legacy schema 2 contracts with an attestation but no mode remain valid as `metered_api`.
- For subscription access, clone the complete native authentication setup into each isolated home rather than creating placeholders. Kimi needs its `config.toml`, `credentials/` and `oauth/`; Codex needs `auth.json` and `config.toml`. Preserve owner-only permissions, copy secrets without printing them, and never put them in the contract, prompt, logs or tests. A config-only home is not sufficient when the native CLI stores subscription credentials separately.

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

The result includes `owner_summary`, resolved paths, CLI capabilities, planned calls, maximum counts and `contract_sha256`. Validation starts no role/check and performs no product/state write. Render `owner_summary` for the owner in their language, including the exact writes/actions, model roles and access modes, checks, budgets and external authorizations. Ask «Запускаем этот контракт?» or its equivalent; the owner confirms the readable summary, not the hash. After explicit confirmation, the agent passes the emitted digest to bind the run to those exact validated bytes. Never ask the owner to compare or retype it:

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

`status` reads only persisted state. `report.md`, `events.jsonl`, `contract.json`, `turns/` and `checkpoints/` are the recovery handoff.

### Exact external authorization

Role actions include command, model, provider and effort as compact JSON; Kimi service type, vendor, endpoint and model alias are included when declared. Codex accepts `max` effort. Check actions include exact argv:

```text
controller:{"command":["kimi"],"model":"kimi-for-coding","provider":"openai","effort":"high","service_type":"kimi","service_vendor":"moonshot","service_endpoint":"https://api.kimi.ai/coding/v1","model_alias":"kimi-code/kimi-for-coding"}
executor:{"command":["codex","exec"],"model":"gpt-6.3-astra","provider":"openai","effort":"medium"}
reviewer:codex:{"command":["codex","exec"],"model":"gpt-6.3-astra","provider":"openai","effort":"medium"}
check:remote-acceptance:["gh","run","view","123"]
```

Put the complete string in `authorized_external_actions`. Every role requires one. Checks require one unless explicitly `external_call:false`. The launcher generates model, sandbox, session and verdict arguments; reviewer commands do not contain `{output}`.

A check with `estimated_tokens` or `estimated_cost_usd` is metered. It must write exactly one JSON object to stdout and no other stdout text, with a `usage` object such as:

```json
{"usage":{"input_tokens":1,"output_tokens":0,"total_tokens":1,"cost_usd":"0.01"}}
```

The usage is persisted in the check's `process.json` and reconciled before another paid role/check is admitted. Missing or malformed usage is unknown, not zero, and blocks the next paid call even when no token/cost ceiling is configured. Token/cost estimates and configured ceilings must be positive finite values. Cached input remains part of raw input/total; uncached input is a separate informational metric, not an automatic subscription-price conversion.

Optional executor fields are `executor_check_policy: "run_before_launcher"` (default) or `"launcher_only"`, and `executor_context.paths` for bounded local UTF-8 source files. The default per-file/total context limits are 64 KiB/256 KiB; validated maxima are 1 MiB/4 MiB. Context guidance does not create a new OS read sandbox. Executor effort remains task-selectable (`medium` in the example); reviewer freshness and identity requirements are unchanged.

Optional per-reviewer `review_mode` is `interactive` (default) or `one_shot`. One-shot changes the exact reviewer action by adding `review_mode`, validates CLI `--disable`/`--output-schema` and stable `shell_tool`, then disables that tool and inlines the complete packet. The one-shot reviewer judges a hash-bound snapshot and rejects insufficient evidence rather than exploring the workspace. Top-level `review_context.paths` declares explicit repository-relative or absolute UTF-8 source files with the same default/max byte limits as executor context; every path is shown in owner summary. Existing interactive contracts and canonical actions are unchanged.

Optional `controller_acceptance_mode` is `resume` (default) or `fresh`; fresh acceptance starts a new Kimi session with compact evidence and adds `acceptance_mode` to the controller action. Optional `deterministic_review` checks required/forbidden strings, TSV schemas/unique keys and TSV foreign-key links before semantic review. `declared_evidence_gaps` records known missing verification. Evidence includes normalized `artifact_refs`, repair-review basis/delta and `evidence_gaps`; report adds model/tool calls, per-call sums and `turn.completed` reconciliation.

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

Validation does not create the validation state directory. The migration state directory is nonempty by definition and must not be passed to new-run `validate`. Migration preserves evidence and unresolved actions and never reverse-applies an original change. It recovers available legacy usage from hash-bound Kimi session/Codex JSONL records without another provider call; unrecoverable usage remains unknown and blocks later paid calls. Because v1 stored no secret-content metadata, migration verifies the current original/workspace/Git state and establishes a new non-content secret baseline with trusted digests. It cannot retrospectively detect a same-mode secret edit made before that migration baseline. New invariants apply before another paid call.

## Exit codes

- `0`: all checkpoints accepted and completion declared.
- `2`: invalid contract, unsafe state or failed precondition.
- `3`: runtime/verification failure or exhausted budget.
- `4`: another launcher holds a required lock.
- `5`: exact owner authorization is required.
- `130`: interruption after process-group cleanup and state persistence.

## Development and tests

From the repository root:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover \
  -s tests/supervised-delivery -p 'test_*.py' -v
claude plugin validate plugins/supervised-delivery --strict
```

Fixtures use temporary Git repositories and local fake CLIs with an executable guard against real agents. They cover rejected attempts, same-thread correction, fresh verified review, accepted-only application, resource limits, reconciliation and status-only recovery. They perform no paid/model call and do not substitute for real CLI, discovery, OS/Python matrix or independent-review evidence.

Changes: [CHANGELOG.md](CHANGELOG.md). License: [MIT](LICENSE).
