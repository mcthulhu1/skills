# Recovery, validation, owner commands and post-run summary

Define `L` as `python3 <skill-dir>/supervised_delivery.py` (absolute path to `supervised_delivery.py`). All commands below run as `L <subcommand> ...`, optional `--json`.

## Validate, confirm, run

```bash
L validate /absolute/contract.json --state-dir /absolute/state --json
L run /absolute/contract.json --state-dir /absolute/state --confirm-contract-sha256 <digest-from-validate>
L run /absolute/contract.json --state-dir /absolute/state   # resume unchanged contract
```

- `validate` runs `check_runtime()` (Python 3.9–3.14, also on `run`), spawns 0 roles/checks and writes no state (`state_writes: 0` for schema 2). Shows `owner_summary` (repo/workspace, task, writes/actions/artifacts, roles/models/homes, checks, budgets, Git state, authorizations, `operator_profile` path/digest or `"no profile"`). Show it to owner and ask only «Запускаем этот контракт?» Never ask owner to retype digest.
- `--confirm-contract-sha256` required on first `run` when `state.json` absent; omit on unchanged resume. Resume needs no new confirmation.
- `state_dir`: outside `repository`/`workspace_root` AND every git worktree (exit 2 `ContractError` otherwise); real non-symlink dir, same user. Launcher keeps dirs `0700`, files `0600` (`owner-commit.sh` `0700`). Holds prompts, spec snapshots, briefs, logs, intents and commit script — never inside a repository. Fresh `validate` requires empty dir except allowed initial `mcp_bridge` files.
- Single preflight exclusions: pure git-ignored directories (no tracked files, first segment outside `allowed_writes` first segments, never `.git`) and ignored non-secret/non-`allowed_writes` single files excluded from snapshots and frozen in preflight data. Secret-named files (`.env` etc.) never excluded (tracked/protected, neither opened nor hashed). Tracked/non-ignored symlinks rejected.
- `workspace_copy_ignored`: optional list (<=32 repo-relative git-ignored untracked paths, default `[]`) copied physically into isolated workspace after copy — excluded from baseline/snapshot/scope and never published at apply. Must exist at preflight, be covered by exclusions and not symlinks, else exit 2; rejected on schema 1 `migrate`. Legacy runs without exclusions snapshot full tree.

## Status, compaction and doctor

- After compaction read `state.json`, `report.md`, `events.jsonl`, `contract.json` and turn evidence — never memory. `status --state-dir DIR [--json]` is strictly read-only; JSON includes full state plus `usage_summary` and `session_summary` (also prints `SESSION_SUMMARY=` path when file exists).
- Plain `status` prints `STATUS=`, `PHASE=`, `CHECKPOINTS_ACCEPTED=`, `CHECKPOINTS_REJECTED=`, `CONTROLLER_SESSION=`, `EXECUTOR_SESSION=`, `UNRESOLVED_INTENTS=`, `ACTUAL_TOTAL_TOKENS=`, `LATE_FINDINGS=` and one `LATE_FINDING=<json>` line per collected late finding, `REVIEWER_STATS=<id> ...` lines and paths. `--json` includes `session_summary` (`quality` rates/rounds/`first_review_pass`/`disputes`/`late_findings`, `malformed_spec_gaps`, `test_line_counts`).
- `doctor --state-dir DIR [--json]` (read-only): launcher path/version/commit/dirty state, manifest agreement (`manifest_matches`), canonical roles, saved vs current build transitions. Same-version build change fails closed on resume; version transition logged.

## Reconcile unresolved intents

`L reconcile --state-dir DIR --intent-id N --observation /absolute/obs.json --decision allow_retry` (decisions `allow_retry`, `accept_result`, `record_failure`, `keep_stopped`).
- Unresolved intent (`intended`/`started`/`reconciliation_required` without verified result): inspect its directory; owner observation outside repo records `not_started`/`completed` + full `process` or `ambiguous`, then exactly one decision.
- `allow_retry`/`accept_result` allowed only on verified exit 0 after parser/identity/hash checks (`accept_result` completes without repeating call). `allow_retry` permits safe retry. Journaled in `reconciliation.json`, idempotent, conflicting observations fail. Runs 0 role/check calls.
- Ambiguous/unknown outcome blocks cross-run equivalent paid action retry. Never hand-edit `intents` or delete `state.json`. Crash lane intents with `started` marker or failed CLI without usage are auto-reconciled by launcher as `unknown` usage with reservation kept and `allow_retry` ([workspace.md](workspace.md)).

## Budget exhaustion, attempt cap and `amend-budgets`

