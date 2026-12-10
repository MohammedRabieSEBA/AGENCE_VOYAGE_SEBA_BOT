# PHASE 05 — Original Acceptance Criteria Reference

Use the following original acceptance criteria to complete the Phase 05-D integrated audit.

The Phase 05-B2 duration-based specification supersedes any conflicting attempt-count-based requirements.

## PHASE 05-A — Persistent Task Model & Database Integrity

01. Database migration preserves all existing records.
02. Repeated initialization is safe.
03. Tasks receive stable unique identifiers.
04. Valid tasks can be created persistently.
05. Tasks remain available after reopening the database.
06. Task ownership is enforced.
07. Unauthorized access is rejected.
08. Administrator access is properly validated.
09. Profile changes do not modify existing task snapshots.
10. Profile deletion preserves task history.
11. Task modifications do not alter source profiles.
12. Supported task parameters are validated.
13. Date and cabin rules remain enforced.
14. Attempt and interval permissions are enforced.
15. Lifecycle states are explicitly defined.
16. Valid state transitions succeed.
17. Illegal state transitions are rejected.
18. Terminal tasks cannot be silently reactivated.
19. Concurrent modifications are revision-protected.
20. Task revision history is preserved.
21. Attempt progression is stored persistently.
22. Duplicate attempt completion cannot increment progress twice.
23. Technical failures are distinguishable from successful empty searches.
24. Price observations are stored with correct currency information.
25. Completion reasons are preserved.
26. Task recovery information survives application restart.
27. Database failures cannot produce inconsistent task records.
28. All 191 existing regression tests and new task persistence tests pass.
29. Python compilation passes.
30. README and CHANGELOG are updated.

## PHASE 05-B — Persistent Monitoring Engine & Automatic Recovery

01. Monitoring launch creates a durable task before execution.
02. Existing monitoring command syntax remains functional.
03. Profile-based monitoring uses persistent tasks.
04. Duplicate launch requests are handled safely.
05. Only one execution controller owns a task at a time.
06. Each attempt remains a complete date-and-cabin cycle.
07. Completed attempts are persisted.
08. Attempt progress survives restart.
09. Price observations and coverage are preserved.
10. Qualifying results stop remaining combinations immediately.
11. Qualifying results are committed before notifications.
12. Maximum-attempt completion stops execution.
13. Departure-date expiration stops execution.
14. Unauthorized tasks cannot execute.
15. Authorization revocation stops active execution.
16. Backend pause stops further execution.
17. Backend resume preserves existing progression.
18. Backend cancellation stops further execution.
19. Paused tasks remain paused after restart.
20. Terminal tasks never restart automatically.
21. Unlaunched and reserved queued tasks are not started by recovery.
22. Eligible unfinished tasks recover automatically.
23. Recovery preserves remaining attempt limits.
24. Recovery respects persisted execution intervals.
25. Extended downtime does not cause catch-up request bursts.
26. Interrupted attempts are handled safely.
27. Completed attempts cannot be counted twice.
28. Stale execution controllers cannot commit obsolete results.
29. Concurrent pause, cancellation and result races are handled safely.
30. Task edits cannot mutate an active attempt's snapshot.
31. Subsequent attempts use the latest authorized task parameters.
32. Temporary search failures remain distinguishable from empty results.
33. Database failures cannot corrupt task progression.
34. Notification failures do not cause repeated searches or lost committed results.
35. Normal shutdown preserves recoverable task state.
36. Runtime resources and background tasks are cleaned up.
37. All 215 existing regression tests and new execution tests pass.
38. Python compilation passes.
39. README and CHANGELOG are updated.

## PHASE 05-B2 — Duration-Based Monitoring Lifecycle

01. Legacy attempt syntax remains supported.
02. Explicit DD:HH:MM:SS duration syntax is supported.
03. Equivalent formats produce equivalent durations.
04. Invalid duration values are rejected.
05. First execution atomically initializes the deadline.
06. Initial waiting time does not consume monitoring duration.
07. Actual completed cycles do not determine normal termination.
08. Monitoring stops at its deadline.
09. Qualifying results stop monitoring immediately.
10. No new HTTP requests start after expiration.
11. Restart recovery preserves the deadline.
12. Expired tasks do not restart.
13. Pause preserves the original deadline.
14. Resume respects remaining duration.
15. Extensions increase monitoring duration correctly.
16. Interval modifications preserve the deadline.
17. Existing user permissions remain enforced.
18. Historical attempt and price data remain preserved.
19. Existing databases migrate safely.
20. Concurrent updates and stale controllers remain protected.
21. All existing unaffected regression tests and new duration tests pass.
22. Python compilation and git diff --check pass.
23. README and CHANGELOG are updated.

## Mandatory supersession rules

- Phase 05-A criterion 14: attempt permissions now represent theoretical scheduling allowances, not actual execution-count limits.
- Phase 05-B criterion 12: replaced by monitoring deadline termination.
- Phase 05-B criterion 19: paused tasks remain paused after restart unless their monitoring deadline has expired.
- Phase 05-B criterion 23: recovery preserves the original deadline and remaining duration.
- Actual completed-cycle counts remain historical and statistical information.
- Extensions increase monitoring duration.
- Interval modifications do not change the deadline.

Identify any other requirements affected by the new duration model and document their equivalent replacement without restoring obsolete behavior.

## Final instructions

Save this original reference in `PHASE_05_SPECIFICATIONS.md` to avoid future context loss.

Complete `PHASE_05_ACCEPTANCE.md` using these 92 criteria together with the existing Phase 05-C and Phase 05-D specifications.

Map every criterion individually to implementation and test evidence.

Continue the current guarded validation without restarting development or discarding existing modifications.

Return the final Phase 05-D implementation report.

Do not start Phase 06.
