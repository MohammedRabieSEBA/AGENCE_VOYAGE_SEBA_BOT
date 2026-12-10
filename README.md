# VOLZ Bot — Phase 05-D

> The administrator bot supports access requests and user administration.
> Global scheduling quotas, priority arbitration and the web interface remain unimplemented.

Telegram flight availability searches and persistent price monitoring use the existing VOLZ availability API. The user bot enforces persistent account status. A separate administrator bot processes access requests.

## Architecture

- `backend/main.py`: shared bot lifecycle and logging.
- `backend/bots/user_bot/bot.py`: Telegram workflows and monitoring tasks.
- `backend/bots/user_bot/access.py`: centralized access control and in-process revocation.
- `backend/bots/user_bot/profile_sessions.py`: correlated profile-name prompts,
  fixed deadlines, and per-user session cleanup.
- `backend/bots/user_bot/task_management.py`: private, duration-based task
  lists, details and revision-fenced user controls.
- `backend/bots/admin_bot/task_management.py`: allowlisted global and
  selected-user task management with target-bound confirmations.
- `backend/services/users.py`: user records and atomic status changes.
- `backend/bots/admin_bot/`: private administrator interface and request delivery.
- `backend/services/volz_api.py`: VOLZ pagination, filtering, and formatting.
- `backend/services/airports.py`: domestic registry, classification, and TXT interchange.
- `backend/services/cabins.py`: domestic and international cabin configuration.
- `backend/services/cabin_search.py`: cabin selection resolution and sequential search orchestration.
- `backend/services/dates.py` and `backend/services/date_search.py`: timezone-aware
  departure validation and permission-checked date-and-cabin execution.
- `backend/services/profiles.py`: ownership-aware profile operations and execution
  snapshots used by the user Telegram profile interface.
- `backend/services/tasks.py`: persistent task and attempt-history service;
  owns revision-checked lifecycle and progression transactions.
- `backend/services/task_executor.py`: fenced monitoring execution, restart
  recovery, and durable notification delivery.
- `backend/database/db_manager.py`: SQLite access and versioned schema migration.
- `bot_telegram.py`: compatible startup entry point.

Network requests run only while the bot process is running; eligible running
monitoring tasks resume from SQLite on restart. Telegram conversational state
times out after 180 seconds by default. Search pagination is limited to the
existing maximum of ten pages.

## Installation on Windows

Python 3.11 or newer is recommended. From the project directory:

```bat
py -3.11 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
copy .env.example .env
```

Edit `.env` privately and set `USER_BOT_TOKEN` and `ADMIN_BOT_TOKEN` to distinct bot tokens. Set `ADMIN_TELEGRAM_IDS` to comma-separated numeric Telegram user IDs. Only these IDs can use the administrator bot, in private chats. Never share or commit `.env`. If administrator configuration is missing, the user bot remains fail-closed and logs a warning. `DATABASE_PATH` is relative to the project root unless absolute. `VOLZ_HTTP_TIMEOUT_SECONDS` controls the total timeout for each HTTP request; `SESSION_TIMEOUT_SECONDS` controls conversation inactivity. `TIMEZONE` controls departure eligibility and archiving.

## Existing databases and migration

The old application opened `volz_bot.db` relative to its working directory. Find the actual file used by your previous deployment before first startup, including any associated WAL/SHM files. Stop the old bot and set `DATABASE_PATH` to that database's absolute path, or to `volz_bot.db` if it is in the project root. Do not copy only the main file while SQLite is active. The default for a fresh installation is `backend/database/volz_bot.db`.

If both a root legacy database and a different configured database exist, startup stops rather than choosing between them. The same applies when a root legacy database exists and the default target does not. Resolve the choice manually. An old database outside the project root cannot be discovered automatically.

On first initialization of an existing database, SQLite's backup API creates a snapshot in `backend/backups/` before the transactional version 1 migration. Existing profiles are preserved; profile names become unique per user. Do not delete the original database or backups. Review the backup and protect it as sensitive user data.

