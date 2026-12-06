"""Routes and application setup for the WorkTap marketplace."""

import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.request
import uuid
from collections import OrderedDict, defaultdict, deque
from math import asin, cos, radians, sin, sqrt
from datetime import date, datetime, timedelta
from functools import wraps
from urllib.parse import quote

import click
from dotenv import load_dotenv
from flask import Flask, abort, flash, jsonify, redirect, render_template, request, send_from_directory, session, url_for
from flask_migrate import Migrate
import flask_migrate
from flask_wtf.csrf import CSRFProtect
import segno
from sqlalchemy import text, update
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.utils import secure_filename

import alerts
import backup
import fields
import notifications
import privacy
import ratelimit
from ratelimit import SlidingWindowLimiter
from alerts import notify
from models import (
    Application, AuditLog, Dispute, Job, Notification, OwnerProfile, Payment, Review, User, VerificationCode, WorkerCredential,
    WorkerProfile, db, utc_now,
)

load_dotenv()


def env_flag(name, default=False):
    """True when an environment variable is set to 1/true/yes/on."""
    value = os.environ.get(name, "").strip().lower()
    return value in ("1", "true", "yes", "on") if value else default


app = Flask(__name__, instance_relative_config=True)
os.makedirs(app.instance_path, exist_ok=True)


def load_secret_key():
    """Use SECRET_KEY from the environment, else a random key persisted in instance/.

    There is deliberately no hard-coded fallback: a guessable key would let
    anyone forge session cookies and log in as any user.
    """
    key = os.environ.get("SECRET_KEY", "").strip()
    if key:
        return key
    key_path = os.path.join(app.instance_path, "secret_key")
    if os.path.exists(key_path):
        with open(key_path, encoding="utf-8") as key_file:
            stored = key_file.read().strip()
        if stored:
            return stored
    key = secrets.token_hex(32)
    with open(key_path, "w", encoding="utf-8") as key_file:
        key_file.write(key)
    return key


app.config["SECRET_KEY"] = load_secret_key()
def database_url():
    """DATABASE_URL, normalised so postgres:// URLs use the psycopg 3 driver."""
    url = os.environ.get("DATABASE_URL", "").strip() or "sqlite:///tempwork.db"
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


app.config["SQLALCHEMY_DATABASE_URI"] = database_url()
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
if not app.config["SQLALCHEMY_DATABASE_URI"].startswith("sqlite"):
    # Drop dead pooled connections (e.g. after a database restart) instead of erroring.
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"pool_pre_ping": True, "pool_recycle": 1800}
app.config["UPLOAD_FOLDER"] = os.path.join(app.instance_path, "uploads")
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024  # 5 MB ID uploads
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
# HTTPS: FORCE_HTTPS redirects plain HTTP, sends HSTS and makes cookies Secure.
FORCE_HTTPS = env_flag("FORCE_HTTPS")
app.config["SESSION_COOKIE_SECURE"] = env_flag("SESSION_COOKIE_SECURE", default=FORCE_HTTPS)
app.config["PREFERRED_URL_SCHEME"] = "https" if FORCE_HTTPS else "http"
# Behind a reverse proxy (Caddy, nginx, a load balancer) trust this many hops of
# X-Forwarded-For/-Proto/-Host so client IPs (rate limits) and https detection work.
# Leave at 0 when the app is reached directly, or clients could spoof their IP.
TRUST_PROXY_HOPS = int(os.environ.get("TRUST_PROXY_HOPS", "0") or 0)
if TRUST_PROXY_HOPS:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=TRUST_PROXY_HOPS, x_proto=TRUST_PROXY_HOPS, x_host=TRUST_PROXY_HOPS)
APP_ENV = os.environ.get("APP_ENV", "development").strip().lower()
ALLOWED_ID_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp", "pdf"}

MIN_PASSWORD_LENGTH = 8
MAX_OTP_ATTEMPTS = 5
LOGIN_MAX_FAILURES = 5
LOGIN_WINDOW_SECONDS = 15 * 60
UPI_ID_PATTERN = re.compile(r"^[A-Za-z0-9._\-]{2,256}@[A-Za-z][A-Za-z0-9.\-]{1,63}$")
NOMINATIM_CONTACT = os.environ.get("NOMINATIM_CONTACT", "").strip()

# One-time codes sent by SMS/email for phone verification and password reset.
CODE_TTL = timedelta(minutes=10)
CODE_MAX_ATTEMPTS = 5
CODE_RESEND_COOLDOWN = timedelta(seconds=60)
CODE_MAX_SENDS_PER_HOUR = 5

# Part-time work spans every field, so categories cover blue-collar, white-collar,
# care, creative and student-friendly gigs. "Other" still accepts free text.
JOB_CATEGORIES = (
    "Hospitality", "Food & Kitchen", "Retail", "Sales & Marketing", "Customer Support",
    "Cleaning", "Home Services", "Construction & Labour", "Warehouse & Logistics",
    "Delivery", "Driving", "Security", "Event Staff", "Healthcare", "Elderly & Childcare",
    "Pet Care", "Beauty & Wellness", "Fitness & Sports", "Tutoring/Education",
    "Software/IT", "Hardware/Technical", "Design & Creative", "Photography & Video",
    "Writing & Translation", "Data Entry & Admin", "Accounting & Finance",
    "Agriculture", "Manufacturing", "Other",
)
NO_SHOW_GRACE = timedelta(minutes=30)
DISPUTE_WINDOW_DAYS = 14
DISPUTE_REASONS = {
    "worker": (
        ("no_show_contested", "I was marked a no-show but I turned up and worked"),
        ("payment_not_received", "I haven't received a payment I'm owed"),
        ("unsafe_workplace", "Unsafe, abusive or harassing workplace"),
        ("job_misrepresented", "The job was different from the listing"),
        ("other", "Something else"),
    ),
    "owner": (
        ("work_not_done", "The work wasn't done, or was done badly"),
        ("misconduct", "Misconduct, theft or harassment by the worker"),
        ("payment_dispute", "Disagreement about payment"),
        ("other", "Something else"),
    ),
}
DISPUTE_REASON_LABELS = {key: label for options in DISPUTE_REASONS.values() for key, label in options}
app.jinja_env.globals["dispute_reason_labels"] = DISPUTE_REASON_LABELS
app.jinja_env.globals.update(
    pay_types=fields.PAY_TYPES,
    credential_types=fields.CREDENTIAL_TYPES,
    field_profiles=fields.FIELD_PROFILES,
    credential_label=fields.credential_label,
    job_detail_items=fields.detail_items,
    job_required_credentials=fields.required_credentials,
    unit_label=fields.unit_label,
    format_units=fields.format_units,
)
DURATION_PRESETS = ("1 hour", "Half day", "1 day", "2 days", "1 week", "2 weeks", "1 month")
JOBS_PAGE_SIZE = 20
JOBS_MAX_LIMIT = 500


# Shared through Redis when REDIS_URL is set (needed with several workers/servers).
login_limiter = SlidingWindowLimiter("login", LOGIN_MAX_FAILURES, LOGIN_WINDOW_SECONDS)
login_ip_limiter = SlidingWindowLimiter("login_ip", LOGIN_MAX_FAILURES * 4, LOGIN_WINDOW_SECONDS)
signup_limiter = SlidingWindowLimiter("signup", 10, 60 * 60)
forgot_limiter = SlidingWindowLimiter("forgot", 10, 60 * 60)
geocode_limiter = SlidingWindowLimiter("geocode", 1, 1.0)  # Nominatim policy: max 1 request/second
_geocode_cache = OrderedDict()
_geocode_cache_lock = threading.Lock()
GEOCODE_CACHE_SIZE = 500

db.init_app(app)
migrate = Migrate(app, db, directory=os.path.join(os.path.dirname(os.path.abspath(__file__)), "migrations"),
                  render_as_batch=True, compare_type=True)
csrf = CSRFProtect(app)
os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)

def running_db_cli():
    """True inside `flask db ...`, where Alembic itself manages the schema."""
    # `flask db ...` or `python -m flask db ...` (argv[0] is then .../flask/__main__.py)
    launcher = sys.argv[0].replace("\\", "/").lower().split("/")
    return any(part.startswith("flask") for part in launcher[-2:]) and "db" in sys.argv[1:]


def schema_revisions():
    """(current, head) Alembic revisions of the connected database."""
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(migrate.get_config())
    with db.engine.connect() as connection:
        current = MigrationContext.configure(connection).get_current_revision()
    return current, script.get_current_head()


def prepare_database():
    """Make sure the schema is in place when the app starts.

    Schema changes are Alembic migrations (`migrations/`). On deploy run
    `flask --app app db upgrade` (the Docker entrypoint does).

    - AUTO_MIGRATE (default on for SQLite, off otherwise) applies pending
      migrations at startup.
    - A SQLite database created before migrations existed is created/patched
      in place and stamped as up to date.
    - In-memory test databases just get create_all().
    """
    if running_db_cli():
        return
    is_sqlite = db.engine.dialect.name == "sqlite"
    if ":memory:" in app.config["SQLALCHEMY_DATABASE_URI"]:
        db.create_all()
        return
    current, head = schema_revisions()
    if current is None and is_sqlite:
        from sqlalchemy import inspect

        if set(inspect(db.engine).get_table_names()) - {"alembic_version"}:
            # A pre-migrations database: bring it to the 0001 shape, then migrate forward.
            tables = [table for table in db.metadata.sorted_tables if table.name in TABLES_AT_0001]
            db.metadata.create_all(db.engine, tables=tables)
            patch_legacy_sqlite()
            flask_migrate.stamp(revision="0001")
        flask_migrate.upgrade()
    elif current != head:
        if env_flag("AUTO_MIGRATE", default=is_sqlite):
            flask_migrate.upgrade()
        else:
            app.logger.warning("Database schema is at %s but the code expects %s: run `flask --app app db upgrade`.",
                               current or "nothing", head)


# Tables in migration 0001, the schema pre-migration SQLite databases are patched up to.
TABLES_AT_0001 = {
    "users", "owner_profiles", "worker_profiles", "jobs", "applications", "payments", "reviews",
    "verification_codes", "notifications", "notification_deliveries", "disputes", "worker_credentials",
}


def patch_legacy_sqlite():
    """Add columns that older local SQLite databases are missing.

    Kept for databases created before migrations existed: it brings them to the
    0001 schema. Never add columns here; new schema changes are migrations
    (`flask --app app db migrate -m "..."`).
    """
    required_columns = {
        "users": {
            "is_admin": "BOOLEAN NOT NULL DEFAULT 0",
            "phone": "VARCHAR(20)",
            "phone_verified": "BOOLEAN NOT NULL DEFAULT 0",
            "email_verified": "BOOLEAN NOT NULL DEFAULT 0",
            "session_version": "INTEGER NOT NULL DEFAULT 0",
            "notify_sms": "BOOLEAN NOT NULL DEFAULT 1",
            "notify_whatsapp": "BOOLEAN NOT NULL DEFAULT 0",
            "notify_email": "BOOLEAN NOT NULL DEFAULT 1",
        },
        "owner_profiles": {
            "upi_id": "VARCHAR(100)",
            "saved_address": "VARCHAR(255)",
            "saved_latitude": "FLOAT",
            "saved_longitude": "FLOAT",
        },
        "worker_profiles": {
            "latitude": "FLOAT",
            "longitude": "FLOAT",
            "upi_id": "VARCHAR(100)",
            "id_document_filename": "VARCHAR(255)",
            "verification_status": "VARCHAR(20) NOT NULL DEFAULT 'unverified'",
        },
        "jobs": {
            "latitude": "FLOAT",
            "longitude": "FLOAT",
            "duration": "VARCHAR(50) NOT NULL DEFAULT 'Not specified'",
            "job_mode": "VARCHAR(20) NOT NULL DEFAULT 'shift'",
            "is_urgent": "BOOLEAN NOT NULL DEFAULT 0",
            "is_remote": "BOOLEAN NOT NULL DEFAULT 0",
            "pay_type": "VARCHAR(20) NOT NULL DEFAULT 'fixed'",
            "pay_rate": "INTEGER",
            "pay_unit": "VARCHAR(30)",
            "estimated_units": "FLOAT",
            "overtime_multiplier": "FLOAT",
            "details": "TEXT",
            "required_credentials": "VARCHAR(255)",
        },
        "applications": {
            "pitch": "TEXT",
            "start_otp": "VARCHAR(4)",
            "end_otp": "VARCHAR(4)",
            "shift_stage": "VARCHAR(20) NOT NULL DEFAULT 'hired'",
            "otp_failed_attempts": "INTEGER NOT NULL DEFAULT 0",
            "reminder_sent_at": "DATETIME",
            "attendance_method": "VARCHAR(10)",
            "no_show_marked_at": "DATETIME",
            "actual_units": "FLOAT",
            "final_amount": "INTEGER",
            "tip_amount": "INTEGER NOT NULL DEFAULT 0",
        },
    }
    for table_name, new_columns in required_columns.items():
        columns = {row[1] for row in db.session.execute(text(f"PRAGMA table_info({table_name})"))}
        for column_name, column_type in new_columns.items():
            if column_name not in columns:
                db.session.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}"))
    # SQLite can't add a UNIQUE column in place, so enforce it with an index.
    db.session.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_phone ON users (phone)"))
    db.session.commit()


