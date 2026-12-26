---
name: supervised-delivery
description: >-
  Supervise coding or document delivery with read-only discovery/architect/chief, resumable executor and fresh
  independent reviewers across Kimi, Codex and Pi: verified diffs/tests/logs, durable budgets, owner stops,
  publication gates and accepted-only handover. Use for supervised implementation, multi-repo delivery or run
  recovery. Exact authorization is required for every external action.
metadata:
  version: "0.11.1"
---

# Supervised delivery

Never emulate the launcher state machine with background PIDs, never edit `state.json` by hand, never replace a required reviewer with your own reading.
Set `S=<skill-dir>/supervised_delivery.py`; commands below run as `python3 "$S" <subcommand> ...`. Discovery hosts: Kimi Code, Claude Code.

## Modes

- **Workspace (`workspace_root`)** (prefer for multi-repo or unknown affected repos): edits happen directly in real repos on owner branches; launcher never commits or switches branches. Phase 0 needs `discovery`, `architect`, `controller`. Example: [contract.workspace.example.json](contract.workspace.example.json).
- **Single (`repository`)**: one known repo in an isolated copy; only accepted work applies back atomically. New M/L contracts also require `architect` and matrix gate. Example: [contract.example.json](contract.example.json).
- `deliverable_kind` `document`/`mixed`: set `deterministic_review.documents`; `mixed` scope rows use `document_paths`.

## First-time setup

Standard config dir is `$XDG_CONFIG_HOME/supervised-delivery` when set, else `~/.config/supervised-delivery` (outside repos; run state stays in its own `--state-dir`).
```bash
CFG="${XDG_CONFIG_HOME:-$HOME/.config}/supervised-delivery"
mkdir -p "$CFG/homes/architect" "$CFG/homes/chief" "$CFG/homes/executor" "$CFG/homes/discovery" "$CFG/homes/rev-one" "$CFG/homes/rev-two"
chmod 700 "$CFG" "$CFG/homes" "$CFG"/homes/*
```
Make one home per non-Pi role (`architect`, `chief`, each `<reviewer id>`, non-Pi `executor`/`discovery`). Never use everyday `~/.kimi-code` or `~/.codex` (refused even via symlink).
Log in once per home: `KIMI_CODE_HOME=<home> kimi login` or `CODEX_HOME=<home> codex login` (Pi homes keep their rules). Launcher never creates homes, logs in or copies credentials.
Put `profile.json` at `"$CFG/profile.json"` (`chmod 600`); `$SUPERVISED_DELIVERY_PROFILE` is only an override. Point role `home` at these dirs (examples use `~/.config/supervised-delivery/homes/<role>`) and run `validate`. Details: [references/contract.md](references/contract.md).

## Pre-run checklist

1. **Verbatim spec attached**: `sources` or `spec_paths` hold exact spec text, not paraphrase.
2. **Rule files listed**: `workspace_config.rule_files` lists root/repo rules (non-native dirs are not auto-loaded).
3. **Checks proven runnable** on current tree (`command`, `cwd`, `env`, `repo` verified; `external_call: false` only for local checks).
4. **Matrix read**: `contract-matrix.json` rows carry all 7 keys `id, spec_ref, field_case, input_units_null, formula_guard, expected, test_spec` and `repos` in workspace; expected values come from spec.
5. **Open questions answered**: answered/dispositioned, deferred with `affects_rows` and reason, or returned via `return-phase0`; never dropped silently.
6. Profile digest or `"no profile"` shown by `validate` matches intended `profile.json`.

## Normal flow and owner stops

1. Copy example outside any repo; fill fields and `authorized_external_actions` (`validate` prints missing). `state_dir` dedicated, empty (except bridge inputs), outside every git worktree.
2. `python3 "$S" validate C --state-dir DIR --json` (0 spawns, 0 writes). Show `owner_summary`, ask only «Запускаем этот контракт?» Never ask owner to type digests.
3. `run C --state-dir DIR --confirm-contract-sha256 <digest>` (`run` = `python3 "$S" run`). Resume unchanged omits confirm.
4. Exit 5 = owner stop: read `status --state-dir DIR --json` (`pending_owner_action.kind`), act per table, then bare `run`.
Write commands: dry-run (omit `--confirm-*` or `--dry-run`) -> digest -> apply with `--confirm-*`.

Bare `run` auto-resumes ONLY: `branch_required`, `head_drift`, `baseline_checks_red` (pipeline v2), `discovery_blocked` (v2), `unchanged_tree_after_reject`, `scope_tree_changed_in_review`,
`phase0_blocked` with `source` `architect_t1`/`architect_protocol`/`chief_protocol`/`chief_owner_return`, `matrix_gate_blocked` with `source` `controller_empty_matrix`/`architect_protocol`, `review_base_evidence_missing`, `scope_snapshot_unreadable`.

