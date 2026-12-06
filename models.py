"""Database tables used by the WorkTap marketplace."""

from datetime import datetime, timezone

from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import check_password_hash, generate_password_hash

# This single ORM object is connected to the Flask app in app.py.
db = SQLAlchemy()


def utc_now():
    """Naive UTC timestamp (replaces the deprecated datetime.utcnow)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class User(db.Model):
    """An account that can hire, work, or do both at different times."""

    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    # Email is now the unique login identifier instead of a phone number.
    email = db.Column(db.String(255), nullable=False, unique=True, index=True)
    name = db.Column(db.String(120), nullable=False)
    # Store a hash, not the password itself, so a database leak cannot reveal it.
    password_hash = db.Column(db.String(256), nullable=False)
    # Admin rights are granted explicitly (``flask --app app make-admin EMAIL``),
    # never inferred from an email address, because signup does not verify email.
    is_admin = db.Column(db.Boolean, nullable=False, default=False)
    # Mobile number in E.164 form (e.g. +919876543210). Verified by SMS one-time code;
    # every account needs a verified phone before it can hire or work.
    phone = db.Column(db.String(20), nullable=True, unique=True, index=True)
    phone_verified = db.Column(db.Boolean, nullable=False, default=False)
    email_verified = db.Column(db.Boolean, nullable=False, default=False)
    # Bumped on password reset so every existing login session is signed out.
    session_version = db.Column(db.Integer, nullable=False, default=0)
    # Notification channel preferences. In-app notifications are always on.
    notify_sms = db.Column(db.Boolean, nullable=False, default=True)
    notify_whatsapp = db.Column(db.Boolean, nullable=False, default=False)
    notify_email = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, default=utc_now, nullable=False)
    # Privacy (DPDP Act 2023): which policy version the person agreed to, and when.
    consent_version = db.Column(db.String(20), nullable=True)
    consent_at = db.Column(db.DateTime, nullable=True)
    # Set when the person deletes their account; their personal data is erased then,
    # and the row stays only so the other side's jobs/payments/reviews still add up.
    deleted_at = db.Column(db.DateTime, nullable=True)

    # These relationships make user.owner_profile and user.worker_profile easy
    # to use in Python. uselist=False enforces the one-profile-per-user idea.
    owner_profile = db.relationship("OwnerProfile", back_populates="user", uselist=False)
    worker_profile = db.relationship("WorkerProfile", back_populates="user", uselist=False)

    def set_password(self, password):
        """Hash password before saving it to the password_hash column."""
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        """Safely compare a submitted password to the stored hash."""
        return check_password_hash(self.password_hash, password)


class OwnerProfile(db.Model):
    """Extra business details for a user acting as an owner."""

    __tablename__ = "owner_profiles"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, unique=True)
    business_name = db.Column(db.String(150), nullable=False)
    business_type = db.Column(db.String(100), nullable=False)
    address = db.Column(db.String(255), nullable=False)
    # Legacy column, no longer shown: payments always go to the worker's UPI ID.
    upi_id = db.Column(db.String(100), nullable=True)
    # Saved address for re-use across job postings
    saved_address = db.Column(db.String(255), nullable=True)
    saved_latitude = db.Column(db.Float, nullable=True)
    saved_longitude = db.Column(db.Float, nullable=True)

    user = db.relationship("User", back_populates="owner_profile")


class WorkerProfile(db.Model):
    """Extra information that helps owners evaluate a potential worker."""

    __tablename__ = "worker_profiles"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, unique=True)
    bio = db.Column(db.Text, nullable=False)
    skills = db.Column(db.Text, nullable=False)
    availability = db.Column(db.Text, nullable=False)
    # Coordinates are optional: a worker can use WorkTap without sharing location.
    latitude = db.Column(db.Float, nullable=True)
    longitude = db.Column(db.Float, nullable=True)
    # UPI VPA where this worker receives payment from job owners.
    upi_id = db.Column(db.String(100), nullable=True)
    id_document_filename = db.Column(db.String(255), nullable=True)
    verification_status = db.Column(db.String(20), nullable=False, default="unverified")
    # When the ID was approved; the document itself is deleted after the retention period.
    verified_at = db.Column(db.DateTime, nullable=True)

    user = db.relationship("User", back_populates="worker_profile")


class Job(db.Model):
    """An on-site daily shift or multi-day micro-gig/task posted by an owner."""

    __tablename__ = "jobs"

    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    title = db.Column(db.String(150), nullable=False)
    description = db.Column(db.Text, nullable=False)
    category = db.Column(db.String(100), nullable=False)
    # "shift" = On-Site Daily Shift; "task" = Multi-Day Project / Task
    job_mode = db.Column(db.String(20), nullable=False, default="shift")
    is_urgent = db.Column(db.Boolean, nullable=False, default=False)
    is_remote = db.Column(db.Boolean, nullable=False, default=False)
    # A readable value such as "Half day" or "3 days" from the posting form.
    duration = db.Column(db.String(50), nullable=False, default="Not specified")
    # Estimated pay per worker in rupees. For fixed jobs this is the agreed amount;
    # for hourly/daily/per-unit jobs it is pay_rate × estimated_units, and the real
    # amount is settled at completion from the units actually worked.
    pay = db.Column(db.Integer, nullable=False)
    pay_type = db.Column(db.String(20), nullable=False, default="fixed")  # fixed, hourly, daily, per_unit
    pay_rate = db.Column(db.Integer, nullable=True)
    pay_unit = db.Column(db.String(30), nullable=True)  # e.g. "delivery" for per-unit jobs
    estimated_units = db.Column(db.Float, nullable=True)
    overtime_multiplier = db.Column(db.Float, nullable=True)  # hourly only, e.g. 1.5
    # Field-specific extras (JSON, e.g. {"subject": "Maths"}) and required credential keys (comma-separated).
    details = db.Column(db.Text, nullable=True)
    required_credentials = db.Column(db.String(255), nullable=True)
    slots_needed = db.Column(db.Integer, nullable=False)
    slots_filled = db.Column(db.Integer, nullable=False, default=0)
    location = db.Column(db.String(255), nullable=False)
    # A job may have a written location without precise map coordinates.
    latitude = db.Column(db.Float, nullable=True)
    longitude = db.Column(db.Float, nullable=True)
    date_needed = db.Column(db.Date, nullable=False)
    # Strings accept the browser's time input directly; a later version can
    # change these to Time columns if it needs time calculations.
    start_time = db.Column(db.String(10), nullable=False)
    end_time = db.Column(db.String(10), nullable=False)
    status = db.Column(db.String(20), nullable=False, default="open")
    created_at = db.Column(db.DateTime, default=utc_now, nullable=False)

    owner = db.relationship("User", backref=db.backref("posted_jobs", lazy=True))
    applications = db.relationship(
        "Application", back_populates="job", cascade="all, delete-orphan", lazy=True
    )
    reviews = db.relationship("Review", back_populates="job", cascade="all, delete-orphan")
    payments = db.relationship("Payment", back_populates="job", cascade="all, delete-orphan")


class Application(db.Model):
    """A worker's request to fill one slot on a shift or task."""

    __tablename__ = "applications"
    # One worker should not be able to apply to the same job twice.
    __table_args__ = (db.UniqueConstraint("job_id", "worker_id", name="unique_job_application"),)

    id = db.Column(db.Integer, primary_key=True)
    job_id = db.Column(db.Integer, db.ForeignKey("jobs.id"), nullable=False)
    worker_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    status = db.Column(db.String(20), nullable=False, default="pending")
    # Optional short note/pitch when applying (especially useful for multi-day tasks).
    pitch = db.Column(db.Text, nullable=True)
    # 4-digit check-in/check-out handshake codes generated when accepted.
    start_otp = db.Column(db.String(4), nullable=True)
    end_otp = db.Column(db.String(4), nullable=True)
    # Shift attendance lifecycle: "hired" -> "checked_in" -> "completed",
    # or "no_show" when the owner reports the worker never came.
    shift_stage = db.Column(db.String(20), nullable=False, default="hired")
    # How attendance was settled: "otp" (Start + End codes) or "owner" (owner confirmed by hand).
    attendance_method = db.Column(db.String(10), nullable=True)
    no_show_marked_at = db.Column(db.DateTime, nullable=True)
    # Pay settled when the job is completed: units actually worked, resulting amount, and any tip.
    actual_units = db.Column(db.Float, nullable=True)
    final_amount = db.Column(db.Integer, nullable=True)
    tip_amount = db.Column(db.Integer, nullable=False, default=0)
    # Wrong OTP guesses; check-in locks at MAX_OTP_ATTEMPTS until the owner issues new codes.
    otp_failed_attempts = db.Column(db.Integer, nullable=False, default=0)
    # Set once the "your shift starts soon" reminder has gone out.
    reminder_sent_at = db.Column(db.DateTime, nullable=True)
    applied_at = db.Column(db.DateTime, default=utc_now, nullable=False)

    job = db.relationship("Job", back_populates="applications")
    worker = db.relationship("User", backref=db.backref("applications", lazy=True))
    payments = db.relationship("Payment", back_populates="application", cascade="all, delete-orphan")