The in-progress version 2 migration creates user, request, delivery, and audit tables.
An existing version 1 database is backed up before migration. Existing profile
owners are not automatically authorized. A first private `/start` creates a pending
request silently. The administrator bot delivers the request to configured administrators;
its `/start` menu provides the dashboard and paginated pending requests. Approval requires
the administrator to enter a name and phone number, select permissions, and confirm.
Rejection also requires confirmation. Approval and rejection workflows expire after
the configured inactivity timeout (180 seconds by default).

Delivery is tracked separately for each administrator. Successful deliveries are not
repeated; transient failures use bounded backoff and permanent failures are recorded.
An interrupted or ambiguous Telegram request may have been accepted despite a local
failure, so a retry can produce a duplicate. Pending requests created before an
administrator was configured are reconciled when the worker starts. Version 3 migrates
delivery metadata and backs up an existing version 2 database before modification.
Version 4 adds a revision counter for detecting concurrent administrative changes;
an existing version 3 database is backed up before migration.
Version 5 creates the airport and cabin tables and backs up an existing version 4
database before migration. No airport list is preloaded.
Version 6 backs up an existing version 5 database, then adds profile lifecycle,
revision and history metadata without rewriting existing profile payloads. Deleted
and archived rows remain in SQLite; history retains previous values. Initialization
also repairs the earlier version 6 no-op revision trigger and protects profile
owner/name identity from updates. Repeated initialization preserves existing data.
Version 7 backs up an existing version 6 database and transactionally adds
monitoring tasks, task revisions, attempts and price observations. Existing
users, profiles and profile history are not rewritten.
Version 8 backs up an existing version 7 database and adds execution leases,
in-flight attempt markers and notification delivery records.
Version 9 backs up an existing version 8 database and removes the old
completed-attempt ceiling while adding monitoring durations, first execution
times and deadlines. Task IDs, owners, history, observations and terminal
states are preserved. For a legacy task the duration is its stored theoretical
attempts multiplied by its interval. The first recorded attempt or in-flight
attempt is used as the start when available. Otherwise, a previously launched
or paused task uses its older launch time, then creation time, and finally the
UTC epoch if neither timestamp is usable. This conservative fallback may
expire an ambiguous legacy task early; it never grants a fresh duration on
migration. Oversized legacy durations are capped at the representable calendar
range and overflowing deadlines at the maximum UTC timestamp.

## Flight configuration

The administrator menu's **Configuration des vols** section manages domestic
airport codes and cabin settings. The registry starts empty and must be populated
from an authoritative list by an administrator. A route is domestic only when
both its origin and destination codes are registered; otherwise it is
international, including when the registry is empty. Codes are three ASCII letters.

Airport TXT import accepts UTF-8, optionally with a BOM, using `CODE` or
`CODE;Display name` per line. Blank lines and lines beginning with `#` are
ignored. Files are limited to 256 KiB. Imports are previewed before confirmation;
invalid or conflicting lines block confirmation, identical duplicates are
skipped, and existing names are not overwritten. Export uses the same format
in code order. Names cannot contain semicolons or line breaks.

Cabin configuration is independent for domestic and international routes. The
defaults are: domestic `ECONOMY` and `FIRST`; international `ECONOMY`,
`PREMIUM_ECONOMY`, and `FIRST`. `BUSINESS` is supported but disabled by default.
At least one cabin must remain enabled for each classification.

The user search lets users select one or several enabled cabins, or all cabins
currently enabled for the route. An explicit selection is saved as selected;
all-classes profiles resolve the current configuration when a new execution
starts. Legacy profiles containing one `cabin` remain usable while that cabin
is enabled. If a saved explicit or legacy cabin is disabled, the profile is
preserved but execution is refused; start a new search and save valid criteria.

Each selected cabin is searched sequentially with the existing single-cabin
VOLZ payload. Results are combined conservatively; comparable DZD prices are
sorted first, and other currencies are not compared as DZD. The summary
distinguishes partial technical failures from confirmed empty results. Search
criteria can be saved even when availability could not be checked.

