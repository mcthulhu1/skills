---
name: supervised-delivery
description: >-
  Supervise a coding delivery with a read-only controller, resumable executor and fresh independent reviewers
  across Kimi, Codex and Pi adapters (including pi-muse): explicit machine-checkable done criteria, protected
  preflight, verified diffs/tests/logs/artifacts, durable budgets, owner reconciliation, parallel executor waves
  and accepted-only application. Use for controller/executor delivery, supervised implementation, checkpoint
  delegation or recovery. Exact authorization is required for every external action.
metadata:
  version: "0.6.1"
---

# Supervised delivery

Use the launcher; never emulate its state machine with background PIDs or replace a required reviewer with the controller's reading. Discovery hosts: Kimi Code, Claude Code.

## 1. Roles and adapters

`cli` is selectable per role (`kimi | codex | pi`; inferred from `command` when omitted: `kimi`→kimi, `codex`→codex, `pi`/`pi-muse`→pi). Defaults: controller `["kimi"]` `k3.2-flash` (`model_alias: kimi-code/k3.2-flash`) effort `high`; executor `["pi-muse"]` cli `pi` `muse-ember-1.1` effort `max`; reviewer `["kimi"]` `k3.2-flash` effort `max`; reviewer alternative `["codex", "exec"]` `gpt-6.3-astra` effort `max`.

- Base argv only: kimi `["kimi"]`, codex `["codex", "exec"]`, pi `["pi"]`/`["pi-muse"]`. Launcher supplies session/sandbox/mode/prompt/tool/verdict flags; user session/resume/fork, sandbox, trust, bypass, remote, write-access, `--yolo` or `--agent-dir` flags are rejected pre-spawn.
- Every role: explicit `model`, `provider`, `home`, positive `estimated_tokens`, `access_mode` (`subscription`|`metered_api`), adapter-valid `effort` (kimi `low|high|max`; codex `low|medium|high|xhigh|max|ultra`; pi `off|minimal|low|medium|high|xhigh|max`).
- `service_type`/`service_vendor`/`service_endpoint` (all three, HTTPS) and `model_alias`: kimi roles only; `service_type` requires `model_alias`. Real kimi controller requires all four. Launcher checks them against the isolated config, requires positive `max_context_size` in the selected model section, writes `[thinking] effort` into the kimi home `config.toml` pre-spawn, and verifies model/alias/`thinkingEffort` in the saved session. Wire provider alone is not vendor evidence.
- `review_mode: one_shot` only for codex/pi reviewers (kimi reviewers are interactive). `controller_acceptance_mode` (`resume` default, `fresh`) is controller-only.
- Homes: non-pi homes existing, owner-only, pairwise distinct (case variants count as identical), outside repository/state. Pi homes may be shared; pi-muse default `~/.pi-muse/agent`. `--agent-dir` only for plain `pi`; launcher never overrides `HOME` for pi. Real homes carry cloned native auth (Kimi `config.toml`+`credentials/`+`oauth/`; Codex `auth.json`+`config.toml`); never print secrets. Codex on macOS Keychain (`cli_auth_credentials_store = "auto"` without `auth.json`) has home-scoped or default keyring entries: provide `auth.json` or verified keyring access for that isolated `home`; isolated Codex Keychain homes are unverified.

## 2. Contract (schema 2)

Copy [contract.example.json](contract.example.json) outside the worktree; fill every field from the owner's instructions.