class Payment(db.Model):
    """Tracks direct UPI payment coordination between owner and worker.

    WorkTap never holds or transfers money — it only records status that
    participants report after paying/receiving via UPI.
    """

    __tablename__ = "payments"

    id = db.Column(db.Integer, primary_key=True)
    job_id = db.Column(db.Integer, db.ForeignKey("jobs.id"), nullable=False)
    application_id = db.Column(db.Integer, db.ForeignKey("applications.id"), nullable=False)
    amount = db.Column(db.Integer, nullable=False)
    payment_type = db.Column(db.String(20), nullable=False)  # "advance" or "remaining"
    status = db.Column(db.String(20), nullable=False, default="pending")  # pending, sent, confirmed
    created_at = db.Column(db.DateTime, default=utc_now, nullable=False)

    job = db.relationship("Job", back_populates="payments")
    application = db.relationship("Application", back_populates="payments")


class Review(db.Model):
    """Feedback between an owner and an accepted worker after a completed job."""

    __tablename__ = "reviews"
    # Including both people means an owner can review each accepted worker once.
    __table_args__ = (db.UniqueConstraint("job_id", "reviewer_id", "reviewee_id", name="unique_job_review_direction"),)

    id = db.Column(db.Integer, primary_key=True)
    job_id = db.Column(db.Integer, db.ForeignKey("jobs.id"), nullable=False)
    reviewer_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    reviewee_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    rating = db.Column(db.Integer, nullable=False)
    comment = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=utc_now, nullable=False)

    job = db.relationship("Job", back_populates="reviews")
    reviewer = db.relationship("User", foreign_keys=[reviewer_id], backref="reviews_written")
    reviewee = db.relationship("User", foreign_keys=[reviewee_id], backref="reviews_received")


