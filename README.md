# WorkTap

A hyperlocal marketplace for temporary work. Local businesses post short-term jobs, and nearby workers apply.

`Python` `Flask` `SQLAlchemy` `SQLite` · Aug 2026 – Present

- 💸 Workers are **paid directly through UPI** (30% advance, 70% on completion), so WorkTap never holds money.
- 📍 Workers find jobs near them, and businesses post urgent on-site shifts or multi-day / remote tasks.
- 🔑 Workers check in on site with a **one-time code**. The app also includes phone verification, login protection, ratings and dispute handling.

## Quick start (Windows PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env      # optional: fill in SECRET_KEY, NOMINATIM_CONTACT
python app.py               # http://127.0.0.1:5000
```

Run the verification suite (uses an in-memory database, never touches your data):

```powershell
python verify_build.py
```

## Phone verification and password reset

Every account verifies a mobile number with a 6-digit SMS code before it can hire or work;
accounts created before this feature are asked to add one at their next login. People can
log in with their email or verified phone, and reset a forgotten password with a code sent
to their verified phone (and email, when SMTP is configured).

- **Local development:** no SMS account is needed. Codes are printed in the server terminal
  as `[console SMS] ...`; with `FLASK_DEBUG=1` they are also shown on the page.
- **Production:** set `SMS_BACKEND=twilio` or `SMS_BACKEND=msg91` (India, needs a
  DLT-approved OTP template) plus its keys, and optionally `EMAIL_BACKEND=smtp`.
  See `.env.example`.
- Codes expire after 10 minutes, allow 5 wrong tries, can be resent once a minute (5 per
  hour), and are stored only as keyed hashes. A password reset signs out every other session.

## Notifications

Every alert appears in the in-app inbox (bell icon). Users choose extra channels at
**Alert settings** (`/account/notifications`): SMS (on by default), WhatsApp, and email
(only after the address is verified with a code).

| Event | Who is told |
|---|---|
| New application / withdrawal | Owner |
| Accepted (with time, place and advance amount) / not selected | Worker |
| Shift reminder 2 hours before start (09:00 for flexible tasks) | Hired worker |
| Worker checked in / finished | Owner |
| Job cancelled | Pending and hired workers |
| Job completed (remaining payment due, review link) | Hired workers |
| UPI payment marked sent / confirmed | Worker / owner |
| ID verified or rejected | Worker |

Delivery is retried 3 times with backoff. Reminders and retries run in a background
thread of the web process every minute. For production, set `NOTIFY_DELIVERY=queue` and
`NOTIFY_SCHEDULER=off`, and run a separate worker so requests never wait on providers:

```powershell
flask --app app notify-worker          # loops every minute
flask --app app notify-worker --once   # single pass, for cron / Task Scheduler
```

India note: commercial SMS needs DLT-registered templates, and WhatsApp business messages
outside a 24-hour customer window need Meta-approved templates. Register these with your
provider before launch.

## Attendance, no-shows and disputes

A job can only be completed once every hired worker's attendance is settled, one of three ways:

1. **OTP**: the worker enters the Start and End codes the owner gives them on site.
2. **Owner confirms**: "Confirm attended" (available once the shift has started), for when codes weren't used.
3. **No-show**: "Mark no-show" (from 30 minutes after the start time, only if the worker never checked in).
   The unsent advance is cancelled, the slot reopens as URGENT if it's still the work day, the worker's
   Show-Up score drops, and they're told how to dispute it.

Remaining (70%) payments are created only for workers who attended.

Either side can **Report a problem** on a hire, up to 14 days after the work date (worker reasons include
"marked no-show but I worked", unpaid, unsafe workplace, misrepresented job; owner reasons include work not
done, misconduct, payment disagreements). The other person and all admins are notified. Admins resolve
disputes at `/admin/disputes` with a written note both sides see. Upholding a contested no-show restores
attendance and creates the advance and remaining payment records.

## Pay types and field requirements

Owners choose how a job pays: **fixed** per shift/task, **per hour** (optionally 1.5× or 2× beyond the
expected hours), **per day**, or **per piece** (they name the unit: delivery, page, client…). For rate-based
jobs the form shows a live per-person estimate; the 30% advance is taken from that estimate.

When completing a job, the owner enters the actual hours/units each attended worker did and an optional
tip. The remaining payment is `max(0, earned − advance) + tip`, and the worker's notification shows the
breakdown. A plain POST to `/jobs/<id>/complete` settles at the estimate with no tip.

Each category (see `fields.py`) has a suggested pay type, extra details the owner fills in (subject and class
for tutoring, vehicle for delivery, care setting for healthcare…) and licences to pre-tick. Workers upload
licences and certificates at `/account/credentials`; admins approve or reject them at `/admin/credentials`
(rejected files are deleted). A worker can apply once the required documents are uploaded; owners see
each applicant's documents as verified, in review or missing.

## Privacy (DPDP Act 2023)

- **Consent**: signup asks people to confirm they're 18+ and agree to the Terms (`/terms`) and Privacy
  Policy (`/privacy`), with a short notice of what's collected and why. The accepted version and time are
  stored. When `privacy.POLICY_VERSION` changes, everyone is asked to accept again before continuing.
- **Your data** (`/account/privacy`, linked in the footer): download a JSON export of everything stored, or
  delete the account (password plus typing DELETE). Deletion is blocked while hires, UPI payments or
  disputes are unfinished. Otherwise it erases name, contact details, profile, UPI ID, location,
  documents, review comments and alerts, and cancels open listings and applications. Completed jobs,
  payments and star ratings remain, attributed to "Deleted user".
- **Retention** (run hourly by the scheduler or `notify-worker`, or on demand with `flask --app app purge-expired-data`):
  ID and licence documents are deleted `ID_DOCUMENT_RETENTION_DAYS` (30) days after approval; rejected ones
  immediately. Expired codes go after a day, alerts after `NOTIFICATION_RETENTION_DAYS` (180), audit
  entries after `AUDIT_LOG_RETENTION_DAYS` (365).
- **Audit log** (`/admin/audit`): every admin view of an ID or licence document, approvals and rejections,
  dispute decisions, admin grants, data exports, deletions and retention purges, with time, actor and IP.
- Set `DATA_FIDUCIARY_NAME`, `GRIEVANCE_OFFICER_NAME`, `GRIEVANCE_EMAIL` and `GRIEVANCE_ADDRESS`. They
  appear in the policy. Have a lawyer review `templates/privacy.html` and `templates/terms.html` before launch.

## Admin access

Admins review worker ID documents at `/admin/verifications` and licences at `/admin/credentials`,
resolve disputes at `/admin/disputes`, and see the audit log at `/admin/audit`. Sign up normally, then grant
rights from the command line:

```powershell
flask --app app make-admin you@example.com
flask --app app make-admin you@example.com --revoke
```

## Configuration

| Variable | Purpose |
|---|---|
| `SECRET_KEY` | Signs session cookies. If unset, a random key is created in `instance/secret_key`. |
| `DATABASE_URL` | SQLAlchemy URL. Defaults to SQLite at `instance/tempwork.db`. |
| `NOMINATIM_CONTACT` | Contact email sent to OpenStreetMap's geocoder (required by its usage policy). |
| `SESSION_COOKIE_SECURE` | Secure-only cookies. Defaults to on when `FORCE_HTTPS=1`. |
| `FLASK_DEBUG` | `1` enables the debugger. Local development only. |
| `PORT` | Port for `python app.py` (default 5000) or `serve.py` (default 8000). |
| `APP_ENV` | `production` refuses to start without `SECRET_KEY` or with `FLASK_DEBUG`, and warns about SQLite, missing Redis or HTTPS. |
| `REDIS_URL` | Shares login/signup/geocode rate limits between processes and servers. Falls back to in-memory limits if Redis is down. |
| `FORCE_HTTPS` | Redirects HTTP to HTTPS (except `/healthz`), sends HSTS, and makes cookies Secure. |
| `TRUST_PROXY_HOPS` | Number of reverse proxies in front of the app (1 behind Caddy/nginx). Needed for real client IPs and https detection. Keep 0 when exposed directly. |
| `AUTO_MIGRATE` | Apply pending migrations at startup. Default on for SQLite, off for PostgreSQL. |
| `BACKUP_DIR`, `BACKUP_KEEP` | Where `backup-db` writes and how many backups it keeps (default `instance/backups`, 14). |

## Database and migrations

The schema lives in Alembic migrations under `migrations/` (Flask-Migrate).

```powershell
flask --app app db upgrade                     # apply migrations (run on every deploy)
flask --app app db migrate -m "add X column"   # after changing models.py; review the file it writes
flask --app app db check                       # fails if models and migrations differ
```

Local SQLite databases are upgraded automatically at startup. A SQLite database created before
migrations existed is patched in place once and stamped as current. PostgreSQL URLs
(`postgres://…` or `postgresql://…`) use the psycopg 3 driver automatically.