One-way searches can cover consecutive departure dates beginning with the
selected date. The default is one day; the administrator's per-user `max_days`
permission limits the range, up to seven days. Round trips retain fixed outbound
and return dates. Input dates use `YYYY-MM-DD`; eligibility uses the configured
`TIMEZONE` rather than the Windows local timezone. The `tzdata` dependency
provides timezone data on Windows.

Legacy profiles without flexibility metadata remain fixed-date profiles. A
saved profile that exceeds a reduced permission is preserved but cannot start
a new execution. Each date-and-cabin combination uses an independent,
sequential single-date VOLZ request. Coverage summaries distinguish errors and
expired dates from successful empty searches.

One monitoring attempt is one cycle over eligible dates and the resolved
cabins. Its captured criteria stay fixed for that cycle, while
expired departure dates are skipped before each request. A qualifying offer
stops the cycle immediately; monitoring stops when all dates expire. The
global scheduling quotas are not implemented.

## Profile backend

The Phase 04-A service separates creation from revision-checked modification and
soft deletion. Duplicate names are rejected even if a matching profile is
archived or deleted. Callers must supply the **authenticated** actor ID and the
target owner ID; the service checks the administrator allowlist for a different
owner and requires the target account to be authorized. Caller-provided IDs must
never be treated as proof of authentication. Access, current flexible-duration
permissions, route classification, cabin availability and criteria are checked
again before execution. Saved parameters are not silently normalized.

An execution captures an independent copy of the stored payload and a Phase 03
execution plan. Later profile edits do not change that snapshot. Dynamic
all-classes selection is resolved afresh for each new snapshot; explicit and
legacy cabin selections must remain enabled. Invalid historical records are
preserved but cannot be executed. Malformed JSON is flagged in active lists and
raises `Invalid` on retrieval.

Fixed dates expire after the departure day in `TIMEZONE`; a flexible profile
expires only after its complete departure window. Profile reads recheck expiry,
and the shared application also sweeps at startup and approximately every 60
seconds while running. Sweeps use revision checks and do not overwrite
concurrent edits. Archived and deleted rows are excluded from active lists.
This lifecycle worker is not persistent task management or a general scheduler.

## User profile management

Open **Mes profils** from `/start`, or send `/profils`. The list supports
consulting, creating, editing and confirming deletion of active profiles.
Creating a profile uses the flight-criteria wizard without making a VOLZ
request; saving from search results remains available. Duplicate names are
rejected instead of overwriting a profile. Profile names are identifiers and
cannot be renamed.

Editing shows the current criteria and reuses the wizard. Cabin selections are
prefilled; saved fields that the wizard does not ask about are retained.
Changes are rejected if the profile was edited elsewhere while the wizard was
open. Deletion requires confirmation and preserves the historical record.
Use **Retour**, **Annuler**, or `/annuler` to leave a workflow. Old profile
buttons expire when the screen or session changes.

From a profile, **Rechercher** starts an immediate search and **Lancer une
surveillance** accepts either `25(60)-90000-[08:00-20:00]` or an explicit
`02:00:00:00(60)-90000-[08:00-20:00]`. Full text commands add the profile
name, for example `ETE26-25(60)-90000-[08:00-20:00]` or
`ETE26-02:00:00:00(60)-90000-[08:00-20:00]`.
The explicit duration is `DD:HH:MM:SS`; the legacy number is multiplied by
the interval in seconds. Thus `25(60)` means 25 minutes, while `2880(60)` and
`02:00:00:00(60)` both mean 48 hours. Each launch rechecks ownership,
eligibility and current permissions. Running monitoring operations retain
their captured parameters when a profile is edited.

When asked to name a new profile, reply to the bot's naming prompt. The naming
session expires **180 seconds after that prompt is sent**, independently of
`SESSION_TIMEOUT_SECONDS`. Invalid or duplicate names do not extend it; reply
again to the original prompt or use `/annuler`. Replies to older naming prompts
cannot complete a newer session.

The deadline and authorization are checked under a per-user session lock
immediately before a save is accepted. A save accepted before the deadline can
finish after it; a concurrent timeout or cancellation cannot undo that save.
The database independently rechecks authorization and permissions. Sessions
and their timers are in memory and are cleaned up on navigation, revocation,
or shutdown; they do not survive restart. The existing general conversation
inactivity timeout remains separate.