def check_production_settings():
    """Refuse unsafe settings when APP_ENV=production; warn about weak ones."""
    if APP_ENV != "production":
        return
    problems = []
    if not os.environ.get("SECRET_KEY", "").strip():
        problems.append("SECRET_KEY must be set (a key stored in instance/ is lost when a container is replaced)")
    if env_flag("FLASK_DEBUG"):
        problems.append("FLASK_DEBUG must be off")
    if problems:
        raise RuntimeError("Unsafe production settings: " + "; ".join(problems))
    if app.config["SQLALCHEMY_DATABASE_URI"].startswith("sqlite"):
        app.logger.warning("APP_ENV=production with SQLite: use PostgreSQL (DATABASE_URL) for real users.")
    if not ratelimit.redis_url():
        app.logger.warning("REDIS_URL is not set: login rate limits are per process, not shared.")
    if not FORCE_HTTPS:
        app.logger.warning("FORCE_HTTPS is off: serve production traffic over HTTPS.")


check_production_settings()
with app.app_context():
    prepare_database()


@app.before_request
def redirect_to_https():
    if FORCE_HTTPS and not request.is_secure and request.path != "/healthz":
        return redirect(request.url.replace("http://", "https://", 1), code=301)
    return None


@app.after_request
def security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=(self)")
    if FORCE_HTTPS and request.is_secure:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


SCHEDULER_INTERVAL_SECONDS = 60
_scheduler_started = threading.Event()


PURGE_INTERVAL_SECONDS = 60 * 60
_last_purge = [0.0]


def run_periodic_purge():
    """Delete data past its retention period, at most once an hour per process."""
    if time.monotonic() - _last_purge[0] < PURGE_INTERVAL_SECONDS and _last_purge[0]:
        return None
    _last_purge[0] = time.monotonic()
    return privacy.purge_expired_data(app.config["UPLOAD_FOLDER"])


def _scheduler_loop():
    while True:
        try:
            with app.app_context():
                alerts.run_scheduled_work()
                run_periodic_purge()
        except Exception:  # never let the background thread die
            app.logger.exception("Notification scheduler tick failed")
        time.sleep(SCHEDULER_INTERVAL_SECONDS)


@app.before_request
def start_notification_scheduler():
    """Run reminders and delivery retries in a background thread of the web process.

    Disable with NOTIFY_SCHEDULER=off when a separate `flask notify-worker` runs.
    Several processes are safe: reminders and deliveries are claimed atomically.
    """
    if _scheduler_started.is_set() or app.testing:
        return
    if os.environ.get("NOTIFY_SCHEDULER", "thread").strip().lower() in ("off", "0", "false", "no"):
        _scheduler_started.set()
        return
    _scheduler_started.set()
    threading.Thread(target=_scheduler_loop, name="worktap-notifications", daemon=True).start()


@app.cli.command("notify-worker")
@click.option("--once", is_flag=True, help="Run a single pass and exit (for cron).")
def notify_worker_command(once):
    """Send queued notifications and shift reminders (loops every minute)."""
    while True:
        reminders, sent = alerts.run_scheduled_work()
        click.echo(f"reminders queued: {reminders}, deliveries sent: {sent}")
        purged = run_periodic_purge()
        if purged and any(purged.values()):
            click.echo(f"purged expired data: {purged}")
        if once:
            return
        time.sleep(SCHEDULER_INTERVAL_SECONDS)


@app.cli.command("backup-db")
@click.option("--dest", default=None, help="Folder for backups (default BACKUP_DIR or instance/backups).")
@click.option("--keep", default=None, type=int, help="How many backups to keep (default BACKUP_KEEP or 14).")
@click.option("--no-uploads", is_flag=True, help="Skip the uploaded documents archive.")
def backup_db_command(dest, keep, no_uploads):
    """Back up the database and uploaded documents, deleting old backups."""
    dest = dest or os.environ.get("BACKUP_DIR") or os.path.join(app.instance_path, "backups")
    keep = keep if keep is not None else int(os.environ.get("BACKUP_KEEP", "14"))
    try:
        # engine.url is absolute for SQLite (Flask-SQLAlchemy resolves it against instance/)
        created, removed = backup.run_backup(db.engine.url, app.config["UPLOAD_FOLDER"], dest,
                                             keep=keep, include_uploads=not no_uploads)
    except RuntimeError as error:
        raise click.ClickException(str(error)) from error
    for path in created:
        click.echo(f"wrote {path} ({os.path.getsize(path):,} bytes)")
    for name in removed:
        click.echo(f"removed old backup {name}")


@app.route("/healthz")
@csrf.exempt
def healthz():
    """Liveness/readiness check for load balancers and uptime monitors."""
    checks, healthy = {}, True
    try:
        db.session.execute(text("SELECT 1"))
        checks["database"] = "ok"
    except Exception:
        db.session.rollback()
        checks["database"], healthy = "unavailable", False
    if ratelimit.redis_url():
        try:
            client = ratelimit.get_redis()
            client.ping()
            checks["redis"] = "ok"
        except Exception:
            checks["redis"] = "unavailable"  # limits fall back to per-process; still serving
    else:
        checks["redis"] = "not configured"
    return jsonify(status="ok" if healthy else "unavailable", **checks), (200 if healthy else 503)


@app.cli.command("purge-expired-data")
def purge_expired_data_command():
    """Delete ID documents, codes, notifications and audit entries past retention."""
    counts = privacy.purge_expired_data(app.config["UPLOAD_FOLDER"])
    click.echo(", ".join(f"{kind}: {count}" for kind, count in counts.items()))


@app.cli.command("make-admin")
@click.argument("email")
@click.option("--revoke", is_flag=True, help="Remove admin rights instead of granting them.")
def make_admin_command(email, revoke):
    """Grant (or revoke) admin rights for an existing account."""
    user = User.query.filter_by(email=email.strip().lower()).first()
    if user is None:
        raise click.ClickException(f"No account found for {email}. Sign up first, then run this again.")
    user.is_admin = not revoke
    privacy.audit("admin_revoked" if revoke else "admin_granted", target_type="user", target_id=user.id,
                  detail="via command line")
    db.session.commit()
    click.echo(f"{user.email} is {'no longer' if revoke else 'now'} an admin.")


@app.template_filter("inr")
def format_inr(amount):
    """Format integer rupee amounts with thousands separators for display."""
    return f"{int(amount):,}"


@app.context_processor
def shared_template_data():
    """Make shared values available to every Jinja template."""
    user = db.session.get(User, session["user_id"]) if session.get("user_id") else None
    return {
        "job_categories": JOB_CATEGORIES,
        "job_filter_categories": ("All", *JOB_CATEGORIES),
        "duration_presets": DURATION_PRESETS,
        "is_admin": bool(user and user.is_admin),
        "max_otp_attempts": MAX_OTP_ATTEMPTS,
        "open_disputes_count": Dispute.query.filter_by(status="open").count() if user and user.is_admin else 0,
        "pending_credentials_count": WorkerCredential.query.filter_by(status="pending").count() if user and user.is_admin else 0,
        "logged_in_user": user,
        "unread_notifications": alerts.unread_count(user.id) if user else 0,
        "today": date.today(),
        "id_retention_days": privacy.ID_DOCUMENT_RETENTION.days,
    }


def average_rating(user_id):
    """Return a user's received-review average, or None until they have reviews."""
    return db.session.query(db.func.avg(Review.rating)).filter_by(reviewee_id=user_id).scalar()


def average_ratings(user_ids):
    """Return {user_id: average rating} for many users in one query."""
    user_ids = set(user_ids)
    if not user_ids:
        return {}
    rows = (
        db.session.query(Review.reviewee_id, db.func.avg(Review.rating))
        .filter(Review.reviewee_id.in_(user_ids))
        .group_by(Review.reviewee_id)
        .all()
    )
    return {user_id: rating for user_id, rating in rows}


def client_ip():
    """Best-effort client address for rate limiting."""
    return request.remote_addr or "unknown"


def is_valid_upi_id(upi_id):
    """Return True for a plausible UPI VPA such as name@okbank."""
    return bool(UPI_ID_PATTERN.match(upi_id))


def credential_statuses(user):
    """{credential_type: status} for a worker's usable credentials (expired ones excluded)."""
    today = date.today()
    return {
        credential.credential_type: credential.status
        for credential in WorkerCredential.query.filter_by(user_id=user.id).all()
        if credential.status in ("pending", "verified") and not (credential.expires_on and credential.expires_on < today)
    }


def missing_credentials(user, job):
    held = credential_statuses(user)
    return [key for key in fields.required_credentials(job) if key not in held]


def normalize_phone(raw):
    """Return an E.164 phone number, or None if it isn't a valid mobile number.

    Indian numbers may be typed as 9876543210, 09876543210, 919876543210 or
    +91 98765 43210. Other countries must include their + country code.
    """
    raw = (raw or "").strip()
    if not raw:
        return None
    has_plus = raw.startswith("+")
    digits = re.sub(r"[\s\-().]", "", raw.lstrip("+"))
    if not digits.isdigit():
        return None
    if has_plus:
        number = "+" + digits
    elif len(digits) == 10:
        number = "+91" + digits
    elif len(digits) == 11 and digits.startswith("0"):
        number = "+91" + digits[1:]
    elif len(digits) == 12 and digits.startswith("91"):
        number = "+" + digits
    else:
        return None
    if number.startswith("+91"):
        return number if re.fullmatch(r"\+91[6-9]\d{9}", number) else None
    return number if re.fullmatch(r"\+[1-9]\d{7,14}", number) else None


def mask_phone(phone):
    """Show only the last 4 digits, e.g. +91 ••••••3210."""
    if not phone:
        return ""
    prefix = "+91 " if phone.startswith("+91") else phone[:3] + " "
    return f"{prefix}••••••{phone[-4:]}"


def find_user_by_identifier(identifier):
    """Look an account up by email, or by a verified phone number."""
    identifier = (identifier or "").strip()
    if "@" in identifier:
        return User.query.filter_by(email=identifier.lower()).first()
    phone = normalize_phone(identifier)
    if phone:
        return User.query.filter_by(phone=phone, phone_verified=True).first()
    return None


def release_unverified_phone(phone, keep_user_id=None):
    """Free a number held by an unverified account, so a typo can't block its real owner."""
    holder = User.query.filter_by(phone=phone).first()
    if holder and holder.id != keep_user_id and not holder.phone_verified:
        holder.phone = None
        db.session.flush()
        return True
    return holder is None or holder.id == keep_user_id


class CodeThrottled(Exception):
    """Too many codes requested recently."""


def hash_code(code):
    """Keyed hash so stored codes can't be read back or brute-forced offline."""
    return hmac.new(app.config["SECRET_KEY"].encode(), code.encode(), hashlib.sha256).hexdigest()


def issue_code(user, purpose, destinations):
    """Create and send a 6-digit code. `destinations` is a list of (channel, address).

    Raises CodeThrottled when the resend cooldown or hourly cap is hit, and
    notifications.DeliveryError when no channel accepted the message.
    """
    now = utc_now()
    recent = (
        VerificationCode.query.filter(
            VerificationCode.user_id == user.id,
            VerificationCode.purpose == purpose,
            VerificationCode.created_at > now - timedelta(hours=1),
        )
        .order_by(VerificationCode.created_at.desc())
        .all()
    )
    if recent and now - recent[0].created_at < CODE_RESEND_COOLDOWN:
        wait = int((CODE_RESEND_COOLDOWN - (now - recent[0].created_at)).total_seconds()) + 1
        raise CodeThrottled(f"Please wait {wait} seconds before requesting another code.")
    if len(recent) >= CODE_MAX_SENDS_PER_HOUR:
        raise CodeThrottled("Too many codes requested. Please try again in an hour.")

    # Only the newest code is valid.
    VerificationCode.query.filter_by(user_id=user.id, purpose=purpose, consumed_at=None).update(
        {"consumed_at": now}, synchronize_session=False
    )
    code = f"{secrets.randbelow(10 ** 6):06d}"
    record = VerificationCode(
        user_id=user.id,
        purpose=purpose,
        channel=",".join(channel for channel, _ in destinations),
        destination=",".join(address for _, address in destinations),
        code_hash=hash_code(code),
        expires_at=now + CODE_TTL,
    )
    db.session.add(record)
    db.session.commit()

    action = {
        "verify_phone": "verify your phone",
        "verify_email": "verify your email",
    }.get(purpose, "reset your password")
    body = f"{code} is your WorkTap code to {action}. It expires in 10 minutes. Never share it with anyone."
    delivered = 0
    for channel, address in destinations:
        try:
            if channel == "sms":
                notifications.send_sms(address, body, otp=code)
            else:
                notifications.send_email(address, "Your WorkTap code", body)
            delivered += 1
        except (notifications.DeliveryError, KeyError) as error:
            app.logger.error("Could not send %s code via %s: %s", purpose, channel, error)
    if not delivered:
        record.consumed_at = utc_now()
        db.session.commit()
        raise notifications.DeliveryError("No channel accepted the message.")

    if notifications.sms_backend() == "console" and (app.debug or app.testing):
        flash(f"Development mode (no SMS provider configured): your code is {code}.")
    return code