| `pending_owner_action.kind` | Action (`<cmd>` flags; apply with shown confirm after dry-run) |
|---|---|
| `scope_approval` | `return-phase0 --file notes.json` (`--confirm-return-sha256`), OR edit `suggested-scope.json` -> `approve-scope --scope-file scope.json` (`--confirm-scope-sha256`; confirm examples, disposition open questions) |
| `phase0_blocked` | `return-phase0` (fresh 2 rounds); OR `approve-scope` with `valid_map` and `accepted_findings` `{id, reason}` for all open findings; OR `refresh-sources` (`--confirm-refresh-sha256`) |
| `matrix_approval` | `approve-scope --scope-file matrix.json` (`{"contract_matrix":[...]}`; `--confirm-scope-sha256`) |
| `branch_required` / `head_drift` | `branch_required`: owner makes branches from `owner_line` (or runs `owner-branches.sh` from brief). `head_drift`: restore HEAD or `approve-scope` with `"rebaseline": true` |
| `baseline_checks_red` | Fix env then bare `run`, or `approve-scope` with scope `baseline_may_fail` |
| `publish_required` | Owner publishes -> `record-publish --repo REPO --artifact-version VER` (`--confirm-publish-sha256`) |
| `spec_gap` | `answer-spec-gap --file answers.json` (`--confirm-answer-sha256` or `--confirm-spec-gap-sha256`); `{"answers":[{"question","answer","blocked_rows"}]}` |
| `finding_dispute` | `resolve-findings --file res.json` (`--confirm-resolution-sha256` or `--confirm-findings-sha256`); `{"resolutions":[{"id","decision":"uphold"|"dismiss","reason"}]}` |
| `late_findings_decision` | `resolve-findings` same flags; `decision` `accept` (complete) or `return` (to executor) with `reason` (aliases `dismiss`/`uphold`) |
| `unchanged_tree_after_reject` / `scope_tree_changed_in_review` | Bare `run` |
| `scope_expansion` | `approve-scope-expansion --delta-file delta.json --request-id ID` (`--confirm-request-sha256`, or `--scope-file`/`--confirm-scope-sha256`) |
| `scope_commit_title_invalid` | Fix `commit_title` in scope -> `approve-scope` (`--confirm-scope-sha256`) |
| `coverage_notes_required` | `record-coverage-notes --file notes.json` (`--confirm-notes-sha256`) |
| `budget_amendment` (`blocked_budget`) | Raise only budgets -> `validate` in empty dir -> `amend-budgets amended.json --confirm-contract-sha256 <new>` -> `run amended.json` |
| `discovery_blocked` | Bare `run` (pipeline v2), `approve-scope`, or `refresh-sources` |
| `reviewer_protocol_failed` / `reviewer_evidence_blocked` | Fix cause -> `resolve-review-block` -> bare `run` |
| `invalid_controller_decision` | `retry-controller-decision --intent-id ID` -> bare `run` |
| `executor_interrupted` | Executor never auto-repeats. Check `changed_files` (`unknown` + reason on error; first 200, `changed_files_total` total) -> run the printed full commands in order (`reconcile ... --decision record_failure` per open call, then `run`); observation files are already written |
| `read_only_interrupted` | Second interruption of a read-only repeat (one kind for lanes, architect, chief, reviewer; `intent_ids` lists open calls of wave) -> run the printed `reconcile ... --decision record_failure` commands then `run`; each reconciled call gets one new call; bare `run` makes none |
| `open_blockers` | Repo-scoped collection: several open items (`items[].kind` = `spec_gap`/`finding_dispute`/`baseline_checks_red`/`publish_required`) with per-item `command`. Run each item command (`--apply` or `run`); partial resolution leaves the rest stopped |
| `provider_login_required` / `provider_wait_exhausted` | Provider login error (never waited) / 24h cumulative provider wait per call reached or reported reset >24h away (immediate stop, `reset_at` shown). Fix login or let quota recover -> bare `run` (printed `run` command) |
| Other stops | `matrix_gate_blocked` `missing_architect` -> new contract with `architect`; `default_cli_home_refused` -> fresh run with isolated homes (saved run's home untouched); unresolved non-auto-repeat intents (controller, checks) -> `reconcile --intent-id ID --observation obs.json --decision ...`; schema 1 -> `migrate` |
| Schema 1 `migration_required` | `validate` schema 2 in empty dir -> `migrate contract2.json --confirm-contract-sha256` |

`reconcile` decisions: `allow_retry`/`accept_result`/`record_failure`/`keep_stopped`. Read-only: `status --state-dir DIR [--json]`, `doctor --state-dir DIR [--json]`.
On macOS keep the machine awake for multi-day runs with `caffeinate -i python3 "$S" run ...` (or `caffeinate -i -w <pid>`).
`status` shows current step (`CURRENT_STEP`), last progress (`LAST_PROGRESS`), what it waits for and until when (`WAITING_FOR`, `WAITING_UNTIL`; `-` = no time deadline). Plain `status` and every `run` exit (including repeated bare `run` at a stop) reprint all commands of `pending_owner_action` (and each `items[]` command). New workspace runs also use policies `provider_wait` (provider quota/rate-limit/outage errors — never exit-0 complete answers — wait for reset or backoff with active clock paused and no product/correction budget spent; never model switch; Ctrl+C aborts immediately with no new call; kill/reboot during the pause resumes remaining pause without owner for all roles; reset >24h away or 24h cap stops `provider_wait_exhausted`), `preapproval_baseline` (`owner-branches.sh` beside brief; baseline checks before Phase 0 stop; only green results reused after approval on identical tree/commit/command, red always re-run), `independent_blockers` and `architect_dispute_decision` (workspace P1 disputes decided by fresh read-only architect — crash auto-repeat once like other read-only roles — binding, listed at end; P0/`ambiguous` go to owner; red env/spec gap/dispute/publish block only affected+dependent repos, continue independent work, then one stop; after last decision targeted correction of exactly the answered/upheld repos with answer/finding in prompt; no final review while any item or correction work is open).
New runs (`read_only_auto_repeat`) auto-repeat an interrupted read-only role once in a fresh session after guard checks, or reuse a valid saved response without a call; controller and checks never auto-repeat. Ctrl+C exits 130 with intent open and guard record kept; watchdog kills the model group when the launcher dies.

## Completion, boundaries and tests

Workspace exit 0 leaves code in owner branches uncommitted. Present in CURRENT message: `сервис | ветка | от какой ветки | заголовок коммита (англ.)` table from `handover_table`; path to `owner-commit.sh` (never run it yourself; it stages only delivery files, check `pre_dirty_included` in `owner-commit-plan.json`); `test_line_counts`; summary/metrics below.
Never push, deploy, publish, install or mutate Git refs on owner's behalf. External effects need exact `authorized_external_actions`. Pi has NO OS sandbox — wrap launcher in an owner-approved OS sandbox for hostile work. Never print secrets. Never bypass publication hooks or edit them.
Product files/tests/comments/commit titles must not contain run `run_id`, state dir path, `supervised-delivery` name, tracking IDs `rev:a1:id` or lane row IDs `lane-0-...`. Domain IDs like `M1`/`B1` are not process traces. Public remotes (`github.com`, `gitlab.com`, `bitbucket.org`) need scope row `allow_public_repo: true`. Python 3.9–3.14 stdlib only.

Test rules (few, precise tests), enforced in v2/workspace executor/reviewer/discovery/controller prompts:
- Every test protects a distinct rule, boundary or reproduced defect and would fail if broken. Every matrix row stays covered, but related rows share one parameterized test; confirmed examples are cases in it, not separate classes.
- Extend an existing test first via the real entry point, not each layer again. Do not test getters, constructors, trivial mapping, framework, mocks or implementation details; no repeated non-boundary numbers; no large copied fixtures.
- `test_spec` names the smallest proving test and, where possible, the existing test class to extend; same proof -> same test. Executor removes/merges non-unique tests before finishing. Coverage percentage and test count are not goals.
- Reviewers report redundant tests as notes (`notes`) only; missing test for a matrix row still blocks; "more tests would be nice" never blocks.
- Launcher counts added product/test lines per repo (excluding generated files and data fixtures) in evidence, report and handover. When test lines > 150 and > 1.5x product lines, it asks the same executor session ONCE to merge/remove or name each protected rule — not a rejection, not a correction round, never repeats; result stands.

## References (read when)

- [references/contract.md](references/contract.md) — fields, homes/profile, canonical actions, budgets/policies, `sources`, matrix gate, `documents`.
- [references/workspace.md](references/workspace.md) — Phase 0, brief/questions, `approve-scope`/`return-phase0`, generated checks, `workspace_config`, baseline, `publish_after`, handover.
- [references/review-protocol.md](references/review-protocol.md) — verdicts/tracking IDs, protocol retries, delta review/lock, `late_findings`, `SPEC_GAP`, disputes and reviewer metrics.
- [references/recovery.md](references/recovery.md) — run/status/doctor, `reconcile`, `amend-budgets`, `migrate`, commands, post-run metrics and lessons.
- [references/internals.md](references/internals.md) — adapters/argv, home config, stages/waves, guards, clock and stores.

## Post-approval session summary

After exit 0 (0 model calls): read `status --json`, `session-summary.json`, `report.md`.
Measure outer-session tokens with your own tool and report separately from launcher tokens (`wall_seconds` includes owner waits; `active_wall_clock` excludes them for budget).
Present `quality` (`attempt_rejection_rate`, `first_pass_accept_rate`, `first_review_pass` — `null` if unreviewed — `review_rounds`, `correction_rounds`, `disputes`), `reviewers` stats, `test_line_counts` and `late_findings`.
Add 1–5 lessons: `python3 "$S" lessons --text "<lesson>" --source-run-id <run_id> --json` (1–8/call, <=600 chars). Edit global config/hooks/skill files ONLY with owner approval. Full metric/lesson rules: [references/recovery.md](references/recovery.md).
