# Phase 04 acceptance audit

The references below are offline tests in `tests/`. Names are shortened by
omitting the `test_` prefix. Compilation and documentation are checked
separately as noted.

| # | Criterion | Evidence |
|---|---|---|
| 01 | Authorized creation | `profile_telegram.creation_without_search_duplicate_and_complete_detail` |
| 02 | Persistence after restart | `admin_profiles.created_profile_persists_after_reinitialization` |
| 03 | Own active list | `profiles.crud_revision_history_and_snapshot`, `profile_telegram.profile_list_pagination_and_old_page_buttons` |
| 04 | Correct details | `profile_telegram.creation_without_search_duplicate_and_complete_detail`, `admin_profiles.details_edit_preserves_other_fields_and_conflict` |
| 05 | Owner editing | `profile_telegram.edit_preserves_unedited_preferences_and_revision_conflict` |
| 06 | Deletion confirmation | `profile_telegram.delete_confirmation_cancel_stale_and_history` |
| 07 | Historical deletion | `profiles.history_revision_noop_and_deletion_cannot_reactivate` |
| 08 | Deleted launch rejected | `profile_telegram.delete_confirmation_cancel_stale_and_history` |
| 09 | Creation cancellation | `profile_sessions.success_and_manual_cancel_clean_timers` |
| 10 | 180-second name deadline | `profile_sessions.result_prompt_timeout_and_late_reply` |
| 11 | Timeout clears state | `profile_sessions.result_prompt_timeout_and_late_reply` |
| 12 | Late input rejected | `profile_sessions.wrong_and_obsolete_replies_do_not_affect_new_session` |
| 13 | Successful creation cancels timer | `profile_sessions.success_and_manual_cancel_clean_timers` |
| 14 | User isolation | `profile_sessions.navigation_invalidates_and_isolates_users` |
| 15 | Successive sessions isolated | `profile_sessions.old_timer_and_stale_callbacks_cannot_touch_new_session` |
| 16 | Fixed-date expiration | `profiles.flexible_expiration_midnight_restart_and_idempotence` |
| 17 | Partially eligible flexible period | `profiles.flexible_expiration_midnight_restart_and_idempotence` |
| 18 | Fully expired flexible period | `profiles.flexible_expiration_midnight_restart_and_idempotence`, `admin_profiles.expiration_between_editor_read_and_write_is_archived` |
| 19 | Archived entries excluded | `profiles.flexible_expiration_midnight_restart_and_idempotence` |
| 20 | Archived stale launch rejected | `profile_telegram.stale_tampered_cross_user_and_archived_callbacks` |
| 21 | Expiration after restart | `profiles.flexible_expiration_midnight_restart_and_idempotence` |
| 22 | Configured timezone | `profiles.timezone_boundary_controls_archive` |
| 23 | Multiple cabins preserved | `profile_telegram.creation_without_search_duplicate_and_complete_detail` |
| 24 | Flexibility preserved | `profile_telegram.creation_without_search_duplicate_and_complete_detail` |
| 25 | Fixed round-trip validation | `profiles.invalid_payloads_and_fixed_round_trip_rules` |
| 26 | Legacy compatibility | `profile_telegram.edit_keeps_legacy_cabin_and_fixed_date_metadata` |
| 27 | Cross-user isolation | `profiles.cross_user_and_admin_owner_boundaries` |
| 28 | Unauthorized writes rejected | `profiles.revoked_user_cannot_read_write_or_prepare_even_for_admin` |
| 29 | Revoked launch rejected | `profile_telegram.revision_and_revocation_reject_launch_or_delete` |
| 30 | Cabin and duration revalidation | `profiles.duration_and_cabins_revalidated_on_save_and_prepare` |
| 31 | Administrator profile CRUD | `admin_profiles.empty_list_create_for_owner_and_duplicate`, `admin_profiles.details_edit_preserves_other_fields_and_conflict`, `admin_profiles.delete_confirmation_cancel_stale_and_history` |
| 32 | Unauthorized administrator blocked | `admin_profiles.admin_authorization_and_tampered_callbacks`, `admin_profiles.admin_allowlist_revocation_and_self_target_are_enforced` |
| 33 | Running execution isolation | `profile_telegram.running_monitor_uses_original_payload_after_edit`, `admin_profiles.running_monitor_not_changed_by_admin_edit` |
| 34 | Migration data preserved | `profiles.ProfileMigrationTests.test_v5_backup_migration_and_repeated_initialization` |
| 35 | Idempotent archive and migration | `profiles.flexible_expiration_midnight_restart_and_idempotence`, `profiles.ProfileMigrationTests.test_v5_backup_migration_and_repeated_initialization` |
| 36 | Search and monitoring regression | `workflow.one_way_search_pagination_save_and_monitor`, `profile_telegram.search_from_profile_runs_each_date_and_cabin` |
| 37 | Existing offline regression suite | Full `unittest discover -s tests` run |
| 38 | Profile-management tests | `test_profiles.py`, `test_profile_telegram.py`, `test_profile_sessions.py`, `test_admin_profiles.py` |
| 39 | Python compilation | `python -m compileall -q backend tests` |
| 40 | Documentation | `README.md`, `CHANGELOG.md` |