## Administrator user management

The private administrator menu includes a paginated user directory with status
filters and a search by Telegram ID, administrator-defined name, phone number,
or username. Individual records show identity, permissions, priority, status,
and registration and approval dates.

Administrators can edit identity fields, each permission, and priority with
explicit old/new confirmation. Status actions are contextual: pending requests
can be approved or rejected; authorized accounts can be suspended or banned;
suspended accounts can be reactivated or banned. Rejected and banned accounts
require the complete approval workflow to be authorized again. Changes are
audited and rejected if the record changed after the confirmation was prepared.

Suspension and banning cancel persistent running monitoring intent atomically
with the status change, and cancel live user operations through the shared
event loop. Reactivation does not restart those tasks. Search and editing
sessions expire after the configured inactivity timeout. Multi-day searches
enforce `max_days`; task quotas and priority scheduling are not implemented.

Administrator status changes use `users.change_status` on the same
event loop as the user bot to cancel active operations and clear sessions immediately.
Direct database status edits do not invoke this in-process cancellation hook.
Reactivation does not restart monitoring. Only private chats are supported.

### Administrator profile management

From a user's details, **Gérer les profils** opens that user's active collection.
Administrators can consult, create, edit individual fields, and confirm soft
deletion. The selected owner and revision are held in the administrator's
session; callbacks do not carry a profile name or owner supplied by the user.
Conflicting edits or deletions are rejected with an option to reload. Existing
parameters not changed in the editor are retained. The saved departure window
is rechecked inside the update transaction, so an expired profile is archived
rather than revived by an edit that crosses midnight.

Creation uses the selected user's current date-duration and cabin permissions;
no VOLZ request is made. The profile remains owned by that user. The name prompt
also requires a reply within 180 seconds and is isolated from user-bot naming
sessions. `/annuler` cancels the administrator workflow. Archived and deleted
profiles are not listed, and deletion preserves history. The profile service
rechecks the administrator allowlist even when the administrator is also the
selected owner.

The individual Phase 04 acceptance checks and their offline evidence are listed
in `PHASE_04_ACCEPTANCE.md`.

### Administrator task management

The private administrator menu's **Gestion des tâches** shows persistent
lifecycle counts and a paginated global list, with status filters, exact
32-character task-ID search, refresh and details. A user's details also provide
**Gérer les tâches**, scoped to that user. Historical tasks remain visible to
administrators even after the owner's authorization is revoked; mutations still
require an authorized owner and current administrator allowlist membership.

Administrators can create a surveillance for the selected user from an active,
eligible profile. The confirmation shows the owner, captured profile criteria,
duration, interval, price and departure hours. Both `2880(60)` and
`02:00:00:00(60)` mean 48 hours; theoretical cycles are not a termination
limit. Creation is idempotent and commits a `RUNNING` task for the target owner
before the shared executor starts. Notifications go to that owner.

Details use `TIMEZONE` and expose the persisted deadline, remaining duration,
actual cycles, terminal reason and qualifying flight. Contextual controls
pause, resume, modify price/interval/hours, extend, cancel or relaunch.
Modifications show old and proposed values; extensions, cancellation and
relaunch require confirmation. Cancellation and relaunch preserve the original
history and observations. Reserved `QUEUED` tasks are never started from the
dashboard. Reply to the specific input prompt; expired or unrendered buttons,
stale prompts, changed revisions and revoked accounts are rejected.

Successful administrator task mutations atomically add an `admin_audit` entry
with actor ID, target owner ID, action, task ID and timestamp. Relaunch entries
also identify the source task. Task revision history retains the corresponding
snapshots; audit fields do not contain flight details or credentials.

## Persistent monitoring

The existing text command and profile-based launch atomically capture a
`RUNNING` task before starting a controller. Telegram message identifiers
provide owner-scoped launch idempotency. The existing date-and-cabin search
orchestrator and VOLZ request format are reused.