- Budget exhaustion -> `status: "blocked_budget"`, `run` exits 5 (bare `run` on saved `blocked_budget` stays budget-blocked until amended). `pending_owner_action.kind == "budget_amendment"` with budget key, `used`, `required` (or `invalid_controller_decision` path below).
- Procedure: raise only budgets in an amended contract copy -> validate with separate empty dir `L validate amended.json --state-dir /abs/empty --json` -> `L amend-budgets amended.json --state-dir DIR --confirm-contract-sha256 <new-digest>` -> resume with `L run amended.json --state-dir DIR`.
- Increases only: non-budget contract fields must be identical after normalization and budget key sets match, EXCEPT `max_attempts_per_checkpoint` which may be added/raised upward (default effective 3 -> higher allowed; lowering below effective rejected). `owner_confirmation_summary` shows effective value without mutating contract budgets.
- At cap launcher stops before next executor call with `pending_correction` and `pending_correction`/`correction_repos` intact (see [contract.md](contract.md) for `correction_rounds` counting). `amend-budgets` sets `status="ready"`, clears `pending_owner_action` without changing `phase` (`"executor"`), preserves correction, refuses when unresolved intents exist or active evidence tree changed, journals under `budget-amendments/<new_digest>/journal.json` (idempotent replay returns `idempotent: true`) and resumes straight into executor without repeating completed external calls.
- Invalid controller decision (e.g. `done=true` on non-final checkpoint) -> `needs_input`/`awaiting_owner` kind `invalid_controller_decision`. After inspection run `L retry-controller-decision --state-dir DIR --intent-id ID` (clears only that pending decision; no role/check runs, no budget changes) then `run`.

## Schema 1 migration

Completed schema 1 state remains readable via `status`; unfinished runs stop `migration_required`. Validate schema 2 contract on separate empty dir (`L validate schema2.json --state-dir /abs/empty --json`) then `L migrate /absolute/schema2-contract.json --state-dir DIR --confirm-contract-sha256 <digest>`. Preserves evidence/unresolved actions, recovers legacy usage from hash-bound records (unrecoverable stays unknown), establishes non-content secret baseline (pre-v2 secret edits undetectable retrospectively). Never repeats unresolved action or reverse-applies. `workspace_copy_ignored` rejected on schema 1 migration.

## Digest owner commands

All lock `run.lock` (except read-only), never mutate on dry-run and exit 2 `ContractError` on wrong stop or mismatched `--confirm-*`. Dry-run omits confirm (or `--dry-run` where supported); apply adds exact confirm from dry-run, then bare `run`. Base commands and flags are in SKILL.md stop table; extra flag aliases and output fields:
- `approve-scope`: `--scope-file` (`--dry-run` optional), apply `--confirm-scope-sha256` (`scope_sha256` in dry-run JSON). Also serves single `matrix_approval` (`{"contract_matrix":[...]}`), `head_drift` rebaseline and `phase0_blocked`.
- `approve-scope-expansion`: `--request-id ID --delta-file delta.json` OR `--scope-file` (confirm `--confirm-request-sha256` or `--confirm-scope-sha256`; dry-run returns `request_id`, `request_sha256`, `scope_sha256`). Apply clears stop so replay exits 2.
- `return-phase0`: `--file`, confirm `--confirm-return-sha256` (`return_sha256` field).
- `record-publish`: `--repo`, `--artifact-version`, confirm `--confirm-publish-sha256` (dry-run returns `publish_sha256`, plain output `PUBLISH_SHA256=`). Only from `publish_required`.
- `answer-spec-gap`: `--file` or single `{question, answer, blocked_rows}` or `--question`/`--answer`; confirm `--confirm-answer-sha256` (alias `--confirm-spec-gap-sha256`); prints `ANSWER_SHA256=`, `APPLIED=`.
- `resolve-findings`: `--file`, confirm `--confirm-resolution-sha256` (alias `--confirm-findings-sha256`); prints `RESOLUTION_SHA256=`, `APPLIED=`. Serves `finding_dispute` and `late_findings_decision`.
- `record-coverage-notes`: `--file` JSON `coverage_notes` (`reason` + verified `evidence`) and optional `spec_item_coverage`; confirm `--confirm-notes-sha256`.
- `refresh-sources`: `--dry-run`, confirm `--confirm-refresh-sha256`.
- No-confirm commands (then bare `run` unless noted): `resolve-review-block`, `retry-controller-decision --intent-id ID`, `reconcile` (non-retry/`keep_stopped` do not auto-`run`).
On exit 5, `pending_owner_action.command` in `status --json` carries the exact suggested command string where launcher provides one.

## Bare `run` auto-resume and interruption

The exact auto-resume list is in SKILL.md. Effects on resume:
- `baseline_checks_red` (pipeline v2) -> `preflight_scope` (baseline checks re-run on tree); `branch_required`/`head_drift` re-check branch/HEAD first.
- `unchanged_tree_after_reject` -> `executor` with `pending_correction` kept (workspace clean-tree cache cleared; review paid only after tree changes, else stops again).
- `scope_tree_changed_in_review` -> clears stale reviews/evidence/protocol state and runs `checks` then `review`.
- `phase0_blocked` invalid-output sources (`architect_t1`, `architect_protocol`, `chief_protocol`, `chief_owner_return`) -> reset protocol counters and resume matching Phase 0 step, keeping accepted map/matrix/lanes. Substantive architect/chief rejection and `matrix_gate_blocked` `missing_architect` are NOT auto-resumed.
- `review_base_evidence_missing`/`scope_snapshot_unreadable` resume their saved resume phase once evidence/environment is fixed.

