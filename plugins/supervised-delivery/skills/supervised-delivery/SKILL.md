---
name: supervised-delivery
description: >-
  Supervise a coding delivery through a fresh Kimi controller and a resumable Codex CLI executor: explicit
  machine-checkable done criteria, protected preflight, verified diffs/tests/logs/artifacts, fresh Codex reviewers
  with rollout identity proof, durable budgets, owner reconciliation and accepted-only application. Use for
  controller/executor delivery, supervised implementation, checkpoint delegation or recovery. Requires exact
  authorization for every external model/reviewer/check action; never bypass repository or owner boundaries.
metadata:
  version: "0.5.0"
---

# Supervised delivery

Use the launcher; do not emulate its state machine with background PIDs or replace a required reviewer with the controller's own reading. The current agent prepares the contract and operates the launcher. Supported role configuration is a Kimi controller with Codex executor and Codex reviewers. Supported discovery hosts are Kimi Code and Claude Code.

## 1. Establish the owner's contract

Copy [contract.example.json](contract.example.json) outside the product worktree and fill every field from the owner's instructions. Schema 2 requires:

- `repository`, `task`, machine-checkable `definition_of_done`, narrow `allowed_writes`, `allowed_actions` and `forbidden_actions`. Relative repository and state paths resolve from the contract and invocation directories respectively. Required artifacts must be allowed writes. No case variant of a `.git` segment is accepted at any depth, including paths admitted by broad globs.
- Base role argv only: `kimi` for controller and `codex exec` for executor/reviewers. Every role requires explicit `model`, `provider`, `home` and positive `estimated_tokens`; Codex roles also require `effort` (`low`, `medium`, `high`, `xhigh` or `max`). A real Kimi controller additionally declares `service_type`, `service_vendor`, HTTPS `service_endpoint` and `model_alias`; the launcher checks them against the isolated configuration, requires a positive `max_context_size` in the actual selected model section before spawn, and verifies model, alias and `thinkingEffort` in the saved session. The wire provider alone is not vendor evidence. Provider-spend attestation follows `service_vendor` when present. The launcher supplies session, sandbox, JSONL, prompt and verdict flags. User-supplied session, resume/fork, sandbox, trust, bypass, remote/cloud, write-access or launcher-owned flags are rejected before spawn.
- Every role home must be an existing owner-only isolated directory outside and disjoint from repository/state. Existing homes must also resolve to distinct directories, including case-variant aliases on case-insensitive filesystems. Real homes must contain owner-prepared native CLI authentication/configuration. For subscriptions, clone the complete native auth setup without printing secrets: Kimi `config.toml` + `credentials/` + `oauth/`, Codex `auth.json` + `config.toml`; config-only placeholders are insufficient. Keep credentials out of contract, prompts, source and tests.
- At least one required Codex reviewer with concrete `requirements`, `timeout_seconds` and `max_calls`. Every accepted verdict binds checkpoint, attempt, immutable evidence digest, fresh thread and actual rollout identity.
- `budgets.controller_turns`, `executor_turns`, `reviewer_calls`, `check_invocations` and `wall_seconds`. Every check has `max_calls`. Optional `max_total_tokens`, `max_input_tokens`, `max_output_tokens` and offline-testable `max_cost_usd` are enforced **at admission between calls**, not as a hard mid-turn provider cutoff; one CLI turn can exceed the cap before its actual usage is known. Retries, corrections, resumed attempts and additional check rounds consume the same ceilings. Usage is raw provider usage: cached input remains part of input/total tokens, while uncached input is reported separately. Validation shows the minimum required chain (`2 controller + 1 executor + each reviewer`), estimate and historical p95 forecasts, and rejects a cap below either complete forecast.
- Optional `executor_check_policy` is `run_before_launcher` (default) or `launcher_only`. The latter avoids duplicate model-driven checks on the success path; the launcher still always runs the selected definition-of-done checks. Optional `executor_context.paths` preloads bounded owner-declared UTF-8 source files into the executor prompt (64 KiB/file and 256 KiB total by default, with validated upper bounds). Context/read guidance is not an additional OS read sandbox. Role prompts receive only the contract projection they need, and prompt/bundle JSON is UTF-8; persisted state/evidence serialization remains unchanged for hash compatibility.
- Optional per-reviewer `review_mode` is `interactive` (default) or `one_shot`. Interactive behavior and existing canonical actions are unchanged. One-shot mode adds `"review_mode":"one_shot"` to the exact reviewer authorization, validates `--disable`/`--output-schema` and stable `shell_tool` capabilities, inlines a complete evidence packet, disables `shell_tool` and uses a launcher-generated verdict schema. Optional top-level `review_context.paths` declares bounded UTF-8 requirement sources; relative paths resolve in the repository and explicit absolute regular files are also shown in owner summary. Default per-file/total limits are 64 KiB/256 KiB with validated maxima of 1 MiB/4 MiB. Secret paths, symlinks, missing files and limit violations fail validation.
- Optional `controller_acceptance_mode` is `resume` (default) or `fresh`. Fresh acceptance uses a new Kimi session with a compact contract/evidence packet and adds `acceptance_mode` to the canonical controller action. Planning and correction behavior is unchanged; every controller session is retained for audit.
- Optional `deterministic_review` declares pre-review checks: `required_strings`/`forbidden_strings`, `tsv` (column count, unique key, required columns) and `links` (TSV foreign keys). Violations block semantic review and drive correction instead of spending model calls on schema defects. Optional `declared_evidence_gaps` records owner-known missing verification as strings.
- Non-secret actual usage profiles are stored under the user state root, keyed by exact role action and deduplicated by run/intent. They contain numeric usage only, not repository/task text or credentials. Missing profiles are unknown, not zero.
- `authorized_external_actions`: exact canonical role identity for every role and exact argv for every external check. Only genuinely local checks may use `external_call:false`. An external check with `estimated_tokens` or `estimated_cost_usd` is metered and must return stdout consisting of exactly one JSON object with a `usage` object, for example `{"usage":{"input_tokens":1,"output_tokens":0,"total_tokens":1,"cost_usd":"0.01"}}`. The launcher persists this usage before the next paid admission. Missing/malformed usage remains unknown and blocks the next relevant paid call; unmetered external checks still consume call budgets and require exact authorization.