def check_code(user, purpose, submitted):
    """Verify a submitted code. Returns (ok, message_if_not_ok); a success consumes it."""
    record = (
        VerificationCode.query.filter_by(user_id=user.id, purpose=purpose, consumed_at=None)
        .order_by(VerificationCode.created_at.desc())
        .first()
    )
    if record is None or record.expires_at < utc_now():
        return False, "That code is invalid or has expired. Request a new one."
    if record.attempts >= CODE_MAX_ATTEMPTS:
        return False, "Too many wrong codes. Request a new one."
    submitted = re.sub(r"\s", "", submitted or "")
    if not hmac.compare_digest(hash_code(submitted), record.code_hash):
        record.attempts += 1
        db.session.commit()
        remaining = CODE_MAX_ATTEMPTS - record.attempts
        if remaining <= 0:
            return False, "Too many wrong codes. Request a new one."
        return False, f"That code is incorrect. {remaining} attempt(s) left."
    record.consumed_at = utc_now()
    db.session.commit()
    return True, None


def start_login_session(user):
    session.pop("user_id", None)
    session["user_id"] = user.id
    session["sv"] = user.session_version


def generate_otp(exclude=None):
    """Generate a cryptographically random 4-digit OTP string."""
    while True:
        code = f"{secrets.randbelow(10000):04d}"
        if code != exclude:
            return code


def worker_reliability(worker_id):
    """Calculate a worker's completed/checked-in shift count and reliability badge."""
    accepted_apps = Application.query.filter_by(worker_id=worker_id, status="accepted").all()
    completed_shifts = sum(
        1 for application in accepted_apps if application.shift_stage in ("checked_in", "completed")
    )
    # Only no-shows the owner actually recorded count as missed, so a worker isn't
    # penalised while an owner hasn't settled attendance yet.
    missed_past = sum(1 for application in accepted_apps if application.shift_stage == "no_show")
    total_evaluated = completed_shifts + missed_past
    if total_evaluated == 0:
        return {
            "count": 0,
            "pct": None,
            "label": "New Talent",
            "is_new": True,
        }
    pct = round((completed_shifts / total_evaluated) * 100)
    unit = "Shift" if completed_shifts == 1 else "Shifts"
    if completed_shifts:
        label = f"✓ {completed_shifts} {unit} • {pct}% Show-Up"
    else:
        label = f"⚠ {missed_past} missed • 0% Show-Up"
    return {
        "count": completed_shifts,
        "pct": pct,
        "missed": missed_past,
        "label": label,
        "is_new": False,
    }


def advance_amount(job_pay):
    """Return the 30% advance portion for a job's per-worker pay."""
    return round(job_pay * 0.3)


def remaining_amount(job_pay):
    """Return the remaining 70% after the advance for a job's per-worker pay."""
    return job_pay - advance_amount(job_pay)


def build_upi_link(worker, amount, payment_type):
    """Build a UPI deep link where the worker is the payee (pa).

    The owner initiates the payment — the worker's UPI ID is the
    receiving address.  Returns None when the worker has no UPI ID.
    """
    profile = worker.worker_profile
    upi_id = profile.upi_id if profile and profile.upi_id else None
    if not upi_id:
        return None
    if not is_valid_upi_id(upi_id):
        return None
    payee = quote(upi_id, safe="@.-_")
    worker_name = quote(worker.name)
    note = quote(f"WorkTap {payment_type} payment")
    return f"upi://pay?pa={payee}&pn={worker_name}&am={int(amount)}&cu=INR&tn={note}"


def allowed_id_file(filename):
    """Return True when the uploaded ID filename has an allowed extension."""
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_ID_EXTENSIONS


def save_id_document(upload):
    """Save an uploaded ID document with a unique safe filename."""
    original = secure_filename(upload.filename)
    if not original or not allowed_id_file(original):
        raise ValueError("Upload a PNG, JPG, GIF, WEBP, or PDF file.")
    extension = original.rsplit(".", 1)[1].lower()
    filename = f"{uuid.uuid4().hex}.{extension}"
    upload.save(os.path.join(app.config["UPLOAD_FOLDER"], filename))
    return filename


def optional_coordinates(form):
    """Return optional latitude/longitude from a form, validating them together."""
    latitude = form.get("latitude", "").strip()
    longitude = form.get("longitude", "").strip()
    if not latitude and not longitude:
        return None, None
    try:
        latitude, longitude = float(latitude), float(longitude)
    except ValueError as error:
        raise ValueError("Location coordinates must be numbers.") from error
    if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
        raise ValueError("Location coordinates are outside the valid map range.")
    return latitude, longitude


def selected_duration(form):
    """Turn a preset or custom duration form choice into one readable string."""
    duration_choice = form.get("duration_choice", "").strip()
    if duration_choice in DURATION_PRESETS:
        return duration_choice
    if duration_choice != "Custom":
        raise ValueError("Choose a duration for this job.")
    custom_duration = form.get("custom_duration", "").strip()
    if not custom_duration:
        raise ValueError("Custom duration cannot be empty.")
    return custom_duration


def haversine_km(latitude_one, longitude_one, latitude_two, longitude_two):
    """Calculate straight-line Earth distance in kilometres between two points."""
    earth_radius_km = 6371
    latitude_change = radians(latitude_two - latitude_one)
    longitude_change = radians(longitude_two - longitude_one)
    calculation = sin(latitude_change / 2) ** 2 + cos(radians(latitude_one)) * cos(radians(latitude_two)) * sin(longitude_change / 2) ** 2
    return 2 * earth_radius_km * asin(sqrt(calculation))


def group_jobs_by_distance(worker_profile, open_jobs):
    """Sort open jobs by distance and split them into dashboard groups."""
    jobs_with_distance = []
    owner_ratings = average_ratings(job.owner_id for job in open_jobs)
    for job in open_jobs:
        distance = None
        if (
            not job.is_remote
            and worker_profile
            and worker_profile.latitude is not None
            and worker_profile.longitude is not None
            and job.latitude is not None
            and job.longitude is not None
        ):
            distance = haversine_km(
                worker_profile.latitude, worker_profile.longitude, job.latitude, job.longitude
            )
        jobs_with_distance.append(
            {"job": job, "distance": distance, "owner_rating": owner_ratings.get(job.owner_id)}
        )
    jobs_with_distance.sort(
        key=lambda item: (
            item["distance"] is None,
            item["distance"] or 0,
            not item["job"].is_urgent,
        )
    )
    nearby_jobs = [item for item in jobs_with_distance if item["distance"] is not None and item["distance"] < 5]
    within_fifteen_jobs = [
        item for item in jobs_with_distance if item["distance"] is not None and 5 <= item["distance"] < 15
    ]
    other_jobs = [item for item in jobs_with_distance if item["distance"] is None or item["distance"] >= 15]
    return nearby_jobs, within_fifteen_jobs, other_jobs, len(open_jobs)


def current_user():
    """Look up the logged-in User from the id stored in the session."""
    user_id = session.get("user_id")
    if not user_id:
        return None
    user = db.session.get(User, user_id)
    # A password reset bumps session_version, signing out every older session.
    if user is not None and (user.deleted_at is not None or session.get("sv", 0) != (user.session_version or 0)):
        session.pop("user_id", None)
        session.pop("sv", None)
        return None
    return user


def login_only(view):
    """Require a logged-in user, whether or not their phone is verified yet."""

    @wraps(view)
    def wrapped_view(*args, **kwargs):
        user = current_user()
        if user is None:
            session.pop("user_id", None)
            flash("Please log in to continue.")
            return redirect(url_for("login"))
        return view(*args, **kwargs)

    return wrapped_view


def login_required(view):
    """Require a logged-in user with a verified phone number."""

    @wraps(view)
    @login_only
    def wrapped_view(*args, **kwargs):
        user = current_user()
        if not user.phone_verified:
            if user.phone:
                return redirect(url_for("verify_phone"))
            flash("Add and verify your mobile number to keep using WorkTap.")
            return redirect(url_for("account_phone"))
        if privacy.needs_consent(user):
            return redirect(url_for("accept_policy", next=request.full_path.rstrip("?") if request.method == "GET" else None))
        return view(*args, **kwargs)

    return wrapped_view


def admin_required(view):
    """Restrict a route to accounts flagged as admins (see `flask make-admin`)."""

    @wraps(view)
    @login_required
    def wrapped_view(*args, **kwargs):
        user = current_user()
        if not user or not user.is_admin:
            flash("You do not have access to that page.")
            return redirect(url_for("choose_role"))
        return view(*args, **kwargs)

    return wrapped_view


def job_when(job):
    """Short human description of when a job happens, for alerts."""
    day = job.date_needed.strftime("%a %d %b")
    if job.start_time and job.start_time != "Flexible":
        return f"{day}, {job.start_time}–{job.end_time}"
    return f"from {day} (flexible hours)"


def payment_participants(payment):
    """Return owner and worker users tied to a payment record."""
    owner = payment.job.owner
    worker = payment.application.worker
    return owner, worker


def user_can_view_payment(payment, user):
    """Return True when the logged-in user is the job owner or accepted worker."""
    owner, worker = payment_participants(payment)
    return user.id in {owner.id, worker.id}


@app.route("/")
def home():
    """Show visitors an introduction, while logged-in users go to their tools."""
    if current_user():
        return redirect(url_for("choose_role"))
    return render_template("index.html")


@app.route("/signup", methods=["GET", "POST"])
def signup():
    """Create an account, then verify the mobile number with an SMS code."""
    if request.method != "POST":
        return render_template("signup.html", form={})

    form = {key: request.form.get(key, "").strip() for key in ("name", "email", "phone")}

    def fail(message):
        flash(message)
        return render_template("signup.html", form=form), 400

    if signup_limiter.is_blocked(client_ip()):
        return fail("Too many sign-up attempts from this network. Please try again later.")
    signup_limiter.hit(client_ip())

    name = form["name"]
    email = form["email"].lower()
    phone = normalize_phone(form["phone"])
    password = request.form.get("password", "")
    if not name or not email or not form["phone"] or not password:
        return fail("Please complete every field.")
    if len(name) > 120 or len(email) > 255 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return fail("Please enter your name and a valid email address.")
    if phone is None:
        return fail("Enter a valid mobile number, e.g. 98765 43210 or +91 98765 43210.")
    if len(password) < MIN_PASSWORD_LENGTH:
        return fail(f"Use a password of at least {MIN_PASSWORD_LENGTH} characters.")
    if request.form.get("consent") != "1":
        return fail(f"To create an account, confirm you are {privacy.MIN_AGE} or older and agree to the "
                    "Terms and Privacy Policy.")
    if User.query.filter_by(email=email).first() or not release_unverified_phone(phone):
        # Same wording for a taken email or phone, so the form does not confirm who has an account.
        db.session.rollback()
        return fail("We couldn't create an account with those details. If you already have one, please log in.")

    user = User(name=name, email=email, phone=phone)
    user.set_password(password)
    privacy.record_consent(user)
    db.session.add(user)
    db.session.commit()
    start_login_session(user)
    flash(f"Account created. We sent a 6-digit code to {mask_phone(phone)}.")
    try:
        issue_code(user, "verify_phone", [("sms", phone)])
    except (CodeThrottled, notifications.DeliveryError):
        flash("We couldn't send the code just now. Tap “Resend code” in a moment.")
    return redirect(url_for("verify_phone"))


@app.route("/login", methods=["GET", "POST"])
def login():
    """Authenticate by email or verified phone and save only the user's id in the session."""
    if request.method != "POST":
        return render_template("login.html")

    identifier = (request.form.get("identifier") or request.form.get("email") or "").strip()
    password = request.form.get("password", "")
    limiter_id = normalize_phone(identifier) or identifier.lower()
    account_key = f"{client_ip()}|{limiter_id}"
    if login_limiter.is_blocked(account_key) or login_ip_limiter.is_blocked(client_ip()):
        flash("Too many failed login attempts. Please wait 15 minutes and try again.")
        return redirect(url_for("login"))
    user = find_user_by_identifier(identifier)
    if user is None or not user.check_password(password):
        login_limiter.hit(account_key)
        login_ip_limiter.hit(client_ip())
        flash("Incorrect email/phone or password.")
        return redirect(url_for("login"))

    login_limiter.reset(account_key)
    start_login_session(user)
    flash(f"Welcome back, {user.name}!")
    return redirect(url_for("choose_role"))


@app.route("/logout", methods=["POST"])
def logout():
    """Remove the login id from the session to log the current user out."""
    session.pop("user_id", None)
    session.pop("sv", None)
    flash("You have been logged out.")
    return redirect(url_for("login"))


