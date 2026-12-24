# Supervised delivery

> **v0.10.0 adds a universal `workspace_root` multi-repo mode** (phases 0–3: read-only Impact/Coverage discovery -> owner scope approval -> direct edits on owner branches across topological waves -> fresh multi-repo review and deterministic coverage gate) plus pluggable `sources` adapters (`local_files`, external `command` fetchers, host-native MCP file bridges) and check `env` pass-through. Single-`repository` isolated-copy delivery is unchanged. See [Workspace-root multi-repo mode](#workspace-root-multi-repo-mode) and operator procedure in [SKILL.md §10](skills/supervised-delivery/SKILL.md#10-workspace-root-multi-repo-mode-and-adaptive-data-adapters-v0100).

**A resumable, evidence-based controller/executor workflow for coding tasks.** A read-only controller plans coherent reviewed checkpoints; a persistent executor builds ordered vertical slices (up to three parallel lanes per wave) and runs its declared tests; fresh independent reviewers audit reviewed checkpoints and the launcher deterministically aggregates evidence into acceptance. The launcher runs the definition of done, enforces durable and per-checkpoint attempt budgets, and applies only accepted changes.

Discovery is supported for **Kimi Code** and **Claude Code**. Role CLIs are selectable per role — `kimi`, `codex`, and `pi` adapters, including the `pi-muse` wrapper — with no role hardcoded to one CLI.

## Default roles

| Role | Command | Model | Effort |
|---|---|---|---|
| Controller | `kimi` | `k3.2-flash` (alias `kimi-code/k3.2-flash`) | `high` |
| Executor | `pi-muse` | `muse-ember-1.1` via the provider declared in the contract | `max` |
| Reviewer 1 (mandatory) | `kimi` | `k3.2-flash` (alias `kimi-code/k3.2-flash`) | `max` |
| Reviewer 2 (mandatory) | `pi-muse` (`cli: "pi"`) | `muse-ember-1.1` (`provider` same value as executor in `contract.example.json`; `home: "~/.pi-muse/agent"`) | `max` |
| Reviewer 3 (mandatory when `task_size: "L"`) | `pi` (`command: ["pi"]`) | `deepseek-v4.1-flash` (`provider` declared in the reviewer spec, matching its Pi provider config; `home: "~/.pi/agent"`) | `max` |

Mandatory reviewer floor: real contracts (`not offline_fake_enabled()`) MUST contain reviewers matching all mandatory slots — R1: Kimi CLI `model: "k3.2-flash"`, `effort: "max"`; R2: `pi-muse` executable (`cli: "pi"`), bare model `muse-ember-1.1`, `effort: "max"`; R3 (only when `task_size: "L"`): plain `pi` executable (not `pi-muse`), bare model `deepseek-v4.1-flash`, `effort: "max"`. Removing a mandatory reviewer or changing its model/effort fails `validate` with exit 2 (`ContractError`). Extra reviewers (e.g. a Codex reviewer `command: ["codex", "exec"]`, `cli: "codex"`, `model: "gpt-6.3-astra"`, `provider: "openai"`, `effort: "max"`) may be added on top. `one_shot` review mode is supported for Codex and Pi reviewers (default `interactive` for all three default reviewers) and rejected for Kimi reviewers. Every configured reviewer has `required: true`, runs sequentially in `review_phase` in a fresh session, and must return `pass` for `deterministic_ok`. Each reviewer needs its exact `reviewer:<id>:...` string in `authorized_external_actions`.

`task_size` is an optional top-level contract field: `"S"`, `"M"` or `"L"`; when omitted it defaults to `"M"` and is materialized into the validated contract. `max_parallel_executors` defaults to 2 (allowed: 1, 2 or 3). The reviewer floor is enforced on `validate` and fresh `run` of real contracts, and is intentionally bypassed when resuming a run whose `state.json` already exists, in `amend-budgets` old/new contract validation, in `migrate`, and in offline fake tests.

## Guarantees and boundaries

- **Explicit schema 2 contract:** repository, task, done commands, artifacts, allowed/forbidden actions, reviewer requirements, isolated CLI homes, model/provider/effort identities, budgets, wall deadline and exact external authorizations. Every role declares `cli` or leaves it inferred from `command` (`kimi`→kimi, `codex`→codex, `pi`/`pi-muse`→pi).
- **Protected preflight:** HEAD, branch, index/config and worktree state are recorded. Common secret files are neither read nor hashed. Content-free size/timestamp/inode metadata detects later changes, and independently persisted ledger digests prevent rebasing those records after a write. The private workspace contains empty placeholders for them. Existing dirty/untracked/ignored/symlinked paths cannot overlap allowed writes; validation applies the same complete inspection and disjointness checks. **Gitignore-aware universe (`workspace_copy_ignored`):** pure git-ignored directories (no tracked files inside, first path segment outside `allowed_writes` first segments, never `.git`) and ignored single files not matching `secret_file_path` or `allowed_writes` are excluded from tree snapshots, symlink preflight checks, `allowed_writes` scope checks, `apply_accepted` comparisons and base workspace copy. The exclusion lists are frozen once in `preflight.json` (`snapshot_exclusions`) and reused on resume (even if `.gitignore` changes mid-run); legacy saved runs lacking the key keep legacy full-tree snapshots. Optional `workspace_copy_ignored` (array of up to 32 repo-relative git-ignored untracked paths, default `[]`, shown in `owner_summary` and executor context, canonical role actions unchanged) physically copies listed dependency directories into the isolated workspace so local build/test/typecheck commands can run with real dependencies without touching source dependencies — copied ignored content stays invisible to snapshots/scope and is never published to the source repository. `workspace_copy_ignored` entries must be covered by snapshot exclusions, exist on disk at preflight and not be symlinks themselves (`ContractError`, exit 2 before any role call; rejected on legacy schema 1 baseline migration). Gitignored directories are also skipped by `secret_metadata` walks (file-level secrets outside them, including gitignored `.env`, remain tracked and protected by `guard_secret_files`). New parent directories of allowed files are accepted and applied automatically without adding bare directory patterns to `allowed_writes` (each changed file/symlink is still matched individually; unrelated empty directories and disallowed files still fail scope enforcement).
- **Accepted-only application:** acceptance is persisted before `applying`. Journaled backups, no-overwrite renames and existing-file exchanges protect concurrent owner edits and interrupted recovery. The launcher performs no original-worktree Git mutation.
- **Verified identities:** Kimi session wire/log (model, alias, `thinkingEffort`), Codex rollout (session metadata, latest turn context, model/provider/effort, cwd, originator, thread) and Pi session files (header id/cwd, model/provider/thinking level) are checked against the contract. Reviewer sessions/threads are always fresh; verdicts bind checkpoint, attempt, immutable evidence digest, thread/session and identity digest. Identity is rechecked at acceptance and apply.
- **Separated Kimi wire and service identity:** Kimi roles declare wire `provider` separately from `service_type`, `service_vendor`, HTTPS `service_endpoint` and `model_alias` (these service fields are Kimi-only). The launcher checks the isolated Kimi model/provider configuration, requires positive `max_context_size` in the selected model section, strips `[[hooks]]`/`[hooks]` tables from the isolated Kimi home `config.toml` (in `prepare_homes` and effort setup, preserving mode and `[thinking]` sections, so inner workers never inherit global Stop/PostToolUse hooks), sets `[thinking] effort` in it before spawn, and verifies model, alias and `thinkingEffort` in the saved session. An OpenAI-compatible provider label is not proof of the Moonshot/Kimi service. An optional spend attestation follows the declared service vendor.
- **Enforced role configuration:** generated profiles/flags bound each role — Kimi controller and interactive reviewer `Read,Grep,Glob`; Kimi executor `Read,Grep,Glob,Edit,Write,Bash` inside the isolated copy; Codex reviewer `read-only`, Codex executor `workspace-write` with network disabled; Pi tool allowlists (`read,grep,find,ls` for controller/interactive reviewer, plus `bash,edit,write` for executor, none for one-shot) with `--no-mcp`. Session, bypass, trust, remote/cloud and other weakening user flags fail before spawn. Pi has no built-in OS filesystem sandbox: its boundary is the tool allowlist plus launcher tree/Git/secret snapshot checks. The pi-muse wrapper keeps its own agent directory (the launcher never passes `--agent-dir` to it and never overrides `HOME` for Pi processes); per-role Pi session directories live under the run state. Tree, Git, original and protected-state checks remain defense in depth.
- **Bounded execution with admission-only budgets:** call limits (`controller_turns` 80, `executor_turns` 80, `reviewer_calls` 40, `check_invocations` 400, `wall_seconds` 14400 by default; reviewer `max_calls` defaults to 10, check `max_calls` to 1000) include retries and recovery. Optional token/cost ceilings are enforced **at admission between calls**, not as a hard mid-turn cutoff — one turn can exceed a cap before actual usage is known. Validation never rejects a cap below estimate/p95 forecasts; it exposes `estimate_cap_exceeded` / `historical_cap_exceeded` warnings. Unknown actual usage blocks admission only when a token/cost ceiling is configured or before a metered check; subscription roles without token caps never stop on unknown usage. Raw input/total includes cached input; cached and uncached input are also reported separately. Stdout/stderr capture is 32 MiB per process; session/wire/rollout logs are read up to 64 MiB with streaming/filename-first Codex rollout lookup. The wall deadline covers initialization through apply, and process groups are terminated and reaped.
- **Measured forecasts:** non-secret usage profiles keyed by exact role action power minimum-chain and historical p95 forecasts in `owner_summary`, always exposing `admission_only` semantics. Missing history is explicit uncertainty, not zero.
- **Post-approval session summary and cross-run lessons:** on final completion the launcher writes `session-summary.json` and a `report.md` section with tokens by role and per executor lane, attempt-rejection and first-pass accept metrics and wall time (labelled as including owner waits), and appends one deduplicated metric row to `runs-history.json` (including `task_size` and `reviewers` stats). Per-reviewer verdict and finding stats (`reviewers` in `session-summary.json`, `status --json` and a `report.md` `### Reviewer findings` table) break down P0/P1 findings per reviewer for cross-run model comparison. Curated tag/repo-relevant lessons from `lessons.json` are frozen once per run in `state["lessons_snapshot"]` and injected read-only into `context.lessons` of planning turns only, never overriding verbatim spec. See [Post-approval summary and lessons](#post-approval-summary-and-lessons).
- **Efficient independent evidence:** a deterministic hash-bound review bundle carries the tracked diff, changed text-file contents and raw checks. Fresh reviewers focus on semantic requirements rather than re-auditing launcher-owned invariants. `repair_review` unions open findings across all prior rejecting reviewers with engine tracking IDs, `previous_correction`/`previous_failures` and delta/full flags. `one_shot` (Codex/Pi) inlines the packet with tools disabled; `needs_evidence` escalates the reviewer to interactive Read tools inside the review phase instead of rejecting product code. Role-specific UTF-8 projections show `required_changes`, verbatim `spec_paths` sources and `contract_matrix` rows.
- **Planning quality (Author Pre-Flight Contract Matrix + slice-first inside reviewed checkpoints):** frozen per-run policies in `state["policies"]` default new runs to `review_policy: "final_only"`, `verdict_format: 2`, `executor_check_policy: "executor_must_test"` and `controller_review_policy: "aggregate"` (explicit contract fields override; old saved runs lacking `policies` backfill once to legacy `every_stage` / `1` / explicit-or-`launcher_only` / `llm_evaluate`). In `final_only` the controller emits ONE `final: true` checkpoint (selecting ALL DoD checks and artifacts) whose `instruction` orders narrow internal vertical slices (~50–150 lines build guide); the executor builds and tests each slice inside one persistent session and the launcher pays one check pass + one external review + one atomic apply. `milestones` supports 2–3 reviewed milestone checkpoints; `every_stage` is explicit legacy. On first plan the controller emits `contract_matrix` row objects (`id, spec_ref, field_case, input_units_null, formula_guard, expected, test_spec`); stages reference `matrix_rows` IDs. Red launcher checks short-circuit directly to a deterministic correction on the same executor session with zero reviewer or controller calls. Reviewers report ALL confirmed P0/P1 defects (no 5-cap; missing tests only for cited matrix/spec rows; P2 in `notes`). Parallel waves (2 or 3 lanes, bounded by `max_parallel_executors` 1..3) require pairwise disjoint `writes` for every pair in one shared isolated workspace and one combined check/review/apply cycle per wave. Inter-role free text is pinned to English in all root and `templates/v2/` templates (verbatim spec quotes keep source language); owner-facing summaries stay in the owner's language.
- **Durable recovery:** common intent records, atomic state, append-only events, role logs and revisioned evidence survive interruption and compaction. A known completed result recovers without repetition. An unknown controller, executor, reviewer or external-check outcome requires explicit owner reconciliation.
- **Secret minimization:** child environments use an allowlist and CLI homes are isolated from repository/state (non-Pi homes pairwise distinct; Pi homes may be shared). Output, prompts, corrections and reports are redacted as defense in depth. No credentials belong in contracts, prompts, source or tests.

The launcher is not a general OS security sandbox. Kimi profiles, Codex sandbox modes and Pi tool allowlists provide the enforced role boundaries; generated tools still execute local code. Codex `read-only` restricts writes but not reads to the workspace, `workspace-write` can permit writes in shared temporary directories outside the repository, and Pi has no OS sandbox at all. Authentication files, original/state write protection outside the CLI's writable roots and unusually named secret-bearing source files therefore require an owner-approved external OS sandbox. It must preserve trusted CLI authentication while denying generated tools credential access. Use trusted CLIs, repositories and contracts; run the entire launcher inside that sandbox for hostile workloads.

## What it runs and sends

The launcher runs the configured controller, executor lane(s), fresh reviewers and definition-of-done commands locally. Role prompts contain the task contract projection, repository/workspace paths, checkpoint instructions and relevant evidence. Reviewer and evaluation inputs can contain the diff, changed-path metadata and bounded changed-file contents, raw logs, required artifacts, owner-declared `review_context.paths`, check results, artifacts, bounded process logs and prior verdicts. Optional `spec_paths` (including files outside the target repo) are snapshotted at validation/start into `state["spec_sources"]` and their verbatim content and sha256 are sent in role prompts; optional `executor_context.paths` sends bounded UTF-8 source contents. When relevant prior-run lessons exist, initial planning prompts carry frozen `context.lessons` text from `state["lessons_snapshot"]` to the controller provider (never on `evaluate` turns). Those prompts and inputs are sent to the model providers explicitly identified in the contract; local checks are not model calls, and a check is externally authorized separately when `external_call` is true. Non-secret numeric usage profiles are stored locally without repository/task text. `lessons.json` stores operator-curated, redacted lesson text (no secrets/customer data) locally under `$XDG_STATE_HOME/supervised-delivery`; `runs-history.json` stores per-run token/attempt metrics and the repository path locally.

Common secret files are not opened, copied with content or hashed. Only their paths and non-content metadata are retained for change detection, and workspace placeholders are empty. Child environments use an allowlist and role homes are separate. This does not make repository source, task text, paths or process output non-sensitive: inspect the contract and evidence before authorizing a provider call. Redaction is defense in depth, not a substitute for the external sandbox boundary described above.

## Requirements

- macOS or Linux, Python 3.9–3.13, Git and POSIX `flock`/process groups. CI covers Python 3.9, 3.10, 3.11, 3.12 and 3.13 on Ubuntu 24.04 and Python 3.9 and 3.13 on macOS (smaller macOS matrix keeps concurrent arm64 hosted runner demand down); every declared combination needs actual CI evidence.
- Kimi Code with `-p`, `-S`, `--agent-file` and `stream-json`. Local command-shape baseline: Kimi 2.10.0; see the [command reference](https://www.kimi.com/code/docs/en/kimi-code-cli/reference/kimi-command.html). The isolated config must define a positive `max_context_size` in the actual `[models."<model>"]` section selected by `--model`; preflight checks it before a role starts.
- Codex CLI with `exec`, `exec resume`, `--model`, `model_reasoning_effort`, both sandbox modes, `-C`, JSONL and `--output-last-message`. One-shot reviewers additionally require `--disable`, `--output-schema` and stable `shell_tool` capability. Local command-shape baseline: Codex 0.177.3; initial and resume capabilities are probed separately, and one-shot capabilities are probed before spawn.
- Pi CLI (`pi` or `pi-muse`) probed via `--help` for `--mode json`, `--print`, `--model`, `--thinking`, `--session-dir`, `--session-id` and `--tools`. Plain `pi` accepts `--agent-dir`; the `pi-muse` wrapper fixes its own agent directory, so the launcher never passes that flag to it and never overrides `HOME` for Pi processes.
- A standard repository with a local `.git` directory and no repository-local `core.worktree`. Linked worktrees and `.git` symlinks are rejected; symlinks are also rejected in tracked files or non-ignored untracked paths (symlinks inside pure git-ignored directories excluded by `snapshot_exclusions` are outside the isolated snapshot). Every case variant of a nested `.git` segment is forbidden in declarations and actual changes; `.github` and `.gitignore` remain legitimate paths.
- Existing owner-only, nonempty real CLI homes outside and disjoint from repository/state (non-Pi homes pairwise distinct; Pi roles may share a home such as the pi-muse default `~/.pi-muse/agent`). Every real role declares `access_mode: "subscription"` or `"metered_api"`. Subscription roles must not contain `provider_spend_limit`. Metered-API roles may contain a non-secret attestation with provider, positive cap, currency and confirmation time; it is optional and is not billing API verification. Legacy schema 2 contracts with an attestation but no mode remain valid as `metered_api`.
- For subscription access, clone the complete native authentication setup into each isolated home rather than creating placeholders. Kimi needs its `config.toml`, `credentials/` and `oauth/`; Codex needs `auth.json` and `config.toml` (if Codex uses macOS Keychain via `cli_auth_credentials_store = "auto"` with no `auth.json`, provide `auth.json` or verified keyring access for that isolated home — isolated Codex Keychain homes are unverified). Preserve owner-only permissions, copy secrets without printing them, and never put them in the contract, prompt, logs or tests. A config-only home is not sufficient when the native CLI stores subscription credentials separately.

No Python packages are needed. The launcher never installs a missing CLI or dependency.

## Workspace-root multi-repo mode

Start with a `workspace_root` contract (instead of `repository`) when work spans several independent git repositories under a common root that may itself not be a git repository and the affected repo set is not known in advance:

- **Phase 0 (deterministic, zero LLM calls):** validates `workspace_root` (real non-symlink dir, `state_dir` outside it), ingests `sources` and `workspace_config.rule_files`, and inventories local git roots (`max_scan_depth` default 3, range 1..8, `repo_scan_depth` alias; accepts real `.git` directories and real `.git` gitfile worktrees resolving to their own root; symlink `.git` and broken pointers skipped; honors `exclude_dirs`, `excluded_repos`, `dead_repo_names`, `excluded_repo_paths`). `sources` (usable in both workspace and single-`repository` contracts) supports three kinds: `local_files` (non-secret non-symlink UTF-8 files, hard caps 512 KiB/file and 256 KiB total per entry — overrides may only lower caps), `command` (external fetcher/courier configured by contract — runs only at ingestion/refresh, optional relative `cwd` inside contract dir, cap `source_max_bytes` default 1 MiB / max 4 MiB with `max_output_bytes` alias, authorized by exact `source:<id>:{"command":...,"timeout_seconds":...}` canonical action which also carries `"cwd"` when set, exact raw stdout stored atomically `0600`, cached so resume never re-fetches) and `mcp_bridge` (host session writes native MCP result to `input_file` — absolute or `state_dir`-relative; relative bridge files may pre-exist in fresh `state_dir`; launcher checks non-symlink regular file, non-secret path, UTF-8/size/optional `expected_sha256` and copies atomically `0600` — launcher never starts MCP servers or touches tokens).
- **Phase 1 (read-only discovery -> owner gate):** a read-only `discovery` role (`Read,Grep,Glob`) returns an Impact/Coverage Map. Launcher verifies on disk every evidence path/line/symbol, requires every `required_coverage_repos` entry (`change` with safe `allowed_writes`, `expected_branch` and declared `checks`, or `not_required` with non-empty reason and verified evidence), enforces `dead_repo_names`/`excluded_repo_paths` and `required_coverage_spec_items`, and retries invalid maps with specific feedback inside bounded `discovery_turns`. Valid maps are saved to `impact-map.json` with `suggested-scope.json` and `run` exits **5** (`phase: awaiting_scope`, `pending_owner_action.kind: scope_approval`) before any product write. `spec_gaps` from discovery are recorded for the spec author/analyst; `approve-scope` accepts `assumptions` (clarification answers injected into executor and reviewer inputs) and `spec_gap_policy` (`proceed` or `require_assumptions`).
- **Scope approval:** `approve-scope --state-dir DIR --scope-file scope.json` (dry-run prints `scope_sha256` and performs zero writes) then `--confirm-scope-sha256 <digest>`. Scope entries carry `repo`, `expected_branch`, `base_branch`, `allowed_writes` (literal first segment), `checks`, `depends_on` (acyclic DAG — cycles rejected) and optional instructions/commit title. Scope approval under `run.lock` freezes state to `preflight_scope` and `ready`.
- **Phase 2 (owner branches, direct worktrees):** branch preflight checks current branch == `expected_branch` using read-only git; on mismatch `run` exits **5** with `pending_owner_action.kind: branch_required` and `owner_line` rendered from `workspace_config.branch_required_template`. Launcher never creates branches, commits or stages files, and never makes scratchpad copies. Per-repo baselines (snapshots + non-secret backups of pre-existing dirty/untracked files) are frozen before edits. Execution runs topological `depends_on` waves with parallel repo lanes bounded by `max_parallel_executors` (`1..3`) and persistent per-repo executor sessions. Wave-gate and final DoD checks run with optional check `env` (e.g. `JAVA_HOME`, `JAVA_TOOL_OPTIONS`) and are bound to per-repo tree hashes at completion. Out-of-scope non-git/non-secret edits are restored from baseline or moved to `state_dir/quarantine/` and corrected on the failing repo's session; `.git`, secret and symlink violations abort fail-closed. Mid-run `SCOPE_EXPANSION_REQUEST` markers with verified on-disk evidence stop with `kind: scope_expansion` for owner `approve-scope-expansion`; completed repos and sessions are preserved.
- **Phase 3 (fresh review, coverage gate, owner handover):** fresh independent reviewers from the same reviewer panel (including the mandatory reviewer floor on real contracts) review the diff against `run_baseline` (excluding owner's pre-existing dirty edits) with `cwd` at `workspace_root` and hash-bound verdicts. Completion requires current-tree green checks, all required reviewers `pass` on current evidence and deterministic `coverage_ok` (computed from measured diffs, verified evidence and owner `record-coverage-notes` entries — never model prose). Code is already in owner worktrees; no apply step runs. The launcher writes `owner-commit.sh` (`bash -n` checked, never executed by launcher; one commit per changed repo, `git add --` with only explicit changed files, never `git add .`) and presents `handover_table` (`branch`, `from_branch`, `commit_title`), reviewer stats and token summary for the owner.

Workspace CLI commands (all writes exclusive-locked and digest-confirmed; dry-run has zero state writes):

```bash
python3 plugins/supervised-delivery/skills/supervised-delivery/supervised_delivery.py validate contract.json --state-dir /abs/state --json
python3 plugins/supervised-delivery/skills/supervised-delivery/supervised_delivery.py run contract.json --state-dir /abs/state --confirm-contract-sha256 <digest>
python3 plugins/supervised-delivery/skills/supervised-delivery/supervised_delivery.py approve-scope --state-dir /abs/state --scope-file scope.json --json
python3 plugins/supervised-delivery/skills/supervised-delivery/supervised_delivery.py approve-scope --state-dir /abs/state --scope-file scope.json --confirm-scope-sha256 <scope-digest> --json
python3 plugins/supervised-delivery/skills/supervised-delivery/supervised_delivery.py approve-scope-expansion --state-dir /abs/state --request-id <id-from-stop> --delta-file delta.json --dry-run --json
python3 plugins/supervised-delivery/skills/supervised-delivery/supervised_delivery.py approve-scope-expansion --state-dir /abs/state --request-id <id-from-stop> --delta-file delta.json --confirm-request-sha256 <request-digest-from-dry-run> --json
python3 plugins/supervised-delivery/skills/supervised-delivery/supervised_delivery.py record-coverage-notes --state-dir /abs/state --file notes.json --confirm-notes-sha256 <digest> --json
python3 plugins/supervised-delivery/skills/supervised-delivery/supervised_delivery.py refresh-sources --state-dir /abs/state --confirm-refresh-sha256 <digest> --json
```

`status --json` includes `session_summary` (with `reviewers` stats and workspace `coverage_table`/`coverage_ok`), `coverage_table` and `coverage_ok` read-only. Engine code contains no hardcoded repository names, chain lists, courier paths or MCP server names; workspace-specific policy comes from contract config and snapshotted rule files.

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

The result includes `owner_summary`, resolved paths, CLI capabilities, planned calls, maximum counts and `contract_sha256`. Validation starts no role/check and performs no product/state write; an optional token cap below the estimate/p95 forecast is a warning there, not a rejection. Render `owner_summary` for the owner in their language, including the exact writes/actions, model roles and access modes, checks, budgets (including `max_parallel_executors`), `task_size`, mandatory reviewer models and external authorizations. Ask «Запускаем этот контракт?» or its equivalent; the owner confirms the readable summary, not the hash. After explicit confirmation, the agent passes the emitted digest to bind the run to those exact validated bytes. Never ask the owner to compare or retype it:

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
- `quality` reports `accepted_attempts`/`rejected_attempts`, `attempt_rejection_rate` (rejected/decided attempts — not code volume), `first_pass_accept_rate` (first product attempt accepted per decided checkpoint), `reviewer_calls_total` and actual `corrections`. `wall_seconds` is accompanied by `wall_time_note` stating it includes owner waits. Run state also freezes `policies`, `spec_sources`, `contract_matrix` and `lessons_snapshot` in `state.json`.
- `task_size` and `reviewers` report per-reviewer review outcomes for model comparison (`model`, `provider`, `effort`, `cli`, `command`, `total_tokens` from `tokens.by_role["reviewer:<id>"]` or `null`): `verdicts` (`pass`, `reject`, `needs_evidence`, `invalid`), `findings_by_severity`/`findings_total` (all findings in valid verdicts; v2 P2 items are auto-demoted to `notes` before persistence, so they are not blocking findings — `notes_total` counts notes) and non-repeat `new_findings_by_severity`/`new_findings_total` (findings with `kind != "prior_open"`, i.e. first-pass findings plus new `fix_regression` items) alongside `prior_open_repeats`, with `findings_total == new_findings_total + prior_open_repeats`. Counts are computed purely from compact `review_summary` records written onto decided attempts (`accepted`/`rejected`/`failed`) at decision time from the already-verified in-memory evidence — `session_summary`, `report` and `status` never reload evidence files from disk, and `status` stays read-only. Red-check short-circuit attempts record an empty `review_summary` and add zero findings; attempts from runs resumed from pre-v0.8 builds that lack `review_summary` contribute zero. Reviewer identity metadata is frozen in `state["reviewer_specs"]` (backfilled on resume of older runs). False-positive labels are not invented — compare models across runs via `runs-history.json` `reviewers` (plus `task_size` and model identity) and combine with `first_pass_accept_rate` and `reviewer_calls_total`. `report.md` renders the same numbers in `### Reviewer findings` and plain `status` prints one `REVIEWER_STATS=<id> ...` line per reviewer without writing any files.

The operator session turns reflection into cross-task learning without extra launcher model calls (real subcommand `lessons`):
- Add 1–8 generalizable lessons per call (≤600 chars after redaction, max 100 stored; casefold-duplicate text merges tags, appends `source_run_id` to `source_run_ids` keeping first `source_run_id`, increments `confirmations`):
  ```bash
  python3 plugins/supervised-delivery/skills/supervised-delivery/supervised_delivery.py \
    lessons --text "Pin units and rounding per product in the contract matrix" \
            --add /absolute/path/lessons-to-add.json --source-run-id <run-id> --json
  ```
  `--add` accepts a JSON list of strings or `{"text": ..., "tags": [...]}` objects (or `{"lessons": [...]}`); running `lessons` with neither flag lists stored lessons. Eviction above 100 keeps higher `confirmations` first, restoring store order. At new-run init the launcher freezes `state["lessons_snapshot"]` by tag/repo relevance (top 3, ≤1200 summed text chars, `continue` past oversized candidates; `general`-tagged only when task tags empty) and injects it ONLY into `phase == "plan"` `context.lessons` — identical on plan crash-retries and absent on `evaluate`. A corrupt lessons file fails open to `[]`.
- Every completed run appends a deduplicated row to `runs-history.json` (last 100 runs, in `$XDG_STATE_HOME/supervised-delivery`): token totals, `accepted_attempts`/`rejected_attempts`, `attempt_rejection_rate`, `first_pass_accept_rate`, `checkpoints_total`, `stack_tag`, `lessons_injected`, `task_size` and `reviewers`. Use these with `first_pass_accept_rate` and `reviewer_calls_total` to check whether reviews actually converge in 1–3 stages; propose retiring unhelpful lessons to the owner.
- Proposals to edit `SKILL.md`, templates, global configs or hooks are presented as concrete patches and applied only with owner approval. Preventable process incidents are appended by the **outer operator session only** (never the launcher) to `~/.claude/incidents.md` after Grep-dedup of open entries for the same cause, in exact one-line format `YYYY-MM-DD supervised-delivery: <cause/what happened>, owner quote «...» verbatim only if genuinely spoken (omit otherwise), consequence.` followed by the status tag written as square brackets containing the word `open`. Never write that literal bracketed tag in comments or docs (the `incidents-open.py` regex counts every occurrence), and never invent owner quotes.

### Exact external authorization

Role actions include command, model, provider and effort as compact JSON; Kimi service type, vendor, endpoint and model alias are included when declared (`cli` itself is not part of the action string). The example contract authorizes these canonical role actions (plus the executor action noted below):

```text
controller:{"command":["kimi"],"model":"k3.2-flash","provider":"openai","effort":"high","service_type":"kimi","service_vendor":"moonshot","service_endpoint":"https://api.kimi.ai/coding/v1","model_alias":"kimi-code/k3.2-flash"}
reviewer:kimi:{"command":["kimi"],"model":"k3.2-flash","provider":"openai","effort":"max","service_type":"kimi","service_vendor":"moonshot","service_endpoint":"https://api.kimi.ai/coding/v1","model_alias":"kimi-code/k3.2-flash"}
```

The executor action uses the same compact format with the `pi-muse` command, `muse-ember-1.1` model and `max` effort; its exact provider value is the one declared in `contract.example.json` (see `authorized_external_actions` there and in `owner_summary`). The exact `reviewer:pi-muse:...` action for the second mandatory reviewer is already in `contract.example.json` `authorized_external_actions` (compact JSON `command` `["pi-muse"]`, `model` `muse-ember-1.1`, the same `provider` value as executor, `effort` `max`). For `task_size: "L"`, also declare the plain `pi` `deepseek-v4.1-flash` reviewer in `reviewers` (`id: "pi-deepseek"`, `command: ["pi"]`, `cli: "pi"`, `provider` matching that model's Pi provider config — the executor's provider in `contract.example.json` serves `deepseek-v4.1-flash` there — `home: "~/.pi/agent"`, `effort: "max"`, `access_mode: "subscription"`, `review_mode: "interactive"`, non-empty `requirements`, `required: true`) and add its exact `reviewer:pi-deepseek:<compact-json>` action with `command` `["pi"]`, `model` `deepseek-v4.1-flash`, that `provider` and `effort` `"max"` (if you choose another `id`, prefix `reviewer:<that-id>:`; `validate` prints the exact missing action string to add when authorization is absent).

Put the complete string in `authorized_external_actions`. Every role requires one. Checks require one unless explicitly `external_call:false` (a check action is `check:<id>:` followed by compact JSON of its exact argv). The launcher generates model, sandbox, session, mode, tool and verdict arguments; reviewer commands do not contain `{output}`.

A check with `estimated_tokens` or `estimated_cost_usd` is metered. It must write exactly one JSON object to stdout and no other stdout text, with a `usage` object such as:

```json
{"usage":{"input_tokens":1,"output_tokens":0,"total_tokens":1,"cost_usd":"0.01"}}
```

The usage is persisted in the check's `process.json` and reconciled before another paid role/check is admitted. Missing or malformed usage is unknown, not zero; it blocks the next paid call only when a token/cost ceiling is configured (or before a metered check). Token/cost estimates and configured ceilings must be positive finite values. Cached input remains part of raw input/total; uncached input is a separate informational metric, not an automatic subscription-price conversion.

`task_size` and `max_parallel_executors` are top-level contract fields, not members of frozen `state["policies"]`. `task_size` is `"S"`, `"M"` or `"L"` (default `"M"` when omitted; materialized into the validated contract and `state["task_size"]`, drives whether the third plain-`pi` `deepseek-v4.1-flash` reviewer is mandatory, and is recorded in `session_summary` and `runs-history.json`). `max_parallel_executors` allows `1`, `2` or `3` (default `2`); values outside `1..3` (or booleans/strings) fail validation.

Optional policy fields (validated when present, never materialized into raw contract defaults, frozen in `state["policies"]` for the run):
- `executor_check_policy`: `"executor_must_test"` (new-run default — executor MUST run declared test checks and see exit 0 before finishing; v2 `templates/v2/executor.md` enforces this prose rule), `"launcher_only"` (explicit opt-in for non-code tasks; launcher runs checks) or `"run_before_launcher"`.
- `review_policy`: `"final_only"` (new-run default: one `final: true` checkpoint containing ordered internal slices), `"milestones"` (2–3 reviewed milestones) or `"every_stage"` (per-stage review).
- `controller_review_policy`: `"aggregate"` (new-run default: deterministic auto-accept when `deterministic_ok` and rollout verified, deterministic batched reject from structured reviewer findings with zero LLM `evaluate` calls; red checks also short-circuit without LLM calls) or `"llm_evaluate"` (controller evaluates each reviewed attempt). Explicit `"verdict_format": 2` (default new runs) uses `templates/v2/`, the exact 9-key verdict (`pass`/`reject`/`needs_evidence`, structured findings, P2 auto-demote to `notes`) and bounded protocol retries (≤2 per reviewer per product attempt, persisted counters, fresh sessions, never resuming executor on format errors; identity errors fail closed). Exhausted retries or `needs_evidence` stop with exit 5 `awaiting_owner` (`reviewer_protocol_failed` or `reviewer_evidence_blocked`); after owner action resume via `resolve-review-block --state-dir DIR --json` followed by `run`.
- `spec_paths` (external paths allowed; non-symlink UTF-8 regular files ≤512 KiB each / ≤256 KiB total snapshotted into `state["spec_sources"]`) and `contract_matrix` / `matrix_rows` (structured Pre-Flight rows projected by IDs). `budgets.max_attempts_per_checkpoint` (default 3) caps product attempts per checkpoint.

`executor_context.paths` provides bounded local UTF-8 source files (default 64 KiB/file, 256 KiB total). Canonical `role_action` strings are unchanged by prompt/template/schema edits — changing only policies/templates does not alter the canonical action unless `review_mode` or `controller_acceptance_mode` identity fields change.

Optional per-reviewer `review_mode` is `interactive` (default) or `one_shot` (Codex/Pi reviewers only). One-shot changes the exact reviewer action by adding `review_mode`, inlines the packet (`packet.repair_review` and `packet.contract` matrix/spec sources included) and disables tools; `needs_evidence` switches that reviewer to interactive mode inside review. Codex and Pi reviewer prompts (both modes) are passed in full via stdin rather than argv/file stubs, so large packets/specs remain readable with tools disabled. Top-level `review_context.paths` declares explicit UTF-8 source files; every path is shown in owner summary. Existing interactive contracts and canonical actions are unchanged.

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

Budget exhaustion — including reaching `max_attempts_per_checkpoint` product attempts (`phase: "executor"`, `status: "blocked_budget"`, `pending_owner_action.budget: "max_attempts_per_checkpoint"`, `pending_correction` preserved) — creates `blocked_budget` and exit 5. Raise budgets (for `max_attempts_per_checkpoint` a legacy contract without the key may add it above effective default 3; other budget keys cannot be added/removed; all budgets increase-only), then validate the amended bytes using a separate **empty** validation state. Use that validation digest for the journaled amendment:

```bash
python3 plugins/supervised-delivery/skills/supervised-delivery/supervised_delivery.py \
  validate /absolute/path/contract-more-budget.json --state-dir /absolute/path/empty/amend-validation --json
python3 plugins/supervised-delivery/skills/supervised-delivery/supervised_delivery.py \
  amend-budgets /absolute/path/contract-more-budget.json --state-dir /absolute/path/existing-state \
  --confirm-contract-sha256 <digest-from-validate> --json
```

Amendment rejects decreases, added/removed non-special budget fields and every non-budget change. It verifies original/workspace/Git/evidence state, unresolved intents and owner-confirmed bytes; it starts no role/check and writes no product file. Journal replay covers interruption between state and contract writes and is idempotent. `wall_seconds` can extend but never shorten the deadline. On success `amend-budgets` sets `status: "ready"` without changing `phase`; for an attempt-cap stop (`phase` stays `"executor"`, `active_attempt` null, `pending_correction` preserved) resuming `run` with the amended contract immediately enters `executor_turn` with the correction and does not repeat completed external calls. Legacy 0.2.7 budget-failed runs are eligible. A hard mid-turn provider token cutoff remains unclaimed.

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
- `2`: invalid contract, unsafe state or failed precondition (including invalid `spec_paths` at preflight).
- `3`: runtime/verification failure or fail-closed reviewer identity/rollout violation.
- `4`: another launcher holds a required lock.
- `5`: owner decision needed — exact external authorization, budget amendment (including `max_attempts_per_checkpoint` cap), invalid controller decision or reviewer protocol/evidence owner stop (`resolve-review-block` then `run` for the last two review kinds).
- `130`: interruption after process-group cleanup and state persistence.

## Development and tests

From the repository root (parallel stdlib runner — default `min(8, cpu_count)` workers, one test per atomic claim, verifies exact result/discovery counts; platform-conditional skips count in `testsRun` and are allowed, while missing or duplicate results fail):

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
