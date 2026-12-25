# Workspace mode (`workspace_root`) and Phase 0

Multi-repo work in one folder. Example: [contract.workspace.example.json](../contract.workspace.example.json). Contract fields/sources: [contract.md](contract.md). Stop command table: SKILL.md.

## Core model

- `workspace_root` instead of `repository`: edits directly on owner branches in real repos; launcher never runs `git checkout`/`branch`/`add`/`commit` and never applies back a copy. `state_dir` outside `workspace_root` AND every git worktree (`0700` dirs, `0600` files, `owner-commit.sh` `0700`).
- Roles `discovery`, `executor`, `reviewers` always, `architect` and `controller` (chief) on new runs. Budgets `discovery_turns` (20 default), `architect_turns` (20), `controller_turns`. `discovery` needs `discovery:<json>` action.
- `max_parallel_executors` (1..3) parallel repo lanes per wave with persistent per-repo executor sessions. Lane writes into non-target scope repos are quarantined/restored as violations.

## Phase 0 pipeline (v2: analyst lanes -> architect t1/t2 -> chief -> owner brief)

Legacy saved runs use `single_discovery` (read-only discovery with `max_discovery_protocol_retries` retries, default 3).

### Analyst lanes rules (owner-visible behavior)

- Lane count: S -> 1 lane; `discovery_lane_split` override wins; else `max_parallel_discovery` (default 2) and coverage needs give 1–2 lanes. Lanes own rows and matrix `repos` only in their share, run read-only (Kimi/Codex/Pi) under content-hash guard across all repos and root non-hidden files (`external_guard_v2` catches untracked/pre-dirty rewrites).
- Lane validation reports ALL errors together (`; `-joined). Fails a lane when: row/matrix `repos` outside share; missing `reason`, `allowed_writes` or verified on-disk `evidence` (`path`, `line`/`symbol`); `commit_title` not single-line English ASCII or with process traces; `depends_on` unresolvable; or:
  - Matrix row lacks `repos` in share, 7 keys, or source (`blocks`/`source_blocks` of known block IDs or `owner_decision` — uncited rows are invented). `test_spec` follows A24.
  - Block dispositions incomplete: EVERY lane must dispose EVERY spec block relative to its share (`matrix` with own `row_ids`, `question` with own `gap_id`, or `not_applicable` with `reason`). Coverage by at least one lane is NOT enough — every lane disposes every block.
  - Spec gap lacks non-empty `question` or `spec_ref` equal to an EXISTING block ID from SPEC BLOCKS JSON (section title/path rejected), or question/`options`/`why_it_matters`/`context` contains run ID, lane IDs or own gap ID. `options` are strings.
  - `not_required` row lacks `reason` or `evidence`. `checks` listed on a lane row are filtered to that repo's known IDs — a check of another repo is never assigned to this row (see generated checks).
- Worked examples: `{inputs, expected, reasoning, spec_block, matrix_row}` with non-empty concrete values/reasoning, known block ID and own local matrix row ID, ordered by importance. Target **3–7 overall M/L, 1–3 S** (NOT 3–7 per lane).
  - Excess above max: launcher picks max alternating lanes (round-robin) and saves remainder in `unselected_examples` (each with `lane`) — NO model retry.
  - Shortage below min: merge feedback goes ONLY to lanes that have `change` rows.