@app.route("/verify-phone", methods=["GET", "POST"])
@login_only
def verify_phone():
    """Enter the SMS code that proves the account owns its mobile number."""
    user = current_user()
    if user.phone_verified:
        return redirect(url_for("choose_role"))
    if not user.phone:
        return redirect(url_for("account_phone"))
    if request.method == "POST":
        ok, message = check_code(user, "verify_phone", request.form.get("code", ""))
        if ok:
            if not release_unverified_phone(user.phone, keep_user_id=user.id):
                flash("That number was just verified on another account. Please use a different number.")
                user.phone = None
                db.session.commit()
                return redirect(url_for("account_phone"))
            user.phone_verified = True
            db.session.commit()
            flash("Phone number verified. You're all set!")
            return redirect(url_for("choose_role"))
        flash(message)
        return redirect(url_for("verify_phone"))
    return render_template("verify_phone.html", masked_phone=mask_phone(user.phone))


@app.route("/verify-phone/resend", methods=["POST"])
@login_only
def resend_phone_code():
    user = current_user()
    if user.phone_verified or not user.phone:
        return redirect(url_for("verify_phone"))
    try:
        issue_code(user, "verify_phone", [("sms", user.phone)])
        flash(f"A new code was sent to {mask_phone(user.phone)}.")
    except CodeThrottled as error:
        flash(str(error))
    except notifications.DeliveryError:
        flash("We couldn't send the code right now. Please try again shortly.")
    return redirect(url_for("verify_phone"))


@app.route("/account/phone", methods=["GET", "POST"])
@login_only
def account_phone():
    """Add a mobile number, or change it (which needs re-verification)."""
    user = current_user()
    if request.method != "POST":
        return render_template("account_phone.html", user=user, masked_phone=mask_phone(user.phone))

    phone = normalize_phone(request.form.get("phone", ""))
    if phone is None:
        flash("Enter a valid mobile number, e.g. 98765 43210 or +91 98765 43210.")
        return redirect(url_for("account_phone"))
    if user.phone_verified and not user.check_password(request.form.get("password", "")):
        flash("Enter your current password to change a verified number.")
        return redirect(url_for("account_phone"))
    if phone == user.phone and user.phone_verified:
        flash("That is already your verified number.")
        return redirect(url_for("choose_role"))
    if not release_unverified_phone(phone, keep_user_id=user.id):
        db.session.rollback()
        flash("That number is already linked to another account.")
        return redirect(url_for("account_phone"))
    user.phone = phone
    user.phone_verified = False
    db.session.commit()
    try:
        issue_code(user, "verify_phone", [("sms", phone)])
        flash(f"We sent a 6-digit code to {mask_phone(phone)}.")
    except CodeThrottled as error:
        flash(str(error))
    except notifications.DeliveryError:
        flash("We couldn't send the code just now. Tap “Resend code” in a moment.")
    return redirect(url_for("verify_phone"))


def safe_internal_link(link):
    """Only follow app-relative links (blocks //evil.com and absolute URLs)."""
    if link and link.startswith("/") and not link.startswith("//") and "\\" not in link:
        return link
    return url_for("choose_role")


@app.route("/notifications")
@login_required
def notification_center():
    """List the latest alerts; viewing the page marks them as read."""
    user = current_user()
    items = (
        Notification.query.filter_by(user_id=user.id)
        .order_by(Notification.created_at.desc(), Notification.id.desc())
        .limit(50)
        .all()
    )
    unread_ids = {item.id for item in items if item.read_at is None}
    if unread_ids:
        Notification.query.filter(Notification.user_id == user.id, Notification.read_at.is_(None)).update(
            {"read_at": utc_now()}, synchronize_session=False
        )
        db.session.commit()
    return render_template("notifications.html", items=items, unread_ids=unread_ids, channels=alerts.user_channels(user))


@app.route("/notifications/<int:notification_id>/open")
@login_required
def open_notification(notification_id):
    notification = db.get_or_404(Notification, notification_id)
    if notification.user_id != current_user().id:
        abort(404)
    if notification.read_at is None:
        notification.read_at = utc_now()
        db.session.commit()
    return redirect(safe_internal_link(notification.link))


@app.route("/account/notifications", methods=["GET", "POST"])
@login_required
def notification_settings():
    """Choose which channels (SMS, WhatsApp, email) carry alerts."""
    user = current_user()
    if request.method == "POST":
        user.notify_sms = request.form.get("notify_sms") == "on"
        user.notify_whatsapp = request.form.get("notify_whatsapp") == "on"
        user.notify_email = request.form.get("notify_email") == "on"
        db.session.commit()
        flash("Notification preferences saved.")
        if user.notify_email and not user.email_verified:
            flash("Verify your email address to start receiving email alerts.")
        return redirect(url_for("notification_settings"))
    return render_template("notification_settings.html", user=user, masked_phone=mask_phone(user.phone))


@app.route("/account/email/send-code", methods=["POST"])
@login_required
def send_email_code():
    user = current_user()
    if user.email_verified:
        flash("Your email is already verified.")
        return redirect(url_for("notification_settings"))
    try:
        issue_code(user, "verify_email", [("email", user.email)])
        flash(f"We emailed a 6-digit code to {user.email}.")
    except CodeThrottled as error:
        flash(str(error))
    except notifications.DeliveryError:
        flash("We couldn't send the email right now. Please try again shortly.")
    return redirect(url_for("verify_email"))


@app.route("/account/email/verify", methods=["GET", "POST"])
@login_required
def verify_email():
    user = current_user()
    if user.email_verified:
        return redirect(url_for("notification_settings"))
    if request.method == "POST":
        ok, message = check_code(user, "verify_email", request.form.get("code", ""))
        if ok:
            user.email_verified = True
            db.session.commit()
            flash("Email verified. Email alerts are on.")
            return redirect(url_for("notification_settings"))
        flash(message)
        return redirect(url_for("verify_email"))
    return render_template("verify_email.html", user=user)


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    """Send a reset code to the account's verified phone (and email when configured)."""
    if request.method != "POST":
        return render_template("forgot_password.html")

    identifier = request.form.get("identifier", "").strip()
    if not identifier:
        flash("Enter the email or mobile number on your account.")
        return redirect(url_for("forgot_password"))
    if forgot_limiter.is_blocked(client_ip()):
        flash("Too many reset requests from this network. Please try again later.")
        return redirect(url_for("forgot_password"))
    forgot_limiter.hit(client_ip())

    session["reset_identifier"] = identifier
    user = find_user_by_identifier(identifier)
    if user is not None:
        destinations = []
        if user.phone and user.phone_verified:
            destinations.append(("sms", user.phone))
        if notifications.email_backend() == "console" or notifications.email_is_configured():
            destinations.append(("email", user.email))
        if destinations:
            try:
                issue_code(user, "reset_password", destinations)
            except (CodeThrottled, notifications.DeliveryError) as error:
                app.logger.info("Password reset code not sent for user %s: %s", user.id, error)
    # Identical response whether or not an account exists.
    flash("If an account matches, we've sent a 6-digit reset code to its verified phone or email.")
    return redirect(url_for("reset_password"))


@app.route("/reset-password", methods=["GET", "POST"])
def reset_password():
    """Set a new password using the reset code."""
    identifier = session.get("reset_identifier")
    if not identifier:
        return redirect(url_for("forgot_password"))
    if request.method != "POST":
        return render_template("reset_password.html", identifier=identifier)

    password = request.form.get("password", "")
    if len(password) < MIN_PASSWORD_LENGTH:
        flash(f"Use a password of at least {MIN_PASSWORD_LENGTH} characters.")
        return redirect(url_for("reset_password"))
    if password != request.form.get("confirm_password", ""):
        flash("The two passwords don't match.")
        return redirect(url_for("reset_password"))

    user = find_user_by_identifier(identifier)
    if user is None:
        flash("That code is invalid or has expired. Request a new one.")
        return redirect(url_for("reset_password"))
    ok, message = check_code(user, "reset_password", request.form.get("code", ""))
    if not ok:
        flash(message)
        return redirect(url_for("reset_password"))

    user.set_password(password)
    user.session_version = (user.session_version or 0) + 1  # sign out all other sessions
    db.session.commit()
    session.pop("reset_identifier", None)
    session.pop("user_id", None)
    session.pop("sv", None)
    login_limiter.reset_matching(f"|{user.email}")
    flash("Password updated. Please log in with your new password.")
    return redirect(url_for("login"))


@app.route("/choose-role")
@login_required
def choose_role():
    """Let an account choose a dashboard without permanently assigning a role."""
    return render_template("choose_role.html", user=current_user())


@app.route("/complete-profile/worker", methods=["GET", "POST"])
@login_required
def complete_worker_profile():
    """Create or update the optional worker profile for the logged-in account."""
    user = current_user()
    profile = user.worker_profile
    if request.method != "POST":
        return render_template("complete_worker_profile.html", profile=profile)

    bio = request.form.get("bio", "").strip()
    skills = request.form.get("skills", "").strip()
    availability = request.form.get("availability", "").strip()
    upi_id = request.form.get("upi_id", "").strip()
    if not bio or not skills or not availability:
        flash("Please complete every profile field.")
        return redirect(url_for("complete_worker_profile"))
    if upi_id and not is_valid_upi_id(upi_id):
        flash("Enter a valid UPI ID such as yourname@okbank.")
        return redirect(url_for("complete_worker_profile"))
    try:
        latitude, longitude = optional_coordinates(request.form)
    except ValueError as error:
        flash(str(error))
        return redirect(url_for("complete_worker_profile"))

    upload = request.files.get("id_document")
    if profile is None:
        profile = WorkerProfile(
            user_id=user.id,
            bio=bio,
            skills=skills,
            availability=availability,
            latitude=latitude,
            longitude=longitude,
            upi_id=upi_id or None,
        )
        db.session.add(profile)
    else:
        profile.bio, profile.skills, profile.availability = bio, skills, availability
        profile.latitude, profile.longitude = latitude, longitude
        profile.upi_id = upi_id or None

    if upload and upload.filename:
        try:
            profile.id_document_filename = save_id_document(upload)
            profile.verification_status = "pending"
            flash("ID document uploaded for review.")
        except ValueError as error:
            flash(str(error))
            return redirect(url_for("complete_worker_profile"))

    db.session.commit()
    flash("Worker profile saved.")
    return redirect(url_for("worker_dashboard"))


@app.route("/complete-profile/owner", methods=["GET", "POST"])
@login_required
def complete_owner_profile():
    """Create or update the business profile used when posting jobs."""
    user = current_user()
    profile = user.owner_profile
    if request.method != "POST":
        return render_template("complete_owner_profile.html", profile=profile)

    business_name = request.form.get("business_name", "").strip()
    business_type = request.form.get("business_type", "").strip()
    address = request.form.get("address", "").strip()
    if not business_name or not business_type or not address:
        flash("Please complete every required profile field.")
        return redirect(url_for("complete_owner_profile"))
    if profile is None:
        profile = OwnerProfile(
            user_id=user.id,
            business_name=business_name,
            business_type=business_type,
            address=address,
        )
        db.session.add(profile)
    else:
        profile.business_name = business_name
        profile.business_type = business_type
        profile.address = address
    db.session.commit()
    flash("Owner profile saved.")
    return redirect(url_for("owner_dashboard"))


@app.route("/dashboard/worker")
@login_required
def worker_dashboard():
    """Show open work, UPI payment status, and earnings from completed jobs."""
    user = current_user()
    requested_limit = request.args.get("limit", JOBS_PAGE_SIZE, type=int) or JOBS_PAGE_SIZE
    limit = min(JOBS_MAX_LIMIT, max(JOBS_PAGE_SIZE, requested_limit))
    open_jobs_query = Job.query.filter_by(status="open")
    total_open_jobs = open_jobs_query.count()
    paginated_jobs = open_jobs_query.order_by(Job.created_at.desc()).limit(limit).all()
    nearby_jobs, within_fifteen_jobs, other_jobs, _ = group_jobs_by_distance(
        user.worker_profile, paginated_jobs
    )
    remote_jobs = [item for item in other_jobs if item["job"].is_remote]
    other_onsite_jobs = [item for item in other_jobs if not item["job"].is_remote]
    has_more_jobs = total_open_jobs > limit and limit < JOBS_MAX_LIMIT
    next_limit = min(JOBS_MAX_LIMIT, limit + JOBS_PAGE_SIZE)

    my_applications = (
        Application.query.filter_by(worker_id=user.id).order_by(Application.applied_at.desc()).all()
    )
    applied_job_ids = {application.job_id for application in my_applications}
    active_applications_count = sum(
        1
        for application in my_applications
        if application.status in ("pending", "accepted") and application.job.status != "completed"
    )
    # Include any custom categories present on open jobs alongside built-in filter categories
    dynamic_categories = list(JOB_CATEGORIES)
    open_categories = db.session.query(Job.category).filter_by(status="open").distinct()
    for (category,) in open_categories:
        if category and category not in dynamic_categories:
            dynamic_categories.append(category)
    dashboard_filter_categories = ("All", *dynamic_categories)

    # Earnings = completed accepted job pay totals (what jobs owe on paper).
    # Confirmed UPI = payments the worker has manually confirmed receiving.
    total_earnings = (
        db.session.query(db.func.coalesce(db.func.sum(
            db.func.coalesce(Application.final_amount, Job.pay) + Application.tip_amount), 0))
        .select_from(Job)
        .join(Application, Application.job_id == Job.id)
        .filter(
            Application.worker_id == user.id,
            Application.status == "accepted",
            Application.shift_stage != "no_show",
            Job.status == "completed",
        )
        .scalar()
    )
    confirmed_payments_total = (
        db.session.query(db.func.coalesce(db.func.sum(Payment.amount), 0))
        .join(Application, Payment.application_id == Application.id)
        .filter(Application.worker_id == user.id, Payment.status == "confirmed")
        .scalar()
    )
    pending_payments = (
        Payment.query.join(Application, Payment.application_id == Application.id)
        .filter(
            Application.worker_id == user.id,
            Application.status == "accepted",
            Payment.status.in_(["pending", "sent"]),
        )
        .order_by(Payment.created_at.desc())
        .all()
    )

    return render_template(
        "dashboard_worker.html",
        user=user,
        nearby_jobs=nearby_jobs,
        within_fifteen_jobs=within_fifteen_jobs,
        remote_jobs=remote_jobs,
        other_jobs=other_onsite_jobs,
        my_applications=my_applications,
        applied_job_ids=applied_job_ids,
        active_applications_count=active_applications_count,
        dashboard_filter_categories=dashboard_filter_categories,
        total_earnings=total_earnings,
        confirmed_payments_total=confirmed_payments_total,
        pending_payments=pending_payments,
        has_more_jobs=has_more_jobs,
        next_limit=next_limit,
        jobs_limit=limit,
        total_open_jobs=total_open_jobs,
        my_credentials=credential_statuses(user),
    )


