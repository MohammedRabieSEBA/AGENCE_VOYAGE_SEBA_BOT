# Phase 05 integrated acceptance audit

## Evidence scope

This audit examines the current implementation and offline tests, rather than
relying on earlier PASS reports. The original 05-A, 05-B and 05-B2
acceptance criteria are preserved in `PHASE_05_SPECIFICATIONS.md` and mapped
individually below, together with the supplied 05-C and 05-D criteria.

Evidence references below use `tests/<file>.py::test_<name>`; class names are
omitted for readability. A reference identifies a test that exercises the
stated behavior, not an earlier phase report. The final guarded-suite result
is recorded separately at the end of this document.

**Integrated verdict: PASS.** The 30 Phase 05-A, 39 Phase 05-B, 23 Phase
05-B2, 38 Phase 05-C and 36 Phase 05-D criteria are individually mapped below.
The superseded Phase 05-A/05-B attempt-count criteria are assessed using
their documented duration-based replacements.

## Superseded attempt-count rules

Any original rule requiring normal termination when completed attempts reach
`max_attempts`, imposing `completed_attempts <= max_attempts`, or presenting
that number as the execution termination condition is superseded by Phase
05-B2. Validate instead:

1. `2880(60)` and `02:00:00:00(60)` both authorize 172800 seconds.
2. The allowance is `ceil(duration_seconds / interval_seconds)` and must
   satisfy `max_attempts`; `min_interval` remains enforced.
3. The UTC deadline is initialized at the first fenced external request and
   remains persistent through pause, restart and interval edits.
4. Actual completed cycles are informational; expiry occurs at the deadline
   or for a separately recorded flight-date/other terminal reason.
5. Extension is revision-checked, permission-checked and cannot revive an
   expired or terminal task.

Evidence: `test_monitoring_duration.py::test_parsing_legacy_explicit_and_invalid_inputs`,
`test_equivalent_formats_and_permission_ceiling`,
`test_first_deadline_starts_with_first_request_not_initial_wait`,
`test_actual_cycle_count_does_not_limit_execution`,
`test_exact_deadline_ends_without_an_extra_request`,
`test_extension_and_interval_changes_preserve_permissions_and_deadline`,
`test_expired_paused_task_is_expired_atomically_on_resume`.

The specific replacements are: **05-A-14**, theoretical scheduling allowance
and minimum interval; **05-B-12**, deadline termination rather than completed
attempt count; **05-B-19**, paused tasks remain paused unless their deadline
expires; and **05-B-23**, recovery preserves deadline and remaining duration.
For **05-B-06**, a cycle covers all eligible combinations unless a qualifying
offer stops it early. For **05-B-22**, only explicitly `RUNNING` unfinished
tasks recover automatically; `CREATED`, `PAUSED` and reserved `QUEUED` tasks
are not implicitly launched. Interrupted cycles under **05-B-26** are retained
without incrementing the informational completed-cycle count. Counts retained
under **05-A-21**, **05-B-07** and **05-B-08** are historical progression,
not remaining execution quotas. Persisted intervals under **05-B-24** can
delay the next cycle but cannot extend the monitoring deadline.

## Individual original criteria — 05-A

`P` = `tests/test_tasks.py`, `E` = `tests/test_task_executor.py`,
`D` = `tests/test_monitoring_duration.py`, `W` = `tests/test_workflow.py`.
Each test reference means the named `test_...` function in that file.