All other `awaiting_owner` kinds return 5 on bare `run` until their command/owner action is applied. `failed` is terminal (start a new run after fixing cause). `interrupted` runs verify clean workspace/read-only state and recover completed calls from persisted process records without repeating them; unknown external outcomes stop for `reconcile`.

## Post-approval session summary and self-improvement

Run in outer operator session right after `run` exits 0 (`status=completed`, accepted-only apply done in single / handover written in workspace). Adds 0 launcher model calls.

1. Read facts from `L status --state-dir DIR --json`, `<state-dir>/session-summary.json` and `report.md` (`## Session summary`, `### Corrections and rework notes`, `### Reviewer findings`, `## Coverage table`, `## Added product and test lines`, `## Late findings`). Never reconstruct from memory.
2. Measure outer-session tokens with your own tool (outside launcher, never summed into launcher role tokens). Report outer-session tokens (state tool scope) and launcher role tokens (`session_summary.tokens`) as two labelled lines, plus arithmetic sum only clearly labelled as combined view. If `tokens.unknown_actual_intents > 0`, state sums exclude unknown intents and are a lower bound.
3. Present to owner:
   - total and `tokens.by_role` / `tokens.by_executor` (`executor` or lane labels) tokens; `wall_seconds` with note (wall includes owner waits; under `active_wall_clock` budget uses active time excluding owner waits — `active_elapsed_seconds` — amendable via `amend-budgets` on exhaustion);
   - checkpoints, accepted vs rejected attempts, `quality.attempt_rejection_rate` (`rejected/(accepted+rejected)` — not code-volume rework; `rework_ratio` intentionally absent), `quality.first_pass_accept_rate` and `quality.first_review_pass`, `quality.review_rounds`, `quality.correction_rounds`, `quality.disputes`, `quality.reviewer_calls_total`, `task_size`, `lessons_injected` IDs, `test_line_counts` (added product/test lines per repo) and `late_findings` (their fixed/owner-accepted status);
   - `reviewers` per-reviewer stats ([review-protocol.md](review-protocol.md)).
   - Metric definitions: checkpoint is externally reviewed only when it actually ran external review rounds (`review_phase` records rounds deduplicated by evidence hash). `first_review_pass` = `true` iff every externally reviewed checkpoint passed its first external review, `false` if any did not, `null` if none was externally reviewed. `first_pass_accept_rate` = fraction of externally reviewed checkpoints with `first_review_pass` true (`null` when 0 externally reviewed), so green wave checks never inflate it. `review_rounds` sums external review rounds; `correction_rounds` sums persisted counters (fallback rejected attempts on old runs); `disputes` counts owner-dispute batches.
   - `runs-history.json` (deduped by `run_id`, last 100 rows) stores these same summary metrics and per-reviewer stats for cross-run comparison of reviewer models on P0/P1 yield, repeats and tokens — propose keep/replace/tune to owner, never switch models automatically.
4. Self-reflection (outer retrospective): analyze failures from concrete evidence (rejected corrections, findings, failed checks, reviewer diagnostics, executor errors, hook/config friction, owner corrections); separate facts from inferred causes. Group fixes into skill (`SKILL.md`, `templates/*`, `references/*`), global configs (`AGENTS.md`/`CLAUDE.md`/CLI configs) and hooks/scripts. Apply ONLY with owner approval (or already approved in current task).
5. Lessons CLI:
   - `L lessons --text "<lesson>" --add /path/lessons.json --source-run-id <run_id> --json` (`--text` repeatable 1–8/call; `--add` file = list of strings or `{text, tags}` objects, or `{"lessons":[...]}`). `L lessons --json` alone lists stored lessons.
   - Persist 1–5 English lessons (`When <trigger> -> do <rule> because <cause>` style, <=600 chars redacted, <=5 tags of <=40 chars). Duplicate casefold text merges tags and source run IDs and increments `confirmations`; store keeps top 100 by confirmations on overflow.
   - Retrieval for new runs: matches contract `tags` (<=8 strings) and detected stack tag (`java`/`node`/`python` from `pom.xml`/`build.gradle*`/`package.json`/`pyproject.toml`/`requirements.txt`) and repo tag; untagged tasks only get `general`-tagged lessons. Picks up to 3 lessons within 1200 total chars by relevance and confirmations; snapshot frozen at run creation and injected into controller `plan` context only (never evaluate/resume; unchanged across plan crash retries; corrupt store -> `[]`). Cross-run files live in `$XDG_STATE_HOME/supervised-delivery` or `~/.local/state/supervised-delivery` (never touched in offline fake without `XDG_STATE_HOME`).
