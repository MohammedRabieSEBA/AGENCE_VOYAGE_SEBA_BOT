# VOLZ Bot — Phase 03-C

> The administrator bot supports access requests and user administration.
> The web interface and persistent monitoring engine remain unimplemented.

Telegram flight availability searches and in-memory price monitoring using the existing VOLZ availability API. The user bot enforces persistent account status. A separate administrator bot processes access requests. The web interface and persistent monitoring are not implemented.

## Architecture

- `backend/main.py`: shared bot lifecycle and logging.
- `backend/bots/user_bot/bot.py`: Telegram workflows and monitoring tasks.
- `backend/bots/user_bot/access.py`: centralized access control and in-process revocation.
- `backend/services/users.py`: user records and atomic status changes.
- `backend/bots/admin_bot/`: private administrator interface and request delivery.
- `backend/services/volz_api.py`: VOLZ pagination, filtering, and formatting.
- `backend/services/airports.py`: domestic registry, classification, and TXT interchange.
- `backend/services/cabins.py`: domestic and international cabin configuration.
- `backend/services/cabin_search.py`: cabin selection resolution and sequential search orchestration.
- `backend/services/dates.py` and `backend/services/date_search.py`: timezone-aware
  departure validation and permission-checked date-and-cabin execution.
- `backend/database/db_manager.py`: SQLite access and versioned schema migration.
- `bot_telegram.py`: compatible startup entry point.

Monitoring tasks run only while the bot process is running. Telegram conversational state times out after 180 seconds by default. Search pagination is limited to the existing maximum of ten pages.

## Installation on Windows

Python 3.11 or newer is recommended. From the project directory:

```bat
py -3.11 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
copy .env.example .env
```

Edit `.env` privately and set `USER_BOT_TOKEN` and `ADMIN_BOT_TOKEN` to distinct bot tokens. Set `ADMIN_TELEGRAM_IDS` to comma-separated numeric Telegram user IDs. Only these IDs can use the administrator bot, in private chats. Never share or commit `.env`. If administrator configuration is missing, the user bot remains fail-closed and logs a warning. `DATABASE_PATH` is relative to the project root unless absolute. `VOLZ_HTTP_TIMEOUT_SECONDS` controls the total timeout for each HTTP request; `SESSION_TIMEOUT_SECONDS` controls conversation inactivity. Host, port, and timezone settings do not start services.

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
cabins. The captured duration and cabins stay fixed for that execution, while
expired departure dates are skipped before each request. A qualifying offer
stops the cycle immediately; monitoring stops when all dates expire. Monitoring
remains in memory. Persistent task management and automatic profile archiving
are not implemented.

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

Suspension and banning immediately cancel in-memory user operations through the
shared event loop. Reactivation does not restart monitoring. Search and editing
sessions expire after the configured inactivity timeout. Permissions and priority
are stored but task quotas, multi-day searching, and scheduling are not enforced
in this phase. Flight-profile administration is not implemented.

Administrator status changes use `users.change_status` on the same
event loop as the user bot to cancel active operations and clear sessions immediately.
Direct database status edits do not invoke this in-process cancellation hook.
Reactivation does not restart monitoring. Only private chats are supported.

## Startup and operations

Double-click `run.bat`, or run `.venv\Scripts\python.exe -m backend.main` from the project directory. The script locates its own directory, checks for the virtual environment and `.env`, and keeps startup errors visible. Do not run multiple instances against the same Telegram bot token.

Logs are written to the console and rotating files in `backend/logs/`; set `LOG_LEVEL` to DEBUG, INFO, WARNING, ERROR, or CRITICAL. Backups and databases should be protected from unauthorized access. The old hardcoded token appeared in Git history: revoke it through BotFather and configure a replacement. Removing it from the current files does not remove it from history.

## Validation

Run `.venv\Scripts\python.exe -m unittest discover -s tests -v`. Tests use temporary databases and mocked HTTP; they do not contact VOLZ or Telegram.