`tasks.create_from_profile` requires an owner-scoped request key to prevent
duplicate creation. It captures the saved search payload, airline, planned
dates, resolved cabins, route classification and monitoring settings
independently of the source profile. Later profile edits, deletion or archiving
do not remove or change that snapshot. General search-snapshot edits are permitted
only while `CREATED` or `PAUSED`. The user interface edits only the price,
interval or departure-time range, and permits these control changes while
`CREATED`, `PAUSED` or `RUNNING`. Running edits and duration extensions fence
and restart the controller. Every edit requires the current revision, and every
change and transition retains a
historical snapshot. Task IDs and ownership are immutable.
An authenticated actor and explicit owner are required; administrator calls
must use the administrator allowlist. Creation, edits and recovery preparation
recheck authorization, date and cabin rules, `max_days`, `max_attempts`, and
`min_interval`.

The lifecycle states and allowed transitions are:

| State | Allowed next states |
|---|---|
| `CREATED` | `QUEUED`, `RUNNING`, `PAUSED`, `CANCELLED`, `FAILED`, `EXPIRED` |
| `QUEUED` | `RUNNING`, `PAUSED`, `CANCELLED`, `FAILED`, `EXPIRED` |
| `RUNNING` | `PAUSED`, `COMPLETED`, `CANCELLED`, `FAILED`, `EXPIRED` |
| `PAUSED` | `QUEUED`, `RUNNING`, `CANCELLED`, `FAILED`, `EXPIRED` |
| `FOUND`, `COMPLETED`, `CANCELLED`, `FAILED`, `EXPIRED` | None |

`FOUND` is recorded atomically with a qualifying DZD-priced flight rather than
through a bare transition. Monitoring-duration expiry and departure-date
expiration both use `EXPIRED` with distinct reasons; revocation and invalid
criteria are recorded separately. Terminal
transitions require a reason. An explicit
backend relaunch normally creates a new `CREATED` task linked to the terminal
task. A confirmed Telegram relaunch atomically creates it as `RUNNING` and starts
its controller after current permissions and criteria are revalidated.
`QUEUED` is stored for future integration only.

Monitoring ends at its persisted UTC deadline, not when the legacy theoretical
attempt number is reached. The deadline is set to the first actual search
request's start time plus the requested duration; waiting before that first
request does not consume the duration. Before each date/cabin request and each
VOLZ pagination request, the executor checks the current deadline and ownership.
A result received after expiry is not committed. The first-start transaction is
committed immediately before the request; a crash in the small gap before the
external call can start the clock without a request reaching VOLZ.

The existing user `max_attempts` permission is a theoretical scheduling
allowance: `ceil(duration_seconds / interval_seconds)` must not exceed it, and
the interval must meet `min_interval`. For example, 48 hours at 60 seconds
requires an allowance of at least 2880; existing permissions are not expanded.
Actual completed cycles can exceed that theoretical allowance and remain
available for diagnostics and history.

An attempt is one date-and-cabin cycle. `SUCCESS` requires complete successful
coverage; `PARTIAL`, `FAILED`, and `INTERRUPTED` retain technical detail, and
`FOUND` can stop early on a qualifying flight. Interrupted attempts are kept in
history but do not increment the completed-attempt count. Attempt IDs are
unique per task, preventing duplicate completion. Each attempt references the
exact task revision used for its cycle, so later edits do not obscure its
criteria. Observations retain each combination's lowest supplied price per
currency and optional flight data; different currencies are not compared as
DZD. Temporary VOLZ failures and skipped dates are not treated as confirmed
empty results.

On startup, only explicitly `RUNNING` tasks are recovered; `CREATED`, `QUEUED`,
`PAUSED` and terminal tasks do not start automatically. Recovery rechecks
authorization, dates, cabins and permissions, issues a new process-local
execution proof, preserves completed attempts, and respects the persisted UTC
deadline. Missed intervals do not generate catch-up bursts. A backend
pause or cancellation fences an in-flight attempt; an explicit resume continues
from persisted progression without moving the deadline. Paused time counts
toward the original duration; a paused task whose deadline passes becomes
`EXPIRED` and cannot be resumed or extended. The revision-checked backend
`tasks.extend` operation adds authorized duration to an unexpired task and
moves an existing deadline by the same amount. Interval or other criteria edits
do not move that deadline, and interval changes recheck the theoretical
allowance. There is no queue scheduler, global quota enforcement or priority
arbitration in this phase.
The controller also periodically reconciles running intent and pending
notifications, without starting reserved queued tasks.