class VerificationCode(db.Model):
    """A short-lived one-time code sent by SMS or email.

    Only an HMAC of the code is stored, so a database leak does not reveal
    usable codes. Purposes: "verify_phone" and "reset_password".
    """

    __tablename__ = "verification_codes"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    purpose = db.Column(db.String(30), nullable=False)
    channel = db.Column(db.String(10), nullable=False)  # "sms" or "email"
    destination = db.Column(db.String(255), nullable=False)
    code_hash = db.Column(db.String(64), nullable=False)
    attempts = db.Column(db.Integer, nullable=False, default=0)
    expires_at = db.Column(db.DateTime, nullable=False)
    consumed_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=utc_now, nullable=False)

    user = db.relationship("User", backref=db.backref("verification_codes", lazy=True, cascade="all, delete-orphan"))


class Notification(db.Model):
    """An in-app notification; external copies are queued as NotificationDelivery rows."""

    __tablename__ = "notifications"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    kind = db.Column(db.String(40), nullable=False)
    title = db.Column(db.String(150), nullable=False)
    body = db.Column(db.Text, nullable=False)
    link = db.Column(db.String(255), nullable=True)  # app-relative path, e.g. /dashboard/worker
    created_at = db.Column(db.DateTime, default=utc_now, nullable=False, index=True)
    read_at = db.Column(db.DateTime, nullable=True)

    user = db.relationship("User", backref=db.backref("notifications", lazy=True, cascade="all, delete-orphan"))
    deliveries = db.relationship("NotificationDelivery", back_populates="notification", cascade="all, delete-orphan")


