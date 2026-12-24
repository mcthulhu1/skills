# Changelog

All notable changes to the `supervised-delivery` plugin. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow [Semantic Versioning](https://semver.org/) and match `version` in `.claude-plugin/plugin.json`. Releases are tagged `supervised-delivery-vX.Y.Z`.

## [0.10.2] - 2026-12-24

### Changed

- Mandatory reviewer floor now requires all three reviewers for **every** `task_size` (`S`, `M` and `L`): Kimi `k3.2-flash` `effort: max`, `pi-muse` `muse-ember-1.1` `effort: max`, and plain `pi` `deepseek-v4.1-flash` `effort: max` (previously the plain-`pi` DeepSeek reviewer was required only for `task_size: "L"`). Fresh real contracts omitting DeepSeek now fail `validate`/`run` with exit 2 `ContractError`; resume of an existing `state.json`, `amend-budgets`, `migrate` and offline fake runs still bypass the floor unchanged.
- `contract.example.json` now includes the `pi-deepseek` reviewer (`command: ["pi"]`, `provider: "opencode-go"`, `home: "~/.pi/agent"`, `review_mode: "interactive"`, `required: true`) and its exact `reviewer:pi-deepseek:...` canonical action in `authorized_external_actions`, and raises example `budgets.reviewer_calls` from 40 to 60 for three mandatory reviewers. README and `SKILL.md` updated accordingly. Plugin version `0.10.2`.

## [0.10.1] - 2026-12-24

### Fixed

- Baseline backups and scope quarantine (WM-11, WM-19): all non-secret pre-dirty/untracked baseline files are now streamed to `0600` baseline blobs with no silent 16 MiB / 256 MiB skip, so out-of-scope restore never overwrites owner pre-dirty edits with `HEAD` bytes (missing backup for a pre-dirty path fails closed instead). Deleting an out-of-scope baseline directory restores all baseline files inside it (including pre-dirty untracked files and baseline directory modes), leftover new empty directories are moved to quarantine instead of raising an unrecoverable `DeliveryError`, and executor lanes writing into non-target scope repos have those writes quarantined/restored against pre-turn snapshots (`turn_isolation_guard`).
- Branch/HEAD drift handling (WM-12): branch/HEAD checks run before every reviewer turn and every individual check in addition to executor/check batch starts; branch or HEAD drift routes to exit 5 `awaiting_owner` with `branch_required` or `head_drift` (via `ScopeOwnerStop`, preserving `awaiting_owner` state across `Delivery.run`) instead of exit 3 `status: failed`, while index-only changes (`git add`) still fail closed.
- Scope approval recovery and digest binding (WM-08, WM-09, WM-12): `approve-scope` with `"rebaseline": true` is now reachable from `head_drift`/`branch_required` `awaiting_owner` stops; omitted `expected_branch` resolves from current branch (explicit `""` still rejected); `base_branch` defaults to `default_base_branch` or `main` and `suggested-scope.json` no longer emits empty `base_branch`; `coverage_notes` are included in `scope_sha256` digest payload; `require_assumptions` rejects bare-string assumptions that would self-answer a gap; `discovery_turns` budget exhaustion on invalid maps stops with `discovery_blocked` instead of `budget_amendment`.
- Relative path resolution and original contract dir (WM-02, WM-04, WM-07): `approve-scope`, `record-coverage-notes`, `amend-budgets`, `refresh-sources` and resume `__init__` revalidate relative `workspace_root`/`repository`/`local_files`/`spec_paths` against the original `contract_path` directory instead of `state_dir`, while `mcp_bridge` relative `input_file` consistently resolves against `state_dir` on initial ingest and refresh (declared relative bridge inputs are whitelisted in fresh `state_dir` emptiness checks).
- Source adapters (WM-02, WM-03, WM-04): legacy `repository` contracts now ingest `sources` into `spec_sources`/`spec_source_records` for role prompts, and `refresh-sources` supports legacy runs (refusing after workspace-copy edits); `command` accepts validated relative `cwd` (included in canonical `source:` action only when set) and `source_max_bytes` (default 1 MiB, max 4 MiB; `max_output_bytes` alias); `local_files` overrides bounded at 512 KiB/256 KiB; `mcp_bridge` rejects secret file paths (`secret_file_path`) and writes snapshots atomically via `os.replace`; `refresh-sources` keeps `spec_paths` provenance records alongside adapter records.
- Workspace config and git worktrees (WM-05): `workspace_config` accepts RFC `max_scan_depth` (default 3, 1..8, `repo_scan_depth` alias), `exclude_dirs`, `excluded_repos` and `source_max_bytes` and scans to the configured depth (BFS beyond level 2); real `.git` gitfile worktrees are accepted in inventory, `light_git_state` and `phase_preflight_scope` while broken/fake pointers are safely ignored.
- Impact Map and evidence validation (WM-06, WM-21): `./` prefix stripped exactly instead of `.lstrip("./")` (dot-directories like `.github` preserved); evidence items resolving to excluded repositories rejected; `line`/`symbol` optional when present verified, `checks` optional (top-level `checks` fallback or first declared check), `summary` optional, `expected_branch` optional; `suggested-scope.json` projects `depends_on` onto change rows so suggested scope passes DAG closure; `commit_title` validated English ASCII and `owner-commit.sh` default title never uses non-ASCII task text.
- Scope expansion verification and CLI (WM-14): markers must carry `line` and/or `symbol` and are verified on disk in an inventoried non-excluded NON-scope repo (invalid line/symbol, missing line/symbol and already-in-scope repo markers ignored without stopping); `approve-scope-expansion` supports `--request-id`, `--delta-file` and `--confirm-request-sha256` alongside `--scope-file`/`--confirm-scope-sha256` aliases, stores `request_id` in the `scope_expansion` stop, binds apply to the matching pending request and consumes it on apply (replay exits 2).
- Review corrections, coverage and completion gates (WM-10, WM-13, WM-15, WM-16, WM-22): review-reject targeted corrections run in topological sub-waves and stay on the checkpoint without appending synthetic `accepted` attempt records with `evidence: None` — active review attempt advances by one per review round (respecting `max_attempts_per_checkpoint`) and `repair_review` is preserved on re-review; all applicable DoD checks (including `repo`-scoped checks targeting scope repos omitted from scope row `checks`) run in final checks and are required green in coverage; `phase_evaluate` verifies evidence file sha256 and blocks completion on deterministic review violations, failed `required_changes` or missing artifacts.
- Durable lane execution on crash resume (WM-13): each lane result is completed and saved immediately as it finishes (persisted `turn_isolation_guard` too); on resume lanes with verified `process.json` and completed intent are recovered without re-running, and unresolved or closed-but-unverified lane intents refuse blind repetition requiring `reconcile` first.
- Check `env` and Codex reviewers / `doctor` / budget estimate (WM-10, WM-15): `check:` authorization is required when `env` is present even with `external_call: false`; `clean_environment` applies `extra_env` after internal defaults so authorized values reach children; legacy `validate` dry-run `planned_calls` and cross-run intent guard use env-bound `canonical_check_action`; Codex reviewers on non-git `workspace_root` get `--skip-git-repo-check`; `doctor` no longer raises `KeyError` when optional `controller` is omitted; `budget_analysis` chain/label reflects discovery and optional controller.
- Round 2 external review closures (WM-02, WM-05, WM-06, WM-09, WM-11, WM-13, WM-14, WM-15, WM-22): `workspace_config.source_max_bytes` is wired as default command source cap in `validate_contract` -> `validate_sources`; `git_state` handles `.git` gitfile worktrees via worktree gitdir + git common dir without `NotADirectoryError` and `snapshot_tree` skips root `.git` gitfiles; literal `"HEAD"` branch normalizes to `None` and any detached HEAD triggers `branch_required` exit 5 instead of passing preflight; expansion markers with explicit `"line": null, "symbol": null` are ignored; reviewer read-only turns use `guard_all=True` whole-workspace content snapshots (root rule files, dot-prefixed root entries, non-scope untracked file content changes); `validate_impact_map` requires `depends_on` targets present as impact map rows; `lane_public_from_saved_process` maps `stdout_sha256`/`stderr_sha256` to executor log hashes so recovered lanes pass `verify_evidence_logs`, and recovered lanes keep their verified expansion requests; failed sub-wave checks during review-reject targeted correction no longer append synthetic `evidence: null` attempts (so `max_attempts_per_checkpoint` bounds review rounds, attempt numbers do not skip, and `repair_review` comes from the last persisted-evidence attempt) and preserve remaining `correction_repos` (failed plus not-yet-run repos) until corrected.

### Changed

- Plugin version `0.10.1` (`plugin.json`, `SKILL.md`, engine `VERSION`). Legacy no-`env` check canonical actions, no-`cwd` `source:` canonical actions, and `repository` isolated-copy delivery defaults are unchanged.

## [0.10.0] - 2026-12-24

### Added

- Universal `workspace_root` delivery mode for working directly on owner branches across multiple independent git repositories from a shared non-git root (no scratchpad repository copies, no `apply_accepted`, launcher Git strictly read-only). Exactly one of `repository` or `workspace_root` is accepted per contract.
- Phases 0–3 in workspace mode: Phase 0 deterministic source ingestion and git inventory (`repo_scan_depth` 1–2, local `.git` dirs only, worktree-pointer/symlink `.git` skipped, `state_dir` outside `workspace_root`); Phase 1 read-only `discovery` role with on-disk evidence (`path`/`line`/`symbol`) verification, `required_coverage_repos` and `required_coverage_spec_items` completeness enforcement, excluded/dead repo blacklist, bounded protocol retries with exact feedback (`budgets.discovery_turns`, `max_discovery_protocol_retries`), structured `spec_gaps` output and stop at `awaiting_scope` (exit 5, `pending_owner_action.kind == "scope_approval"`, `impact-map.json`, `suggested-scope.json`); Phase 2 owner-branch preflight and direct-worktree execution in topological `depends_on` waves with parallel lanes bounded by `max_parallel_executors` (`1..3`), persistent per-repo executor sessions, current-tree wave checks, automatic quarantine/restore of out-of-scope non-git/non-secret writes from per-repo baseline snapshots and non-secret baseline blobs (never `git checkout`/`rm`), fail-closed `.git`/secret/symlink guards, `SCOPE_EXPANSION_REQUEST` verified owner stop and re-run of only targeted repos on check/review failure; Phase 3 combined baseline-diff review by fresh hash-bound reviewers (`cwd = workspace_root`, review bundle excludes owner pre-existing dirty content), current-tree check-green verification and deterministic `coverage_ok` gate (never trusts LLM `coverage_done`), writing `owner-commit.sh` (`0700`, `bash -n` checked, never executed by launcher, `git add -- <explicit changed files>` per repo, one commit per repo, English title, pre-existing dirty files outside our diff excluded) plus `owner-commit-plan.json` and `handover_table` in `session-summary.json`/`status --json`.
- Adaptive `sources` input adapters usable in `workspace_root` and single-`repository` contracts: `local_files` (configurable byte caps), `command` (external fetcher/courier CLI producing exact UTF-8 payload on stdout, authorized by exact `source:<id>:{"command":...,"timeout_seconds":...}` action, raw byte capture without log redaction into `state_dir/spec-sources` mode `0600`, cached in state so resume never re-fetches), and `mcp_bridge` (host session writes native MCP payload to `input_file` with optional `expected_sha256`; launcher validates and copies atomically — never launches MCP servers or handles tokens itself). Provenance recorded in `state["spec_source_records"]` while `state["spec_sources"]` element shape `{path, sha256, content}` stays unchanged. Real environment secret values inside fetched payloads fail ingestion closed.
- Universal `env` map on `definition_of_done.checks` (merged after `clean_environment` into check processes; canonical action includes sorted `env` only when non-empty so legacy action strings are unchanged). Secret-looking env keys and values are rejected.
- `workspace_config` knobs (no domain strings hardcoded in engine): `dead_repo_names`, `excluded_repo_paths`, `required_coverage_repos`, `required_coverage_spec_items`, `rule_files` (explicit relative files snapshotted into `state["rule_sources"]` and projected scoped into executor prompts: root rules + own-repo rules), `branch_required_template` (renders `owner_line`, e.g. owner-specific wording, without Git writes by launcher), `default_base_branch`, `max_discovery_protocol_retries`, `spec_gap_policy` (`proceed` default or `require_assumptions` requiring matching `assumptions` for every gap), `repo_scan_depth`, `wave_gate_checks`.
- Owner CLI commands for workspace runs (all write commands take exclusive `run.lock`, dry-run without confirmation digest performs zero state writes, apply requires exact digest of recomputed canonical payload): `approve-scope`, `approve-scope-expansion` (merges/expands scope without re-running completed repos or losing per-repo baselines/sessions; `rebaseline: true` flag re-freezes baselines after owner external commits), `record-coverage-notes` (records verified owner `reason` + `evidence` for unchanged/unscoped repos and resumes `evaluate` without extra model calls when stopped on `coverage_notes_required`), `refresh-sources` (re-ingests adapters explicitly, bumps `spec_version`, archives old impact map and resets downstream scope/baselines/checkpoints; refuses if any baselined repo already has changes relative to its run baseline).
- `make_delivery` factory dispatches to `WorkspaceDelivery` when `workspace_root` is present; `amend-budgets` works for workspace `blocked_budget` runs (including `max_attempts_per_checkpoint` caps). `WorkspaceDelivery` subclasses `Delivery` reusing `review_turn`/`review_phase`, durable `admit_call` intents/budgets and adapters; engine source contains no product/workspace/courier/MCP domain strings.

### Changed

- `max_parallel_executors` domain remains `1..3` in both modes. Optional `controller` in `workspace_root` mode (validated if present, 0 controller LLM turns consumed in deterministic wave scheduling). Legacy single-`repository` mode, templates, prompts and canonical action strings are unchanged. Plugin version `0.10.0`.

## [0.9.1] - 2026-12-24

### Fixed

- Parallel test runner `run_parallel.py` no longer fails runs on `skipped > 0` when every discovered test produced a result (`testsRun == expected`, all indices and IDs present, no worker crashes): case-insensitive-filesystem tests legitimately skip on Linux while passing on macOS. Pure `count_results_ok` helper unit-tested for skips, missing results, duplicates and wrong IDs.
- `SUPERVISOR` process wrapper `forward_stdin` now reads stdin via unbuffered `os.read(0, ...)` instead of `sys.stdin.buffer.read(...)` and joins briefly after child exit. Prevents fatal Python `_enter_buffered_busy` SIGABRT (exit -6) when the child exits while its stdin pipe is still open and the daemon forwarder thread holds `<stdin>`'s lock at interpreter shutdown. Verified with a 30/30 red reproduction before fix and regression tests covering open-pipe fast child exit, stdin forwarding integrity and preserved child exit codes.
- CI `supervised-delivery-unit` matrix now excludes macOS Python 3.10/3.11/3.12 (Ubuntu 24.04 keeps all five versions 3.9–3.13; macOS runs 3.9 and 3.13), reducing concurrent macOS arm64 hosted runner demand that caused GitHub capacity cancellations.

## [0.9.0] - 2026-12-24

### Added

- Universal `workspace_copy_ignored` contract field (optional array of up to 32 relative paths, default `[]`, materialized into the validated contract, shown in `owner_confirmation_summary` and executor `role_contract`, canonical `role_action` strings unchanged). Listed git-ignored paths (dependencies directories such as package caches, virtualenvs or build inputs) are physically copied into the isolated workspace at initialization while staying excluded from baseline/tree snapshots, `allowed_writes` scope checks and `apply_accepted` publication. Entries must be fully git-ignored untracked paths (skipped by snapshot exclusions), exist at preflight and not be symlinks; invalid entries fail preflight with `ContractError` (exit 2) before any role call. Not supported on legacy schema 1 baseline migration.

### Changed

- Gitignore-aware snapshots and workspace isolation (universal, stack-agnostic): `git_snapshot_exclusions` derives pure git-ignored directories (no tracked files inside, first path segment outside `allowed_writes` first segments, never `.git`) and ignored individual files (never secret-named files like `.env` and never paths matched by `allowed_writes`), persisted immutably in `preflight.json` `snapshot_exclusions` and reused on resume. `snapshot_tree`, `inspect_repository`, `enforce_allowed` (via `snapshot=self.snapshot_for`), `apply_accepted`/`guard_unchanged`/evidence tree hashes and `copy_repository_tree` skip those excluded ignored directories/files, and `secret_metadata` prunes skipped directories while still protecting root/file secret names. Result: large ignored output trees and gitignored symlinks (dependency `.bin` links, ignored tool links) are neither hashed nor copied nor rejected by preflight and do not trip scope enforcement when checks regenerate them; workspace changes under ignored paths are never published to the source repository. Tracked or non-ignored symlinks, `.git` metadata, secret-file metadata and pre-existing ignored files matched by `allowed_writes` remain rejected/protected exactly as before. Legacy saved runs lacking `snapshot_exclusions` in `preflight.json` keep legacy full-tree snapshots (`skip_dirs`/`skip_files` empty). `snapshot_tree` and `secret_metadata` default arguments are unchanged.

## [0.8.0] - 2026-12-24

### Fixed

- Aggregate reviewer-reject correction now caps each line to 1200 UTF-8 bytes via `utf8_byte_prefix` and total to 32000 UTF-8 bytes (no mid-codepoint split on Cyrillic findings); `build_deterministic_correction` places failing-check and missing-artifact lines before per-line 2000-byte-capped `required_change`/`deterministic_review`/fallback failure strings so long detail text cannot push short failing check IDs out of the 32000-byte budget.
- Resumed controller turns with `phase == "plan"` render the full `controller.md` (`templates/v2/controller.md` on v2 runs) instead of evaluate-only `controller-resume.md`; non-plan resumed turns keep `controller-resume.md`.
- `templates/v2/reviewer.md` and `templates/v2/reviewer-one-shot.md` bottom rules now explicitly state `reject` requires empty `missing_evidence`, matching `normalize_v2_verdict`.

### Added

- `task_size` contract field (`"S"`, `"M"`, `"L"`; missing key defaults to `"M"` and is materialized into the validated contract). Surfaced in `owner_summary`, controller `role_contract`, run `state["task_size"]`, `session_summary` and `runs-history.json` rows.
- Per-reviewer outcome statistics in `session_summary()["reviewers"]` (top-level `"reviewers"` in `session-summary.json` and `status --json`), a `### Reviewer findings` table in `report.md`, `REVIEWER_STATS=` lines in plain `status`, and `"reviewers"`/`"task_size"` fields on each `runs-history.json` row for cross-run model comparison. Per reviewer: model/provider/effort/cli/command, verdict counts (`pass`/`reject`/`needs_evidence`/`invalid`), `findings_by_severity` and `findings_total`, non-repeat `new_findings_by_severity`/`new_findings_total` (excluding `prior_open`), `prior_open_repeats`, `notes_total` and `total_tokens`. Computed purely from compact `review_summary` records persisted on decided attempts at decision time (derived from the already-verified in-memory evidence) plus frozen `state["reviewer_specs"]` — `session_summary`/`report`/`status` perform zero evidence `load_json` reloads and `status` stays read-only. Pre-v0.8 attempts without `review_summary` contribute zero.

### Changed

- `max_parallel_executors` now allows `1`, `2` or `3` (default stays `2`). Parallel plan validation, `parallel_executor_turn` (2..`max_parallel_executors` stages, thread pool sized to the wave's lane count), lane `base_ok` (2..`max_parallel_executors` verified lanes), `templates/v2/controller.md` and docs support 3-stage parallel waves with pairwise disjoint `writes` and one check/review/apply cycle per wave. Root `templates/controller.md` stays byte-identical to v0.7.
- Real contracts (`not offline_fake_enabled()`) now have a hard reviewer floor in `validate_contract`: Kimi `k3.2-flash` `effort: max` plus `pi-muse` (`muse-ember-1.1` `effort: max`), plus for `task_size: "L"` a plain `pi` (not `pi-muse`) `deepseek-v4.1-flash` `effort: max` reviewer (default `provider: "opencode-go"`, `home: "~/.pi/agent"`). Extra reviewers remain allowed; every configured reviewer is still required to `pass`. `validate` and fresh `run` enforce the floor (`ContractError`, exit 2); resume of an existing `state.json`, offline fake tests, `amend-budgets` and schema 1 migration bypass it. `contract.example.json` now carries the two base reviewers and their exact `authorized_external_actions`.

## [0.7.1] - 2026-12-24

### Fixed

- Redact the synthesized v2 `needs_evidence` candidate from plain/JSON-string `insufficient_evidence:` text before persistence so raw markers cannot reach `process.json`, `state.json` or `report.md` on the Codex reviewer path (and other adapters).
- Deliver Pi reviewer prompts (including `one_shot` with `--no-tools`) in full via stdin instead of `prompt_argument` file-reference stubs, so large inline packets/spec sources are actually readable by tools-disabled Pi processes and avoid per-argument OS argv limits.
- Compute one-shot `ALLOWED OBSERVATION REFERENCES` from full evidence retaining `review_bundle.path` and pass the identical `allowed_refs` set to initial, adapter, replay and reconciliation verdict validation, restoring `file:` refs for included bundle `context_sources`/`required_artifacts`.
- Make deterministic correction `<32 KB` bound a true UTF-8 byte bound (`<=32000` bytes, never splitting UTF-8 sequences), fitting all cause summary lines before bounded log excerpts.
- Allow `matrix_rows` to reference the union of supplied and stored `contract_matrix` IDs and merge later `contract_matrix` additions without overwriting immutable stored row IDs.
- Reject non-dict `pending_owner_action` cleanly (`ContractError`, exit 2) in `resolve-review-block` instead of crashing with `AttributeError` on authorization-wait states.
- Remove hardcoded `/opt/homebrew/bin/python3.13` from TOML hygiene test helper: probe `tomllib`-capable Python >=3.11 candidates portably so Ubuntu Python 3.9/3.10 CI legs pass.

## [0.7.0] - 2026-12-23

### Changed

- Freeze role policies per run in `state["policies"]` (`verdict_format: 2`, `review_policy: "final_only"`, `executor_check_policy: "executor_must_test"`, `controller_review_policy: "aggregate"` for new runs; legacy values backfilled on resumed runs), add `templates/v2/`, verbatim external `spec_paths` and `contract_matrix` propagation, deterministic red-check and `aggregate` evaluate routing, v2 structured verdicts with bounded protocol retries and `needs_evidence` escalation, multi-reviewer repair union, `max_attempts_per_checkpoint` budget cap, and frozen tag-scored plan-only lessons with honest summary metrics.

### Fixed

- Accept newly created parent directories of allowed changed files in serial `enforce_allowed` without requiring bare directory patterns in `allowed_writes` (previously `tests/test_shipping.py` failed with `writes outside allowed_writes ...: tests` when `tests/` did not exist in baseline). Unrelated empty new directories and disallowed files/symlinks still fail; directory records are omitted from reviewer `changed_files`/`evidence_gaps` and published atomically by `apply_accepted`.
- Strip `[[hooks]]` / `[hooks]` tables from isolated Kimi role-home `config.toml` when preparing homes and setting thinking effort (preserving `[thinking]` and model/provider tables), so inner workers cannot inherit global Stop/PostToolUse policy hooks.
- Add explicit Pi branch in `verify_saved_reviewer_identity` / `valid_id(..., "pi")` (strict UUID check), neutralize CLI `argparse` description and module docstring, and update README exit-code descriptions.
- Record reviewer `usage` and `thread_id` immediately after stream/session verification so format-invalid paid reviewer results reconcile usage instead of blocking protocol retries with `availability=unknown`.
- Harden pre-existing flaky `test_bounded_output_and_process_group_reaping` child print timeout from 0.2 s to 1.5 s (exit-124 and process-group reaping assertions unchanged).

## [0.6.1] - 2026-12-23

### Changed

- All role templates (`controller.md`, `controller-resume.md`, `controller-acceptance.md`, `executor.md`, `reviewer.md`, `reviewer-one-shot.md`) now pin inter-role free text (`instruction`, `correction`, `summary`, `findings`, final report) to English; only verbatim spec quotes and code strings/snippets keep their source language. Outer owner-facing rendering stays in the owner's language; stored lessons are also specified in English.

## [0.6.0] - 2026-12-23

### Verified

- Passed 306 offline tests on macOS (Python 3.10, `umask 0022`) and the CI plugin-manifest step; all changed Python files parse under Python 3.9 grammar (`ast.parse(feature_version=(3, 9))`). CI matrix across Python 3.9–3.13 on Ubuntu/macOS was not executed locally.
- Live default smoke completed and applied in one wave with zero rejections in 2m03s: Kimi `k3.2-flash` `high` controller (resumed on evaluation) → `pi-muse` `muse-ember-1.1` `max` executor → fresh Kimi `k3.2-flash` `max` reviewer (`pass`); saved session/log identities verified for all three roles. Re-run on final Author Pre-Flight templates completed in 1m39s with zero rejections (`40,379` reported tokens vs `52,864` in first run, single-run observation): controller embedded a spec-anchored 5-row pre-flight mapping table in the stage instruction.
- Live two-lane parallel wave completed and applied with two concurrent `pi-muse` `muse-ember-1.1` `max` lanes in disjoint `writes`: lane processes overlapped 56.6s (0.16s apart start) with distinct session files, one combined review (`k3.2-flash` `max` `pass`), zero rejections, 3m36s wall.
- Live Codex role execution is not verified end-to-end: `codex` Keychain auth fails with `--ignore-user-config` unless `cli_auth_credentials_store="auto"` is passed explicitly (flag added to all Codex argv builders, covered by offline tests), and the provider returned `usage limit ... try again at Dec 27th, 2026 5:46 AM` for `gpt-6.3-astra` on this account.

### Added

- Per-role CLI adapters (`kimi`, `codex`, `pi` including `pi-muse`) selectable for controller, executor and every reviewer; no role is hardcoded to one CLI. Defaults: controller Kimi `k3.2-flash` effort `high`, executor `pi-muse` `muse-ember-1.1` effort `max`, reviewer Kimi `k3.2-flash` effort `max` (Codex `gpt-6.3-astra` effort `max` alternative).
- Parallel executor waves: `max_parallel_executors` 1 or 2 (default 2); two stages with disjoint `writes` and independent logic run concurrently in one shared isolated workspace under one check+review+evaluate cycle, lane-persistent sessions and a post-wave changed-path scope check.
- `required_changes` rendered into the executor prompt (`REQUIRED CHANGES`, `STAGE NAME`, `ROLE` sections); controller prompts document single-stage and parallel `stages` responses, grounded pre-plan inspection, and one batched root-cause correction per rejection.
- Author Pre-Flight and Slice-first in role prompts: pre-code mapping table (`field | spec anchor | product/case | null/missing/empty | units/rounding | error/exception | expected test`) inside stage `instruction` anchored to verbatim spec; one narrow vertical slice (~50–150 product lines as boundary guide, tests from requirement values) per stage → checks → review → accept → next slice; executor pre-edit mapping trace and reviewer mapping audit. Codex argv passes `cli_auth_credentials_store="auto"` explicitly alongside `--ignore-user-config`.
- Post-approval session summary and self-improvement loop: `session-summary.json` + `report.md` session-summary section with per-role and per-executor-lane token totals (`usage_summary` `by_role`/`by_executor`), rework/corrections and wall time; `status --json` `session_summary`; bounded redacted cross-run lessons store (`lessons` CLI, `lessons.json`) auto-injected into controller `context.lessons` and `runs-history.json` trend tracking; SKILL.md post-approval retrospective procedure (outer tokens via `kimi-tokens` reported separately, incidents logged, config/hook/skill edits proposed as patches only with owner approval).
- Optional per-role `timeout_seconds`; raised defaults (`controller_turns`/`executor_turns` 80, `executor_turns` 80, `reviewer_calls` 40, `check_invocations` 400, `wall_seconds` 14400; reviewer `max_calls` 10, check `max_calls` 1000).

### Changed

- Budgets are admission-only and non-blocking at validation: token/cost ceilings are optional, estimate/p95 breaches are warnings (`estimate_cap_exceeded`/`historical_cap_exceeded`), and unknown subscription usage without token caps no longer blocks admission. `executor_check_policy` defaults to `launcher_only`.
- Capture/session limits raised (32 MiB stdout/stderr, 64 MiB session logs); Codex rollout lookup streams filename-matched candidates instead of loading every rollout.
- Prompts are CLI-neutral and denser (`read-only controller`, role-labelled executor, launcher-enforced read-only reviewers); reviewer rubric caps blocking findings at 5 reachable defects with evidence, consequence and fix. Pi boundaries are documented honestly: tool allowlist plus launcher snapshots, no launcher `--agent-dir`/`HOME` override for `pi-muse`, shared Pi homes allowed while non-Pi homes stay pairwise distinct.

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
