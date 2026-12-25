# Contract reference (schema 2)

Read when editing `contract.json` or operator profile. Examples: [contract.example.json](../contract.example.json) and [contract.workspace.example.json](../contract.workspace.example.json).
Copy examples outside any repository. Example models, providers and commands are synthetic; replace from your setup and keep isolated home paths. Workspace rules: [workspace.md](workspace.md).

## Base fields

Single uses `repository`; workspace uses `workspace_root` (never both).
- Required: `schema_version: 2`, `task`, `definition_of_done` (`checks` with `max_calls`, `artifacts`), narrow `allowed_writes`, `allowed_actions`, `forbidden_actions`, `controller`, `executor`, `reviewers` (plus `discovery`/`architect` in workspace and `architect` in new single M/L). Artifacts must be allowed writes.
- Never use a `.git` segment in any case at any depth. Every changed file/symlink must match `allowed_writes`; secrets/symlinks fail. New directories pass as ancestors of allowed files (applied before children); pre-existing dir mode changes outside patterns fail.
- `task_size`: `"S"|"M"|"L"` (default `"M"`; null/lowercase/unknown rejected).
- `deliverable_kind`: `code` (default), `document` or `mixed`. Adds document prompt rules and runs `documents` checks. Workspace `mixed` scope rows use `document_paths` (non-empty repo-relative strings); rules also apply to these paths without duplication.
- `max_parallel_executors`: 1..3 (default 2). `executor_check_policy`: `executor_must_test` (new default), `run_before_launcher` or `launcher_only`.

## Profile and home layout

Profile lookup: `$SUPERVISED_DELIVERY_PROFILE` if set (override), else `$XDG_CONFIG_HOME/supervised-delivery/profile.json` or `~/.config/supervised-delivery/profile.json` (default path works with no env var).
Explicit override path missing, or an existing profile that is symlink/non-regular/unreadable/bad UTF-8 JSON/schema-invalid fails closed (`ProfileError`, exit 2). Default path absent -> `"no profile"` and generic floor. New runs freeze profile sha256; `validate`/`owner_summary` show path/digest or `"no profile"`.

Standard layout (base `$XDG_CONFIG_HOME/supervised-delivery` when set):
- root directory `0700`, `profile.json` `0600`;
- `homes/architect`, `homes/chief`, `homes/<reviewer id>` (and `homes/executor`, `homes/discovery` for non-Pi roles) each `0700`.
- Run state never belongs in config dir: specs and logs stay in their own `--state-dir` outside git worktrees.

Profile JSON: `version: 1`, keys subset of `roles`, `reviewers_by_size`, `check_templates` (at least one required).
- `roles` keys: `analyst` (`discovery`), `architect`, `chief` (`controller`), `executor`. Matchers use `cli`, `command`, `model`, `provider`, `effort`, `home`, `model_alias`, `service_type`/`service_vendor`/`service_endpoint`, `controller_acceptance_mode` (reviewer matchers also `review_mode`).
- `reviewers_by_size` maps `S`/`M`/`L` to arrays of reviewer matchers (exact floor by size). Secret-like keys or bearer/`sk-` values rejected.
- `check_templates` overrides built-in check templates (selection/generation in [workspace.md](workspace.md)). Name `^[a-z0-9][a-z0-9-]{0,39}$`; keys: `argv` (required string array), optional `module_argv` (may use `{module}`), `cwd` (relative dir inside repo, no `..`), `env` (str:str map), `timeout_seconds` (int 1..86400, default 600), `max_calls` (int 1..86400, default 60), `build_files` (string array), `external_call` (`false` only).
  Templates may never publish, deploy, push or install: every `:`-separated segment of every argv token (case-insensitive) is checked against `publish`, `deploy`, `push`, `install`, `installDist`, `release`, `upload`, `uploadArchives` and `prefix_...` forms plus prefixes `publish...`, `upload...`, `deploy...`; shells invoked with inline command flags (`bash -c ...`, `sh -c ...`, `cmd /c ...`, etc.) are also rejected in profile validation and check rendering.

Homes:
- Everyday CLI homes `~/.kimi-code` and `~/.codex` are refused for Kimi/Codex roles via `realpath` (catches symlinks, `..`, other spellings) in `validate`, fresh `run` and `prepare_homes` before any write; error names recommended `.../homes/<role>` path. Reason: hook stripping and effort rewrite must never touch everyday homes.
- Saved run already using a default home: `run` stops recoverably (exit 5, `pending_owner_action.kind = "default_cli_home_refused"`), leaves home unchanged, never switches it silently. Fix: fresh run with isolated homes.
- `validate` reports ALL home problems at once before paid calls, each line with exact fix command (`mkdir -p <h> && chmod 700 <h>`, `chmod 700 <h>`, or login command below): missing dir, mode != `0700`, empty (not logged in), shared by two non-Pi roles, inside `workspace_root` or state dir, default home, boundary/overlap violation.
- First-time login is owner-run once per home: `KIMI_CODE_HOME=<home> kimi login` or `CODEX_HOME=<home> codex login` (Pi homes keep their rules). Launcher never creates real homes, never logs in, never copies credentials. Codex isolated Keychain homes are unverified — provide `auth.json` or verified keyring access.
- Non-default homes must be `0700`, non-symlink dirs, pairwise distinct for non-Pi roles (case variants count as same), outside and not enclosing repo/workspace or state dir. Pi homes may be shared and use `--session-dir`/`--session-id` (no `--agent-dir` for `pi`).
- `~` in `home` is expanded everywhere (paths, profile matching); examples use `~/.config/supervised-delivery/homes/<role>`. Canonical role actions do not contain `home`.