Run every test suite against PostgreSQL and Redis (the database's tables are dropped, so its name
must contain "test"):

```powershell
$env:WORKTAP_TEST_DATABASE_URL = "postgresql://worktap:secret@localhost:5432/worktap_test"
$env:WORKTAP_TEST_REDIS_URL = "redis://localhost:6379/0"
python verify_build.py
```

## Deploying

### Docker (recommended)

`docker-compose.yml` runs PostgreSQL 17, Redis, the app under gunicorn, a notification worker,
daily backups, and Caddy, which obtains and renews Let's Encrypt HTTPS certificates. On a server
whose DNS name points at it:

```powershell
copy .env.production.example .env.production   # set DOMAIN, SECRET_KEY, POSTGRES_PASSWORD, providers
docker compose --env-file .env.production up -d --build
docker compose --env-file .env.production exec web flask --app app make-admin you@example.com
```

The `web` container runs `flask db upgrade` before starting, so deploying a new version is
`git pull` followed by the same `up -d --build`. Health check: `https://DOMAIN/healthz`.

### Without Docker

- Windows: `python serve.py` (Waitress, `HOST`/`PORT`); Linux: `gunicorn -w 3 -b 127.0.0.1:8000 wsgi:app`.
- Put it behind a reverse proxy that terminates HTTPS, and set `TRUST_PROXY_HOPS=1`, `FORCE_HTTPS=1`,
  `APP_ENV=production`, `SECRET_KEY`, `DATABASE_URL` (PostgreSQL) and `REDIS_URL`.