@app.route("/jobs/<int:job_id>/apply", methods=["POST"])
@login_required
def apply_to_job(job_id):
    """Allow a worker to apply once, with an optional pitch note."""
    user = current_user()
    job = db.get_or_404(Job, job_id)
    pitch = request.form.get("pitch", "").strip() or None
    if user.id == job.owner_id:
        flash("You cannot apply to your own job.")
        return redirect(url_for("worker_dashboard"))
    if user.worker_profile is None:
        flash("Complete your worker profile before applying.")
        return redirect(url_for("complete_worker_profile"))
    if job.status != "open":
        flash("This job is no longer accepting applications.")
    elif Application.query.filter_by(job_id=job.id, worker_id=user.id).first():
        flash("You have already applied to this job.")
    elif missing := missing_credentials(user, job):
        names = ", ".join(fields.credential_label(key) for key in missing)
        flash(f"This job needs: {names}. Upload it under Licences & certificates, then apply.")
        return redirect(url_for("worker_credentials"))
    else:
        db.session.add(Application(job_id=job.id, worker_id=user.id, pitch=pitch))
        db.session.commit()
        notify(
            job.owner, "new_application", f"New applicant for {job.title}",
            f"{user.name} applied ({job.slots_filled}/{job.slots_needed} slots filled). Review and accept on your dashboard.",
            link="/dashboard/owner",
        )
        flash("Application sent! Track its status and check-in OTPs in Your Applications below.")
    return redirect(url_for("worker_dashboard"))


@app.route("/dashboard/owner")
@login_required
def owner_dashboard():
    """Show an owner's existing jobs, applications, OTPs, and pending payment links."""
    user = current_user()
    jobs = Job.query.filter_by(owner_id=user.id).order_by(Job.created_at.desc()).all()
    applications = [application for job in jobs for application in job.applications]
    worker_ids = {application.worker_id for application in applications}
    applicant_ratings = average_ratings(worker_ids)
    applicant_reliability = {worker_id: worker_reliability(worker_id) for worker_id in worker_ids}
    applicant_credentials = {}
    if worker_ids and any(job.required_credentials for job in jobs):
        applicant_credentials = {worker_id: credential_statuses(db.session.get(User, worker_id)) for worker_id in worker_ids}
    pending_payments_by_application = {}
    latest_payments_by_application = {}
    application_ids = [application.id for application in applications]
    if application_ids:
        # One query for all payments; oldest first so later rows win.
        payments = (
            Payment.query.filter(Payment.application_id.in_(application_ids))
            .order_by(Payment.created_at.asc(), Payment.id.asc())
            .all()
        )
        for payment in payments:
            latest_payments_by_application[payment.application_id] = payment
            if payment.status == "pending":
                pending_payments_by_application[payment.application_id] = payment
    now_local = alerts.local_now()
    attendance_actions = {}
    for application in applications:
        job = application.job
        if application.status != "accepted" or job.status not in ("open", "filled"):
            continue
        start = alerts.shift_start(job)
        attendance_actions[application.id] = {
            "can_confirm": application.shift_stage in ("hired", "checked_in") and now_local >= start,
            "can_no_show": application.shift_stage == "hired" and now_local >= start + NO_SHOW_GRACE,
        }
    return render_template(
        "dashboard_owner.html",
        attendance_actions=attendance_actions,
        user=user,
        jobs=jobs,
        applicant_ratings=applicant_ratings,
        applicant_reliability=applicant_reliability,
        applicant_credentials=applicant_credentials,
        pending_payments_by_application=pending_payments_by_application,
        latest_payments_by_application=latest_payments_by_application,
    )


def parse_pay_settings(form):
    """Validate the pay section of the job form; returns Job column values.

    Fixed jobs take `pay` directly. Hourly/daily/per-unit jobs take a rate and
    the expected number of units; `pay` becomes the estimate used for the 30%
    advance, and the real amount is settled at completion.
    """
    pay_type = form.get("pay_type", "fixed").strip() or "fixed"
    if pay_type not in fields.PAY_TYPES:
        raise ValueError("Choose how this job pays.")
    if pay_type == "fixed":
        return {"pay_type": "fixed", "pay": int(form["pay"]), "pay_rate": None, "pay_unit": None,
                "estimated_units": None, "overtime_multiplier": None}
    try:
        rate = int(form.get("pay_rate", ""))
        units = float(form.get("estimated_units", ""))
    except ValueError as error:
        raise ValueError("Enter the pay rate and how many hours/days/units you expect.") from error
    if not 1 <= rate <= fields.MAX_RATE:
        raise ValueError(f"The rate must be between ₹1 and ₹{fields.MAX_RATE:,}.")
    if not 0 < units <= fields.MAX_UNITS:
        raise ValueError("Expected hours/days/units must be more than zero.")
    unit = fields.PAY_TYPES[pay_type]["unit"]
    if pay_type == "per_unit":
        unit = form.get("pay_unit", "").strip().lower()
        if not re.fullmatch(r"[a-z][a-z \-]{0,29}", unit):
            raise ValueError("Name the unit you pay per, e.g. delivery, item or page.")
    overtime = None
    if pay_type == "hourly" and form.get("overtime_multiplier", "").strip():
        overtime = float(form["overtime_multiplier"])
        if overtime not in fields.OVERTIME_CHOICES:
            raise ValueError("Choose a valid overtime rate.")
    return {"pay_type": pay_type, "pay": fields.estimated_total(pay_type, rate, units), "pay_rate": rate,
            "pay_unit": unit, "estimated_units": units, "overtime_multiplier": overtime}


@app.route("/dashboard/owner/post-job", methods=["GET", "POST"])
@login_required
def post_job():
    """Display and process the dedicated shift/task posting page."""
    user = current_user()
    if user.owner_profile is None:
        flash("Complete your owner profile before posting a job.")
        return redirect(url_for("complete_owner_profile"))
    if request.method != "POST":
        return render_template("post_job.html", owner_profile=user.owner_profile)

    try:
        job_mode = request.form.get("job_mode", "shift").strip() or "shift"
        if job_mode not in {"shift", "task"}:
            raise ValueError("Choose either On-Site Daily Shift or Multi-Day Project / Task.")

        is_remote = request.form.get("is_remote") in ("1", "true", "on", "yes")
        latitude, longitude = optional_coordinates(request.form)
        if is_remote:
            latitude, longitude = None, None

        duration = selected_duration(request.form)
        category = request.form.get("category", "").strip()
        if category == "Other":
            custom_category = request.form.get("custom_category", "").strip()
            category = custom_category or "Other"
        if not category or len(category) > 100:
            raise ValueError("Please enter or select a job category.")
        pay_settings = parse_pay_settings(request.form)
        details = fields.parse_details(category, request.form)
        required_creds = sorted({key for key in request.form.getlist("required_credentials") if key in fields.CREDENTIAL_TYPES})

        location = request.form.get("location", "").strip()
        if is_remote:
            location = location or "Remote"
        elif not location:
            raise ValueError("Location is required for on-site jobs.")

        date_needed = datetime.strptime(request.form["date_needed"], "%Y-%m-%d").date()
        is_urgent = (date_needed == date.today()) or (
            request.form.get("is_urgent") in ("1", "true", "on", "yes")
        )

        start_time = request.form.get("start_time", "").strip()
        end_time = request.form.get("end_time", "").strip()
        if job_mode == "task":
            start_time = start_time or "Flexible"
            end_time = end_time or "Flexible"
        elif not start_time or not end_time:
            raise ValueError("Start and end times are required for shifts.")

        job = Job(
            owner_id=user.id,
            title=request.form["title"].strip(),
            description=request.form["description"].strip(),
            category=category,
            job_mode=job_mode,
            is_urgent=is_urgent,
            is_remote=is_remote,
            duration=duration,
            **pay_settings,
            details=json.dumps(details) if details else None,
            required_credentials=",".join(required_creds) or None,
            slots_needed=int(request.form["slots_needed"]),
            location=location,
            date_needed=date_needed,
            start_time=start_time,
            end_time=end_time,
            latitude=latitude,
            longitude=longitude,
        )
        if not all([job.title, job.description, job.category, job.location]) or job.pay < 0 or job.slots_needed < 1:
            raise ValueError
    except (KeyError, TypeError, ValueError) as error:
        specific = str(error) if isinstance(error, ValueError) and error.args and "invalid literal" not in str(error) else ""
        flash(specific or "Provide all job details. Pay must be zero or more and slots must be at least one.")
        return redirect(url_for("post_job"))

    if not is_remote and request.form.get("save_address") in ("yes", "1", "true", "on") and user.owner_profile:
        user.owner_profile.saved_address = location
        user.owner_profile.saved_latitude = latitude
        user.owner_profile.saved_longitude = longitude

    db.session.add(job)
    db.session.commit()
    flash("Job posted.")
    return redirect(url_for("owner_dashboard"))


def nominatim_get(path, params):
    """Call Nominatim with caching and a global 1 request/second throttle.

    Returns (data, error_message). Raw exception text is never sent to clients.
    """
    query = "&".join(f"{key}={quote(str(value))}" for key, value in params.items())
    url = f"https://nominatim.openstreetmap.org/{path}?format=jsonv2&{query}"
    with _geocode_cache_lock:
        if url in _geocode_cache:
            _geocode_cache.move_to_end(url)
            return _geocode_cache[url], None
    if geocode_limiter.is_blocked("nominatim"):
        return None, "Location service is busy. Please try again in a moment."
    geocode_limiter.hit("nominatim")
    user_agent = "WorkTap-Marketplace/1.0"
    if NOMINATIM_CONTACT:
        user_agent += f" ({NOMINATIM_CONTACT})"
    req = urllib.request.Request(url, headers={"User-Agent": user_agent, "Accept-Language": "en"})
    try:
        with urllib.request.urlopen(req, timeout=6) as response:
            data = json.loads(response.read().decode("utf-8"))
    except Exception as error:  # network, timeout, HTTP or JSON errors
        app.logger.warning("Nominatim %s lookup failed: %s", path, error)
        return None, "Location service is unavailable right now. You can type the address manually."
    with _geocode_cache_lock:
        _geocode_cache[url] = data
        while len(_geocode_cache) > GEOCODE_CACHE_SIZE:
            _geocode_cache.popitem(last=False)
    return data, None


@app.route("/api/geocode/reverse")
@login_required
def geocode_reverse():
    """Reverse-geocode latitude & longitude using OpenStreetMap Nominatim."""
    try:
        lat = float(request.args.get("lat", "").strip())
        lon = float(request.args.get("lon", "").strip())
    except ValueError:
        return jsonify({"error": "Invalid coordinates"}), 400
    if not -90 <= lat <= 90 or not -180 <= lon <= 180:
        return jsonify({"error": "Invalid coordinates"}), 400

    # Round to ~11 m so nearby GPS fixes share a cache entry.
    data, error = nominatim_get("reverse", {"lat": round(lat, 4), "lon": round(lon, 4)})
    if error:
        return jsonify({"error": error}), 502
    try:
        return jsonify({
            "address": data.get("display_name", ""),
            "lat": float(data.get("lat", lat)),
            "lon": float(data.get("lon", lon)),
        })
    except (AttributeError, TypeError, ValueError):
        return jsonify({"error": "No address found for this location."}), 502