Reviewer floor on fresh runs (skipped on resume, `amend-budgets`, `migrate`, `enforce_reviewer_floor=False` and offline fake): generic S >= 1, M >= 2, L >= 3 reviewers (same-model-as-executor reviewer warns only); with profile, `reviewers_by_size` matchers extend/replace floor. All configured reviewers are `required: true`.

## Roles and canonical actions

Role spec: `command` (base argv), `cli` (`kimi|codex|pi`, inferred if omitted; `pi-muse` binary -> `pi`), `model`, `provider`, `home`, positive `estimated_tokens`, `access_mode` (`subscription`|`metered_api`), `effort` (kimi `low|high|max`; codex `low|medium|high|xhigh|max|ultra`; pi `off|minimal|low|medium|high|xhigh|max`), `external_call: true`, optional positive `timeout_seconds` (capped by remaining wall), `estimated_cost_usd`, reviewer `max_calls` (default 10).
- Reviewer `review_mode`: `interactive` default or `one_shot` (codex/pi only). Controller `controller_acceptance_mode`: `resume` (default) or `fresh`.
- Kimi `service_type`/`service_vendor`/`service_endpoint` (HTTPS) + `model_alias`: all-or-none style rules (`service_type` requires `model_alias`); real Kimi controller outside offline fake needs all four and positive `max_context_size` in its model section. Adapter details: [internals.md](internals.md).
- Only local checks set `external_call: false`; metered checks print one JSON with `usage` to stdout. Check `env` (e.g. `JAVA_HOME`) is passed after clean defaults; secret-like keys or real secret values in `env` fail `ContractError`.

`authorized_external_actions` must contain exact strings printed by `validate` (copy them from `validate` output; identity change needs a new string):
- Roles: `controller:<json>`, `executor:<json>`, `discovery:<json>`, `architect:<json>`, `reviewer:<id>:<json>` (compact JSON of command/model/provider/effort plus optional mode/service fields; `cli` never included).
- Checks: `check:<id>:<argv-json>` (`check:<id>:{"command":...,"env":...}` when `env` non-empty, sorted compact JSON). Required when check `external_call` true or `env` non-empty; checks without `env` keep legacy bytes.
- Command sources: `source:<id>:<compact-json>` of command/timeout (plus `cwd` when set).

## Budgets, ceilings and policies

Defaults: `controller_turns` 80, `executor_turns` 80, `reviewer_calls` 40, `check_invocations` 400, `wall_seconds` 14400, `discovery_turns` 20 (workspace), `architect_turns` 20 (point of use), check `max_calls` 1000.
- `max_attempts_per_checkpoint` (optional int 1..100, default 3): under `correction_cap` policy `correction_rounds` per checkpoint counts every product correction round after a reject (review, deterministic check/doc, red sub-wave) and stops at cap as `blocked_budget` (`budget: "max_attempts_per_checkpoint"`) before next executor call. Attempt numbers/`repair_review` keep numbering; legacy runs use attempt-number cap. Raising via `amend-budgets` preserves `pending_correction`.
- Ceilings `max_total_tokens`, `max_input_tokens`, `max_output_tokens`, `max_cost_usd` are admission-only between calls (never mid-turn). Caps below forecasts only warn (`estimate_cap_exceeded`/`historical_cap_exceeded`). Unknown usage blocks admission only with a ceiling configured or unknown metered check intent; subscription roles without caps never stop on it. Retries share ceilings; cached input counts in input/total. Capture limits: 32 MiB per process stdout/stderr, 64 MiB session/wire logs.
- New-run frozen policies (validated, not materialized into raw contract): `verdict_format: 2`, `review_policy` (`final_only`; `every_stage`/`milestones`), `executor_check_policy` (`executor_must_test`), `controller_review_policy` (`aggregate`; `llm_evaluate`), `phase0_flow` (`pipeline` workspace / `single_discovery` single), `matrix_gate` (single M/L), `reviewers_by_size` when applicable, and true flags `external_guard_v2`, `active_wall_clock`, `matrix_binding`, `spec_gap_stop`, `delta_lock`, `review_convergence`, `correction_cap`, `read_only_auto_repeat` (state-only frozen flag for crash auto-repeat of read-only roles). Old runs missing policies backfill legacy values (`read_only_auto_repeat: false`) once and keep legacy resume/reconciliation behavior and templates.

## Verbatim spec `spec_paths` and `sources`