- Merge: prefixes matrix IDs `<lane>-` (existing prefix kept) and remaps dispositions/examples; dedups repo rows (`checks` unioned) and gaps by `(question, spec_ref)`. Blocks not mapped by ANY lane to `matrix` or `question` become `not_implemented_blocks`. Merge feedback also checks `required_coverage_repos` rows, `depends_on` targets present in map, a matrix row per change repo and matrix reference for each `covered` spec item.
- Lane retries, cache and crash intents:
  - Invalid output resumes verified lane session with ALL errors in feedback. Missing/mismatched session -> drop entry and run fresh session with previous output + all errors in feedback. Success clears lane feedback.
  - Lane and merge protocol failures each bounded by `max_discovery_protocol_retries` -> `discovery_blocked` exit 5. Bare `run` on pipeline `discovery_blocked` resets BOTH counters, clears lane cache and bumps generations (real new model calls, not cache).
  - Completed lanes cached by `(share, generation, spec_version, blocks hash)`; lane feedback bumps only affected generations; owner return re-runs only selected lanes and reuses unchanged cached lanes.
  - Under `read_only_auto_repeat` (new runs), a crashed lane intent first recovers its saved valid response without a new call; otherwise it auto-reconciles as usage `unknown` with reservation kept (`allow_retry`, no manual owner input) and its retry runs once in a fresh session with `intent.automatic_repeat` recorded (link recovered from that closed record if killed before repeat admission). A second interruption stops recoverably as `read_only_interrupted` (exit 5, `awaiting_owner`) for printed `reconcile ... --decision record_failure` + `run` commands. Legacy runs keep A15 reconciliation: lane intent with `started` marker or failed CLI call without usage -> usage `unknown`, reservation kept, `allow_retry` retry allowed. Only truly unstarted intents stay `not_started`.

### Architect, chief and round cap

- Architect (Kimi read-only persistent session resumed `-S`):
  - Turn 1 (`ARCHITECT PHASE0 TURN: independent`): spec/task only, no merged map or matrix shown; output non-empty `expected_change_repos` and optional `consumers`/`dependency_order`/`key_rules` lists; saved before review.
  - Turn 2+ (`ARCHITECT PHASE0 TURN: review`, next line `REPO DIFFERENCES TO RESOLVE:` JSON array): `approve` requires resolving every reported repo difference in `repo_resolutions` (`evidence`/`reason` or `finding_id`, else protocol retry); `reject` feeds owning lanes.
- Chief (`controller` spec, separate chief session, `PHASE0 CHIEF TURN` + `PHASE0 DIGEST: <digest>`, `controller_turns` budget): `accept` accepted only with matching `digest`. Architect + chief rejections together capped at 2 correction rounds -> `phase0_blocked` exit 5.

### Stop files, brief (A23) and questions

Written at `scope_approval` and `phase0_blocked`: `impact-map.json`, `contract-matrix.json`, `suggested-scope.json` (with matrix, never prefilled confirmations; `accepted_findings: []` on blocked), `analyst-questions.md`, `phase0-brief.md`. `pending_owner_action` carries their paths, change repos, gaps, examples, matrix digest and `chief_digest`.

`phase0-brief.md` plain Markdown in exact order (no raw JSON; dicts rendered `key=value`; table cells escape `|` and newlines). Nothing owner must judge appears only in JSON:
1. `## Summary` — <=10 lines (task, scope, counts, publication order, decisions pointer).
2. `## Decisions needed from the owner` — unresolved findings and owner example corrections with chief disagreement reason first (examples unconfirmed), unmatched-check repos, open questions (options/why + link to questions file), assumptions, prior returns, chief conclusion/risks.
3. `## Repositories in and out of scope (and why)` — table `Repository | Change | Reason | Order | Check` (one row per repo; generated checks show command + `[generated]`; unmatched flagged).
4. `## Contract matrix rules` — table `Case | Rule | Expected result | Source` (`field_case`, `formula_guard`, `expected`, `spec_ref`/blocks).
5. `## Worked examples` — input, expected result, reasoning, confirmation status.
6. `## What will not be implemented` — unmapped passages with source/lines (or none).
7. `## Architect findings and their resolution` — decisions, findings, resolutions.
8. End `## Linked JSON files` — Markdown links to `[impact-map.json](impact-map.json)`, `[contract-matrix.json](contract-matrix.json)`, `[suggested-scope.json](suggested-scope.json)`.

`analyst-questions.md`: numbered question, quoted passage ONLY of block with `id == spec_ref` (or exact text `Spec passage is not specified.`), why it matters and options; appended plain section for unmatched-check repos when any. Contains no run/lane/gap IDs or role/model names; numeric mapping kept internally.

