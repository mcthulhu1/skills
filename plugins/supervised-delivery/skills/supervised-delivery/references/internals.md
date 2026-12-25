# Internals: adapters, stages, guards and boundaries

Read when debugging adapter flags, home config identity, parallel waves, guard failures or policies.

## Engine module map (`sd_engine/`)

`supervised_delivery.py` is the thin entry point and re-export facade: it inserts the real skill directory into `sys.path` (works through symlinks and any cwd) and delegates `main` to `sd_engine.cli.main`. All engine code lives in the stdlib-only package `sd_engine/`; standalone `sd_*.py` files were moved inside it without the `sd_` prefix.

| Module(s) | Responsibility |
|---|---|
| `errors.py` | `DeliveryError` hierarchy and `ProfileError` (`operator_profile` re-exports it) |
| `runtime.py` | `VERSION`, `SCHEMA_VERSION`, size/lesson limits, runtime and offline-fake checks, `SKILL_DIR`, `LAUNCHER_PATH`, sole owner of mutable `WALL_DEADLINE` |
| `secret_guard.py` | Secret patterns, detection and text/JSON redaction (named without stdlib collision) |
| `files.py` | Atomic writes, JSON persistence, `FileLock`, hashing, `rename_*` and path helpers |
| `process.py` | Subprocess runner and supervisor scripts, `local_process`, timeouts, environment cleaning, `executable_path` |
| `gitrepo.py` | Read-only Git state/status/output, repository inspection and `preflight`, `build_identity` |
| `snapshots.py` | Tree snapshots, path records/fingerprints, allowed-write enforcement and tree copy |
| `adapters/` (`common`, `kimi`, `codex`, `pi`, `identity`) | Role argv, command/home validation, stream parsing, session identity, Kimi config effort/hooks |
| `check_templates.py`, `operator_profile.py` | Built-in/profile check command templates (no upward imports); operator profile loading, floor matching and validation |
| `sources.py`, `matrix.py`, `contract.py`, `scope.py` | Spec/rule/source intake; matrix rows and impact map validation; `validate_contract` and role-check row resolution; normalized scope and workspace inventory/coverage |
| `delta_lock.py`, `disputes.py`, `document_checks.py`, `publication_boundary.py`, `spec_gaps.py` | Former standalone `sd_*.py` modules (stdlib-only) |
| `phase0/` (`lanes`, `brief`) | Lane validation/merge/split, worked examples, architect review validation, questions and Phase 0 brief rendering |
| `verdicts.py`, `evidence.py` | Verdict normalization and schema, required changes, deterministic review checks, evidence verification |
| `usage.py`, `history.py` | Token usage profiles/buckets/summaries and path/test classifiers; session summaries, reviewer stats, lessons and run history |
| `factory.py` | `make_delivery` dispatch between `Delivery` and `WorkspaceDelivery` |
| `single/` | `Delivery` phase mixins (`init`, `budgets`, `apply`, `controller`, `executor`, `checks`, `evidence`, `review`, `correction`, `run`), assembled in `single/__init__.py` |
| `phase0/ws_lanes.py`, `phase0/ws_chief.py` | Workspace Phase 0 methods (lanes/baseline and architect/chief/brief/discovery) as mixins |
| `read_only.py` | Shared command/plan builder, subprocess runner, stream/identity parsing, guarded turn lifecycle and interrupted-call recovery for architect and chief (lanes share runner/parser); per-role differences passed explicitly |
| `workspace/` | `WorkspaceDelivery` mixins (`init`, `baseline`, `scope_guard`, `executor`, `checks`, `review`, `run`) plus `Delivery`, assembled in `workspace/__init__.py` |
| `commands/` (`dryrun`, `scope`, `phase0`, `publish`, `budgets`, `migrate`, `reconcile`, `doctor`) | Owner write/dry-run commands (`approve-scope`, `return-phase0`, `resolve-findings`, `publish`, `amend`, `migrate`, `reconcile`, `doctor`) |
| `cli.py` | Argument parsing, `main` and `status` output |