| # | Criterion | Implementation | Test evidence |
|---|---|---|---|
| 01 | Migration preserves records | `db_manager.init_db` v7–v9 | `P.v6_migration_backup_preserves_profiles_and_history`, `D.v8_migration_preserves_data_and_uses_conservative_start_evidence` |
| 02 | Repeated initialization safe | `db_manager.init_db` | `P.v6_migration_backup_preserves_profiles_and_history`, `W.fresh_database_repeat_initialization` |
| 03 | Stable unique identifiers | UUID and immutable trigger | `P.creation_persistence_idempotency_and_no_runtime_proof`, `P.task_identity_and_owner_are_database_immutable` |
| 04 | Persistent task creation | `tasks.create_from_profile` | `P.creation_persistence_idempotency_and_no_runtime_proof` |
| 05 | Task available after reopening | SQLite task read/reinitialization | `P.creation_persistence_idempotency_and_no_runtime_proof` |
| 06 | Ownership enforced | `tasks._actor`, `_row` | `P.ownership_admin_authorization_and_revocation` |
| 07 | Unauthorized access rejected | `tasks._permissions` | `P.ownership_admin_authorization_and_revocation` |
| 08 | Administrator validated | `tasks._actor`, allowlist | `P.ownership_admin_authorization_and_revocation`, `tests/test_admin_tasks.py::test_admin_allowlist_revoked_during_confirmation` |
| 09 | Profile edits do not mutate snapshot | task payload snapshot | `P.profile_and_task_edits_are_independent_after_deletion` |
| 10 | Profile deletion preserves history | task/history schema | `P.profile_and_task_edits_are_independent_after_deletion` |
| 11 | Task edits do not alter profile | `tasks.update` | `P.profile_and_task_edits_are_independent_after_deletion` |
| 12 | Task parameters validated | `tasks._settings` | `P.input_attempt_interval_price_and_time_validation` |
| 13 | Date and cabin rules enforced | `tasks._execution` | `P.flexible_dates_cabins_and_current_permissions` |
| 14 | Theoretical allowance and minimum interval enforced | `tasks._settings`, `_allowance` | `D.equivalent_formats_and_permission_ceiling`, `P.reduced_attempt_and_interval_permissions_block_preparation` |
| 15 | Explicit lifecycle states | `tasks.STATES`, `TRANSITIONS` | `P.state_transitions_timestamps_terminal_and_relaunch`, `P.illegal_transitions_conflicts_and_reasons` |
| 16 | Valid transitions succeed | `tasks.transition` | `P.state_transitions_timestamps_terminal_and_relaunch` |
| 17 | Illegal transitions rejected | `tasks.transition` | `P.illegal_transitions_conflicts_and_reasons` |
| 18 | Terminal tasks not silently reactivated | transition rules and linked relaunch | `P.state_transitions_timestamps_terminal_and_relaunch` |
| 19 | Concurrent revisions protected | revision-checked transactions | `P.concurrent_updates_only_one_revision_wins` |
| 20 | Revision history preserved | `monitoring_task_history` | `P.attempt_keeps_reference_to_its_original_task_revision` |
| 21 | Attempt progression persisted | `tasks.record_attempt` | `P.attempt_cycles_failures_interruptions_and_price_currencies` |
| 22 | Duplicate attempt cannot double-count | attempt ID and transaction | `P.concurrent_duplicate_attempt_cannot_double_count` |
| 23 | Failures distinct from empty results | attempt outcome and coverage | `E.failed_combinations_are_not_treated_as_empty_results` |
| 24 | Currency-aware price observations | `tasks._observations` | `P.attempt_cycles_failures_interruptions_and_price_currencies`, `E.observations_preserve_lowest_price_per_currency_and_coverage` |
| 25 | Completion reason preserved | `monitoring_tasks.reason` | `P.state_transitions_timestamps_terminal_and_relaunch`, `P.attempt_cycles_failures_interruptions_and_price_currencies` |
| 26 | Recovery data survives restart | persistent tasks and attempts | `D.restart_before_deadline_retains_progress_and_wait` |
| 27 | Database failures cannot corrupt task records | transactional rollback | `P.database_failure_rolls_back_whole_attempt`, `P.creation_history_failure_rolls_back_task` |
| 28 | 191 baseline and new persistence regressions | guarded suite | final validation below |
| 29 | Python compilation | `compileall` | final validation below |
| 30 | Documentation | `README.md`, `CHANGELOG.md` | documentation review |

## Individual original criteria — 05-B

`F` = `tests/test_flexible_dates.py`, `G` = `tests/test_profile_telegram.py`;
`P`, `E`, `D` and `W` are defined above.

