# Review protocol, delta reviews, disputes and convergence

Read for verdicts, protocol retries, `repair_review`, `late_findings`, `spec_gap` or `finding_dispute`.

## Independent review and identity

- Reviewers always run in fresh sessions/processes, never shared with each other, executor or controller. Verdict binds checkpoint, attempt, evidence base sha256 and verified adapter identity (Kimi wire/session log, Codex rollout JSONL, Pi session JSONL).
- Identity failure (reused thread, rollout mismatch) fails closed immediately: exit 3, `status: failed`, 0 product attempts, NO protocol retry and NO executor resume. Apply/evaluate re-verifies executor and reviewer identities.
- Reviewers are read-only under content-hash guards: product write discards verdict -> `scope_tree_changed_in_review` (workspace bare `run` drops stale reviews/checks and re-runs `checks` then `review`). Tampered evidence/bundle/log hashes raise `DeliveryError` before evaluation.

## `verdict_format: 2` validation

All adapters share one v2 normalizer (`verdict_format: 1` legacy runs keep v1 validator). v2 has EXACTLY 9 top keys: `checkpoint, attempt, evidence_sha256, verdict, summary, findings, notes, missing_evidence, observations`.
- `verdict` = `pass`/`reject`/`needs_evidence`; `notes` strings; `missing_evidence` `{path, reason}`; `observations` `{reference, detail}` (non-empty strings).
- Finding: 8 required non-empty strings `id, severity (P0|P1|P2), spec_ref, file, scenario, expected, actual, minimal_fix` plus optional `kind` (`prior_open`|`fix_regression`), `caused_by` and `origin_id`. No other keys.
- Validation order: shape/keys -> `evidence_sha256` matches reviewer input -> P2 demoted to `notes` (`<id> (<spec_ref>): <minimal_fix> [<file>]`) -> `fix_regression` needs `caused_by` -> consistency/refs:
  - `pass`: 0 findings, 0 `missing_evidence`, >=1 observation. `reject`: >=1 P0/P1 finding (no count cap; report all confirmed P0/P1 at once), 0 `missing_evidence`. `needs_evidence`: non-empty `missing_evidence`, 0 findings.
  - Observation refs must be verbatim from prompt `ALLOWED OBSERVATION REFERENCES` (`check:`, `artifact:`, `file:`; interactive allows all regular non-secret files, one-shot changed/included files). Ref lists computed per review, not hashed into evidence.

Identity of findings and owner dismissals (A5):
- Launcher assigns canonical tracking `id` `<reviewer_id>:a<attempt>:<raw>` (collision `-2` suffixes; reload keeps existing tracking IDs) and `origin_id` (raw local ID). Match to an open item by tracking ID (or unambiguous raw/origin) maps back to open item's tracking ID with `kind: prior_open`.
- Repeats of owner-dismissed findings (by `id`, `origin_id` or stored aliases) are dropped from findings and noted in `notes` as non-blocking. If `reject` has then 0 findings and empty `missing_evidence`, verdict becomes `pass` (safe `check:` observation added).
- Reviewers get dismissed entries (`id`, `origin_id`, `aliases`, reason) to avoid re-reporting. Executor structured findings and repair `open_findings` exclude dismissed and carry `origin_id` next to tracking `id`.

## Protocol retries and `needs_evidence`