Invariants:
- Module-level imports form a DAG from `errors`/`runtime` up to `commands` and `cli.py`. No function-local imports or `import *`; cross-module calls go through module objects (`_m_files.atomic_json(...)`), so monkeypatch a function at its defining module (`sd_engine.files.atomic_json`), never on the `supervised_delivery` re-export.
- `WALL_DEADLINE` lives only in `sd_engine/runtime.py`; read and write `runtime.WALL_DEADLINE` (never `from ... import WALL_DEADLINE`). `templates/` resolves from `runtime.SKILL_DIR` and `build_identity()` launcher path from `runtime.LAUNCHER_PATH`, not from mixin module `__file__`.
- `WorkspaceDelivery` bases list all workspace and Phase 0 mixins before `Delivery`, keeping class names, method names, MRO and all 25 overrides (including `super()` chains) unchanged. `ProfileError` moved to `errors.py` so `check_templates` does not import `operator_profile` (`operator_profile` imports `check_templates` one way).
- Two legacy references cross upward from `Delivery` to `WorkspaceDelivery`/`reconcile_intent_unlocked` (the latter constructs instances through `make_delivery`); they are resolved via `runtime.late` attributes bound when `workspace` and `commands/reconcile` load, avoiding module cycles and function-local imports. Boundary adjustments from the original `sd_*.py` layout: `ProfileError` lives in `errors.py`, and main-file row-check resolution lives in `contract.py` rather than `check_templates.py`.

## Adapters, argv and homes

- Adapters by `cli`: `kimi`, `codex`, `pi` (inferred from `command` when omitted; `pi-muse` executable uses `pi`). Models, providers, efforts and homes come from contract/profile, never hardcoded owner values.
- Base argv only: kimi `["kimi"]`, codex `["codex", "exec"]`, pi `["pi"]`/`["pi-muse"]`. Launcher supplies session/sandbox/mode/prompt/tool/verdict flags. User-supplied session/resume/fork, sandbox, trust, bypass, remote, write-access, `--yolo` or `--agent-dir` flags rejected pre-spawn.
- Effort enums in [contract.md](contract.md). Role `model`, `provider`, `home`, positive `estimated_tokens` and `access_mode` required; metered vs subscription access validated.
- Kimi `service_type`/`service_vendor`/`service_endpoint` (HTTPS) and `model_alias`: `service_type` requires `model_alias`. Real Kimi controller outside offline fake requires all four and positive `max_context_size` in its model section.
  In isolated NON-default Kimi home, `prepare_homes` and effort setting strip all `[[hooks]]`/`[hooks]` tables from `config.toml` (atomic write keeping mode, model/provider and `[thinking]` sections) and set `[thinking] effort` before spawn, so inner workers never inherit global Stop/PostToolUse hooks. Launcher verifies saved session model/alias/effort (wire provider alone is not vendor evidence).
  Everyday `~/.kimi-code`/`~/.codex` are never read/written or stripped — refused beforehand ([contract.md](contract.md)).
- `review_mode: one_shot` codex/pi only; `controller_acceptance_mode` (`resume`/`fresh`) controller only.
- Non-Pi homes: `0700`, pairwise distinct (case-insensitive), outside repo/workspace/state and not enclosing them, non-symlink, never default CLI home. Default layout and first-time login in [contract.md](contract.md).
  Launcher never creates real homes, never logs in and never copies credentials — owner places native auth (`config.toml` + `credentials/` + `oauth/` for Kimi; `auth.json` + `config.toml` for Codex) in each isolated home. Isolated Codex Keychain homes unverified: provide `auth.json` or verified keyring access.
- Pi homes may be shared; launcher uses `--session-dir`/`--session-id`, never `--agent-dir` for plain Pi, and never overrides `HOME` for Pi. Role sessions/threads never reused across roles; reviewers never share executor/controller session.

## Single isolation vs direct workspace

- Single `repository`: launcher copies visible non-secret files into `<state-dir>/workspace`; executor edits there; only `apply_accepted` after acceptance publishes into original repo (journaled backups, atomic, concurrent-edit protected). Secrets never opened/hashed (content-free ledgers/placeholders).
- Workspace: direct edits on owner branches, no apply-back, no launcher Git mutations ([workspace.md](workspace.md)).

