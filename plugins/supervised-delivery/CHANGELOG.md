# Changelog

All notable changes to the `supervised-delivery` plugin. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow [Semantic Versioning](https://semver.org/) and match `version` in `.claude-plugin/plugin.json`. Releases are tagged `supervised-delivery-vX.Y.Z`.

## [0.5.0] - 2026-12-15

### Verified

- Passed 288 offline tests and strict plugin validation. Fresh acceptance and repair-delta review have no live A/B result yet.

### Added

- Added repair-review basis with previous findings and bounded artifact deltas, normalized artifact refs, explicit evidence gaps and declarative deterministic review rules for strings, TSV schemas, unique keys and foreign-key links.
- Added opt-in `controller_acceptance_mode: fresh`, typed `invalid_controller_decision` recovery through `retry-controller-decision`, and `doctor` for launcher/build identity and saved/current build transitions.
- Added full delegation metrics: model/tool calls, first/last call usage, per-call sums, context occupancy and reconciliation with `turn.completed`.


## [0.4.0] - 2026-12-15

### Verified

- Passed 282 offline tests and strict plugin validation. The positive one-shot smoke completed with a 19,566-token reviewer (one model call, zero shell commands), and the negative smoke correctly rejected wrong content then accepted the correction; each reviewer used one model call and zero shell commands.

### Added

- Added opt-in per-reviewer `review_mode: one_shot` with exact action identity, CLI capability probes, a complete inline evidence packet, disabled `shell_tool` and a launcher-generated JSON Schema verdict. Existing contracts default to interactive review with unchanged action strings.
- Added bounded `review_context.paths` for explicit repository-relative or absolute requirement sources, plus review bundle schema 2 with every required artifact's current content and context-source contents/hashes.
- One-shot reviewers reject insufficient evidence instead of exploring the workspace; fresh rollout identity, evidence binding and accepted-only application remain mandatory.


## [0.3.0] - 2026-12-15

### Verified

- Passed 279 offline tests with no failures or errors and passed strict plugin validation. No live efficiency measurement is claimed for this version.

### Added

- Added owner-confirmed `amend-budgets` recovery with increase-only contract checks, legacy budget-failure support, wall-deadline extension, journaled crash recovery and no repetition of completed roles.
- Added cached/uncached usage accounting, non-secret historical role profiles, minimum-chain and historical p95 forecasts, explicit admission-only budget semantics, and usage details in status/report output.
- Added deterministic hash-bound review bundles with tracked diff, changed text-file contents and raw check logs, plus bounded optional `executor_context.paths` and `executor_check_policy: launcher_only`.

### Changed

- Controller, executor and reviewer prompts now receive role-specific UTF-8 projections; resumed controllers use compact evidence references. Reviewers focus on semantic correctness instead of repeatedly auditing launcher-owned invariants.
- Token/cost exhaustion now produces a recoverable `blocked_budget` owner-action state (exit 5) instead of a terminal generic failure. Persisted state/evidence JSON remains byte-compatible; UTF-8 prompt serialization is scoped to prompts and review bundles.


## [0.2.7] - 2026-12-15

### Verified

- Passed 266 offline tests and strict plugin validation. A separately authorized live subscription smoke completed controller planning, executor editing, a local check, fresh reviewer pass, controller acceptance and accepted-only application, with five completed durable intents and no unresolved actions.

### Fixed

- Codex rollout verification now accepts the observed non-interactive `exec`/`codex_exec` origin as well as legacy `cli`/`codex_cli_rs`, and recognizes the current `effort` turn-context key.
- Completed executor reconciliation can recover verified rollout identity and usage into the exact persisted pre-enrichment process, matching the controller recovery behavior.

## [0.2.6] - 2026-12-15

### Fixed

- Reconciliation of a completed legacy controller process can now accept the exact persisted process before identity enrichment. The launcher verifies runtime evidence and then persists the recovered identity/usage instead of requiring contradictory observation bytes.

## [0.2.5] - 2026-12-15

### Fixed

- Kimi session evidence now discovers `agents/main/wire.jsonl`, reads the session-bound `llm config` identity from `logs/kimi-code.log`, and normalizes Kimi 2.10 cache/output usage fields while retaining legacy fixture compatibility.

## [0.2.4] - 2026-12-15

### Fixed

- The Kimi controller now invokes the configured `model_alias` instead of the upstream model name. This preserves the alias's thinking configuration and saved-session identity; preflight checks `max_context_size` in that same selected alias section.

## [0.2.3] - 2026-12-15

### Fixed

- Kimi preflight now requires a positive `max_context_size` in the actual selected model section, catching isolated CLI configuration errors before any role starts.
- A nonzero Kimi controller exit now reports the saved stderr diagnostic directly instead of being masked by a secondary `session.resume_hint` parser error. The durable intent remains available for explicit owner reconciliation.

## [0.2.2] - 2026-12-15

### Added

- Added explicit `subscription` and `metered_api` role access modes. Subscription roles need no provider-spend attestation; metered-API attestations are optional, while legacy attested schema 2 contracts remain compatible.
- Validation now emits an `owner_summary` containing the human-reviewable task, writes, roles, checks, budgets and exact external authorizations.

### Changed

- Owners confirm the readable contract summary rather than interpreting a SHA-256 digest. The agent still passes the validation digest to bind the run to the exact validated bytes.

## [0.2.1] - 2026-12-15

### Fixed

- Separated the Kimi wire provider from the actual service identity. Real controllers now declare and verify service type, vendor, HTTPS endpoint and model alias against the isolated Kimi configuration; provider-spend attestation follows the service vendor rather than an OpenAI-compatible wire label.
- Kimi session verification now checks `modelAlias` and `thinkingEffort`, while Codex roles accept `max` effort.

## [0.2.0] - 2026-12-11

### Added

- Schema 2 contracts with explicit role identity, isolated CLI homes, per-check and total invocation budgets, token/cost admission, provider-spend attestations and machine-readable dry-run confirmation.
- Durable usage/intent ledgers and journaled owner reconciliation for controller, executor, reviewer and external-check outcomes, including cross-run duplicate protection and schema 1 migration.
- Verified Codex reviewer rollout/thread identity bound to checkpoint, attempt and immutable evidence, plus launcher-enforced Kimi/Codex role boundaries and unsafe-flag rejection.
- Environment allowlisting, common-secret omission, bounded process/verdict/evidence capture, full-run deadlines and nested case-insensitive Git metadata protection.
- Isolated Kimi Code and Claude Code loading instructions, a 512×512 PNG icon and discriminating offline readiness regressions.

### Changed

- Reviewer commands now contain only base `codex exec` argv; the launcher generates sandbox, JSONL and `--output-last-message` arguments.
- Unknown external outcomes stop for explicit reconciliation instead of implicit retry. Unknown usage is never treated as zero and blocks the next relevant paid call.
- Plugin discovery support is limited to Kimi Code and Claude Code; role support is limited to Kimi controller and Codex executor/reviewers.
- Codex executor/reviewer examples and offline fixtures use `gpt-6.3-astra` with `medium` effort.

### Fixed

- Removed the unsupported initial-only `--color` argument from Codex resume calls and added separate resume capability validation.
- Made cross-run role deduplication independent of generated session/prompt argv, with fail-closed handling for legacy unresolved role records.
- Added content-free secret-file metadata guards across roles, checks, recovery and apply without reading or hashing secret contents; independent state digests prevent ledger replacement and missing post-crash baselines fail closed.
- Persisted strict stdout JSON usage for metered external checks, validated positive finite estimates/caps, blocked every later paid call after unknown usage and recovered interrupted controller enrichment without duplicate planning.
- Unified dry-run and run repository/home-boundary preflight, rejected equivalent CLI-home aliases and documented the separate validation state required for schema 1 migration.
- Made migration fixtures match the real v1 layout; migration recovers available provider-native usage from hash-bound records and establishes trusted secret-metadata baselines without another provider call.

## [0.1.0] - 2026-12-11

### Added

- A non-interactive launcher with a fresh Kimi controller, one resumable Codex CLI executor, sequential stages, persistent checkpoints and CLI-assigned thread IDs.
- Optional per-stage required_changes manifests, deterministic post-attempt file/string verification and terminal controller fail decisions bound to immutable evidence.
- Full-worktree preflight, an isolated repository copy and accepted-only application to the original after concurrent-change checks; dirty, untracked, ignored and symlinked paths are protected.
- Stage-scoped machine checks, final full definition of done, artifact hashes, fresh independent reviewer processes and attempt-bound JSON verdicts.
- Repository-wide, run and executor kernel locks inherited by child processes, independent timeout watchdogs, full process-group cleanup and redacted output logs.
- Durable executor/checks/review/evaluate phases, Codex thread recovery, stale-evidence invalidation and correction without blindly repeating an interrupted stage.
- Exact-action authorization for external model/reviewer calls, bounded budgets, recovery after launcher exit and an observable status report.
- Role and reviewer prompt templates, an example contract, documentation and stdlib-only tests with local fake CLIs and a pre-launch executable guard against real model calls.