@app.route("/api/geocode/search")
@login_required
def geocode_search():
    """Forward-geocode address or area query using OpenStreetMap Nominatim."""
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify({"error": "Missing query"}), 400
    if len(q) > 200:
        return jsonify({"error": "Search text is too long"}), 400

    data, error = nominatim_get("search", {"limit": 5, "q": q.lower()})
    if error:
        return jsonify({"error": error}), 502
    results = []
    for item in (data or [])[:5]:
        try:
            results.append({
                "display_name": item.get("display_name", ""),
                "lat": float(item["lat"]) if item.get("lat") else None,
                "lon": float(item["lon"]) if item.get("lon") else None,
            })
        except (AttributeError, TypeError, ValueError):
            continue
    return jsonify({"results": results})


@app.route("/applications/<int:application_id>/<action>", methods=["POST"])
@login_required
def review_application(application_id, action):
    """Let the posting owner accept or reject a pending application safely."""
    application = db.get_or_404(Application, application_id)
    job = application.job
    if job.owner_id != current_user().id:
        flash("You can only review applications for your own jobs.")
    elif action not in {"accept", "reject"} or application.status != "pending":
        flash("This application has already been reviewed or the action is invalid.")
    elif action == "accept" and (job.status != "open" or job.slots_filled >= job.slots_needed):
        flash("This job is filled and cannot accept more applicants.")
    else:
        if action == "accept":
            # Claim a slot atomically so two simultaneous accepts cannot overfill the job.
            claimed = db.session.execute(
                update(Job)
                .where(Job.id == job.id, Job.status == "open", Job.slots_filled < Job.slots_needed)
                .values(slots_filled=Job.slots_filled + 1)
                .execution_options(synchronize_session=False)
            ).rowcount
            if not claimed:
                db.session.rollback()
                flash("This job is filled and cannot accept more applicants.")
                return redirect(url_for("owner_dashboard"))
            db.session.refresh(job)
        application.status = "accepted" if action == "accept" else "rejected"
        if action == "accept":
            application.start_otp = generate_otp()
            application.end_otp = generate_otp(exclude=application.start_otp)
            application.shift_stage = "hired"
            application.otp_failed_attempts = 0
            if job.slots_filled >= job.slots_needed:
                job.status = "filled"
            db.session.add(
                Payment(
                    job_id=job.id,
                    application_id=application.id,
                    amount=advance_amount(job.pay),
                    payment_type="advance",
                )
            )
        db.session.commit()
        if application.status == "accepted":
            notify(
                application.worker, "application_accepted", f"You're hired: {job.title}",
                f"{job_when(job)} at {job.location}. Pay ₹{format_inr(job.pay)}; a 30% advance (₹{format_inr(advance_amount(job.pay))}) "
                "is coming by UPI. Get your Start OTP from the owner on arrival.",
                link="/dashboard/worker",
            )
        else:
            notify(
                application.worker, "application_rejected", f"Update on {job.title}",
                "The owner chose other applicants this time. New shifts near you are on your dashboard.",
                link="/dashboard/worker",
            )
        flash(f"Application {application.status}.")
    return redirect(url_for("owner_dashboard"))


@app.route("/applications/<int:application_id>/verify-otp", methods=["POST"])
@login_required
def verify_shift_otp(application_id):
    """Verify the 4-digit Start OTP or End OTP for an accepted shift/task."""
    application = db.get_or_404(Application, application_id)
    user = current_user()
    if application.worker_id != user.id:
        flash("You can only verify OTPs for your own applications.")
        return redirect(url_for("worker_dashboard"))
    if application.status != "accepted":
        flash("OTP check-in is only available for accepted applications.")
        return redirect(url_for("worker_dashboard"))

    otp_type = request.form.get("otp_type", "").strip().lower()
    submitted_otp = request.form.get("otp", "").strip()

    if application.job.status in ("completed", "cancelled"):
        flash("This job is closed, so OTP check-in is no longer available.")
        return redirect(url_for("worker_dashboard"))
    if application.shift_stage == "no_show":
        flash("The owner recorded a no-show for this shift. If you're there, ask them to reissue codes, or raise a dispute.")
        return redirect(url_for("worker_dashboard"))
    if (application.otp_failed_attempts or 0) >= MAX_OTP_ATTEMPTS:
        flash("OTP check-in is locked after too many wrong codes. Ask the owner to issue new codes.")
        return redirect(url_for("worker_dashboard"))

    def record_wrong_code(label):
        application.otp_failed_attempts = (application.otp_failed_attempts or 0) + 1
        db.session.commit()
        remaining = MAX_OTP_ATTEMPTS - application.otp_failed_attempts
        if remaining <= 0:
            flash(f"Incorrect {label} OTP. Check-in is now locked; ask the owner to issue new codes.")
        else:
            flash(f"Incorrect {label} OTP. Please ask the owner for the 4-digit {label} OTP. {remaining} attempt(s) left.")

    if otp_type == "start":
        if application.shift_stage != "hired":
            flash("You have already checked in for this shift.")
        elif not application.start_otp or not secrets.compare_digest(submitted_otp, application.start_otp):
            record_wrong_code("Start")
        else:
            application.otp_failed_attempts = 0
            application.shift_stage = "checked_in"
            db.session.commit()
            notify(
                application.job.owner, "worker_checked_in", f"{user.name} checked in",
                f"{user.name} verified their Start OTP for {application.job.title}.",
                link="/dashboard/owner",
            )
            flash("Checked in! Start OTP verified.")
    elif otp_type == "end":
        if application.shift_stage == "hired":
            flash("Please verify your Start OTP first before entering the End OTP.")
        elif application.shift_stage == "completed":
            flash("Your attendance is already verified for this shift.")
        elif not application.end_otp or not secrets.compare_digest(submitted_otp, application.end_otp):
            record_wrong_code("End")
        else:
            application.otp_failed_attempts = 0
            application.shift_stage = "completed"
            application.attendance_method = "otp"
            db.session.commit()
            notify(
                application.job.owner, "worker_checked_out", f"{user.name} finished {application.job.title}",
                "Attendance is verified. Mark the job completed to release the remaining 70% UPI payment.",
                link="/dashboard/owner",
            )
            flash("Attendance verified! The owner can now complete the shift and release your remaining UPI payment.")
    else:
        flash("Invalid OTP verification request.")

    return redirect(url_for("worker_dashboard"))


@app.route("/applications/<int:application_id>/reset-otp", methods=["POST"])
@login_required
def reset_shift_otp(application_id):
    """Let the owner issue fresh OTPs (e.g. after a lockout or a leaked code)."""
    application = db.get_or_404(Application, application_id)
    if application.job.owner_id != current_user().id:
        flash("You can only manage codes for your own jobs.")
    elif application.status != "accepted" or application.shift_stage == "completed":
        flash("Codes can only be reissued for hired workers who have not finished.")
    else:
        if application.shift_stage == "hired":
            application.start_otp = generate_otp()
        application.end_otp = generate_otp(exclude=application.start_otp)
        application.otp_failed_attempts = 0
        db.session.commit()
        flash(f"New check-in codes issued for {application.worker.name}.")
    return redirect(url_for("owner_dashboard"))


@app.route("/applications/<int:application_id>/withdraw", methods=["POST"])
@login_required
def withdraw_application(application_id):
    """Let a worker withdraw an application the owner has not acted on yet."""
    application = db.get_or_404(Application, application_id)
    if application.worker_id != current_user().id:
        flash("You can only withdraw your own applications.")
    elif application.status != "pending":
        flash("Only pending applications can be withdrawn. Contact the owner if plans changed.")
    else:
        application.status = "withdrawn"
        db.session.commit()
        notify(
            application.job.owner, "application_withdrawn", f"Applicant withdrew from {application.job.title}",
            f"{application.worker.name} withdrew their application.",
            link="/dashboard/owner",
        )
        flash("Application withdrawn.")
    return redirect(url_for("worker_dashboard"))


@app.route("/jobs/<int:job_id>/cancel", methods=["POST"])
@login_required
def cancel_job(job_id):
    """Let an owner cancel a job before any money has been reported as sent."""
    job = db.get_or_404(Job, job_id)
    if job.owner_id != current_user().id:
        flash("You can only cancel jobs that you posted.")
    elif job.status in ("completed", "cancelled"):
        flash("This job is already closed.")
    elif any(payment.status != "pending" for payment in job.payments):
        flash("A payment for this job was already sent, so it can't be cancelled here. Complete it instead.")
    else:
        job.status = "cancelled"
        affected_workers = []
        for application in job.applications:
            if application.status in ("pending", "accepted"):
                application.status = "cancelled"
                affected_workers.append(application.worker)
        for payment in list(job.payments):
            db.session.delete(payment)
        db.session.commit()
        for worker in affected_workers:
            notify(
                worker, "job_cancelled", f"Cancelled: {job.title}",
                f"The owner cancelled this job ({job_when(job)}). You don't need to go. Find another shift on your dashboard.",
                link="/dashboard/worker",
            )
        flash("Job cancelled. Applicants will see it as cancelled.")
    return redirect(url_for("owner_dashboard"))


def ensure_payment(application, payment_type):
    """Create the advance or remaining payment record for an application if missing."""
    existing = Payment.query.filter_by(application_id=application.id, payment_type=payment_type).first()
    if existing:
        return existing
    job = application.job
    if payment_type == "advance":
        amount = advance_amount(job.pay)
    else:
        # Settled pay (actual hours/units) when recorded, else the agreed amount; tip on top.
        advance = Payment.query.filter_by(application_id=application.id, payment_type="advance").first()
        earned = application.final_amount if application.final_amount is not None else job.pay
        amount = max(0, earned - (advance.amount if advance else 0)) + (application.tip_amount or 0)
        if amount <= 0:
            return None
    payment = Payment(job_id=job.id, application_id=application.id, amount=amount, payment_type=payment_type)
    db.session.add(payment)
    return payment


def shift_has_started(job):
    return alerts.local_now() >= alerts.shift_start(job)


def parse_settlement(job, application, form):
    """Read the actual units worked and the tip for one attended worker.

    Missing fields fall back to the estimate and no tip, so a plain POST settles
    the job exactly as agreed.
    """
    units = None
    if job.pay_type != "fixed" and job.pay_rate:
        raw = form.get(f"units_{application.id}", "").strip()
        units = float(raw) if raw else float(job.estimated_units or 0)
        if not 0 <= units <= fields.MAX_UNITS:
            raise ValueError(f"Enter the {fields.unit_label(job, plural=True)} {application.worker.name} worked (0–{fields.MAX_UNITS}).")
    raw_tip = form.get(f"tip_{application.id}", "").strip()
    tip = int(raw_tip) if raw_tip else 0
    if not 0 <= tip <= fields.MAX_TIP:
        raise ValueError(f"Tips can be ₹0 to ₹{format_inr(fields.MAX_TIP)}.")
    return units, fields.settled_amount(job, units) if units is not None else job.pay, tip


@app.route("/jobs/<int:job_id>/complete", methods=["GET", "POST"])
@login_required
def complete_job(job_id):
    """Close a job once every hired worker's attendance is settled.

    Attendance is settled by the worker's Start + End OTPs, by the owner confirming
    it by hand, or by the owner recording a no-show. GET shows a settlement form for
    actual hours/units and tips; remaining payments are only created for workers
    who attended.
    """
    job = db.get_or_404(Job, job_id)
    accepted_apps = [application for application in job.applications if application.status == "accepted"]
    unresolved = [application for application in accepted_apps if application.shift_stage not in ("completed", "no_show")]
    if job.owner_id != current_user().id:
        flash("You can only complete jobs that you posted.")
        return redirect(url_for("owner_dashboard"))
    if job.status in ("completed", "cancelled"):
        flash("This job is already closed.")
        return redirect(url_for("owner_dashboard"))
    if not accepted_apps:
        flash("Hire at least one worker before completing this job, or cancel it instead.")
        return redirect(url_for("owner_dashboard"))
    if unresolved:
        names = ", ".join(application.worker.name for application in unresolved)
        flash(f"Settle attendance first: confirm that {names} attended, or mark them as a no-show.")
        return redirect(url_for("owner_dashboard"))

    attended = [application for application in accepted_apps if application.shift_stage == "completed"]
    if request.method != "POST":
        advances = {
            application.id: Payment.query.filter_by(application_id=application.id, payment_type="advance").first()
            for application in attended
        }
        return render_template("complete_job.html", job=job, attended=attended,
                               no_shows=[a for a in accepted_apps if a.shift_stage == "no_show"], advances=advances)
    try:
        settlements = {application.id: parse_settlement(job, application, request.form) for application in attended}
    except ValueError as error:
        message = str(error)
        flash(message if "could not convert" not in message and "invalid literal" not in message
              else "Enter numbers for hours/units and tips.")
        return redirect(url_for("complete_job", job_id=job.id))

    job.status = "completed"
    for application in attended:
        application.actual_units, application.final_amount, application.tip_amount = settlements[application.id]
        ensure_payment(application, "remaining")
    db.session.commit()
    for application in accepted_apps:
        if application.shift_stage == "no_show":
            notify(
                application.worker, "job_completed_no_show", f"Job closed: {job.title}",
                "You were recorded as a no-show, so no remaining payment is due. If you did attend, "
                f"raise a dispute within {DISPUTE_WINDOW_DAYS} days.",
                link=f"/applications/{application.id}/dispute",
            )
            continue
        remaining = Payment.query.filter_by(application_id=application.id, payment_type="remaining").first()
        amount_text = f" Your remaining ₹{format_inr(remaining.amount)} UPI payment is due from the owner." if remaining else ""
        if application.actual_units is not None:
            amount_text = (f" Settled for {fields.format_units(application.actual_units)} {fields.unit_label(job, plural=True)}: "
                           f"₹{format_inr(application.final_amount)}.") + amount_text
        if application.tip_amount:
            amount_text += f" Includes a ₹{format_inr(application.tip_amount)} tip."
        notify(
            application.worker, "job_completed", f"Job completed: {job.title}",
            f"Thanks for your work!{amount_text} Leave a review for the owner when you can.",
            link=f"/jobs/{job.id}/review",
        )
    flash("Job marked as completed.")
    return redirect(url_for("owner_dashboard"))