Canonical role action format is `controller:<compact-json>`, `executor:<compact-json>` and `reviewer:<id>:<compact-json>`. The object has `command`, `model`, `provider` and `effort` in that order. A fresh-acceptance controller additionally has `acceptance_mode` after `effort`; a one-shot reviewer has `review_mode` after `effort`. Check format is `check:<id>:<compact-json-argv>`. Compact JSON has no spaces after commas or colons. Changing any identity field, review/acceptance mode or check argv requires a new exact authorization.

Every real role declares `access_mode`: `subscription` or `metered_api`. Subscription access uses the CLI's existing subscription and forbids `provider_spend_limit`; do not ask the owner for a dollar cap. Metered-API access makes the non-secret `provider_spend_limit` attestation optional; when present, validate its provider, positive cap, currency and confirmation time without treating it as billing API verification. Legacy schema 2 contracts with an attestation but no `access_mode` remain valid as `metered_api`. A real role with neither an explicit mode nor a legacy attestation fails validation. Exact action authorization and call/token/wall budgets apply in both modes. The launcher never reads or prints credentials.

## 2. Validate, confirm and run

Always validate the exact contract bytes first:

```bash
python3 <skill-directory>/supervised_delivery.py validate /absolute/path/contract.json \
  --state-dir /absolute/persistent/state-directory --json
```

