#!/usr/bin/env python3
"""Evidence-based supervised delivery across Kimi, Codex and Pi controller, executor and reviewer adapters."""

import os as _os
import sys as _sys

_SKILL_DIR = _os.path.dirname(_os.path.realpath(__file__))
if _SKILL_DIR not in _sys.path:
    _sys.path.insert(0, _SKILL_DIR)

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time

from sd_engine import check_templates as sd_check_templates
from sd_engine import delta_lock as sd_delta_lock
from sd_engine import disputes as sd_disputes
from sd_engine import document_checks as sd_document_checks
from sd_engine import operator_profile as sd_operator_profile
from sd_engine import publication_boundary as sd_publication_boundary
from sd_engine import spec_gaps as sd_spec_gaps

from sd_engine.adapters.codex import _stream_rollout_identity_records, codex_delegation_metrics, parse_codex_bytes, read_jsonl_bounded, verify_codex_rollout
from sd_engine.adapters.common import ADAPTER_EFFORTS, CONTROL_FLAGS, DANGEROUS_CONFIG_KEYS, DANGEROUS_FLAGS, IDENTIFIER
from sd_engine.adapters.common import KIMI_ID, SUPPORTED_ADAPTERS, _cli_from_executable, _entry_cli, _iter_role_home_entries
from sd_engine.adapters.common import _role_base_word, collect_home_problems, default_cli_home_problems, is_pi_muse, positive_decimal
from sd_engine.adapters.common import recommended_role_home, role_action, role_cli, role_home, valid_id
from sd_engine.adapters.common import validate_command, validate_distinct_homes, validate_home_boundaries, validate_provider_access, validate_role
from sd_engine.adapters.identity import recover_legacy_usage, validate_cli, verify_role_identity
from sd_engine.adapters.kimi import KIMI_HOOKS_HEADER, ensure_kimi_thinking_effort, kimi_session_evidence, normalized_kimi_usage, parse_kimi
from sd_engine.adapters.kimi import parse_kimi_bytes, parse_kimi_stream, strip_kimi_hooks, toml_positive_int, toml_section
from sd_engine.adapters.kimi import toml_string, verify_kimi_service, verify_kimi_session, write_kimi_config_atomic
from sd_engine.adapters.pi import _pi_bare_model, _pi_common_flags, _pi_model_args, parse_pi_bytes, verify_pi_session
from sd_engine.check_templates import CHECK_PARAM_FORBIDDEN_KEYS, WORKSPACE_CHECK_REPO_VALUES
from sd_engine.cli import main, print_status
from sd_engine.commands.budgets import amend_budgets, budget_amount, compare_amended_budgets, legacy_budget_failure, recover_budget_amendment_journal
from sd_engine.commands.doctor import doctor_report
from sd_engine.commands.dryrun import budget_analysis, owner_confirmation_summary, validate_dry_run, validate_workspace_dry_run, workspace_owner_confirmation_summary
from sd_engine.commands.migrate import legacy_role_directories, migrate_legacy_intents, migrate_secret_ledgers, migrate_state, schema2_migration_candidate
from sd_engine.commands.phase0 import answer_spec_gap_action, resolve_findings_action, return_phase0_action
from sd_engine.commands.publish import record_coverage_notes, record_publish_action
from sd_engine.commands.reconcile import reconcile_intent, reconcile_intent_unlocked, resolve_review_block, retry_controller_decision, validate_reconciled_process
from sd_engine.commands.scope import _scope_eligible, _scope_summary, matrix_approval_action, refresh_sources_action, scope_action
from sd_engine.contract import REVIEWER_COUNT_FLOOR, _check_targets_other_repo, _default_check_templates, _load_operator_profile_checked, _validate_check_params
from sd_engine.contract import _validate_row_check_choice, canonical_check_action, commit_title_trace_violations, profile_summary_or_info, required_reviewer_gaps
from sd_engine.contract import resolve_repo_row_checks, validate_check_env, validate_contract
from sd_engine.errors import BudgetExhausted, ContractError, ControllerDecisionError, DeliveryError, Interrupted
from sd_engine.errors import LockBusy, ScopeOwnerStop
from sd_engine.evidence import evaluate_deterministic_review, verify_evidence_item
from sd_engine.factory import make_delivery
from sd_engine.files import FileLock, append_json, atomic_json, atomic_write, atomic_write_noreplace
from sd_engine.files import canonical_digest, ensure_inside, load_json, optional_sha256_file, relative_path
from sd_engine.files import rename_exchange, rename_noreplace, same_or_inside, secure_copy_stream, secure_write
from sd_engine.files import secure_write_bytes, sha256_file
from sd_engine.gitrepo import GIT_STATE_KEYS, _git_head_fields, build_identity, build_transition, git_ignored_paths
from sd_engine.gitrepo import git_output, git_path, git_snapshot_exclusions, git_state, git_status
from sd_engine.gitrepo import inspect_repository, light_git_state, porcelain_paths, preflight, repo_branch_name
from sd_engine.gitrepo import repo_head_commit, repo_status_porcelain
from sd_engine.history import add_lessons, attempt_review_summary, detect_stack_tag, lessons_for_prompt, lessons_path
from sd_engine.history import load_lessons, normalize_lesson_input, persistent_memory_enabled, record_run_history, reviewer_identity_specs
from sd_engine.history import reviewer_stats_summary, run_history_path, session_summary
from sd_engine.matrix import CONTRACT_MATRIX_MAX_BYTES, CONTRACT_MATRIX_MAX_ROWS, CONTRACT_MATRIX_ROW_KEYS, MATRIX_OPTIONAL_KEYS, diff_contract_matrix_rows
from sd_engine.matrix import gaps_matched_by_assumptions, matrix_row_referenced, merge_contract_matrix, normalize_assumptions, normalize_matrix_rows
from sd_engine.matrix import normalize_spec_item_coverage, validate_impact_map, validate_matrix_coverage
from sd_engine.phase0.brief import ARCHITECT_FINDING_KEYS, _md_brief_cell, _plain_brief_value, analyst_questions_markdown, architect_repo_list
from sd_engine.phase0.brief import render_phase0_brief, validate_architect_review, validate_architect_turn1, validate_architect_turn2
from sd_engine.phase0.lanes import PHASE0_GAP_EXTRA_KEYS, _analyst_row_matches_share, compute_analyst_lane_split, merge_analyst_lane_results, split_spec_blocks
from sd_engine.phase0.lanes import validate_analyst_lane_output
from sd_engine.process import SUPERVISOR, WATCHDOG, bounded_communicate, clean_environment, executable_path
from sd_engine.process import finish_aux_output, finish_watchdog, local_process, run_process, save_process_output
from sd_engine.process import start_aux_output, terminate_process
from sd_engine.runtime import GIT_TIMEOUT_SECONDS, LESSONS_LIMIT, LESSONS_PROMPT_MAX, LESSONS_PROMPT_MAX_CHARS, LESSON_TEXT_MAX_CHARS
from sd_engine.runtime import MAX_CAPTURE_BYTES, MAX_EVIDENCE_BYTES, MAX_REVIEW_BUNDLE_BYTES, MAX_REVIEW_FILE_BYTES, MAX_SESSION_BYTES
from sd_engine.runtime import MAX_VERDICT_BYTES, RUN_HISTORY_LIMIT, SCHEMA_VERSION, USAGE_PROFILE_SAMPLES, VERSION
from sd_engine.runtime import _contains_any_token, _positive_bounded_int, canonical_action, check_deadline
from sd_engine.runtime import check_runtime, excluded_dir_rel, excluded_repo_rel, json_text, offline_fake_enabled
from sd_engine.runtime import parse_json_document, prompt_argument, prompt_json_text, require_list, resolve_repo_name
from sd_engine.runtime import utcnow, utf8_byte_prefix
from sd_engine.scope import _expansion_request_id, build_normalized_scope, compute_workspace_coverage, find_scope_violations, scan_workspace_inventory
from sd_engine.scope import topological_waves
from sd_engine.secret_guard import INCOMPLETE_JSON_SECRET, INCOMPLETE_QUOTED_SECRET, INCOMPLETE_SECRET, INCOMPLETE_UNQUOTED_SECRET, SAFE_USAGE_FIELDS
from sd_engine.secret_guard import SECRET_ALL_MARKERS, SECRET_FILE_NAMES, SECRET_FILE_SUFFIXES, SECRET_KEY, SECRET_KW_MARKERS
from sd_engine.secret_guard import SECRET_VALUE, check_no_secrets, contains_environment_secret, contains_unclosed_secret, dangerous_jsonl_redactions
from sd_engine.secret_guard import environment_secret_key_events, incomplete_secret_structure, pattern_spans_sub, redact_environment_text, redact_malformed_text
from sd_engine.secret_guard import redact_nonprotocol_keys, redact_secret_channels, redact_text, redact_value, secret_channels
from sd_engine.secret_guard import secret_file_path, secret_json_key_matches, secret_key_channels, secret_keys, secret_spans
from sd_engine.secret_guard import secret_structure_starts, secret_value_starts
from sd_engine.single import Delivery
from sd_engine.snapshots import _relative_workspace_entry, allowed, changed_paths, contains_git_segment, copy_file_checked
from sd_engine.snapshots import copy_repository_tree, enforce_allowed, open_parent, parent_is_current, path_fingerprint
from sd_engine.snapshots import path_identity, path_lexists, path_record, raise_walk_error, reject_git_symlinks
from sd_engine.snapshots import secret_metadata, snapshot_tree, validate_allowed_write_patterns, validate_repository_path
from sd_engine.sources import RULE_SOURCE_MAX_FILE_BYTES, RULE_SOURCE_MAX_TOTAL_BYTES, SOURCE_ADAPTER_MAX_BYTES, SOURCE_COMMAND_DEFAULT_MAX_BYTES, SOURCE_COMMAND_MAX_BYTES
from sd_engine.sources import SPEC_SOURCE_MAX_FILE_BYTES, SPEC_SOURCE_MAX_TOTAL_BYTES, _decode_source_bytes, _resolve_adapter_path, allowed_initial_state_names
from sd_engine.sources import canonical_source_action, ingest_rule_sources, ingest_sources, legacy_spec_records, load_spec_sources
from sd_engine.sources import original_contract_base_dir, validate_sources, validate_workspace_config
from sd_engine.usage import FIXTURE_DIR_NAMES, TEST_DIR_NAMES, USAGE_BUCKET_TOKEN_KEYS, _added_text_lines, accumulate_usage_bucket
from sd_engine.usage import external_check_usage, is_fixture_path, is_generated_file_path, is_test_file_path, load_usage_profiles
from sd_engine.usage import record_usage_profile, usage_bucket, usage_profile_path, usage_statistics, usage_summary
from sd_engine.usage import user_state_root
from sd_engine.verdicts import TRACKING_FINDING_ID_RE, V2_FINDING_ALLOWED, V2_FINDING_REQUIRED, V2_VERDICT_TOP_KEYS, _dismissed_finding_aliases
from sd_engine.verdicts import evaluate_required_changes, late_finding_key, normalize_v2_verdict, render, reviewer_verdict_schema
from sd_engine.verdicts import structured_rejected_findings
from sd_engine.workspace import WorkspaceDelivery


if __name__ == "__main__":
    sys.exit(main())