@app.route("/applications/<int:application_id>/confirm-attendance", methods=["POST"])
@login_required
def confirm_attendance(application_id):
    """Owner confirms by hand that a hired worker attended (e.g. OTPs weren't used)."""
    application = db.get_or_404(Application, application_id)
    job = application.job
    if job.owner_id != current_user().id:
        flash("You can only manage attendance for your own jobs.")
    elif application.status != "accepted" or application.shift_stage not in ("hired", "checked_in"):
        flash("Attendance for this worker is already settled.")
    elif job.status in ("completed", "cancelled"):
        flash("This job is closed.")
    elif not shift_has_started(job):
        flash("You can confirm attendance once the shift has started.")
    else:
        application.shift_stage = "completed"
        application.attendance_method = "owner"
        db.session.commit()
        flash(f"Attendance confirmed for {application.worker.name}.")
    return redirect(url_for("owner_dashboard"))


@app.route("/applications/<int:application_id>/no-show", methods=["POST"])
@login_required
def mark_no_show(application_id):
    """Owner records that a hired worker never arrived.

    Only possible 30 minutes after the start time and before the worker checked in.
    The slot reopens (as urgent) if the work day isn't over, an unsent advance is
    voided, and the worker can dispute the record.
    """
    application = db.get_or_404(Application, application_id)
    job = application.job
    if job.owner_id != current_user().id:
        flash("You can only manage attendance for your own jobs.")
        return redirect(url_for("owner_dashboard"))
    if application.status != "accepted" or application.shift_stage != "hired":
        flash("Only hired workers who haven't checked in can be marked as a no-show.")
        return redirect(url_for("owner_dashboard"))
    if job.status in ("completed", "cancelled"):
        flash("This job is closed.")
        return redirect(url_for("owner_dashboard"))
    if alerts.local_now() < alerts.shift_start(job) + NO_SHOW_GRACE:
        flash("You can mark a no-show 30 minutes after the shift starts.")
        return redirect(url_for("owner_dashboard"))

    application.shift_stage = "no_show"
    application.no_show_marked_at = utc_now()
    voided = Payment.query.filter_by(application_id=application.id, status="pending").all()
    for payment in voided:
        db.session.delete(payment)
    job.slots_filled = max(0, job.slots_filled - 1)
    reopened = False
    if job.status == "filled" and job.date_needed >= alerts.local_now().date():
        job.status = "open"
        job.is_urgent = True
        reopened = True
    db.session.commit()
    notify(
        application.worker, "no_show_recorded", f"No-show recorded: {job.title}",
        f"The owner reported that you didn't arrive on {job.date_needed.strftime('%d %b')}. This affects your Show-Up score. "
        f"If you did attend, raise a dispute within {DISPUTE_WINDOW_DAYS} days.",
        link=f"/applications/{application.id}/dispute",
    )
    message = f"{application.worker.name} marked as a no-show."
    if voided:
        message += " The unsent advance payment was cancelled."
    if reopened:
        message += " The slot is open again as URGENT so you can hire a replacement."
    flash(message)
    return redirect(url_for("owner_dashboard"))


@app.route("/payments/<int:payment_id>", methods=["GET"])
@login_required
def view_payment(payment_id):
    """Show a UPI payment coordination page for owner and worker."""
    payment = db.get_or_404(Payment, payment_id)
    user = current_user()
    if not user_can_view_payment(payment, user):
        flash("You do not have access to that payment.")
        return redirect(url_for("choose_role"))

    owner, worker = payment_participants(payment)
    upi_link = build_upi_link(worker, payment.amount, payment.payment_type)
    qr_svg = segno.make(upi_link).svg_inline(scale=5, border=2, dark="#0f172a") if upi_link else None
    worker_has_upi = bool(worker.worker_profile and worker.worker_profile.upi_id)
    is_owner = user.id == owner.id
    is_worker = user.id == worker.id
    return render_template(
        "payment.html",
        payment=payment,
        job=payment.job,
        owner=owner,
        worker=worker,
        upi_link=upi_link,
        qr_svg=qr_svg,
        worker_has_upi=worker_has_upi,
        is_owner=is_owner,
        is_worker=is_worker,
    )


@app.route("/payments/<int:payment_id>/mark-sent", methods=["POST"])
@login_required
def mark_payment_sent(payment_id):
    """Let the owner report that they sent a UPI payment."""
    payment = db.get_or_404(Payment, payment_id)
    user = current_user()
    if payment.job.owner_id != user.id:
        flash("Only the job owner can mark a payment as sent.")
    elif payment.status != "pending":
        flash("This payment has already moved past the pending stage.")
    else:
        payment.status = "sent"
        db.session.commit()
        notify(
            payment.application.worker, "payment_sent", f"₹{format_inr(payment.amount)} sent for {payment.job.title}",
            f"The owner says they sent your {payment.payment_type} UPI payment. Check your bank app, then confirm receipt.",
            link=f"/payments/{payment.id}",
        )
        flash("Payment marked as sent. The worker can now confirm receipt.")
    return redirect(url_for("view_payment", payment_id=payment.id))


@app.route("/payments/<int:payment_id>/confirm", methods=["POST"])
@login_required
def confirm_payment_received(payment_id):
    """Let the worker confirm they received a sent UPI payment."""
    payment = db.get_or_404(Payment, payment_id)
    user = current_user()
    if payment.application.worker_id != user.id:
        flash("Only the assigned worker can confirm receipt.")
    elif payment.status != "sent":
        flash("The owner must mark the payment as sent before you can confirm receipt.")
    else:
        payment.status = "confirmed"
        db.session.commit()
        notify(
            payment.job.owner, "payment_confirmed", f"Payment received: ₹{format_inr(payment.amount)}",
            f"{user.name} confirmed receiving the {payment.payment_type} payment for {payment.job.title}.",
            link=f"/payments/{payment.id}",
        )
        flash("Payment confirmed as received.")
    return redirect(url_for("view_payment", payment_id=payment.id))


def dispute_role(application, user):
    """'owner' or 'worker' if the user is a party to this hired application, else None."""
    if application.status != "accepted":
        return None
    if user.id == application.job.owner_id:
        return "owner"
    if user.id == application.worker_id:
        return "worker"
    return None


def notify_admins(kind, title, body, link):
    for admin in User.query.filter_by(is_admin=True).all():
        notify(admin, kind, title, body, link=link)


@app.route("/applications/<int:application_id>/dispute", methods=["GET", "POST"])
@login_required
def raise_dispute(application_id):
    """Either side of a hire can report a problem for an admin to resolve."""
    application = db.get_or_404(Application, application_id)
    user = current_user()
    role = dispute_role(application, user)
    back = url_for("owner_dashboard" if role == "owner" else "worker_dashboard")
    if role is None:
        flash("You can only raise disputes about jobs you hired for or were hired on.")
        return redirect(url_for("choose_role"))
    job = application.job
    if date.today() > job.date_needed + timedelta(days=DISPUTE_WINDOW_DAYS):
        flash(f"Disputes must be raised within {DISPUTE_WINDOW_DAYS} days of the work date.")
        return redirect(back)
    existing = Dispute.query.filter_by(application_id=application.id, raised_by_id=user.id, status="open").first()
    if existing:
        flash("You already have an open dispute for this job. Our team will get back to you.")
        return redirect(back)

    reasons = [
        (key, label) for key, label in DISPUTE_REASONS[role]
        if key != "no_show_contested" or application.shift_stage == "no_show"
    ]
    other = job.owner if role == "worker" else application.worker
    if request.method != "POST":
        return render_template(
            "raise_dispute.html", application=application, job=job, other=other, reasons=reasons, role=role,
            preselect="no_show_contested" if application.shift_stage == "no_show" and role == "worker" else "",
        )

    reason = request.form.get("reason", "")
    description = request.form.get("description", "").strip()
    if reason not in {key for key, _ in reasons}:
        flash("Choose what the problem is.")
        return redirect(url_for("raise_dispute", application_id=application.id))
    if not 20 <= len(description) <= 2000:
        flash("Describe what happened in 20 to 2,000 characters.")
        return redirect(url_for("raise_dispute", application_id=application.id))
    dispute = Dispute(
        application_id=application.id, raised_by_id=user.id, against_id=other.id, reason=reason, description=description,
    )
    db.session.add(dispute)
    db.session.commit()
    label = DISPUTE_REASON_LABELS[reason]
    notify(
        other, "dispute_raised", f"Dispute raised about {job.title}",
        f"{user.name} reported: “{label}”. WorkTap's team will review it and may contact you.",
        link="/dashboard/owner" if role == "worker" else "/dashboard/worker",
    )
    notify_admins("dispute_admin", f"New dispute: {label}", f"{user.name} vs {other.name} on {job.title}.", "/admin/disputes")
    flash("Dispute submitted. Our team will review it, usually within 2 working days.")
    return redirect(back)


@app.route("/disputes/<int:dispute_id>/withdraw", methods=["POST"])
@login_required
def withdraw_dispute(dispute_id):
    dispute = db.get_or_404(Dispute, dispute_id)
    user = current_user()
    if dispute.raised_by_id != user.id:
        flash("You can only withdraw disputes you raised.")
    elif dispute.status != "open":
        flash("This dispute is already closed.")
    else:
        dispute.status = "withdrawn"
        dispute.resolved_at = utc_now()
        db.session.commit()
        notify(
            dispute.against, "dispute_withdrawn", f"Dispute withdrawn: {dispute.application.job.title}",
            f"{user.name} withdrew their dispute.", link=None,
        )
        flash("Dispute withdrawn.")
    return redirect(url_for("owner_dashboard" if dispute.application.job.owner_id == user.id else "worker_dashboard"))


@app.route("/admin/disputes")
@admin_required
def admin_disputes():
    open_disputes = Dispute.query.filter_by(status="open").order_by(Dispute.created_at.asc()).all()
    closed = (
        Dispute.query.filter(Dispute.status != "open").order_by(Dispute.resolved_at.desc()).limit(20).all()
    )
    return render_template("admin_disputes.html", open_disputes=open_disputes, closed=closed,
                           reliability={d.application.worker_id: worker_reliability(d.application.worker_id) for d in open_disputes})


def overturn_no_show(application):
    """Reverse a no-show the admin found was wrong: attendance stands and pay is due."""
    job = application.job
    application.shift_stage = "completed"
    application.attendance_method = "admin"
    application.no_show_marked_at = None
    if job.status in ("open", "filled") and job.slots_filled < job.slots_needed:
        job.slots_filled += 1
        if job.slots_filled >= job.slots_needed:
            job.status = "filled"
    ensure_payment(application, "advance")
    if job.status == "completed":
        ensure_payment(application, "remaining")


@app.route("/admin/disputes/<int:dispute_id>/resolve", methods=["POST"])
@admin_required
def resolve_dispute(dispute_id):
    dispute = db.get_or_404(Dispute, dispute_id)
    outcome = request.form.get("outcome", "")
    note = request.form.get("note", "").strip()
    if dispute.status != "open":
        flash("That dispute is already closed.")
        return redirect(url_for("admin_disputes"))
    if outcome not in ("upheld", "rejected") or not 5 <= len(note) <= 2000:
        flash("Choose an outcome and write a short note (5+ characters) explaining the decision.")
        return redirect(url_for("admin_disputes"))
    dispute.status = outcome
    dispute.resolution_note = note
    dispute.resolved_by_id = current_user().id
    dispute.resolved_at = utc_now()
    effect = ""
    if outcome == "upheld" and dispute.reason == "no_show_contested" and dispute.application.shift_stage == "no_show":
        overturn_no_show(dispute.application)
        effect = " The no-show record was removed and payment for the shift is due."
    privacy.audit("dispute_resolved", current_user(), "dispute", dispute.id, detail=outcome)
    db.session.commit()
    job = dispute.application.job
    verdict = "in your favour" if outcome == "upheld" else "not in your favour"
    notify(
        dispute.raised_by, "dispute_resolved", f"Dispute resolved {verdict}: {job.title}",
        f"Decision note: {note}{effect}",
        link=None,
    )
    notify(
        dispute.against, "dispute_resolved", f"Dispute about {job.title} resolved",
        f"The dispute raised by {dispute.raised_by.name} was {'upheld' if outcome == 'upheld' else 'not upheld'}. Note: {note}{effect}",
        link=None,
    )
    flash(f"Dispute #{dispute.id} marked {outcome}.{effect}")
    return redirect(url_for("admin_disputes"))


