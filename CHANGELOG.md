# Changelog

## Phase 05-D

- Added the private administrator task dashboard, lifecycle counts, status
  filters, identifier search, pagination and selected-user task lists.
- Added target-bound task creation from eligible profiles and revision-fenced
  pause, resume, individual controls, extension, cancellation and relaunch.
- Added read-only administrator access to historical tasks of revoked owners;
  mutations still recheck both administrator and target-user authorization.
- Added atomic administrator audit entries alongside task revision history,
  plus guarded administrator integration and concurrency regressions.
- Fixed Windows SQLite handle retention by closing outstanding cursors before
  their worker-thread connection closes; added cancellation and retained-cursor
  regressions.
- Added the integrated Phase 05 acceptance evidence in `PHASE_05_ACCEPTANCE.md`.

## Phase 05-C

- Added the French **Mes tâches** menu, owner-scoped paginated active, paused
  and historical lists, and timezone-aware duration and flight details.
- Added pause/resume, field-by-field monitoring controls, confirmed duration
  extensions, cancellation and linked relaunch with fresh first-request timing.
- Added revision-fenced running control edits and atomic, idempotent confirmed
  relaunches; existing task history, deadlines and source profiles are retained.
- Added isolated Telegram dispatcher and concurrency tests. Strengthened the
  offline runner's subprocess safeguards and disabled deployment credential loading.

## Phase 05-B2

- Replaced attempt-count termination with a persistent UTC monitoring duration
  and deadline initialized at the first fenced search request.
- Added explicit `DD:HH:MM:SS(interval)` input while retaining legacy
  `attempts(interval)` as a theoretical duration and permission allowance.
- Added version 9 migration with a version 8 backup, conservative legacy
  start-time recovery, preserved histories, and actual cycle counts independent
  of the theoretical allowance.
- Preserved deadline and lease fencing across pauses, restart, extension,
  interval changes, and individual VOLZ pagination requests.

## Phase 05-B

- Connected both monitoring launch paths to persistent, revision-fenced task
  execution using the existing date-and-cabin search orchestration.
- Added version 8 lease, interrupted-attempt and notification-outbox storage,
  with automatic recovery of explicitly running tasks and a version 7 backup.
- Added persisted interval progression, terminal conditions, authorization
  revocation, pause/cancel fencing and safe shutdown; no task-management menus,
  global quotas or queue scheduler were introduced.
- Added offline executor, restart, concurrency, notification and fault-injection
  tests, plus a runner that blocks external network and non-temporary databases.

## Phase 05-A

- Added the non-destructive version 7 monitoring-task, revision, attempt and
  price-observation schema with version 6 backup.
- Added ownership-aware persistent task lifecycle operations, idempotent
  creation, revision checks, explicit linked relaunch and recovery snapshots.
- Preserved the existing in-memory monitoring engine; no persistent execution,
  automatic recovery, scheduling or task-management UI was added.

## Phase 04-D

- Added target-bound administrator profile listing, creation, field editing
  and confirmed soft deletion with revision-conflict handling.
- Added isolated, correlated administrator naming deadlines and rechecked
  administrator authorization, including when the administrator owns the
  target profile.
- Added administrator integration tests and an individual Phase 04 acceptance
  audit in `PHASE_04_ACCEPTANCE.md`.

## Phase 04-C

- Added correlated profile-name prompts with a fixed, monotonic 180-second
  deadline independent of the general conversation inactivity timeout.
- Serialized save, timeout, cancellation and replacement per user; added
  revocation and shutdown cleanup and guarded stale prompt replies.
- Added offline clock-controlled race, isolation and cleanup tests.

## Phase 04-B

- Integrated user profile listing, details, creation, editing and confirmed
  deletion with the ownership-aware profile service.
- Added profile-based immediate searches and monitoring with captured execution
  criteria, stale-button protection and revision-conflict handling.
- Kept the existing monitoring command and search-result save flow. The dedicated
  race-safe profile-name timeout and administrator profile UI remain future work.

## Phase 04-A

- Added the ownership-aware profile backend with distinct duplicate, missing,
  expired, authorization and revision-conflict outcomes.
- Added version 6 profile lifecycle and history support, revision-trigger repair,
  expiration sweeps and independently captured execution criteria.
- Added isolated migration, permission, concurrency, lifecycle and compatibility
  tests. Telegram profile-management integration remains outside this phase.

## Phase 03-C

- Added permission-limited, timezone-aware one-way departure flexibility and
  fixed-date round-trip validation.
- Added sequential date-and-cabin search coverage, progress updates, and
  expiry-aware monitoring while retaining legacy profiles.

## Phase 03-B

- Added route-aware multiple-cabin selection and backward-compatible profile
  resolution, including dynamically resolved all-classes profiles.
- Added sequential per-cabin search aggregation, partial-error reporting, and
  multi-cabin monitoring cycles with early termination.

## Phase 03-A

- Added the domestic airport registry, route classification, and previewed TXT
  import and export.
- Added independent domestic and international cabin settings and administrator
  configuration screens, with audit and conflict checks.
- Existing user flight-search and monitoring behavior remains unchanged.

## Phase 02-D

- Added the administrator user directory, status filters, and paginated search.
- Added confirmed identity, permission, priority, and account-status management.
- Added versioned record revisions for conflict detection and preserved the
  existing immediate user-operation revocation hook.

## Phase 02-C

- Added the private allowlisted administrator bot and shared bot lifecycle.
- Added leased persistent request delivery, retry tracking, dashboard, pending
  requests, approval and rejection workflows, and administrator timeouts.
- Advanced user directory and profile editing remain unimplemented.

## Phase 02-B

- Added centralized, fail-closed user-bot authorization and silent registration.
- Added an authorized-user menu, protected profile writes, session cleanup, and
  in-process cancellation of searches and monitoring on status changes.
- Administrator notification delivery and approval UI remain unimplemented.

## Phase 02 (incomplete)

- Added the version 2 user, access request, notification delivery, and audit schema.
- Added isolated persistence and concurrency tests. Bot access control and the
  administrator bot are not yet implemented; do not deploy as an authorized service.

## Phase 01

- Introduced backend startup, centralized configuration and rotating logging.
- Removed the embedded Telegram token and added environment and runtime-data protections.
- Added SQLite backup and versioned profile migration with per-user ownership.
- Preserved the user-bot workflows while hardening VOLZ pagination, errors, malformed data and price alerts.
- Added Windows startup, installation documentation and isolated foundation tests.