Both modes accept `spec_paths` or typed `sources`, ingested once before roles run into frozen spec snapshots projected verbatim into role prompts. Later external edits never affect resume (`refresh-sources` re-ingests). `validate_contract` checks path syntax only. Relative paths resolve against original contract dir on resume and owner commands.
- `spec_paths` / `local_files` (`kind: local_files`, `id`, `paths`, optional `max_file_bytes`/`max_total_bytes`): regular non-symlink non-secret UTF-8 files; hard caps 512 KiB/file and 256 KiB total (smaller caps allowed, larger rejected).
- `command` (`kind`, `id`, `command`, optional `cwd`, `timeout_seconds` default 300, `source_max_bytes`): fetcher/courier script run only at ingestion and `refresh-sources`. `cwd` relative inside contract dir. Cap default 1 MiB, hard max 4 MiB (`max_output_bytes` alias; `workspace_config.source_max_bytes` default). Raw output stored `0600` in `state_dir/spec-sources/`. Non-zero exit, timeout, empty/non-UTF-8 output or real secret values fail closed (exit 2). Resume runs 0 fetchers.
- `mcp_bridge` (`kind`, `id`, `input_file`, optional `source_ref`, `expected_sha256`, `max_output_bytes`): outer host calls its own MCP read tool before `run` and writes exact UTF-8 bytes to `input_file` (absolute or relative to `state_dir`; may pre-exist in fresh `state_dir`). Non-symlink regular non-secret UTF-8 within cap and sha256. Launcher copies to `state_dir/spec-sources/<id>.txt` (`0600`), never touches MCP. `validate` checks `local_files`/`mcp_bridge` without writes and never runs `command` fetchers.

## Matrix and single matrix gate

1..60 rows, <=200 KiB JSON, unique `id` and 7 non-empty string keys `id, spec_ref, field_case, input_units_null, formula_guard, expected, test_spec`. Optional `repos` (required non-empty inventory paths on workspace rows), `spec_items`, `blocks`/`source_blocks`, `owner_decision`. `matrix_rows` on `execute` lists row IDs from matrix. `baseline_may_fail` belongs on scope rows, not matrix rows.
`test_spec` names smallest proving test and existing test class to extend where possible; related rows share one parameterized test (confirmed examples are cases in it); same proof -> same test name. Document matrix rows reuse keys: reader question, facts/unknowns, limits, required statement, verification.

Single M/L fresh runs (`matrix_gate` true) gate before first executor:
- Empty matrix after plan: up to 3 controller plan calls (initial + 2 fresh with `context.matrix_gate_feedback` strings); then recoverable `matrix_gate_blocked` (`source: "controller_empty_matrix"`).
- Missing `architect` -> `matrix_gate_blocked` (`source: "missing_architect"`, not auto-resumed).
- Architect protocol errors (including `approve` with non-empty `findings`): up to 3 attempts with feedback, then `matrix_gate_blocked` (`source: "architect_protocol"`).
- Valid architect `reject` -> plan feedback (up to 2 gate rounds, fresh controller call); then `matrix_approval` stop. Owner runs `approve-scope` with `{"contract_matrix":[...]}` (dry-run + `--confirm-scope-sha256`); scope digest binds matrix digest. Bare `run` auto-resumes only `controller_empty_matrix` and `architect_protocol` sources.
Workspace `approve-scope` binds matrix digest, confirmed examples and question dispositions; matrix `repos` cover all change scope repos. `executor_context.paths`/`review_context.paths` preloads are bounded UTF-8 guidance (64 KiB/file, 256 KiB total). Contract `tags` (<=8 strings) steer lessons.

## Deterministic review and `documents`

Types: `required_strings` (`{path, values}`), `forbidden_strings` (`{path, values}`), `tsv` (`{path, columns, unique_key, required_columns?}`), `links` (`{from, to}` `path:key`), `documents` (array). Non-document paths are non-secret repo-relative and inside `allowed_writes` for strings/tsv/links; `documents` paths workspace-relative.
`documents` entry: `path` or non-empty `paths`, optional `required_headings` and booleans `check_placeholders`, `check_links`, `check_anchors`, `check_fences`, `check_refs` (all default `true`).
- Markdown checks outside fences (inline `` `...` `` ignored for placeholders/links/refs): ATX headings for `required_headings` (case-insensitive); `TODO`/`TBD`/`{{...}}`; relative link targets must exist (`http(s)`/`mailto`/`tel` skipped; URLs excluded from ref scan); `#anchor` slugs from ATX + setext (`---`/`===`) headings, `{#custom}` and HTML `id` attributes (links stripped from heading text, duplicate slugs `-1`/`-2` collision-safe); unclosed fences (reported at open line).
- Non-UTF-8 `.md` anchor target or ref target is reported as a violation, never raises. `path:line` checked only when path has `/` or matches an existing file; line within file line count. Host/IP-like strings (`example.com`, IP literals) are not files.
- Errors `deterministic_review: <path>:<line>: <message>`; fail pre-review without reviewer calls into bounded executor correction (workspace reason `documents_deterministic`). Commit-title trace errors are handled at approval, never as document corrections.
`declared_evidence_gaps` lists owner-known missing verification (reported as gaps, never verified).