- Run `flask --app app db upgrade` before starting each new version.
- With several web processes, set `NOTIFY_SCHEDULER=off` and run one `flask --app app notify-worker`.
- Never use `python app.py` (Flask's development server) for real users.

## Backups

```powershell
flask --app app backup-db                 # database + uploaded documents, keeps the newest 14
flask --app app backup-db --keep 30 --dest D:\worktap-backups
```

SQLite is copied online and gzipped. PostgreSQL uses `pg_dump --format=custom`, which needs the
PostgreSQL client tools (set `PG_DUMP` if they aren't on PATH). Uploaded ID documents and licences
are archived as `.tar.gz`. With Docker the `backup` service does this every
`BACKUP_INTERVAL_SECONDS` (daily) into the `backups` volume. For an extra backup, run
`docker compose --env-file .env.production exec backup flask --app app backup-db`.
Without Docker, schedule the command with Windows Task Scheduler or cron.

Restoring:

```powershell
# PostgreSQL (pg_restore must be the same major version as pg_dump or newer)
pg_restore --clean --if-exists --no-owner -d "postgresql://user:pass@host/worktap" worktap-db-YYYYMMDD-HHMMSS.dump
# SQLite: stop the app, then decompress over instance\tempwork.db
```

Backups contain personal data and government IDs. Copy them off the server to encrypted
storage, and test a restore regularly.

See `PROJECT_REPORT.md` for the architecture and `IMPROVEMENT_ROADMAP.md` for what comes next.