| # | Criterion | Implementation | Test evidence |
|---|---|---|---|
| 01 | Durable launch before execution | `launch_profile_monitor`, task insert | `W.repeated_text_launch_is_durable_and_idempotent` |
| 02 | Existing command syntax works | Telegram monitoring regex | `W.one_way_search_pagination_save_and_monitor`, `D.text_launch_accepts_equivalent_legacy_and_explicit_formats` |
| 03 | Profile monitoring persistent | profile monitoring handler | `G.monitor_button_and_snapshot_isolation` |
| 04 | Duplicate launch safe | owner-scoped request key | `W.repeated_text_launch_is_durable_and_idempotent` |
| 05 | One controller owns task | executor lease | `E.two_controllers_cannot_own_same_running_task` |
| 06 | Complete eligible date/cabin cycle, except early qualifying stop | `date_search.search` | `F.each_monitoring_attempt_is_a_complete_multiday_cycle`, `E.found_committed_before_notification_and_stops_combinations` |
| 07 | Completed cycles persisted | `tasks.record_attempt` | `P.attempt_cycles_failures_interruptions_and_price_currencies` |
| 08 | Progress survives restart | executor recovery | `D.restart_before_deadline_retains_progress_and_wait` |
| 09 | Prices and coverage preserved | observations and coverage | `E.observations_preserve_lowest_price_per_currency_and_coverage` |
| 10 | Qualifying result stops combinations | search early stop | `E.found_committed_before_notification_and_stops_combinations` |
| 11 | Result committed before notification | transactional outbox | `E.found_committed_before_notification_and_stops_combinations` |
| 12 | **Superseded:** deadline, not attempt count, ends monitoring | executor deadline checks | `D.actual_cycle_count_does_not_limit_execution`, `D.exact_deadline_ends_without_an_extra_request` |
| 13 | Departure-date expiry stops execution | executor date eligibility | `E.expired_on_recovery_never_contacts_volz`, `D.departure_expires_before_first_request_without_starting_duration` |
| 14 | Unauthorized tasks cannot execute | `_permissions`, `_valid` | `E.revocation_cancels_running_intent_and_prevents_notification` |
| 15 | Revocation stops active execution | `users.change_status`, executor fencing | `E.revocation_cancels_running_intent_and_prevents_notification` |
| 16 | Pause stops further execution | `tasks.transition`, listener | `E.pause_fences_active_attempt_and_resume_uses_persisted_task` |
| 17 | Resume preserves progression | persisted attempt/deadline state | `E.pause_fences_active_attempt_and_resume_uses_persisted_task` |
| 18 | Cancellation stops execution | transition fencing | `E.cancel_racing_with_result_fences_old_controller` |
| 19 | Paused after restart unless deadline elapsed | recovery and expiry sweeper | `E.recovery_ignores_created_paused_queued_and_terminal`, `D.paused_deadline_is_reconciled_without_a_resume` |
| 20 | Terminal tasks do not auto-restart | `TaskExecutor.recover` | `E.recovery_never_starts_any_terminal_state` |
| 21 | Unlaunched/queued tasks not started | `TaskExecutor.recover` | `E.recovery_ignores_created_paused_queued_and_terminal` |
| 22 | Eligible running intent recovers | executor reconciliation | `E.reconciliation_recovers_committed_intent_without_a_launch_callback` |
| 23 | **Superseded:** preserve original deadline and remaining duration | persisted `monitoring_deadline` | `D.restart_before_deadline_retains_progress_and_wait` |
| 24 | Persisted interval respected | `next_eligible_at` | `E.restart_respects_deadline_and_downtime_does_not_catch_up` |
| 25 | No catch-up bursts after downtime | executor wait loop | `E.restart_respects_deadline_and_downtime_does_not_catch_up` |
| 26 | Interrupted cycles handled safely | durable in-flight marker | `E.stale_lease_cannot_commit_and_interruption_is_recorded` |
| 27 | Cycles not counted twice | attempt ID uniqueness | `P.concurrent_duplicate_attempt_cannot_double_count` |
| 28 | Stale controller cannot commit | revision and lease fencing | `E.stale_lease_cannot_commit_and_interruption_is_recorded` |
| 29 | Pause/cancel/result races safe | transitions and attempt transaction | `E.pause_fences_active_attempt_and_resume_uses_persisted_task`, `E.cancel_racing_with_result_fences_old_controller` |
| 30 | Active cycle snapshot not mutated | captured snapshot and fencing | `tests/test_task_telegram.py::test_running_edit_fences_inflight_result_and_keeps_captured_deadline` |
| 31 | Later cycles use latest parameters | task revision reload | `E.edit_while_paused_is_used_only_by_subsequent_attempts` |
| 32 | Search failure distinct from empty | coverage outcomes | `E.failed_combinations_are_not_treated_as_empty_results` |
| 33 | Database errors do not corrupt progression | SQLite transaction | `E.database_failure_does_not_commit_partial_attempt` |
| 34 | Notification failure does not repeat search | durable outbox | `E.notification_failure_recovers_without_repeating_search`, `E.ambiguous_commit_recovers_outbox_without_repeating_search` |
| 35 | Shutdown preserves recoverable intent | `TaskExecutor.shutdown` | `E.shutdown_preserves_running_state_and_records_interruption` |
| 36 | Resources and workers cleaned up | `db_manager.connection`, executor shutdown | `E.cancellation_during_database_open_closes_worker_connection`, `E.shared_startup_recovers_and_shutdown_leaves_running_intent`, `tests/test_admin_tasks.py::test_connection_closes_even_if_select_cursor_is_retained` |
| 37 | 215 baseline and execution regressions | guarded suite | final validation below |
| 38 | Python compilation | `compileall` | final validation below |
| 39 | Documentation | `README.md`, `CHANGELOG.md` | documentation review |

## Individual original criteria — 05-B2

`D` = `tests/test_monitoring_duration.py`; `E` = `tests/test_task_executor.py`.

| # | Criterion | Implementation | Test evidence |
|---|---|---|---|
| 01 | Legacy syntax supported | `tasks.parse_duration`, Telegram regex | `D.parsing_legacy_explicit_and_invalid_inputs`, `D.text_launch_accepts_equivalent_legacy_and_explicit_formats` |
| 02 | Explicit duration syntax | `tasks.parse_duration` | `D.parsing_legacy_explicit_and_invalid_inputs` |
| 03 | Equivalent formats agree | duration conversion | `D.equivalent_formats_and_permission_ceiling` |
| 04 | Invalid durations rejected | `tasks.parse_duration` | `D.parsing_legacy_explicit_and_invalid_inputs` |
| 05 | First execution atomically initializes deadline | `_start_request` transaction | `D.first_deadline_starts_with_first_request_not_initial_wait` |
| 06 | Initial waiting consumes no duration | executor start logic | `D.first_deadline_starts_with_first_request_not_initial_wait` |
| 07 | Actual cycles do not terminate | deadline-aware executor | `D.actual_cycle_count_does_not_limit_execution` |
| 08 | Deadline stops monitoring | watchdog and expiry | `D.exact_deadline_ends_without_an_extra_request` |
| 09 | Qualifying offer stops monitoring | early-stop search | `E.found_committed_before_notification_and_stops_combinations` |
| 10 | No new HTTP after expiry | request/page fencing | `D.deadline_is_checked_before_every_http_page`, `D.exact_deadline_ends_without_an_extra_request` |
| 11 | Restart preserves deadline | persisted UTC deadline | `D.restart_before_deadline_retains_progress_and_wait` |
| 12 | Expired tasks do not restart | executor expiry/recovery | `D.paused_deadline_is_reconciled_without_a_resume`, `D.expiration_during_http_rejects_late_qualifying_result`, `E.recovery_never_starts_any_terminal_state` |
| 13 | Pause preserves deadline | lifecycle transition | `D.pause_expiry_fences_late_result_and_cannot_resume` |
| 14 | Resume respects remaining duration | deadline checked in transition | `D.expired_paused_task_is_expired_atomically_on_resume` |
| 15 | Extensions increase duration | `tasks.extend` | `D.extension_and_interval_changes_preserve_permissions_and_deadline` |
| 16 | Interval change preserves deadline | `tasks.update` | `D.interval_edit_with_recalculated_allowance_keeps_exact_duration` |
| 17 | Permissions enforced | `tasks._settings` | `D.equivalent_formats_and_permission_ceiling`, `D.extension_and_interval_changes_preserve_permissions_and_deadline` |
| 18 | Attempt and price history retained | v9 migration and observations | `D.v8_migration_preserves_data_and_uses_conservative_start_evidence` |
| 19 | Existing databases migrate safely | transactional v9 migration and backup | `D.v8_migration_preserves_data_and_uses_conservative_start_evidence`, `D.v8_migration_rolls_back_on_invalid_foreign_keys` |
| 20 | Concurrent edits and stale controllers fenced | revision/lease/transition checks | `D.concurrent_extensions_do_not_double_apply`, `D.running_extension_fences_stale_revision` |
| 21 | Unaffected and duration regressions pass | guarded suite | final validation below |
| 22 | Compilation and diff validation | `compileall`, `git diff --check` | final validation below |
| 23 | Documentation | `README.md`, `CHANGELOG.md` | documentation review |