The result contains `owner_summary`, the contract SHA-256, resolved paths, CLI capabilities, planned calls and maximum counts. Validation starts no controller, executor, reviewer or check and writes neither product worktree nor state. Show the owner a human-readable rendering of `owner_summary` in their language: repository, task, exact writes/actions/artifacts, roles and access modes, checks, budgets, existing Git status and exact external authorizations. Ask only «Запускаем этот контракт?» (or the owner's language equivalent). Do not ask the owner to interpret, compare or retype the digest. After the owner explicitly confirms that summary, the current agent—not the owner—supplies the emitted digest to bind the run to the validated bytes:

```bash
python3 <skill-directory>/supervised_delivery.py run /absolute/path/contract.json \
  --state-dir /absolute/persistent/state-directory \
  --confirm-contract-sha256 <digest-from-validate>
```

Resume with the unchanged contract and state directory; the confirmation is needed only for a new run. Ambiguous repository, task, done criteria, writes/actions, reviewers, budgets or authorizations require an owner answer, not invented defaults.

The state directory must be outside the target repository, on the same filesystem and owned by the same user. Validation and initialization share the complete repository inspection and CLI-home/repository/state disjointness checks, including symlinks, ignored/untracked allowed paths and assume-unchanged/skip-worktree flags. The launcher records HEAD, branch, Git state and every non-secret worktree hash, then copies the repository into its private workspace. Common secret files are not opened or hashed; content-free size/timestamp/inode ledgers detect changes after roles, checks, recovery and during apply, while independent state digests prevent ledger replacement from rebasing those records. Empty placeholders prevent accidental use from the copy. Source paths and prompts remain sensitive operational data.

Controller and reviewer tree/Git/original/state checks are defense in depth. The generated Kimi profile enforces Read/Grep/Glob only. Codex reviewers run in `read-only`; the executor runs in `workspace-write`. Codex network access is disabled and launcher argv rejects weakening flags. Codex `read-only` does not confine reads to the workspace, and `workspace-write` can permit writes in shared temporary directories. Real runtime requires probes and an owner-approved external sandbox for credential reads and original/state writes outside the CLI's enforced roots.

Every process has bounded stdout/stderr, reviewer FIFO and persisted evidence. Wall time covers initialization, Git, hashing, copying, role calls, checks, review, evaluation and apply. Timeout or cancellation terminates and reaps the process group. Completed valid results recover without another call. Unknown external outcomes never repeat automatically.

## 3. Review and acceptance

The controller plans one stage. The executor performs that stage; a rejection resumes its assigned Codex thread with exact corrections. Reviewers are always fresh processes: resume/fork, reused executor/reviewer threads, missing or ambiguous rollouts, wrong model/provider/effort/cwd/originator and identity changes fail closed.

Reviewer final output is one JSON `pass`/`reject` object. The launcher supplies `--output-last-message`; no user `{output}` substitution is used. A verdict binds checkpoint, attempt and evidence digest, then receives verified `thread_id` and `identity_sha256`. A pass needs concrete observations referencing current checks, artifacts or changed files. Empty, oversized, malformed, mismatched and rejecting verdicts block acceptance even at exit zero.

Only a deterministic green, independently reviewed and controller-accepted attempt reaches the original. Application uses journaled backups and atomic publication, preserves concurrent owner changes and never performs a Git mutation.

The launcher writes a deterministic, hash-bound review bundle with the tracked diff, changed text-file contents, raw check logs and launcher-verified facts. Fresh reviewers use it to assess semantics, correctness and scope without repeatedly recomputing launcher-owned Git/identity/ledger invariants. Binary, oversized or bundle-limit content is explicitly marked and must be inspected in the actual workspace. Bundle tampering blocks acceptance; verdicts bind the bundle content digest, not a revision filename. Bundle schema 2 additionally includes every required artifact, even when unchanged, and any declared `review_context.paths` contents/hashes. In `one_shot` mode the complete bounded packet is inlined and `shell_tool` is disabled. The reviewer judges the hash-bound snapshot and does not claim live workspace exploration. Missing required evidence produces a rejection rather than another tool turn. Interactive mode remains available when a complete packet is insufficient.

Repair reviews use `repair_review`: previous verdict/findings, source evidence hash and artifact deltas. First review or a changed rubric requires the full packet; repair review focuses on old findings and changed lines rather than re-auditing unchanged content. `artifact_refs` normalizes path/SHA-256/bytes/required/evidence revision for handoff, and `evidence_gaps` combines declared gaps, deterministic failures and bundle omissions. Delegation metrics record model/tool calls, per-call sums and reconciliation with `turn.completed`; resumed mismatches are reported, never silently re-budgeted.

## 4. Status and durable reconciliation

```bash
python3 <skill-directory>/supervised_delivery.py status --state-dir /absolute/persistent/state-directory
python3 <skill-directory>/supervised_delivery.py status --state-dir /absolute/persistent/state-directory --json
```

After compaction, read `state.json`, `report.md`, `events.jsonl`, `contract.json` and turn evidence instead of reconstructing status from memory. `status` is read-only.

For an unresolved intent, inspect its durable directory and create an owner observation outside the repository. Example for a proven unstarted call:

```json
{"observed_outcome":"not_started"}
```

Then authorize exactly one retry:

```bash
python3 <skill-directory>/supervised_delivery.py reconcile \
  --state-dir /absolute/persistent/state-directory --intent-id 2 \
  --observation /absolute/path/observation.json --decision allow_retry --json
```

For a completed result, observation contains `observed_outcome:"completed"` and the complete `process` object with the intent's argv, cwd, exit code, relative log paths and actual log hashes. Use `accept_result` only for exit zero after parser, semantic, identity and hash verification succeeds. Use `record_failure` for a nonzero known result. `failed` observations accept `record_failure` or `keep_stopped`.

For an ambiguous outcome:

```json
{"observed_outcome":"ambiguous"}
```

Use `keep_stopped`; it leaves the run stopped and blocks an equivalent action from another state directory. Reconciliation starts no role/check, writes a journal before applying the decision, and is idempotent across repeated commands and interruption. A conflicting observation fails. Resume only after a safe `accept_result`, `record_failure` or `allow_retry` decision.

### Budget amendment without repeating completed roles

Token/cost exhaustion creates `blocked_budget` and exit 5. To raise only existing budgets, edit the contract, validate its exact new bytes with a separate **empty** validation state, then supply that digest to the journaled amendment command:

```bash
python3 <skill-directory>/supervised_delivery.py validate /absolute/path/contract-more-budget.json \
  --state-dir /absolute/path/empty/amendment-validation-state --json
python3 <skill-directory>/supervised_delivery.py amend-budgets /absolute/path/contract-more-budget.json \
  --state-dir /absolute/path/existing-delivery-state \
  --confirm-contract-sha256 <digest-from-that-validate> --json
```

Amendment permits increases only; adding/removing budget fields or changing task, roles, writes, checks, actions or any other non-budget field is rejected. It verifies original/workspace/Git/evidence state and unresolved intents, performs no role/check and writes no product file. `wall_seconds` can extend but never shorten the saved deadline. Journal replay is idempotent across interruption, including a crash between state and contract writes. A legacy 0.2.7 run whose last failure is token/cost exhaustion is eligible. Unreviewed old evidence receives a bundled evidence revision without another executor call; existing old reviewer verdicts are not rebound to a new bundle.

Resume afterwards with the amended contract and existing state. A hard mid-turn token stop is not claimed; a future CLI capability probe would require separate authorization.

### Build doctor and invalid controller decisions

`doctor --state-dir DIR [--json]` is read-only: it reports launcher path/version/commit/dirty state, manifest agreement, canonical roles and saved/current build transitions. A same-version build change fails closed; a version transition is logged. Use it when a launcher might have changed between validation and resume.

A controller `done=true` on a non-final checkpoint becomes typed `invalid_controller_decision` with a diagnostic separate from accepted attempts. After inspecting it, the owner may call `retry-controller-decision --state-dir DIR --intent-id ID [--json]`; this starts no role/check and clears only the invalid pending decision. Turn budgets are unchanged; if exhausted, raise them through the same `amend-budgets` flow rather than repeating executor or reviewer.

## 5. Schema 1 migration

Completed schema 1 state remains readable through `status`. An unfinished run stops with `migration_required` and cannot continue under schema 1. Prepare a complete schema 2 contract and validate it with a separate empty validation state directory; new-run `validate` intentionally rejects the nonempty saved migration state. Then explicitly migrate the saved state with the digest from that validation:

```bash
python3 <skill-directory>/supervised_delivery.py validate /absolute/path/contract-v2.json \
  --state-dir /absolute/empty/migration-validation-state --json
python3 <skill-directory>/supervised_delivery.py migrate /absolute/path/contract-v2.json \
  --state-dir /absolute/persistent/state-directory \
  --confirm-contract-sha256 <digest-from-that-validate> --json
```

Validation does not create the separate state directory. Migration preserves evidence, applied originals and unresolved actions, records backups/journal and applies new admission rules before another paid call. Available legacy usage is recovered from hash-bound Kimi session and Codex JSONL records without another provider call; unrecoverable usage remains unknown and blocks later paid calls. V1 had no secret-content metadata, so migration verifies current original/workspace/Git state and establishes a new non-content secret baseline with trusted digests; same-mode secret edits predating that baseline cannot be detected retrospectively. Migration never repeats an unresolved action or reverse-applies a product change. A v1 `validate` result identifies missing v2 decisions and a candidate digest; it is not authorization to run.

## 6. Preserve boundaries

The launcher performs no push, deploy, production migration, upload, package installation or original-worktree Git mutation. Exact authorization covers one declared action only. Executor instructions must stop and request an owner decision for any additional external effect.

Runtime is standard-library-only Python 3.9–3.13 on macOS/Linux with POSIX `flock` and process groups. The CI matrix covers Python 3.9, 3.10, 3.11, 3.12 and 3.13 on Ubuntu/macOS; every declared combination requires actual CI evidence before readiness is claimed.

Trust boundary: Kimi tool enforcement and Codex sandbox are CLI security boundaries; snapshots are tamper detection. Agent CLIs and checks execute local code. Authentication files and unusually named secret-bearing source files require an owner-approved external OS sandbox that denies generated tools access to them. Use trusted CLIs, repositories and contracts; for hostile workloads run the entire launcher inside that sandbox. Redaction is defense in depth, not primary secret isolation. The launcher does not install missing programs or dependencies.