### `return-phase0`

Flags in SKILL.md (`--confirm-return-sha256` from dry-run). Eligible at `scope_approval` and `phase0_blocked` (v2 `awaiting_owner`).
- File keys: `comments`, `notes` (string or string array), `answers` (non-empty array), `example_corrections` (array of objects with existing non-empty example `id`; unknown `id` ignored on apply, non-object rejected), `partial` (bool). At least one content key required.
- Apply archives stop files to `phase0-history/<seq>/`, stores verbatim return, sets `phase="discover"`, `status="ready"` and chief return step, resets correction rounds to 0 and protocol counters. Chief gets `PHASE0 OWNER RETURN` verbatim.
- Chief `no_change` skips lanes/architect back to `scope_approval` with new digest — EXCEPT returns with `example_corrections` where `no_change` is refused (`allow_no_change=False`).
- `example_corrections` applied ONCE per return sequence (`inputs`/`expected`/`reasoning` replaced when provided; plain `correction` appended to reasoning) and set `confirmed: false`. Re-applied after lane merge on re-run; if chief disagrees they STILL apply, chief reason recorded, and brief Decisions shows correction + chief reason first with examples still unconfirmed until `confirmed_examples` confirms.
- After return from `phase0_blocked`, chief must pass fresh architect approval before brief again (cannot bypass architect on that return). Bare `run` from `phase0_blocked` auto-resumes ONLY invalid-output sources `architect_t1`, `architect_protocol`, `chief_protocol`, `chief_owner_return` (counters reset, map/matrix kept); substantive rejection returns 5.

### `approve-scope` rules

Flags in SKILL.md (`--confirm-scope-sha256` from dry-run). Allowed at `scope_approval`, `discovery_blocked` (owner scope) and `phase0_blocked`.
- Normal v2 `scope_approval` scope JSON requires:
  - `confirmed_examples`: `true` or array of all proposed example IDs / 1-based indices. Every proposed example must be confirmed, else exit 2. Confirmed examples flow to executor (implement as executed tests with exact values) and reviewers (missing/altered test = P1).
  - `question_dispositions`: array covering every open question (`[]` allowed when none): `{id, disposition: "answered"|"assumption", answer}` (`reason` accepted for assumption text; `accepted_assumption`/`assumed` -> `assumption`) or `{id, disposition: "deferred", reason, affects_rows: [...]}` (non-empty `reason` and `affects_rows` of existing matrix row IDs). Answers become assumptions; deferred rows shown to executor as do-not-implement-by-guesswork and reviewers as non-findings. Missing/unknown/duplicate keys exit 2.
- From `phase0_blocked`: `valid_map` must be true (non-empty impact repos and matrix) and `accepted_findings` `[{"id": ..., "reason": ...}]` (non-empty strings, unique, sorted) must equal EXACT set of open blocking finding IDs in stop. Bound into `scope_sha256`, stored and shown to executor (`role_contract`/prompt) and reviewers (review bundle) so they do not re-block; owner override replaces chief acceptance. Baseline checks still run after approval.
- Editable scope row keys: `repo`, `expected_branch` (omit -> current non-detached branch), `base_branch`, `allowed_writes`, `checks`, `depends_on` (must resolve inside final scope), `notes`, `instruction`, `commit_title`, `no_changes_reason`, `publish_after` (bool), `baseline_may_fail` (check IDs, green at final completion), `document_paths` (`mixed`), `spec_items`, `allow_public_repo` (bool).
  Top keys: `assumptions` (`{question, answer}` objects — bare strings rejected when `spec_gap_policy: "require_assumptions"`), `spec_item_coverage`, `coverage_notes` (reason + verified evidence), `contract_matrix`, `rebaseline` (`head_drift`/`branch_required` stops only).