## Supplementary 05-A implementation cross-reference

These additional capability rows provide implementation-level cross-references.

| Capability | Implementation | Offline evidence |
|---|---|---|
| Non-destructive schema and backup | `db_manager.init_db` v7 | `test_tasks.v6_migration_backup_preserves_profiles_and_history` |
| Persistent task creation and idempotency | `tasks.create_from_profile` | `test_tasks.creation_persistence_idempotency_and_no_runtime_proof` |
| Immutable owner and task identity | database trigger | `test_tasks.task_identity_and_owner_are_database_immutable` |
| Snapshot independent of source profile | task payload and history | `test_tasks.profile_and_task_edits_are_independent_after_deletion` |
| Profile archive does not remove task history | foreign keys and lifecycle | `test_tasks.profile_archiving_does_not_remove_task_history` |
| Owner/admin authorization and revocation | `tasks._actor`, `_permissions` | `test_tasks.ownership_admin_authorization_and_revocation` |
| Settings validation | `tasks._settings` | `test_tasks.input_attempt_interval_price_and_time_validation` |
| Reduced permissions rechecked | `tasks.prepare_recovery` | `test_tasks.reduced_attempt_and_interval_permissions_block_preparation` |
| Revocation serialized with creation | SQLite write transaction | `test_tasks.revocation_committed_before_creation_is_rechecked_atomically` |
| Date and cabin permissions | `tasks._execution` | `test_tasks.flexible_dates_cabins_and_current_permissions` |
| Legal transitions and linked relaunch | `tasks.transition`, `tasks.relaunch` | `test_tasks.state_transitions_timestamps_terminal_and_relaunch` |
| Illegal transitions and stale revisions | transition/update checks | `test_tasks.illegal_transitions_conflicts_and_reasons` |
| Concurrent edits cannot overwrite | revision-checked transaction | `test_tasks.concurrent_updates_only_one_revision_wins` |
| Attempts, observations and currencies | `tasks.record_attempt` | `test_tasks.attempt_cycles_failures_interruptions_and_price_currencies` |
| Attempt and observation validation is atomic | `tasks._observations` | `test_tasks.duplicate_attempt_and_invalid_observations_are_atomic` |
| Qualifying offer must be comparable DZD | observation validation | `test_tasks.qualifying_offer_requires_comparable_dzd_price` |
| Failed writes do not leave partial attempts | connection rollback | `test_tasks.database_failure_rolls_back_whole_attempt` |
| Creation history and task commit together | creation transaction | `test_tasks.creation_history_failure_rolls_back_task` |
| Duplicate creation/transition races | request key and revision | `test_tasks.concurrent_duplicate_creations_and_transitions` |
| Duplicate completion cannot double-count | attempt identity | `test_tasks.concurrent_duplicate_attempt_cannot_double_count` |
| Attempt identifiers scoped to tasks | composite key | `test_tasks.attempt_identifiers_are_scoped_to_the_task` |
| Attempt timestamps cannot move backwards | `tasks.record_attempt` | `test_tasks.attempt_timestamps_cannot_move_backwards` |
| Attempts retain original revision | attempt foreign key and history | `test_tasks.attempt_keeps_reference_to_its_original_task_revision` |
| Captured all-class selection and recovery | `tasks.prepare_recovery` | `test_tasks.recovery_state_and_captured_all_classes` |

## Supplementary 05-B implementation cross-reference