- Required: `repository`, `task`, machine-checkable `definition_of_done` (checks each with `max_calls`; artifacts), narrow `allowed_writes`, `allowed_actions`, `forbidden_actions`. Artifacts must be allowed writes. No case variant of a `.git` segment at any depth, even via globs.
- Budget defaults when absent: `controller_turns: 80`, `executor_turns: 80`, `reviewer_calls: 40`, `check_invocations: 400`, `wall_seconds: 14400`. Reviewer `max_calls` default 10; check `max_calls` default 1000. Optional role `timeout_seconds` (positive int) caps one call at `min(timeout_seconds, remaining wall)`.
- Token/cost ceilings (`max_total_tokens`, `max_input_tokens`, `max_output_tokens`, `max_cost_usd`) are optional, admission-only (between calls vs actual usage; never mid-turn — one turn can exceed a cap). Validation never rejects a cap below estimate/p95 forecasts; it exposes `estimate_cap_exceeded`/`historical_cap_exceeded` warnings. Unknown usage blocks admission only with a token/cost ceiling configured or for an unknown metered check intent; subscription roles without caps never stop on it. Retries/corrections consume the same ceilings. Raw usage: cached input stays in input/total. Missing profiles are unknown, not zero.
- Limits: stdout/stderr capture 32 MiB/process; session/wire/rollout logs 64 MiB; persisted evidence bounded separately. Codex rollout lookup streams candidates, not every file.
- `executor_check_policy` default `launcher_only` (launcher always runs selected DoD checks; executor does not duplicate). Explicit `run_before_launcher` makes the executor run them first.
- `max_parallel_executors`: 1 or 2, default 2 (§4).
- `executor_context.paths`/`review_context.paths`: bounded UTF-8 preloads (default 64 KiB/file, 256 KiB total); guidance, not a sandbox. Prompts carry only the role's projection.
- `deterministic_review` (strings, `tsv`, `links`) blocks semantic review on violation. `declared_evidence_gaps`: owner-known missing verification. Usage profiles (user state root) are numeric-only, keyed by exact action.
- `authorized_external_actions`: exact canonical action per role/check; only genuinely local checks may use `external_call:false`. Metered checks (`estimated_tokens`/`estimated_cost_usd`) must print exactly one JSON object with `usage` to stdout.
- Canonical action: `controller:<json>`, `executor:<json>`, `reviewer:<id>:<json>`, `check:<id>:<argv-json>`; compact JSON, key order `command, model, provider, effort`, then `acceptance_mode` (fresh), `review_mode` (one-shot), then kimi `service_type, service_vendor, service_endpoint, model_alias`. `cli` is never in the action. Any identity change needs a new exact authorization.

## 3. Validate, confirm, run

```bash
python3 <skill-directory>/supervised_delivery.py validate /absolute/path/contract.json --state-dir /absolute/state --json
python3 <skill-directory>/supervised_delivery.py run /absolute/path/contract.json --state-dir /absolute/state --confirm-contract-sha256 <digest>
```

- Validate first: no role/check starts, no writes. Show the owner a human rendering of `owner_summary` (repository, task, writes/actions/artifacts, roles, checks, budgets, Git status, authorizations); ask only «Запускаем этот контракт?» Never ask the owner to retype the digest; the agent supplies it after confirmation. Resume unchanged contract+state without new confirmation. Ambiguity needs an owner answer, never invented defaults.
- State dir outside the repository, same filesystem/user. Validate/init share full inspection (HEAD/branch/Git state, non-secret hashes, symlink/ignored checks, disjointness). The launcher copies the repo into its private workspace; secret files are neither opened nor hashed (content-free ledgers + digests; empty placeholders).
- Wall time covers init→apply. Timeout/cancellation terminates and reaps the process group. Completed valid results recover without a new call; unknown external outcomes never repeat automatically.

## 4. Stages and parallel waves