## Stages, review policies and parallel waves (single)

- Reference is verbatim `task`/DoD/`spec_sources`, never prod/legacy defaults; plan grounded in inspected real entry points/callers. Inter-role free text in templates is English (verbatim spec quotes keep source language); templates carry exact line `Language: all inter-role free text ... is in English; only verbatim spec quotes`.
- Author Contract Matrix on first plan: `spec_ref`, `field_case`, `input_units_null` (null/missing/empty, units/scale/rounding), `formula_guard` per product/branch (including guards NOT applied where field absent from formula), `expected`, `test_spec` (smallest proving test/class). Executor tests expected values from spec, never observed code output; reviewers audit matrix/spec, not controller paraphrase.
- `review_policy`:
  - `final_only` (new default): ONE `final: true` checkpoint whose instruction lists narrow internal vertical slices (~50–150 changed lines per slice as build guide, never artificial split). Executor builds and self-tests slice by slice in ONE persistent session; launcher pays 1 check pass + 1 external review (plus delta review if rejected) + 1 `apply_accepted`.
  - `milestones`: 2–3 vertical milestone checkpoints reviewed before apply (L tasks); non-final milestones select non-empty `checks` subset/`artifacts`; last milestone `final: true` with ALL declared checks and artifacts (validated).
  - `every_stage` (legacy/v1): one checkpoint per slice reviewed each stage.
- Single plan execute JSON: `{"action":"execute","checkpoint":"...","instruction":"...","final":true,"checks":[...],"artifacts":[],"matrix_rows":[...]}` (first plan also `contract_matrix`). Final must carry all DoD checks and artifacts. `needs_authorization` `{"action":"needs_authorization","required_action":"..."}` only when an external action outside authorization is genuinely required (ends run for owner decision, never disguised as correction). `done=true` on non-final -> `invalid_controller_decision`.
- Parallel wave JSON: `{"action":"execute","final":false,"stages":[{...},{...}],"matrix_rows":[...]}` — 2 or 3 stages only when independent vertical slices with pairwise disjoint literal-first-segment `writes` inside `allowed_writes`, `required_changes` inside own lane and independent tests. Run concurrently in ONE shared isolated workspace; post-wave scope check rejects out-of-lane writes; acceptance requires every lane rollout verified and lane count within 2..`max_parallel_executors`.
- Rejection resumes SAME executor session (`executor_session_id` persisted before resume: Codex `resume <id>`, Kimi `-S <id>`, Pi `--session-id`) with ONE batched correction plus structured rejected findings. Executor calls use durable intents under `executor.lock` and repository flock.

## Guards, failure classes, clock and build

- Fail-closed guards:
  - `.git` HEAD/branch/index/config/metadata changes during turns: index/config edits (like `git add`) fail `failed`; workspace branch/HEAD drift stops exit 5 `branch_required`/`head_drift` (recoverable by owner).
  - Secret file content/metadata changes abort closed; `enforce_allowed` rejects out-of-scope writes in single and quarantines/restores them in workspace lanes.
  - Prompts/inter-role texts redacted before saving. Reviewer thread/identity failures exit 3 `failed` (no retry/executor resume); verdict format/delta-lock protocol errors retry per [review-protocol.md](review-protocol.md).