| Capability | Implementation | Offline evidence |
|---|---|---|
| Qualifying result commits before notification | executor and outbox | `test_task_executor.found_committed_before_notification_and_stops_combinations` |
| Failed combinations are not confirmed empty | coverage outcomes | `test_task_executor.failed_combinations_are_not_treated_as_empty_results` |
| Currency and lowest-price observations | executor observation capture | `test_task_executor.observations_preserve_lowest_price_per_currency_and_coverage` |
| Only running intent recovers | `TaskExecutor.recover` | `test_task_executor.recovery_ignores_created_paused_queued_and_terminal` |
| Terminal states never recover as running | recovery state check | `test_task_executor.recovery_never_starts_any_terminal_state` |
| Pause fences active work and resumes progress | transition listener and lease | `test_task_executor.pause_fences_active_attempt_and_resume_uses_persisted_task` |
| Authorization revocation stops execution | `users.change_status`, executor | `test_task_executor.revocation_cancels_running_intent_and_prevents_notification` |
| Stale lease cannot commit | lease/revision fencing | `test_task_executor.stale_lease_cannot_commit_and_interruption_is_recorded` |
| Shutdown preserves intent and interruption | executor cleanup | `test_task_executor.shutdown_preserves_running_state_and_records_interruption` |
| v7 to v8 migration backs up tasks | `db_manager.init_db` | `test_task_executor.v7_migration_backup_preserves_task` |
| Cancelled connection opening releases workers | `db_manager.connection` | `test_task_executor.cancellation_during_database_open_closes_worker_connection` |
| Recovery recreates process-local proof | date/cabin restore | `test_task_executor.recovery_reissues_process_local_execution_proof` |
| Reconciler discovers committed intent | recovery scan | `test_task_executor.reconciliation_recovers_committed_intent_without_a_launch_callback` |
| Shared startup and shutdown | `backend.main.run_bots` | `test_task_executor.shared_startup_recovers_and_shutdown_leaves_running_intent` |
| Expired recovery does not contact VOLZ | executor date checks | `test_task_executor.expired_on_recovery_never_contacts_volz` |
| Expiry during search preserves coverage | executor date checks | `test_task_executor.expiration_during_request_stops_and_persists_coverage` |
| Expiry before result commit is terminal | transactional checks | `test_task_executor.expiration_between_search_and_commit_is_terminal_and_notified` |
| Changed permissions reject stale result | `tasks.record_attempt` | `test_task_executor.permission_reduction_during_request_rejects_result` |
| Restart observes deadlines without catch-up burst | persisted next eligibility | `test_task_executor.restart_respects_deadline_and_downtime_does_not_catch_up` |
| Backward clock changes do not trigger early work | executor wait loop | `test_task_executor.backward_clock_change_does_not_start_an_early_attempt` |
| Lease heartbeat can recover controller | executor heartbeat | `test_task_executor.heartbeat_expiry_restarts_a_running_controller` |
| Notification retry does not repeat search | notification outbox | `test_task_executor.notification_failure_recovers_without_repeating_search` |
| Two controllers cannot own the same task | SQLite lease | `test_task_executor.two_controllers_cannot_own_same_running_task` |
| Cancellation fences a result race | revision and lease checks | `test_task_executor.cancel_racing_with_result_fences_old_controller` |
| Database failures roll back partial attempts | attempt transaction | `test_task_executor.database_failure_does_not_commit_partial_attempt` |
| Transient storage retries are bounded | retry workers | `test_task_executor.temporary_database_failure_retries_without_double_counting`, `test_database_retries_are_bounded` |
| Ambiguous commit recovers outbox | notification reconciliation | `test_task_executor.ambiguous_commit_recovers_outbox_without_repeating_search` |
| Edits apply to later cycles | snapshot and revision fencing | `test_task_executor.edit_while_paused_is_used_only_by_subsequent_attempts` |

## Supplementary 05-B2 implementation cross-reference

| Capability | Implementation | Offline evidence |
|---|---|---|
| Legacy and explicit duration syntax | `tasks.parse_duration` | `test_monitoring_duration.parsing_legacy_explicit_and_invalid_inputs` |
| Theoretical allowance and minimum interval | `tasks._settings` | `test_monitoring_duration.equivalent_formats_and_permission_ceiling` |
| Deadline begins at first request | executor `_start_request` | `test_monitoring_duration.first_deadline_starts_with_first_request_not_initial_wait` |
| Actual cycle count does not terminate work | executor and v9 schema | `test_monitoring_duration.actual_cycle_count_does_not_limit_execution` |
| Pause preserves deadline, history and fencing | transition/expiry | `test_monitoring_duration.pause_expiry_fences_late_result_and_cannot_resume` |
| Interval edits preserve exact deadline | task update | `test_monitoring_duration.extension_and_interval_changes_preserve_permissions_and_deadline`, `test_interval_edit_with_recalculated_allowance_keeps_exact_duration` |
| Expired tasks cannot resume or extend | transaction and sweeper | `test_monitoring_duration.expired_paused_task_is_expired_atomically_on_resume` |
| Both launch paths accept durations | Telegram launch parsing | `test_monitoring_duration.text_launch_accepts_equivalent_legacy_and_explicit_formats`, `test_profile_monitor_parameters_accept_explicit_duration` |
| Exact deadline prevents extra request | executor check | `test_monitoring_duration.exact_deadline_ends_without_an_extra_request` |
| Flight-date expiry remains distinct | executor reason | `test_monitoring_duration.departure_expires_before_first_request_without_starting_duration` |
| Restart retains deadline and progression | recovery | `test_monitoring_duration.restart_before_deadline_retains_progress_and_wait` |
| Late HTTP result cannot commit | deadline fence | `test_monitoring_duration.expiration_during_http_rejects_late_qualifying_result`, `test_deadline_watcher_interrupts_active_http` |
| Paused tasks expire without resume | deadline reconciliation | `test_monitoring_duration.paused_deadline_is_reconciled_without_a_resume` |
| Every VOLZ page is fenced | context-local request guard | `test_monitoring_duration.deadline_is_checked_before_every_http_page` |
| Deadline crossing during result transaction rolls back | attempt transaction | `test_monitoring_duration.deadline_crossed_during_result_transaction_rolls_back_found` |
| Running extension fences stale controller | transition listener | `test_monitoring_duration.running_extension_fences_stale_revision`, `test_live_extension_restarts_fenced_controller_with_new_deadline` |
| Concurrent extension applies at most once | revision lock | `test_monitoring_duration.concurrent_extensions_do_not_double_apply` |
| Cancelled database writer releases lock | connection cleanup | `test_monitoring_duration.cancelled_write_releases_lock_and_rolls_back` |
| v8 conversion preserves historical data | v9 migration/backup | `test_monitoring_duration.v8_migration_preserves_data_and_uses_conservative_start_evidence` |
| Oversized legacy duration capped conservatively | v9 migration | `test_monitoring_duration.v8_oversized_legacy_duration_is_conservatively_capped` |
| Invalid foreign keys roll back migration | transactional migration | `test_monitoring_duration.v8_migration_rolls_back_on_invalid_foreign_keys` |