- With `chief_acceptance` (not `phase0_blocked`), on-disk `impact-map.json` and `contract-matrix.json` must match chief digests else exit 2. Matrix must cover all change scope repos. Owner matrix diff recorded; `scope_sha256` and `owner_approval_digest` bind matrix sha256, confirmed examples sha256, dispositions and used generated checks. Apply -> `phase="preflight_scope"`, `status="ready"` -> `run`.

## Checks and generated checks (A21)

- Workspace-level check has `repo` absent/`""`/`"<workspace>"`/`"."`; others target one repo. Final DoD = scope row `checks` union applicable DoD checks (no `repo` or `repo` in scope) union `wave_gate_checks`; never checks targeting out-of-scope repos. Check `cwd` inside repo and `workspace_root`. `check:` action needed when check `external_call` true or `env` non-empty.
- Resolution per repo (never alphabetical first check): (1) valid explicit row `checks` (scope file list strictly checked at approval: unknown ID or foreign-repo check -> `ContractError` exit 2 naming check and target repo, never reassigned); (2) valid top-level lane/map `checks`; (3) declared contract checks whose `repo` resolves to this repo; (4) generated check; (5) unmatched (`checks: []`, repo in `unmatched_check_repos`).
- Built-in templates (`external_call: false`, `max_calls` 60, `cwd` `.`, timeout 900 for gradle/maven else 600):

  | Template | Default `argv` (and module form) | Detected by build files |
  |---|---|---|
  | `gradle` | `["./gradlew","test"]` / `["./gradlew",":{module}:test"]` | `gradlew`, `build.gradle`, `build.gradle.kts` (no `gradlew` -> `gradle`) |
  | `maven` | `["./mvnw","-q","test"]` / `["./mvnw","-q","-pl","{module}","-am","test"]` | `mvnw`, `pom.xml` (no `mvnw` -> `mvn`) |
  | `go` | `["go","test","./..."]` | `go.mod` |
  | `cargo` | `["cargo","test"]` | `Cargo.toml` |
  | `npm` | `["npm","test"]` | `package.json` with non-empty `scripts.test` |
  | `python_pytest` | `["python3","-m","pytest"]` | `pytest.ini`, `pytest` in `pyproject.toml`/`setup.cfg`, `[pytest]` in `tox.ini` or `pytest` line in `requirements*.txt` |
  | `python` | `["python3","-m","unittest","discover"]` | test `.py` files exist (`test*.py` or `*_test.py` in root or `tests/`/`test/` up to one subdir) |

  Model `check_template` chosen if template matches build files; mentions in `.gitlab-ci.yml`, `.github/workflows/*.yml`, `AGENTS.md`, `Makefile` boost candidate score. Profile `check_templates` overrides built-ins ([contract.md](contract.md) spec and no publish/deploy/push/install tokens). Python repo with neither pytest indicator nor test files has no Python template and becomes the normal unmatched-check Phase 0 question.
- Model may pass `check_template` and typed `check_params` (`{"module": "app"}`) — NEVER free command (`command` is not a row key; `command`/`argv`/`cmd`/`script`/`exec`/`shell` inside `check_params` rejected). `module` must match `^:?[A-Za-z0-9_][A-Za-z0-9_:-]{0,80}$`, no `..`/leading `.`, and resolve to a Gradle project path from `settings.gradle`/`settings.gradle.kts` after applying sequential `project(...).name = ...` renames (literal names, nested projects, `.kts` supported; old directory/unrenamed name is not accepted once renamed); invalid module or non-literal/unresolvable settings names fall back to plain `./gradlew test` and no `{module}` remains in argv.
- Generated ID deterministic from `(repo, template, module)` (`gen-...` <=64 chars; `:app` == `app`), explicit checks win on collision. Frozen in state and `impact-map.json`, bound into `scope_sha256` (`generated_checks` in digest payload), proven by baseline run after approval and included in executor/reviewer check lists and final DoD. Covered by normal `approve-scope` with NO separate approval (brief shows one row per repo with its checks).
- Unmatched repo (no declared check, no matching template): no lane protocol retry; in `unmatched_check_repos`, `analyst-questions.md` and brief Decisions asking for a local test command (add explicit contract check) or repo exclusion. Approving with unresolved/empty `checks` refused at approval (`ContractError` exit 2) with remedy — never terminal `failed` later. `wave_gate_checks` also validated at approval to exist and target only scope/workspace.

