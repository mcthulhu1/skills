# Internals: adapters, stages, guards and boundaries

Read when debugging adapter flags, home config identity, parallel waves, guard failures or policies.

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
- Clock: `active_wall_clock: true` (new runs) counts active launcher time excluding owner stops (`active_elapsed_seconds`); `wall_seconds` exhaustion raises `blocked_budget` (amendable). Legacy `active_wall_clock: false` uses wall deadline from init to apply. Timeouts/cancellation kill and reap whole process group. Completed valid results recover from persisted process records without a new model call; unknown external outcomes never repeat automatically (need `reconcile`).

## Tool boundaries and storage

- Kimi read-only roles `Read,Grep,Glob` (executor profile adds `Edit,Write,Bash`); Codex reviewer read-only sandbox / executor `workspace-write` with network disabled (`sandbox_workspace_write.network_access=false`); Pi tool allowlists (read-only `read,grep,find,ls`; executor adds `bash,edit,write`; one-shot `--no-tools`) with `--no-mcp` and strict flags.
- Reviewer read-only turns also guarded by pre/post content-hash snapshots — changes discard verdict and stop or retry safely. Every CLI can still execute local code via allowed tools: Pi has NO built-in OS sandbox, so wrap launcher in an owner-approved external OS sandbox for hostile workloads. Redaction is defense-in-depth; launcher installs nothing and never prints secrets.
- Run storage in `--state-dir` (`0700` dirs, `0600` files via atomic temp+replace): `state.json`, `contract.json`, `preflight.json`, `events.jsonl` (append-only JSONL), `report.md`, `session-summary.json` on completion, turn/checkpoint/review/discovery/architect logs, Phase 0 history files, `quarantine/`, `run.lock` and role locks, intent and reconciliation records.
- Cross-run storage under `$XDG_STATE_HOME/supervised-delivery` or default `~/.local/state/supervised-delivery` (never touched in offline fake without `XDG_STATE_HOME`): `lessons.json` (limit 100, rules in [recovery.md](recovery.md)), `runs-history.json` (last 100 runs by `run_id`, old rows preserved) and numeric usage profiles per exact action (20 samples, missing = unknown never zero).