class NotificationDelivery(db.Model):
    """One attempt-tracked copy of a notification over SMS, WhatsApp or email."""

    __tablename__ = "notification_deliveries"

    id = db.Column(db.Integer, primary_key=True)
    notification_id = db.Column(db.Integer, db.ForeignKey("notifications.id"), nullable=False, index=True)
    channel = db.Column(db.String(10), nullable=False)  # sms, whatsapp, email
    destination = db.Column(db.String(255), nullable=False)
    # pending -> sending -> sent | failed (after retries)
    status = db.Column(db.String(10), nullable=False, default="pending", index=True)
    attempts = db.Column(db.Integer, nullable=False, default=0)
    last_error = db.Column(db.String(255), nullable=True)
    next_attempt_at = db.Column(db.DateTime, default=utc_now, nullable=False)
    sent_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=utc_now, nullable=False)

    notification = db.relationship("Notification", back_populates="deliveries")


class Dispute(db.Model):
    """A problem one side of a job raises about the other, resolved by an admin."""

    __tablename__ = "disputes"

    id = db.Column(db.Integer, primary_key=True)
    application_id = db.Column(db.Integer, db.ForeignKey("applications.id"), nullable=False, index=True)
    raised_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    against_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    reason = db.Column(db.String(40), nullable=False)
    description = db.Column(db.Text, nullable=False)
    # open -> upheld (raiser was right) | rejected (raiser was wrong) | withdrawn
    status = db.Column(db.String(20), nullable=False, default="open", index=True)
    resolution_note = db.Column(db.Text, nullable=True)
    resolved_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=utc_now, nullable=False)
    resolved_at = db.Column(db.DateTime, nullable=True)

    application = db.relationship("Application", backref=db.backref("disputes", lazy=True, cascade="all, delete-orphan"))
    raised_by = db.relationship("User", foreign_keys=[raised_by_id])
    against = db.relationship("User", foreign_keys=[against_id])
    resolved_by = db.relationship("User", foreign_keys=[resolved_by_id])


class WorkerCredential(db.Model):
    """A licence or certificate a worker uploaded, checked by an admin."""

    __tablename__ = "worker_credentials"
    __table_args__ = (db.UniqueConstraint("user_id", "credential_type", name="unique_worker_credential"),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    credential_type = db.Column(db.String(40), nullable=False)
    document_filename = db.Column(db.String(255), nullable=True)
    reference = db.Column(db.String(60), nullable=True)  # e.g. licence number
    expires_on = db.Column(db.Date, nullable=True)
    status = db.Column(db.String(20), nullable=False, default="pending")  # pending, verified, rejected
    review_note = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=utc_now, nullable=False)
    reviewed_at = db.Column(db.DateTime, nullable=True)

    user = db.relationship("User", backref=db.backref("credentials", lazy=True, cascade="all, delete-orphan"))


class AuditLog(db.Model):
    """Append-only record of sensitive actions (admins viewing IDs, reviews, deletions)."""

    __tablename__ = "audit_logs"

    id = db.Column(db.Integer, primary_key=True)
    actor_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)  # None = system/CLI
    action = db.Column(db.String(50), nullable=False, index=True)
    target_type = db.Column(db.String(30), nullable=True)
    target_id = db.Column(db.Integer, nullable=True)
    detail = db.Column(db.String(255), nullable=True)
    ip_address = db.Column(db.String(45), nullable=True)
    created_at = db.Column(db.DateTime, default=utc_now, nullable=False, index=True)

    actor = db.relationship("User", foreign_keys=[actor_id])
