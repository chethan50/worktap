# WorkTap

A marketplace for part-time and temporary work. Businesses post urgent on-site shifts or
multi-day / remote tasks; workers find nearby jobs, check in with one-time codes, and get
paid directly over UPI. WorkTap never holds money.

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

## Admin access

Admins review worker ID documents at `/admin/verifications`. Sign up normally, then grant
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
| `SESSION_COOKIE_SECURE` | Set to `1` when serving over HTTPS. |
| `FLASK_DEBUG` | `1` enables the debugger. Local development only. |
| `PORT` | Port for `python app.py` (default 5000). |

## Production notes

- Serve with a WSGI server (e.g. `waitress-serve --port 8000 app:app` on Windows, gunicorn on Linux) behind HTTPS.
- Login, signup and geocoding rate limits are in-process; with several worker processes use
  Flask-Limiter backed by Redis.
- Schema changes are applied by a small SQLite-only startup routine. Adopt Flask-Migrate
  (Alembic) before moving to PostgreSQL.

See `PROJECT_REPORT.md` for the architecture and `IMPROVEMENT_ROADMAP.md` for what comes next.
