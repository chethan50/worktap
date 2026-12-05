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