- Reference = verbatim `task`/DoD/spec files — never prod/legacy defaults. Ground plan in inspected real entry points, callers and interfaces.
- Author Pre-Flight (before first code stage, extended in later ones): embed in stage `instruction` a mapping table `| field | spec anchor | product/case | null/missing/empty | units/rounding | error/exception | expected test |` covering every touched field/flag/branch (null vs missing vs empty, units/rounding, both flag branches, error guards). Executor traces rows against entry/callers before editing; controller acceptance and reviewers audit rows vs code/tests within max-5-finding budget.
- Slice-first: 1 narrow end-to-end vertical slice per stage (~50–150 product lines as boundary guide, never pad/split an indivisible rule or make layer-only stages) + tests derived from requirement values → selected checks → fresh review → controller accept → next slice. Never merge independent slices into a big-bang or split one vertical slice into micro-fragments; every slice still pays its check+review round.
- Single stage: `{"action":"execute","checkpoint":"...","instruction":"...","final":false,"checks":["..."],"artifacts":[],"required_changes":[...]}`. Intermediate: relevant non-empty check subset + stage artifacts. Final: `final=true`, ALL checks and artifacts.
- Parallel wave (only with `max_parallel_executors: 2`): `{"action":"execute","final":false,"stages":[{...},{...}]}`. Two stages only when BOTH are independent vertical slices with disjoint `writes` (inside `allowed_writes`; required_changes paths inside own lane, outside other's) and independent tests/logic. Lanes run concurrently in ONE shared isolated workspace (not separate worktrees); a post-wave scope check rejects paths outside all lane writes. One check+review+evaluate cycle covers the wave.
- Executor instructions are self-contained: exact files, mapping rows, interface/signature changes, tests with expected values, non-goals. `required_changes` is rendered into the executor prompt and enforced deterministically — satisfy it first pass.
- Rejection resumes the same session(s) with ONE batched, bounded, root-cause correction for all findings — never piecemeal, never scope creep. `accept` only when selected deterministic conditions are green AND every required reviewer passes; `done=true` only when a final stage/wave completes the whole task. `needs_authorization` only for actions outside exact authorization; it ends the run with no further executor call.

## 5. Review and acceptance

- Reviewers are always fresh sessions/processes, never executor/controller identities. Verdict binds checkpoint, attempt, evidence SHA-256, fresh session/thread and verified identity (Kimi wire/log, Codex rollout, Pi session file: model/provider/effort/cwd must match). Ambiguous identity fails closed.
- Rubric: max 5 blocking findings, ranked; each a reachable defect with `file:line`/log evidence, consequence, fix. No style nits or speculative hardening. Verdict JSON keys: `checkpoint, attempt, evidence_sha256, verdict, summary, findings, observations`. Pass: no findings + ≥1 observation referencing a real `check:<id>`/`artifact:<path>`/`file:<changed-path>`. Empty/malformed/mismatched/rejecting verdicts block acceptance even at exit zero.
- `one_shot` (Codex/Pi): inline hash-bound packet, tools disabled, reject insufficient evidence. Interactive: start from the review bundle; inspect the workspace only for omitted/binary/oversized content or unsettled requirements.
- Repair review (`repair_review`): previous findings vs artifact delta only; first review or changed rubric needs the full packet. Bundle tampering blocks acceptance; verdicts bind the bundle digest.
- Only deterministic-green, independently reviewed, controller-accepted work reaches the original. Apply: journaled backups, atomic publication, concurrent-edit preservation, no Git mutation.

## 6. Status, reconciliation, amendments

```bash
python3 <skill-directory>/supervised_delivery.py status --state-dir /absolute/state [--json]
python3 <skill-directory>/supervised_delivery.py reconcile --state-dir /absolute/state --intent-id 2 --observation /absolute/obs.json --decision allow_retry --json
```

- After compaction read `state.json`, `report.md`, `events.jsonl`, `contract.json`, turn evidence — never reconstruct from memory. `status` is read-only.
- Unresolved intent: inspect its directory; owner observation outside the repo (`not_started`/`completed`+full `process`/`ambiguous`), then exactly one `allow_retry`/`accept_result` (exit zero after parser/identity/hash checks)/`record_failure`/`keep_stopped` (ambiguous blocks equivalent actions cross-run). No role/check starts; journaled, idempotent; conflicting observations fail.
- Budget exhaustion → `blocked_budget` (exit 5). Raise only existing budgets; validate with a separate empty state; `amend-budgets` with that digest. Increases only; no role/check/product write; wall deadline never shortened; journal replay idempotent.
- `doctor --state-dir DIR [--json]` (read-only): launcher path/version/commit/dirty state, manifest agreement, canonical roles, saved/current build transitions; same-version build change fails closed, version transition is logged.
- Controller `done=true` on a non-final checkpoint → typed `invalid_controller_decision`. After inspection, `retry-controller-decision --state-dir DIR --intent-id ID [--json]` clears only that decision; no role/check runs, no budget changes.

## 7. Schema 1 migration

Completed schema 1 state stays readable via `status`; unfinished runs stop with `migration_required`. Validate a schema 2 contract with a separate empty state, then `migrate` with that digest. Migration preserves evidence/unresolved actions, recovers legacy usage from hash-bound records (unrecoverable stays unknown, §2), and establishes a non-content secret baseline (v1 predating secret edits are undetectable retrospectively). It never repeats an unresolved action or reverse-applies.

## 8. Boundaries

- Never push, deploy, migrate production, upload, install packages, or mutate original-worktree Git. Exact authorization covers one declared action. Any further external effect needs an owner decision first.
- Tool boundaries (launcher flags/profiles + snapshots): Kimi controller/reviewer `Read,Grep,Glob`, Kimi executor `Read,Grep,Glob,Edit,Write,Bash` in the isolated copy; Codex reviewer `read-only`/executor `workspace-write`, network off; Pi allowlists (`read,grep,find,ls`; executor adds `bash,edit,write`; one-shot none) with `--no-mcp`.
- Pi has no built-in OS filesystem sandbox: tool allowlist + launcher snapshots are its boundary. Every CLI still executes local code via allowed tools. Credentials/secret-bearing sources need an owner-approved external OS sandbox (run the whole launcher inside it for hostile workloads). Redaction is defense in depth. The launcher installs nothing.
- Runtime: stdlib-only Python 3.9–3.13, macOS/Linux, POSIX `flock`/process groups. CI: Python 3.9–3.13 on Ubuntu/macOS; each declared combination needs actual CI evidence.

## 9. Post-approval session summary and self-improvement

Run this procedure in the outer operator session right after `run` exits 0 (`status=completed`, i.e. after controller `done=true` approval and accepted-only apply). It adds no launcher model call, gate or counter.

1. Read deterministic facts: `python3 <skill-directory>/supervised_delivery.py status --state-dir DIR --json` (`session_summary`), `<state-dir>/session-summary.json` and `report.md` (`## Session summary`, `### Corrections and rework notes`). Do not reconstruct numbers from memory.
2. Measure outer session tokens separately: on Kimi run `~/.local/bin/kimi-tokens <outer-session-uuid>` (use the real session UUID, never guess). Report outer tokens (`kimi-tokens`, includes its subagents) and launcher role tokens (`session_summary.tokens`) as two labelled lines plus their arithmetic sum. Never mix scopes silently. If `tokens.unknown_actual_intents > 0`, state that sums exclude unknown intents and are a lower bound.
3. Present the summary to the owner: total tokens, per-role (`tokens.by_role`: controller, executor, each `reviewer:<id>`) and per-executor/lane (`tokens.by_executor`: `executor` or `lane-0`/`lane-1`) tokens, wall time, checkpoints, accepted vs rejected attempts (`quality.accepted_attempts`/`rejected_attempts`, `rework_ratio`), injected prior-lesson IDs (`lessons_injected`).
4. Self-reflection and review: analyze what went badly using concrete evidence (rejected corrections, reviewer findings, failed checks, executor errors, outer-session hook/config friction or owner corrections). Separate observed facts from inferred causes. For each recurring or costly defect propose a concrete fix in three buckets: skill (`SKILL.md`, `templates/*`), global configs (`AGENTS.md`/`CLAUDE.md`/CLI configs), hooks/scripts. Apply edits to those files ONLY after explicit owner approval (or when already approved in the current task); never auto-rewrite global hooks/configs after a run.
5. Teach future runs (automatic feed-forward): persist 1–5 distilled, generalizable lessons (in English, imperative, ≤600 chars each, no secrets/customer data/file dumps) via:
   `python3 <skill-directory>/supervised_delivery.py lessons --text "<lesson>" [--text ...] --source-run-id <run_id> --json`
   The launcher stores them redacted in `lessons.json` under `$XDG_STATE_HOME/supervised-delivery` (default `~/.local/state/supervised-delivery`), records one run metric row per completed `run_id` in `runs-history.json`, and automatically injects bounded recent lessons (≤12 items / ≤4000 chars) into `context.lessons` of subsequent controller turns. Lessons never override verbatim spec. Use `runs-history.json` trends (`rework_ratio`, `total_tokens` per task) and `lessons_injected` to check whether injected lessons actually reduce rework; retire or replace lessons that do not help by proposing a clean `lessons.json` edit to the owner.
6. Preventable process incidents (e.g. reviewer/verification misses or owner-corrected misunderstandings): append one line per incident to `~/.claude/incidents.md` matching its header rules (`YYYY-MM-DD supervised-delivery: cause, owner quote «...» verbatim, consequence.` ending in the open square-bracket status tag). Never write literal examples of that tag inside `incidents.md` comments; logging an incident never authorizes editing rules/hooks by itself.