## Phase 05-C — supplied acceptance criteria

Each row maps the criterion to the user interface (`user_bot.task_management`,
abbreviated `user UI`), task service/executor and current offline evidence.
`T` = `tests/test_task_telegram.py`; `D` = `tests/test_monitoring_duration.py`.

| # | Criterion | Implementation | Test evidence |
|---|---|---|---|
| 01 | Task menu accessible | `user_bot.bot.welcome`, user UI menu | `T.menu_lists_own_tasks_categories_empty_states_and_pagination` |
| 02 | Own active tasks listed | user UI `_list`, `tasks.list_tasks` | `T.menu_lists_own_tasks_categories_empty_states_and_pagination` |
| 03 | Paused and historical tasks consulted | user UI `_list` state filters | `T.menu_lists_own_tasks_categories_empty_states_and_pagination` |
| 04 | Complete persistent details | user UI `_details`, `task_summary` | `T.started_detail_remaining_timezone_and_refresh`, `T.round_trip_and_qualifying_flight_detail` |
| 05 | Authorized duration accurate | user UI `task_summary` | `T.unstarted_detail_uses_duration_not_cycle_limit` |
| 06 | Remaining duration accurate | user UI `remaining` | `T.started_detail_remaining_timezone_and_refresh` |
| 07 | Actual start and deadline accurate | user UI `timestamp`, persisted task | `T.started_detail_remaining_timezone_and_refresh` |
| 08 | Unstarted countdown | user UI `task_summary` | `T.unstarted_detail_uses_duration_not_cycle_limit` |
| 09 | Cycles informational | user UI `task_summary`, executor deadline | `T.unstarted_detail_uses_duration_not_cycle_limit`, `D.actual_cycle_count_does_not_limit_execution` |
| 10 | Contextual actions | user UI `_details`, allowed actions | `T.menu_lists_own_tasks_categories_empty_states_and_pagination`, `T.unrendered_actions_with_valid_screen_nonce_are_rejected` |
| 11 | Pagination and empty states | user UI `_list` | `T.menu_lists_own_tasks_categories_empty_states_and_pagination` |
| 12 | Running pause | user UI callback, `tasks.transition` | `T.pause_fences_inflight_and_resume_has_one_controller` |
| 13 | Pause preserves deadline | `tasks.transition` | `T.pause_resume_preserves_deadline_and_duplicate_resume_is_rejected` |
| 14 | Eligible resume | user UI callback, `tasks.transition` | `T.pause_resume_preserves_deadline_and_duplicate_resume_is_rejected` |
| 15 | Expired resume rejected | `tasks.transition`, expiry | `T.expired_paused_task_cannot_resume` |
| 16 | No duplicate controllers | `TaskExecutor.spawn` | `T.pause_fences_inflight_and_resume_has_one_controller` |
| 17 | Additional duration input | user UI `task_input`, `tasks.parse_duration` | `T.extension_preview_confirm_and_duplicate_callback` |
| 18 | Proposed deadline | user UI extension preview | `T.extension_preview_confirm_and_duplicate_callback` |
| 19 | Extension confirmation | user UI confirmation screen | `T.extension_preview_confirm_and_duplicate_callback` |
| 20 | Extension permissions | `tasks.extend`, `_settings` | `T.extension_permission_and_expiration_are_rechecked_at_confirmation` |
| 21 | Duplicate extension rejected | user UI nonce, `tasks.extend` revision | `T.extension_preview_confirm_and_duplicate_callback` |
| 22 | Price edit | user UI editor, `tasks.update_controls` | `T.edit_price_interval_and_time_preserves_deadline_and_profile` |
| 23 | Interval edit | user UI editor, `tasks.update_controls` | `T.edit_price_interval_and_time_preserves_deadline_and_profile` |
| 24 | Departure-time edit | user UI editor, `tasks.update_controls` | `T.edit_price_interval_and_time_preserves_deadline_and_profile` |
| 25 | Interval preserves deadline | `tasks.update_controls`, `tasks.update` | `T.edit_price_interval_and_time_preserves_deadline_and_profile` |
| 26 | Source profile preserved | task snapshot and control update | `T.edit_price_interval_and_time_preserves_deadline_and_profile` |
| 27 | Concurrent edits safe | revision and executor fencing | `T.concurrent_edit_or_completion_rejects_stale_input`, `T.running_edit_fences_inflight_result_and_keeps_captured_deadline` |
| 28 | Eligible historical relaunch | user UI confirmation, `tasks.relaunch` | `T.relaunch_confirmation_is_linked_fresh_and_not_duplicated`, `T.relaunch_rechecks_current_permissions_and_dates` |
| 29 | Relaunch linked with fresh duration | `tasks.relaunch`, executor first request | `T.relaunch_confirmation_is_linked_fresh_and_not_duplicated` |
| 30 | Original history preserved | task history/parent relationship | `T.relaunch_confirmation_is_linked_fresh_and_not_duplicated` |
| 31 | Cancellation confirmation | user UI confirmation | `T.cancellation_requires_confirmation_and_old_confirmation_is_rejected` |
| 32 | Cancellation stops execution | `tasks.transition`, executor listener | `T.cancel_fences_inflight_result_and_preserves_history` |
| 33 | Both launch formats | `user_bot.bot` regex, `tasks.parse_duration` | `D.text_launch_accepts_equivalent_legacy_and_explicit_formats` |
| 34 | Cross-user access rejected | user access middleware, owner-scoped service | `T.cross_user_tampered_stale_and_revoked_callbacks_are_rejected` |
| 35 | Stale callbacks and revoked users rejected | user UI nonce, access middleware | `T.cross_user_tampered_stale_and_revoked_callbacks_are_rejected`, `T.unrendered_actions_with_valid_screen_nonce_are_rejected` |
| 36 | Baseline and integration regression | guarded test runner | final guarded suite below |
| 37 | Compilation and diff validation | `compileall`, `git diff --check` | final validation below |
| 38 | Documentation updated | `README.md`, `CHANGELOG.md` | documentation review |

