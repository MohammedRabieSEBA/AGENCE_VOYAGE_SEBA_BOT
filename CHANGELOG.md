# Changelog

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