## Preflight, baseline and review bases

1. `preflight_scope` verifies each scope repo is own git worktree root on expected branch (`branch_required` exit 5 with `owner_line` rendered via `branch_required_template`; detached HEAD refused). Freezes run baseline and `review_base` (snapshots/meta/blobs) and non-scope status baseline. `review_base` (commit-tree base for review diff and `owner-commit.sh`) differs from run baseline (keeps pre-dirty owner files out of review diff and staging). Non-secret pre-dirty baseline files backed up (`0600`, no size skip; missing backup fails closed rather than substituting HEAD).
2. Review bases from preflight baselines (not Phase 0). Resuming `0.10.2` runs missing review bases restores them from saved baseline snapshots/blobs/meta ONLY for scope repos with baseline meta (never current tree; repos without meta get preflight baseline). Missing snapshot/`head_sha`/blob -> recoverable `awaiting_owner` `review_base_evidence_missing` (bare `run` resumes saved resume phase once fixed).
3. Guard snapshots tolerate disappearing files; scope snapshot `OSError` retried (4 attempts) then recoverable `scope_snapshot_unreadable` (`awaiting_owner`, bare `run` resumes saved phase), not `failed`. Non-scope unreadable/disappeared files appear via `external_status_deltas`.
4. Pipeline v2 `run_baseline_checks` before first plan runs scope row checks on unchanged tree (no reuse cache). Red check outside row `baseline_may_fail` stops `baseline_checks_red` exit 5 (`awaiting_owner`), 0 executor calls, 0 checkpoints, tree untouched. Owner fixes env -> bare `run` (auto-resumes v2), or `baseline_may_fail` via `approve-scope`. Results shown in prompts/evidence; `baseline_may_fail` checks must be green on current hashes at final non-publish-gate completion.

## `workspace_config` and execution stops

Optional keys (engine hardcodes none of domain lists): `max_scan_depth` (default 3, int 1..8; `repo_scan_depth` alias must match if both set), `exclude_dirs`, `excluded_repos` (+ aliases `dead_repo_names`, `excluded_repo_paths` — never `change`/scope), `required_coverage_repos`, `required_coverage_spec_items`, `rule_files`, `branch_required_template` (`{{service}}`, `{{expected_branch}}`, `{{base_branch}}` -> `owner_line`), `default_base_branch`, `max_discovery_protocol_retries` (3), `spec_gap_policy` (`proceed`/`require_assumptions`), `source_max_bytes` (1..4 MiB), `wave_gate_checks`, `max_parallel_discovery` (1 or 2), `discovery_lane_split`.
- Inventory bounded depth, real git worktrees (`.git` dir or valid gitfile resolving to itself via `git rev-parse --show-toplevel`; symlinks/broken pointers skipped).
- `required_coverage_repos` each need impact row and final coverage; `required_coverage_spec_items` in `spec_item_coverage` (`{item, disposition: covered|not_applicable, reason, repos?}`).
- `rule_files` snapshotted (non-symlink non-secret UTF-8, <=256 KiB each, <=1 MiB total). Executor in R gets root rules (outside inventoried repos) + R's rules only; list non-native rule dirs explicitly.