## Phase 05-D — supplied acceptance criteria

`A` = `tests/test_admin_tasks.py`; `T` and `D` retain their meanings above.
`admin UI` = `backend/bots/admin_bot/task_management.py`. The listed tests
are run under the guarded offline runner.

| # | Criterion | Implementation | Test evidence |
|---|---|---|---|
| 01 | Administrator menu entry | `admin_bot.bot.MENU` | `A.dashboard_counts_filters_pagination_search_and_empty_states` |
| 02 | Accurate global lifecycle counts | admin UI `_list`, `tasks.admin_catalog` | `A.dashboard_counts_filters_pagination_search_and_empty_states` |
| 03 | Status filter | admin UI `_filters`, `_list` | `A.dashboard_counts_filters_pagination_search_and_empty_states` |
| 04 | Identifier search | admin UI `input_value`, `_list` | `A.dashboard_counts_filters_pagination_search_and_empty_states` |
| 05 | Selected-user isolation | admin UI `open_owner`, `tasks.admin_catalog` | `A.owner_scope_and_revoked_historical_reads` |
| 06 | Pagination and empty states | admin UI `_list`, `_profiles` | `A.dashboard_counts_filters_pagination_search_and_empty_states` |
| 07 | Persistent task details | admin UI `_details`, `tasks.admin_get` | `A.details_show_duration_timestamps_progress_and_owner`, `A.relaunch_linked_fresh_preserves_found_observations` |
| 08 | Remaining duration and deadline | shared `task_summary`, admin UI `_details` | `A.details_show_duration_timestamps_progress_and_owner` |
| 09 | Create for eligible user | admin UI confirmation, `tasks.create_from_profile` | `A.create_both_duration_formats_owner_and_duplicate_confirmation` |
| 10 | Correct task ownership | owner-bound creation/executor | `A.create_both_duration_formats_owner_and_duplicate_confirmation`, `A.admin_create_uses_real_executor_and_notifies_owner` |
| 11 | Both launch formats | shared monitoring regex and `tasks.parse_duration` | `A.create_both_duration_formats_owner_and_duplicate_confirmation` |
| 12 | Target permissions enforced | `tasks._permissions`, `_settings`, `_execution` | `A.creation_revalidates_permissions_profile_and_revocation`, `A.edit_validation_and_target_user_permission` |
| 13 | Persistent shared executor | admin UI confirmation, `TaskExecutor` | `A.admin_create_uses_real_executor_and_notifies_owner`, `A.admin_created_intent_recovers_after_reinitialization` |
| 14 | Running pause | `tasks.transition`, executor listener | `A.admin_pause_and_resume_fence_inflight_and_deduplicate_controller` |
| 15 | Eligible resume | admin UI callback, `tasks.transition` | `A.pause_resume_deadline_audit_and_duplicate` |
| 16 | Pause/resume deadline | `tasks.transition` | `A.admin_pause_and_resume_fence_inflight_and_deduplicate_controller` |
| 17 | Supported parameter edits | admin UI editor, `tasks.update_controls` | `A.edits_confirm_old_new_preserve_deadline_source_and_history` |
| 18 | Interval preserves deadline | `tasks.update_controls`, `tasks.update` | `A.edits_confirm_old_new_preserve_deadline_source_and_history` |
| 19 | Duration extension | admin UI confirmation, `tasks.extend` | `A.extension_preview_confirm_duplicate_and_permission`, `A.admin_running_extension_fences_inflight_and_moves_deadline` |
| 20 | Extension confirmation | admin UI confirmation screen | `A.extension_preview_confirm_duplicate_and_permission` |
| 21 | Duplicate extension rejected | admin UI nonce, service revision | `A.extension_preview_confirm_duplicate_and_permission` |
| 22 | Cancellation confirmation | admin UI confirmation screen | `A.cancel_confirmation_back_stale_and_audit` |
| 23 | Cancellation stops and preserves | `tasks.transition`, attempt history | `A.admin_cancel_fences_late_offer_preserves_prior_observation` |
| 24 | Eligible terminal relaunch | admin UI, `tasks.relaunch` | `A.relaunch_linked_fresh_preserves_found_observations`, `A.relaunch_rechecks_permissions_and_dates` |
| 25 | Linked relaunch, fresh duration | `tasks.relaunch`, executor first request | `A.relaunch_linked_fresh_preserves_found_observations` |
| 26 | Stale/tampered callbacks | admin UI nonce, owner and allowed actions | `A.tampering_unauthorized_actor_and_switch_target`, `A.unrendered_and_old_callbacks_are_rejected`, `A.allowlisted_administrators_cannot_replay_each_others_confirmation` |
| 27 | Unauthorized administrator blocked | admin middleware, `tasks._actor` | `A.admin_allowlist_revoked_during_confirmation`, `A.tampering_unauthorized_actor_and_switch_target` |
| 28 | Owner/admin concurrent updates | SQLite revision-checked mutation | `A.concurrent_owner_and_administrator_edits_have_one_winner` |
| 29 | Expiration/result races fenced | `tasks.extend`, `tasks.record_attempt` | `A.extension_expiration_race_cannot_revive_task`, `A.admin_cancel_fences_late_offer_preserves_prior_observation` |
| 30 | Administrator actions audited | `tasks._admin_audit`, `admin_audit` transaction | `A.pause_resume_deadline_audit_and_duplicate`, `A.audit_failure_rolls_back_task_mutation`, `A.admin_running_edit_fences_stale_offer` |
| 31 | Historical/price data preserved | task history/observations and admin reads | `A.relaunch_linked_fresh_preserves_found_observations`, `A.revoked_owner_found_observation_remains_readable_only_by_admin` |
| 32 | Existing user/admin functionality | existing handlers and services | final complete regression suite below |
| 33 | Baseline and new tests pass | guarded test runner | final complete regression suite below |
| 34 | Compilation and diff validation | `compileall`, `git diff --check` | final validation below |
| 35 | README and changelog updated | `README.md`, `CHANGELOG.md` | documentation review |
| 36 | Complete integrated Phase 05 audit | `PHASE_05_SPECIFICATIONS.md`, this audit | All 92 original criteria, 05-C and 05-D criteria are individually mapped; final validation below. |