### User task controls

Open **Mes tâches** from `/start`, or send `/taches`. The paginated active,
paused and historical lists show only the authenticated user's tasks. Details
show the captured profile reference and flight criteria, current status,
authorized and remaining duration, actual first-request start, deadline, next
eligible time, price, departure hours, completed cycles and any terminal reason
or qualifying flight. Timestamps use `TIMEZONE`. Before the first request the
countdown is explicitly unstarted; the actual cycle count is informational and
never terminates monitoring.

Pause stops further requests without moving the deadline. Resume rechecks
authorization, dates, cabins and permissions and cannot revive an expired task.
Price, interval and departure hours can be edited independently without changing
the source profile or deadline. Interval changes still enforce the theoretical
allowance and minimum interval. To enter an edit, reply to the bot's specific
prompt; old prompt replies and old buttons cannot operate on a newer screen.

**Prolonger** accepts an additional `DD:HH:MM:SS` duration and previews the
remaining time and old and proposed deadlines. Confirmation rechecks current
permissions and the task revision. Cancellation and historical relaunch also
require explicit confirmation. Relaunch keeps the original history, creates a
linked task with zero completed cycles and starts a fresh duration only at its
first real request. If the task, authorization or permissions change during a
dialog, reopen or refresh the task. Repeated confirmations cannot apply twice.
Screen sessions are in memory and expire with the normal conversation timeout;
persistent tasks and their history survive bot restarts.

Each active controller holds a renewable SQLite lease. Its token, task revision,
authorization and in-flight attempt identity are checked again before results
are committed. Interrupted cycles are recorded without incrementing completed
attempts, and an uncertain cycle waits at least its configured interval before
retry. SQLite transactions are not held open across VOLZ or Telegram requests.
No asyncio objects or process-local execution proofs are persisted.
Database connection cleanup rolls back pending work and finalizes retained
SQLite cursors on the connection's worker thread before closing the file handle.
Transient storage errors receive three bounded retries (after 5, 30 and 120
seconds). If storage remains unavailable after those retries, running intent
is retained for startup recovery; restore the database and restart the bot.
Integrity failures are marked `FAILED` when the database can commit that state.

Qualifying details and terminal state are committed together with a notification
outbox before Telegram delivery. Failed deliveries remain pending and are
retried; pending notifications are also discovered on restart without rerunning
completed searches. A crash or timeout after VOLZ received a request can require
that request to be repeated. Likewise, Telegram may accept a message before an
acknowledgement is recorded, so retries can duplicate delivery. Neither
external HTTP execution nor Telegram delivery is exactly once.

## Startup and operations

Double-click `run.bat`, or run `.venv\Scripts\python.exe -m backend.main` from the project directory. The script locates its own directory, checks for the virtual environment and `.env`, and keeps startup errors visible. Do not run multiple instances against the same Telegram bot token.

Logs are written to the console and rotating files in `backend/logs/`; set `LOG_LEVEL` to DEBUG, INFO, WARNING, ERROR, or CRITICAL. Backups and databases should be protected from unauthorized access. The old hardcoded token appeared in Git history: revoke it through BotFather and configure a replacement. Removing it from the current files does not remove it from history.

## Validation

Run `.venv\Scripts\python.exe tests\offline_runner.py`. The runner blocks
external DNS/socket connections and SQLite files outside the system temporary
directory, including in spawned Python processes; tests use isolated temporary
databases and mocked services. The runner disables deployment `.env` loading
and removes inherited bot tokens, administrator IDs and database paths.
An optional test filename pattern may be passed as an argument.
The integrated Phase 05 requirements and test evidence are documented in
`PHASE_05_ACCEPTANCE.md`; the original Phase 05-A, 05-B and 05-B2
acceptance reference is preserved in `PHASE_05_SPECIFICATIONS.md`.