Execution stops and flows:
- Branch/HEAD checked before every role turn and every check: drift stops `branch_required`/`head_drift` exit 5 (bare `run` auto-resumes, re-checked); `.git` index/config or secret changes fail `failed`. `scope_commit_title_invalid` stop before executor asks owner to fix `commit_title` via `approve-scope` (`command` in stop) — titles never sent to executor as corrections.
- Waves by `depends_on`; green intermediate wave checks advance progress without reviewers. Final/targeted rounds run external review and evaluate. Review reject reopens finding target repos in topological corrective sub-waves without synthetic intermediate attempts (`correction_rounds` cap applies). Rebaseline `head_drift` via `"rebaseline": true` scope (shifts `review_base` only for shifted baselines).
- `scope_expansion`: `SCOPE_EXPANSION_REQUEST` one-line JSON array marker with `reason`, `evidence_file` (verified on disk in inventoried non-excluded repo outside scope) and `line` and/or `symbol`. Unverifiable/already-scoped markers recorded as ignored without stopping. Review `suggested-expansion.json` (row checks only from that repo or resolved at approval) -> `approve-scope-expansion` (flags in SKILL.md). Apply under `run.lock` checks matching pending stop and digests, clears `pending_owner_action` (replay exit 2); unions prior `checks`/`allowed_writes`, leaves prior matrix rows unchanged (additions only), keeps baselines/sessions of completed repos and baselines new repos before edits.

`publish_after`: publication stop ONLY when an unfinished scope repo depends on it directly or transitively (excluding itself). Otherwise gate skipped and final handover used. Publish gate passes external review first (never complete from wave checks alone), then `publish_required` exit 5. Owner publishes externally -> `record-publish` (`--confirm-publish-sha256` from dry-run) -> bare `run` for dependents. Passes verified to still match reviewed content.

`refresh-sources` (dry-run -> `--confirm-refresh-sha256`): re-ingests sources (fetchers run, bridge/local files read), bumps `spec_version`, updates provenance (incl. `spec_paths`); refuses on completed/failed. Workspace also refuses if any baselined repo differs from run baseline, archives old map to `impact-history/impact-map-spec-<prev>.json` and resets scope/baselines/checkpoints/Phase 0 to `discover`/`analysts`. Single legacy updates cache and `spec_version` without reset only while isolated copy unchanged vs baseline.

## Completion and boundaries

Exit 0: code in owner branches uncommitted. Written `session-summary.json` (coverage, handover, `test_line_counts`, `late_findings`, reviewer/token/quality stats, assumptions/gaps, external deltas), `report.md` (`## Coverage table`, `## Added product and test lines`, `## Late findings`), `owner-commit-plan.json` and `owner-commit.sh` (`0700`, `bash -n` checked, NEVER run by launcher).
Present `сервис | ветка | от какой ветки | заголовок коммита (англ.)` from `handover_table`, path to `owner-commit.sh` (stages only explicit delivery files differing from HEAD, never `git add .`; warn on `pre_dirty_included` mixed-hunk files), `test_line_counts`, reviewer/token metrics, `late_findings` outcome, open `spec_gaps` and `external_status_deltas`.
Guarantees: out-of-scope edits restored (dir modes and pre-dirty untracked files too); unauthorized new entries and leftover new empty dirs moved to `state_dir/quarantine/` (never `rm`/`git checkout`). Non-scope repos untouched (external drift recorded only; not an OS sandbox). Completion gate: DoD and `baseline_may_fail` green on current hashes, reviewers `pass` (fresh or valid `carried` under `reviewers_by_size`), no deterministic/doc/trace violations, `required_changes` pass, artifacts present, `coverage_ok` and review invariant (current tree hash and bundle file list equal `review_base` diff). Late P1 gate ([review-protocol.md](review-protocol.md)) and A24 ratio check run BEFORE `owner-commit.sh` is written.

Publication boundary: block run ID, state dir path, `supervised-delivery` marker, inline tracking IDs (`<x>:a<N>:<id>`) and lane row IDs (`lane-<n>-...`) in added product lines and commit titles; `M1`/`B1`/gap IDs/short names NOT blocked. Unreadable added file content reported as trace violation. Added-line hits return to executor pre-review without reviewer calls; commit titles checked at both approve commands (exit 2). Public remotes (`github.com`, `gitlab.com`, `bitbucket.org` in `git remote -v`) refused in scope unless row `allow_public_repo: true` (explicit owner authorization).