@app.route("/admin/verifications")
@admin_required
def admin_verifications():
    """List worker ID uploads awaiting manual review."""
    pending_workers = (
        WorkerProfile.query.filter_by(verification_status="pending")
        .order_by(WorkerProfile.id.desc())
        .all()
    )
    return render_template("admin_verifications.html", pending_workers=pending_workers)


@app.route("/admin/verifications/<int:profile_id>/<action>", methods=["POST"])
@admin_required
def review_verification(profile_id, action):
    """Approve or reject a pending worker ID verification."""
    profile = db.get_or_404(WorkerProfile, profile_id)
    if profile.verification_status != "pending":
        flash("That verification request is no longer pending.")
    elif action == "approve":
        profile.verification_status = "verified"
        profile.verified_at = utc_now()
        privacy.audit("id_verification_approved", current_user(), "user", profile.user_id)
        db.session.commit()
        notify(
            profile.user, "id_verified", "Your ID is verified",
            "Owners now see a ✓ Verified badge on your applications.",
            link="/dashboard/worker",
        )
        flash(f"{profile.user.name} is now verified.")
    elif action == "reject":
        profile.verification_status = "unverified"
        # Don't keep sensitive ID documents that were rejected.
        if profile.id_document_filename:
            document_path = os.path.join(app.config["UPLOAD_FOLDER"], secure_filename(profile.id_document_filename))
            if os.path.isfile(document_path):
                os.remove(document_path)
            profile.id_document_filename = None
        privacy.audit("id_verification_rejected", current_user(), "user", profile.user_id)
        db.session.commit()
        notify(
            profile.user, "id_rejected", "ID verification not approved",
            "We couldn't verify the document you uploaded. Please upload a clear photo of a valid government ID.",
            link="/complete-profile/worker",
        )
        flash(f"{profile.user.name}'s verification was rejected.")
    else:
        flash("Invalid verification action.")
    return redirect(url_for("admin_verifications"))


def delete_upload(filename):
    if filename:
        path = os.path.join(app.config["UPLOAD_FOLDER"], secure_filename(filename))
        if os.path.isfile(path):
            os.remove(path)


@app.route("/account/credentials", methods=["GET", "POST"])
@login_required
def worker_credentials():
    """Workers upload licences/certificates that some fields require."""
    user = current_user()
    if request.method == "POST":
        credential_type = request.form.get("credential_type", "")
        reference = request.form.get("reference", "").strip()[:60] or None
        upload = request.files.get("document")
        try:
            if credential_type not in fields.CREDENTIAL_TYPES:
                raise ValueError("Choose which licence or certificate this is.")
            expires_raw = request.form.get("expires_on", "").strip()
            expires_on = date.fromisoformat(expires_raw) if expires_raw else None
            if expires_on and expires_on < date.today():
                raise ValueError("That document has already expired. Upload a current one.")
            if not upload or not upload.filename:
                raise ValueError("Attach a photo or PDF of the document.")
            filename = save_id_document(upload)
        except ValueError as error:
            message = str(error)
            flash("Enter a valid expiry date." if "isoformat" in message else message)
            return redirect(url_for("worker_credentials"))
        credential = WorkerCredential.query.filter_by(user_id=user.id, credential_type=credential_type).first()
        if credential is None:
            credential = WorkerCredential(user_id=user.id, credential_type=credential_type)
            db.session.add(credential)
        else:
            delete_upload(credential.document_filename)
        credential.document_filename = filename
        credential.reference = reference
        credential.expires_on = expires_on
        credential.status = "pending"
        credential.review_note = None
        credential.reviewed_at = None
        credential.created_at = utc_now()
        db.session.commit()
        flash(f"{fields.credential_label(credential_type)} uploaded. You can apply to jobs that need it while we review it.")
        return redirect(url_for("worker_credentials"))
    credentials = WorkerCredential.query.filter_by(user_id=user.id).order_by(WorkerCredential.created_at.desc()).all()
    return render_template("credentials.html", credentials=credentials, today=date.today(),
                           preselect=request.args.get("type", ""))


@app.route("/account/credentials/<int:credential_id>/delete", methods=["POST"])
@login_required
def delete_credential(credential_id):
    credential = db.get_or_404(WorkerCredential, credential_id)
    if credential.user_id != current_user().id:
        abort(404)
    delete_upload(credential.document_filename)
    db.session.delete(credential)
    db.session.commit()
    flash("Document removed.")
    return redirect(url_for("worker_credentials"))


@app.route("/admin/credentials")
@admin_required
def admin_credentials():
    pending = WorkerCredential.query.filter_by(status="pending").order_by(WorkerCredential.created_at.asc()).all()
    return render_template("admin_credentials.html", pending=pending, today=date.today())


@app.route("/admin/credentials/<int:credential_id>/<action>", methods=["POST"])
@admin_required
def review_credential(credential_id, action):
    credential = db.get_or_404(WorkerCredential, credential_id)
    label = fields.credential_label(credential.credential_type)
    note = request.form.get("note", "").strip()[:255] or None
    if credential.status != "pending":
        flash("That document was already reviewed.")
    elif action == "approve":
        credential.status = "verified"
        credential.review_note = note
        credential.reviewed_at = utc_now()
        privacy.audit("credential_approved", current_user(), "user", credential.user_id, detail=credential.credential_type)
        db.session.commit()
        notify(credential.user, "credential_verified", f"{label} verified",
               "Owners now see it as verified on your applications.", link="/account/credentials")
        flash(f"{label} verified for {credential.user.name}.")
    elif action == "reject":
        credential.status = "rejected"
        credential.review_note = note or "The document couldn't be verified."
        credential.reviewed_at = utc_now()
        # Don't keep rejected identity documents.
        delete_upload(credential.document_filename)
        credential.document_filename = None
        privacy.audit("credential_rejected", current_user(), "user", credential.user_id, detail=credential.credential_type)
        db.session.commit()
        notify(credential.user, "credential_rejected", f"{label} not approved",
               f"{credential.review_note} Upload a clear, current copy to try again.", link="/account/credentials")
        flash(f"{label} rejected for {credential.user.name}.")
    else:
        flash("Invalid review action.")
    return redirect(url_for("admin_credentials"))


@app.route("/privacy")
def privacy_policy():
    return render_template("privacy.html", contact=privacy.grievance_contact(), policy_version=privacy.POLICY_VERSION,
                           id_retention_days=privacy.ID_DOCUMENT_RETENTION.days,
                           notification_retention_days=privacy.NOTIFICATION_RETENTION.days,
                           audit_retention_days=privacy.AUDIT_LOG_RETENTION.days, min_age=privacy.MIN_AGE)


@app.route("/terms")
def terms():
    return render_template("terms.html", contact=privacy.grievance_contact(), policy_version=privacy.POLICY_VERSION,
                           min_age=privacy.MIN_AGE)


@app.route("/consent", methods=["GET", "POST"])
@login_only
def accept_policy():
    """Existing users accept the current privacy policy and terms before continuing."""
    user = current_user()
    next_url = request.values.get("next", "")
    if not next_url.startswith("/") or next_url.startswith("//"):
        next_url = url_for("choose_role")
    if not privacy.needs_consent(user):
        return redirect(next_url)
    if request.method == "POST":
        if request.form.get("consent") != "1":
            flash("Tick the box to continue, or delete your account from this page.")
            return redirect(url_for("accept_policy", next=next_url))
        privacy.record_consent(user)
        db.session.commit()
        return redirect(next_url)
    return render_template("consent.html", next_url=next_url, min_age=privacy.MIN_AGE,
                           policy_version=privacy.POLICY_VERSION)


@app.route("/account/privacy")
@login_only
def account_privacy():
    user = current_user()
    return render_template("account_privacy.html", user=user, blockers=privacy.deletion_blockers(user),
                           id_retention_days=privacy.ID_DOCUMENT_RETENTION.days)


@app.route("/account/export", methods=["POST"])
@login_only
def export_my_data():
    """Download everything stored about the logged-in person (right to access)."""
    user = current_user()
    payload = json.dumps(privacy.export_user_data(user), indent=2, ensure_ascii=False)
    privacy.audit("data_exported", user, "user", user.id, commit=True)
    response = app.response_class(payload, mimetype="application/json")
    response.headers["Content-Disposition"] = f'attachment; filename="worktap-my-data-{date.today().isoformat()}.json"'
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/account/delete", methods=["POST"])
@login_only
def delete_account():
    """Erase the person's personal data and sign them out (right to erasure)."""
    user = current_user()
    if not user.check_password(request.form.get("password", "")):
        flash("That password isn't right. Your account was not deleted.")
        return redirect(url_for("account_privacy"))
    if request.form.get("confirm", "").strip().upper() != "DELETE":
        flash("Type DELETE to confirm. Your account was not deleted.")
        return redirect(url_for("account_privacy"))
    blockers = privacy.deletion_blockers(user)
    if blockers:
        flash("Your account can't be deleted yet: " + " ".join(blockers))
        return redirect(url_for("account_privacy"))
    privacy.anonymise_user(user, app.config["UPLOAD_FOLDER"])
    db.session.commit()
    session.clear()
    flash("Your account has been deleted and your personal data erased.")
    return redirect(url_for("home"))


@app.route("/admin/audit")
@admin_required
def admin_audit():
    action = request.args.get("action", "")
    query = AuditLog.query
    if action:
        query = query.filter_by(action=action)
    entries = query.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(200).all()
    actions = [row[0] for row in db.session.query(AuditLog.action).distinct().order_by(AuditLog.action)]
    users = {u.id: u for u in User.query.filter(User.id.in_(
        {e.target_id for e in entries if e.target_type == "user"} | {e.actor_id for e in entries if e.actor_id}
    )).all()} if entries else {}
    return render_template("admin_audit.html", entries=entries, actions=actions, selected=action, users=users,
                           retention_days=privacy.AUDIT_LOG_RETENTION.days)


@app.route("/admin/uploads/<filename>")
@admin_required
def admin_upload(filename):
    """Serve an uploaded ID document to admins only."""
    safe_name = secure_filename(filename)
    if safe_name != filename:
        abort(404)
    profile = WorkerProfile.query.filter_by(id_document_filename=filename).first()
    credential = None if profile else WorkerCredential.query.filter_by(document_filename=filename).first()
    if profile is None and credential is None:
        abort(404)  # only serve files that still belong to someone
    if profile is not None:
        privacy.audit("viewed_id_document", current_user(), "user", profile.user_id, commit=True)
    else:
        privacy.audit("viewed_credential_document", current_user(), "user", credential.user_id,
                      detail=credential.credential_type, commit=True)
    response = send_from_directory(app.config["UPLOAD_FOLDER"], filename)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/jobs/<int:job_id>/review", methods=["GET", "POST"])
@login_required
def leave_review(job_id):
    """Allow completed-job participants to review the other party once."""
    job = db.get_or_404(Job, job_id)
    user = current_user()
    accepted_workers = [application.worker for application in job.applications if application.status == "accepted"]
    if job.status != "completed" or (user.id != job.owner_id and user not in accepted_workers):
        flash("Reviews are only available to completed-job participants.")
        return redirect(url_for("choose_role"))
    reviewees = accepted_workers if user.id == job.owner_id else [job.owner]
    if request.method == "POST":
        try:
            reviewee_id = int(request.form["reviewee_id"])
            rating = int(request.form["rating"])
            if reviewee_id == user.id:
                flash("You cannot review yourself.")
                return redirect(url_for("leave_review", job_id=job.id))
            if reviewee_id not in {person.id for person in reviewees} or rating not in range(1, 6):
                raise ValueError
        except (KeyError, ValueError):
            flash("Choose a valid person and rating from 1 to 5.")
            return redirect(url_for("leave_review", job_id=job.id))
        if Review.query.filter_by(job_id=job.id, reviewer_id=user.id, reviewee_id=reviewee_id).first():
            flash("You have already reviewed this person for this job.")
        else:
            db.session.add(
                Review(
                    job_id=job.id,
                    reviewer_id=user.id,
                    reviewee_id=reviewee_id,
                    rating=rating,
                    comment=request.form.get("comment", "").strip() or None,
                )
            )
            db.session.commit()
            flash("Thanks for your review.")
        return redirect(url_for("owner_dashboard" if user.id == job.owner_id else "worker_dashboard"))
    return render_template("review.html", job=job, reviewees=reviewees, user=user)


if __name__ == "__main__":
    # Debug mode exposes an interactive code console, so it is opt-in only.
    app.run(
        debug=os.environ.get("FLASK_DEBUG", "").lower() in ("1", "true", "yes"),
        port=int(os.environ.get("PORT", "5000")),
    )