- Runtime: stdlib-only Python 3.9–3.14 (checked in `validate` and `run`), macOS/Linux, POSIX flock/process groups. CI matrix Linux + macOS across supported Python minors incl. 3.14.
- Build transitions: `build_identity()` records version/commit/build digest and manifest agreement (`doctor` reports `manifest_matches`); same-version build change fails closed on resume, version transition logged as build transition event.
- Clock: `active_wall_clock: true` (new runs) counts active launcher time excluding owner stops (`active_elapsed_seconds`); `wall_seconds` exhaustion raises `blocked_budget` (amendable). Legacy `active_wall_clock: false` uses wall deadline from init to apply. Timeouts/cancellation kill and reap whole process group. Completed valid results recover from persisted process records without a new model call.
- Crash recovery (`read_only_auto_repeat: true` on new runs): `run` acquires `shared_lock` and `run.lock` via `BoundedFileLocks` with a 5 s bounded wait (`CRASH_LOCK_WAIT_SECONDS`); if still held after 5 s by a live holder, exits 4 `LockBusy`. On launcher death without `D` the watchdog SIGTERMs the model group, pauses 0.5 s, SIGKILLs and exits, releasing its inherited `shared_lock` fd. Interrupted analyst lane, architect, chief and reviewer calls auto-repeat once in a fresh session after a clean read-only guard check, or reuse a saved valid response without a new call — including an already `completed` intent with `process.json` whose `prompt_sha256` matches the current prompt and whose answer the phase has not consumed; consumed answers are flagged `phase_consumed` and protocol-invalid answers `protocol_rejected`, and neither is ever reused. Automatic repeats carry `intent.automatic_repeat` (never an owner `reconciliation` for single-turn roles; lanes auto-reconcile via A15 `allow_retry` without owner input) with budget reservation kept. Repeat link is recovered from a saved `superseded` call if the crash hit before repeat admission. Ctrl+C (`Interrupted`/`KeyboardInterrupt`) and wall-budget exhaustion propagate out of every read-only runner with open intent and `read_only_turn` kept (SIGINT exit 130; lane wave kills child groups). An interrupted repeat stops recoverably at `awaiting_owner` exit 5 as `read_only_interrupted` (never `failed`, never a third auto call). Interrupted executors stop as `executor_interrupted`. Both stops write `reconcile-observation-<id>.json` per open call (no `usage`, `null` hashes for missing logs) and print full paste-ready `reconcile --decision record_failure` commands plus `run`; `record_failure` keeps reservation via `usage_kept_reserved` and clears `pending_owner_action` after the last open call. Guard violations still fail as before. Older saved runs keep `read_only_auto_repeat: false` and prior `reconcile` behavior.
- Read-only guards and intent closure: single architect guard (`begin_read_only`) starts before its subprocess and `architect_session_id` is accepted only after guard success. On unexpected workspace architect/chief exceptions (e.g. `UnicodeDecodeError` from session evidence) or single architect parser/identity errors, the real process result is written to `process.json` and the intent is closed (`complete_intent`, reservation kept if usage unknown); if guard check did not run, `read_only_turn` (and `read-only-before.json`) stays set so the next `run` verifies it. Chief (including Codex) requires verified session identity; `unavailable` is rejected like analyst lanes.

## Tool boundaries and storage

- Kimi read-only roles `Read,Grep,Glob` (executor profile adds `Edit,Write,Bash`); Codex reviewer read-only sandbox / executor `workspace-write` with network disabled (`sandbox_workspace_write.network_access=false`); Pi tool allowlists (read-only `read,grep,find,ls`; executor adds `bash,edit,write`; one-shot `--no-tools`) with `--no-mcp` and strict flags.
- Reviewer read-only turns also guarded by pre/post content-hash snapshots — changes discard verdict and stop or retry safely. Every CLI can still execute local code via allowed tools: Pi has NO built-in OS sandbox, so wrap launcher in an owner-approved external OS sandbox for hostile workloads. Redaction is defense-in-depth; launcher installs nothing and never prints secrets.
- Run storage in `--state-dir` (`0700` dirs, `0600` files via atomic temp+replace): `state.json`, `contract.json`, `preflight.json`, `events.jsonl` (append-only JSONL), `report.md`, `session-summary.json` on completion, turn/checkpoint/review/discovery/architect logs, Phase 0 history files, `quarantine/`, `run.lock` and role locks, intent and reconciliation records.
- Cross-run storage under `$XDG_STATE_HOME/supervised-delivery` or default `~/.local/state/supervised-delivery` (never touched in offline fake without `XDG_STATE_HOME`): `lessons.json` (limit 100, rules in [recovery.md](recovery.md)), `runs-history.json` (last 100 runs by `run_id`, old rows preserved) and numeric usage profiles per exact action (20 samples, missing = unknown never zero).