## Integrated operational coverage

- Database preservation and foreign-key validation: `test_tasks` migration
  and transaction tests; `test_task_executor.v7_migration_backup_preserves_task`;
  `test_monitoring_duration` v8 migration/rollback tests.
- Connection cleanup and Windows retained cursors:
  `test_task_executor.cancellation_during_database_open_closes_worker_connection`,
  `test_admin_tasks.cancelled_admin_write_rolls_back_and_releases_sqlite_lock`,
  `test_admin_tasks.connection_closes_even_if_select_cursor_is_retained`.
- Recovery and controller ownership: `test_task_executor` recovery, lease,
  heartbeat, competing-controller and notification-outbox tests.
- User and administrator authorization: `test_access`, `test_admin`,
  `test_task_telegram`, `test_admin_tasks`, including revoked owners.
- Profile and search regressions: `test_profiles`, `test_profile_telegram`,
  `test_admin_profiles`, `test_workflow`, `test_flexible_dates`,
  `test_multiclass` and `test_flight_config`.
- Reserved queued tasks remain inactive: `test_task_executor.recovery_ignores_created_paused_queued_and_terminal`
  and `test_admin_tasks.queued_task_is_not_activated_by_admin_navigation_or_tampering`.

## Final validation

The final guarded run passed **331 tests** in 416.546 seconds. Focused runs
also passed 35 administrator-task tests, 25 duration tests, 29 executor tests,
28 administrator-profile tests and 11 administrator-management tests.
`py -3.11 -m compileall -q backend tests` and `git diff --check` passed.

Tests block external DNS/socket connections, restrict SQLite to temporary
paths and prevent deployment `.env` loading. External VOLZ and Telegram
behavior is mocked; neither HTTP execution nor Telegram delivery is
guaranteed exactly once.

After those corrections, a complete guarded run passed 330 tests. The
subsequently added cross-administrator replay case and presentation updates
passed in the focused 35-test administrator suite; the final complete run
includes those changes.

Earlier validation exposed and addressed three issues rather than treating
failed runs as successful:

- The first administrator concurrency run exposed aiogram event-isolation
  locks retained across unittest's separate event loops. The administrator
  test fixture now clears idle locks between cases, while still testing
  simultaneous callbacks.
- A Windows live-extension run failed to remove its temporary SQLite file.
  A retained, partially consumed cursor reproduced the open handle
  deterministically. `db_manager` now closes outstanding cursors on the
  connection worker before close; the retained-cursor test passes, and the
  live-extension test passed eight consecutive guarded runs.
- The first complete 330-test run failed the existing administrator-menu
  assertion because it expected five menu entries. The assertion now checks
  all five existing destinations plus the new task-management destination,
  and separately verifies the user-details task action. The 11-test
  administrator-management suite passed after the correction.