- Verdict format/JSON/schema/ref/oversize/UTF-8 and delta-lock ID/`caused_by` errors NEVER enter product `reviews`/`attempts` and NEVER resume executor. They retry the SAME reviewer in a fresh session with error feedback and allowed refs appended.
- Budget: 1 initial + max 2 protocol retries per reviewer per attempt; retry count persisted BEFORE spawn (crash reload replays finished local result for free). Retries count `reviewer_usage`/`reviewer_calls` and wall/token budgets, but skip reviewer `max_calls` and global `reviewer_calls` count caps for these <=2 retries. Usage from failed format still recorded so intent is not unknown usage.
- `needs_evidence` (and `insufficient_evidence:` normalized to it): `one_shot` escalates same reviewer to `interactive` (persisted per attempt, uses 1 of 2 retries); `interactive` retries within same budget. Never resumes executor. Interactive has Read/Grep/Glob; `one_shot` disables tools and sends inline hash-bound `packet` (with contract projection and `packet.repair_review`). Codex and Pi reviewers receive full prompt via stdin. `verdict-schema.json` written per one-shot dir.
- Budget spent -> `reviewer_protocol_failed` or `reviewer_evidence_blocked` exit 5 `awaiting_owner` (`active_attempt` kept). Owner fixes cause -> `resolve-review-block --state-dir DIR [--json]` (no digest; resets that reviewer's retry count/mode, sets `phase="review"`) -> `run` skips reviewers already completed in this attempt.

## `repair_review` and delta (A6)

Stored in `evidence` (and one-shot `packet.repair_review`/`packet.evidence.repair_review`); `null` on first attempt with no prior evidence. Prior evidence read after sha256 check.
- `open_findings`: UNION of findings from EVERY prior `reject` verdict of source attempt (dismissed excluded), `id` = canonical tracking `<reviewer>:a<prev_attempt>:<local>` (`local` = unique raw ID or `index+1` with `-2` suffixes; existing tracking IDs kept), `origin_id`, `from_reviewer`, `kind: "prior_open"`. Also `previous_verdict` (minus dismissed), `previous_correction`, `previous_failures`, `source_evidence` and sha256.
- `full_review_required` true when prior attempt had no valid `pass`/`reject` verdicts, bundle missing/not v2/unavailable, or review requirements changed; else false.
- `delta` covers union of `changed_files` and `required_artifacts` paths (added and deleted non-artifact files too); unchanged excluded. Entry `{"status": "delta"|"full"|"reverted"|"deleted", "content": ...}`: diff or full text. Missing/oversized/binary/non-UTF-8 prior content or non-text current -> `status: "full"`. Deleted files `"deleted"`. Reverted change `"reverted"` with restored current text in `content` (empty delta ranges). Empty `delta` while tree hash differs = engine `DeliveryError`, never delta review.
- `delta_files`: path -> changed NEW-line ranges `{"start": a, "end": b}` plus deleted ranges `{"deleted": true, "old_start", "old_end", "new_position"}` (`[]` when full entry has no diff ranges; path match suffices there).

## Delta lock and `late_findings` (A6, A22)

Active when `delta_lock` true and `repair_review` is an object (after normalizer):
- `prior_open`: `id` not in `open_findings` -> protocol `DeliveryError` into 1+2 retry with feedback.
- `fix_regression`: `caused_by` = `path:line` or `path:start-end` (`path` in `delta_files`, numeric line(s)). When ranges non-empty and line(s) given, interval must intersect a changed `start..end` range, deleted `old_start..old_end` range or `new_position` within ±3 lines. Protocol error contains `line is outside changed delta lines`, `path:line` and valid ranges summary (into retry feedback). `file` manifestation may be an unchanged caller.
- Other new P1 on delta review (`full_review_required` false) moves to review `late_findings` (non-blocking under delta lock). New P0 blocks; on full review new P1 blocks. If nothing blocking and `missing_evidence` empty -> effective `verdict` `pass` (safe `check:` observation added). Review record keeps effective `verdict`, `raw_verdict` and `late_findings`. Collected late findings deduplicated by finding identity and shown in `report.md` `## Late findings`, plain `status` (`LATE_FINDINGS=`/`LATE_FINDING=`) and summary/`status --json`.

Pre-completion late P1 round and owner stop (A22) — single and workspace, before completion and BEFORE commit script / apply:
1. Unresolved late P1 and round not yet run -> ONE batch turn to the SAME executor session with all late P1 (fix or dispute). Not a rejection and does NOT increment `correction_rounds`. Then run checks and ONE delta review. Flag `late_findings_round_done` set once per run.
2. P1 appearing in that extra review NEVER start another round.
3. Batch items not re-reported under passing reviews and not disputed by executor are marked fixed. Still-reported, executor-disputed and newly reported late P1 remain unresolved. Failed batch checks/rejected batch attempt stop straight to owner stop (no normal rejection loop).
4. Unresolved remain (or batch checks failed) -> stop ONCE exit 5 `awaiting_owner` with `pending_owner_action.kind = "late_findings_decision"` (`disputes` entries `id`/`origin_id`/`finding`, `late_findings`). Workspace `owner-commit.sh` and `owner-commit-plan.json` are NOT written yet; single `apply_accepted` has NOT run yet.
5. Owner decides via `resolve-findings --file res.json` (dry-run -> `--confirm-resolution-sha256 <resolution_sha256>`): `{"resolutions":[{"id":"...","decision":"accept"|"return","reason":"..."}]}` (aliases `dismiss`->`accept`, `uphold`->`return` accepted here):
   - All `accept` (reason non-empty required): findings marked accepted with reasons, `phase="evaluate"`, `status="ready"`. Bare `run` completes via normal evaluate (0 new executor/reviewer calls while tree/checks/reviews green and unchanged) and only then writes commit script or applies work.
   - Any `return`: returned items go to executor (`phase="executor"`, `status="ready"`, correction text and structured findings carry owner reason, active attempt cleared, workspace clean-tree cache cleared for target repos, same executor session). They follow normal review rules and NEVER trigger another A22 batch round. Other items in same file are accepted.
6. No unresolved late P1 at completion -> complete without stop.

## Reviewer selection and carried passes

- Reviewer floor per [contract.md](contract.md). Metrics mark reviewers sharing executor's model and separate cross-model pass counts from same-model passes.
- `reviewers_by_size` policy true: repair round after review reject runs reviewers that rejected plus one passer (prefer model != executor model); if all rejected or non-review deterministic rejection, run all configured reviewers. Non-re-run passes recorded `carried: true` with original evidence sha256 and tree hash (never claimed as fresh current-tree review; hash check skipped for them). Acceptance accepts fresh `pass` on current base hash or valid `carried` pass; fresh reject/invalid blocks. Policy false runs all reviewers each round.

## Short-circuits, evaluate and apply

- Red checks, `documents` or deterministic violations pre-review NEVER call reviewers or controller `evaluate`. Bounded redacted (<32 KB) correction lists all causes (executor failure, lane identity, required changes, deterministic/doc errors, failing check exit codes + stdout/stderr tails from state dir, missing artifacts) -> product rejection with evidence sha256/tree for `repair_review` (single `deterministic_checks`; workspace wave/final/publish or `documents_deterministic`). Hard `.git`/secret/scope violations abort or quarantine per mode.
- Structured rejected findings on product reject: canonical `id`, `origin_id`, `scenario`, `expected`, `actual`, `location` (plus `minimal_fix`/`spec_ref`/`severity`; `check-<id>` fallback for check failures), given to executor in prompt.
- `controller_review_policy`:
  - `aggregate` (new default): after evidence/log/tree hash checks, NO controller `evaluate` call. Accepts iff `deterministic_ok` and rollout verified -> accepted attempt (`gate_aggregate`), `pending_completion = checkpoint.final`, `phase="applying"` -> `apply_accepted` + `finish_accepted` (single) or workspace completion. Non-accept builds ONE batched correction from all rejecting reviewers (`[id] (severity, spec_ref, file): expected -> actual; fix: minimal_fix`, fallback deterministic failures) -> product rejection with cap check.
  - `llm_evaluate` (opt-in/legacy): controller `evaluate` call (resume or fresh acceptance template); `reject` -> product rejection with cap; `fail` -> `failed`.
- Single `base_ok`: executor verified, parallel lanes verified and within count, required changes pass, no deterministic/scope violations, checks exit 0, artifacts exist. Workspace also checks lane identities, `coverage_ok` (or `coverage_notes_required`), `baseline_may_fail` green at final non-publish-gate, all required reviewers `pass` on hash-bound evidence (or `carried` passes).
- Single `apply_accepted`: journaled backups, atomic publish, concurrent-edit protection, no Git mutation.

## `SPEC_GAP` (`spec_gap_stop` policy)

- Executor line `SPEC_GAP: [{"question":"...","spec_ref":"...","options":[...],"blocked_rows":[...]}]`. Malformed lines (bad JSON/array/fields) recorded and shown in stop `malformed_spec_gaps` and summary — never silently ignored.
- Valid question not already answered (whitespace/case-normalized match) stops BEFORE checks/review: exit 5 `spec_gap` `awaiting_owner` with gaps, malformed markers and `resume_repos` (workspace). No attempt appended, 0 reviewers, tree preserved. Bare `run` returns 5 (not auto-resumed).
- `answer-spec-gap` (dry-run -> `--confirm-answer-sha256`, alias `--confirm-spec-gap-sha256`; or single `{question, answer, blocked_rows}` / `--question`/`--answer`): `{"answers":[{"question","answer","blocked_rows"}]}` must cover every pending gap and no unknown question. `blocked_rows` resolve to matrix row IDs (exact or unique `-<ref>` suffix; omitted falls back to gap `blocked_rows` then `spec_ref` rows).
  Answer becomes digest-bound assumption, sets `owner_decision` on affected matrix rows (and matrix files), records answer sha256 and resumes SAME executor session with answers in correction and `OWNER ANSWERS TO SPEC GAPS` prompt block.
- Repeating an answered question never stops owner again (recorded and injected into next correction/prompt); mixed batch stops only for new questions.

## `FINDING_DISPUTE` and `resolve-findings` (`review_convergence`)

- Correction turn executor may fix undisputed and emit `FINDING_DISPUTE: [{"id":"...","reason":"...","spec_ref":"...","evidence":[{"path":"...","line":1}]}]`. Verified: `id` matches a rejected finding's canonical tracking `id` or unambiguous `origin_id` (raw ID shared by multiple findings -> malformed `ambiguous raw finding id`; same raw ID from two reviewers never merged), non-empty reason, `evidence` of existing regular non-symlink files inside root with line in range.
  Unknown/duplicate IDs or bad evidence/JSON logged as malformed (shown in stop `malformed_disputes`). Already-upheld IDs/aliases ignored for owner stop and returned for fixing.
- Valid disputes stop ONCE batch before checks/review: exit 5 `finding_dispute` (`disputes: [{id, origin_id, finding, dispute}]` with canonical `id`, `undisputed_ids`, `malformed_disputes`). No new attempt appended; undisputed fixes stay in tree; dispute count recorded.
- `resolve-findings` (`{"resolutions":[{"id","decision":"uphold"|"dismiss","reason"}]}` covering EXACT pending IDs with non-empty reasons; dry-run -> `--confirm-resolution-sha256`, alias `--confirm-findings-sha256`; `run.lock`):
  - `uphold`: IDs/aliases marked upheld; structured findings with `owner_uphold_reason` merged into pending executor items without dropping other pending items; resumes `phase="executor"`, `status="ready"` on SAME executor session with `pending_correction` (active attempt and unchanged-tree guard cleared). Cannot be re-disputed.
  - `dismiss`: stored in dismissed list with aliases, finding and reason; removed from open rejected/executor lists. If ALL dismissed and active attempt exists without executor failure: resumes `phase="checks"` with `active_attempt` kept (reviews/evidence reset — no extra executor turn); else executor. Later reviewers get `OWNER DISMISSED FINDINGS` with reasons; repeats non-blocking.
  - `finding_dispute` accepts only `uphold`/`dismiss` (not `accept`/`return`). For `late_findings_decision` see A22 above.
- Unchanged tree after reject: post-rejection tree equals rejected tree hash, no valid dispute and no executor failure -> stops before checks/review exit 5 `unchanged_tree_after_reject`. Bare `run` auto-resumes one fresh executor turn with preserved correction (no review paid while tree unchanged); still unchanged -> stops again without review.

## Honest reviewer metrics

Per-reviewer stats in `session_summary`, `report.md`, plain `status` (`REVIEWER_STATS=`) and `runs-history.json`: model/provider/effort/cli/command, `total_tokens` (or null), `verdicts` (`pass`/`reject`/`needs_evidence`/`invalid`), `findings_by_severity`/`findings_total` (valid verdicts; P2 counted in `notes_total`), `new_findings_by_severity`/`new_findings_total` (non-`prior_open`) and `prior_open_repeats` (total = new + repeats). Computed from compact review-summary records saved at decision time and frozen reviewer specs — summary/report/status never re-read evidence files from disk (`status` read-only). Short-circuit attempts have empty summary; older runs contribute zero. False-positive labels never invented.
