"""Routes and application setup for the TempWork marketplace."""

import json
import os
import urllib.request
import uuid
from math import asin, cos, radians, sin, sqrt
from datetime import date, datetime
from functools import wraps
from urllib.parse import quote

from dotenv import load_dotenv
from flask import Flask, abort, flash, jsonify, redirect, render_template, request, send_from_directory, session, url_for
from flask_wtf.csrf import CSRFProtect
from sqlalchemy import text
from werkzeug.utils import secure_filename

from models import Application, Job, OwnerProfile, Payment, Review, User, WorkerProfile, db

load_dotenv()

app = Flask(__name__, instance_relative_config=True)

# Sessions are signed with this secret. Set SECRET_KEY in .env for a real app;
# the fallback is only convenient while learning locally.
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "tempwork-development-secret")
app.config["SQLALCHEMY_DATABASE_URI"] = os.environ.get("DATABASE_URL", "sqlite:///tempwork.db")
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["UPLOAD_FOLDER"] = os.path.join(app.instance_path, "uploads")
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024  # 5 MB ID uploads
ALLOWED_ID_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp", "pdf"}

class AdminEmailList(list):
    """List of admin emails supporting add/discard for set-like tests."""

    def add(self, email):
        if email not in self:
            self.append(email)

    def discard(self, email):
        if email in self:
            self.remove(email)


# Comma-separated admin emails, loaded from environment.
# Set in .env:  ADMIN_EMAILS=admin@example.com,other@example.com
ADMIN_EMAILS = AdminEmailList(
    email.strip()
    for email in os.environ.get("ADMIN_EMAILS", "").split(",")
    if email.strip()
)

JOB_CATEGORIES = (
    "Hospitality", "Retail", "Cleaning", "Home Services", "Software/IT",
    "Hardware/Technical", "Delivery", "Event Staff", "Tutoring/Education", "Other",
)
DURATION_PRESETS = ("1 hour", "Half day", "1 day", "2 days", "1 week", "2 weeks", "1 month")
JOBS_PAGE_SIZE = 20

db.init_app(app)
csrf = CSRFProtect(app)
os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)

with app.app_context():
    db.create_all()
    if db.engine.dialect.name == "sqlite":
        required_columns = {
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
            },
        }
        for table_name, new_columns in required_columns.items():
            columns = {row[1] for row in db.session.execute(text(f"PRAGMA table_info({table_name})"))}
            for column_name, column_type in new_columns.items():
                if column_name not in columns:
                    db.session.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}"))
        db.session.commit()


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
        "is_admin": user.email in ADMIN_EMAILS if user else False,
        "logged_in_user": user,
        "today": date.today(),
    }


def average_rating(user_id):
    """Return a user's received-review average, or None until they have reviews."""
    return db.session.query(db.func.avg(Review.rating)).filter_by(reviewee_id=user_id).scalar()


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
    worker_name = quote(worker.name)
    note = quote(f"TempWork {payment_type} payment")
    return f"upi://pay?pa={upi_id}&pn={worker_name}&am={amount}&cu=INR&tn={note}"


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
    for job in open_jobs:
        distance = None
        if (
            worker_profile
            and worker_profile.latitude is not None
            and worker_profile.longitude is not None
            and job.latitude is not None
            and job.longitude is not None
        ):
            distance = haversine_km(
                worker_profile.latitude, worker_profile.longitude, job.latitude, job.longitude
            )
        jobs_with_distance.append(
            {"job": job, "distance": distance, "owner_rating": average_rating(job.owner_id)}
        )
    jobs_with_distance.sort(key=lambda item: (item["distance"] is None, item["distance"] or 0))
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
    return db.session.get(User, user_id)


def login_required(view):
    """Redirect anonymous visitors before they can run a protected route."""

    @wraps(view)
    def wrapped_view(*args, **kwargs):
        user = current_user()
        if user is None:
            session.pop("user_id", None)
            flash("Please log in to continue.")
            return redirect(url_for("login"))
        return view(*args, **kwargs)

    return wrapped_view


def admin_required(view):
    """Restrict a route to emails listed in ADMIN_EMAILS."""

    @wraps(view)
    @login_required
    def wrapped_view(*args, **kwargs):
        user = current_user()
        if not user or user.email not in ADMIN_EMAILS:
            flash("You do not have access to that page.")
            return redirect(url_for("choose_role"))
        return view(*args, **kwargs)

    return wrapped_view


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
    """Create an email-based account; profiles are chosen later."""
    if request.method == "GET":
        return render_template("signup.html")

    name = request.form.get("name", "").strip()
    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")
    if not name or not email or not password:
        flash("Please complete every field.")
        return redirect(url_for("signup"))
    if User.query.filter_by(email=email).first():
        flash("That email address is already registered. Please log in instead.")
        return redirect(url_for("login"))

    user = User(name=name, email=email)
    user.set_password(password)
    db.session.add(user)
    db.session.commit()
    flash("Account created. Please log in.")
    return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    """Authenticate by email and save only the user's id in the session."""
    if request.method == "GET":
        return render_template("login.html")

    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")
    user = User.query.filter_by(email=email).first()
    if user is None or not user.check_password(password):
        flash("Incorrect email or password.")
        return redirect(url_for("login"))

    session["user_id"] = user.id
    flash(f"Welcome back, {user.name}!")
    return redirect(url_for("choose_role"))


@app.route("/logout")
def logout():
    """Remove the login id from the session to log the current user out."""
    session.pop("user_id", None)
    flash("You have been logged out.")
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
    if request.method == "GET":
        return render_template("complete_worker_profile.html", profile=profile)

    bio = request.form.get("bio", "").strip()
    skills = request.form.get("skills", "").strip()
    availability = request.form.get("availability", "").strip()
    upi_id = request.form.get("upi_id", "").strip()
    if not bio or not skills or not availability:
        flash("Please complete every profile field.")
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
    if request.method == "GET":
        return render_template("complete_owner_profile.html", profile=profile)

    business_name = request.form.get("business_name", "").strip()
    business_type = request.form.get("business_type", "").strip()
    address = request.form.get("address", "").strip()
    upi_id = request.form.get("upi_id", "").strip()
    if not business_name or not business_type or not address:
        flash("Please complete every required profile field.")
        return redirect(url_for("complete_owner_profile"))
    if profile is None:
        profile = OwnerProfile(
            user_id=user.id,
            business_name=business_name,
            business_type=business_type,
            address=address,
            upi_id=upi_id or None,
        )
        db.session.add(profile)
    else:
        profile.business_name = business_name
        profile.business_type = business_type
        profile.address = address
        profile.upi_id = upi_id or None
    db.session.commit()
    flash("Owner profile saved.")
    return redirect(url_for("owner_dashboard"))


@app.route("/dashboard/worker")
@login_required
def worker_dashboard():
    """Show open work, UPI payment status, and earnings from completed jobs."""
    user = current_user()
    limit = max(JOBS_PAGE_SIZE, request.args.get("limit", JOBS_PAGE_SIZE, type=int))
    all_open_jobs = Job.query.filter_by(status="open").order_by(Job.created_at.desc()).all()
    total_open_jobs = len(all_open_jobs)
    paginated_jobs = all_open_jobs[:limit]
    nearby_jobs, within_fifteen_jobs, other_jobs, _ = group_jobs_by_distance(
        user.worker_profile, paginated_jobs
    )
    has_more_jobs = total_open_jobs > limit
    next_limit = limit + JOBS_PAGE_SIZE

    my_applications = (
        Application.query.filter_by(worker_id=user.id).order_by(Application.applied_at.desc()).all()
    )

    # Earnings = completed accepted job pay totals (what jobs owe on paper).
    # Confirmed UPI = payments the worker has manually confirmed receiving.
    total_earnings = (
        db.session.query(db.func.coalesce(db.func.sum(Job.pay), 0))
        .join(Application, Application.job_id == Job.id)
        .filter(
            Application.worker_id == user.id,
            Application.status == "accepted",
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
        other_jobs=other_jobs,
        my_applications=my_applications,
        total_earnings=total_earnings,
        confirmed_payments_total=confirmed_payments_total,
        pending_payments=pending_payments,
        has_more_jobs=has_more_jobs,
        next_limit=next_limit,
        jobs_limit=limit,
        total_open_jobs=total_open_jobs,
    )


@app.route("/jobs/<int:job_id>/apply", methods=["POST"])
@login_required
def apply_to_job(job_id):
    """Allow a worker to apply once, but never to a filled/non-open job."""
    user = current_user()
    job = db.get_or_404(Job, job_id)
    if user.id == job.owner_id:
        flash("You cannot apply to your own job.")
    elif user.worker_profile is None:
        flash("Complete your worker profile before applying.")
    elif job.status != "open":
        flash("This job is no longer accepting applications.")
    elif Application.query.filter_by(job_id=job.id, worker_id=user.id).first():
        flash("You have already applied to this job.")
    else:
        db.session.add(Application(job_id=job.id, worker_id=user.id))
        db.session.commit()
        flash("Application sent.")
    return redirect(url_for("worker_dashboard"))


@app.route("/dashboard/owner")
@login_required
def owner_dashboard():
    """Show an owner's existing jobs, applications, and pending payment links."""
    user = current_user()
    jobs = Job.query.filter_by(owner_id=user.id).order_by(Job.created_at.desc()).all()
    applicant_ratings = {
        application.worker_id: average_rating(application.worker_id)
        for job in jobs
        for application in job.applications
    }
    pending_payments_by_application = {}
    for job in jobs:
        for application in job.applications:
            pending = Payment.query.filter_by(
                application_id=application.id, status="pending"
            ).order_by(Payment.created_at.desc()).first()
            if pending:
                pending_payments_by_application[application.id] = pending
    return render_template(
        "dashboard_owner.html",
        user=user,
        jobs=jobs,
        applicant_ratings=applicant_ratings,
        pending_payments_by_application=pending_payments_by_application,
    )


@app.route("/dashboard/owner/post-job", methods=["GET", "POST"])
@login_required
def post_job():
    """Display and process the dedicated job-posting page."""
    user = current_user()
    if user.owner_profile is None:
        flash("Complete your owner profile before posting a job.")
        return redirect(url_for("complete_owner_profile"))
    if request.method == "GET":
        return render_template("post_job.html", owner_profile=user.owner_profile)

    try:
        latitude, longitude = optional_coordinates(request.form)
        duration = selected_duration(request.form)
        category = request.form.get("category", "").strip()
        if category == "Other":
            custom_category = request.form.get("custom_category", "").strip()
            if not custom_category:
                raise ValueError("Please specify your category.")
            category = custom_category
        elif category not in JOB_CATEGORIES:
            raise ValueError("Choose a valid job category.")

        location = request.form.get("location", "").strip()
        if not location:
            raise ValueError("Location is required.")

        job = Job(
            owner_id=user.id,
            title=request.form["title"].strip(),
            description=request.form["description"].strip(),
            category=category,
            duration=duration,
            pay=int(request.form["pay"]),
            slots_needed=int(request.form["slots_needed"]),
            location=location,
            date_needed=datetime.strptime(request.form["date_needed"], "%Y-%m-%d").date(),
            start_time=request.form["start_time"],
            end_time=request.form["end_time"],
            latitude=latitude,
            longitude=longitude,
        )
        if not all([job.title, job.description, job.category, job.location]) or job.pay < 0 or job.slots_needed < 1:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        flash("Provide all job details. Pay must be zero or more and slots must be at least one.")
        return redirect(url_for("post_job"))

    if request.form.get("save_address") in ("yes", "1", "true", "on") and user.owner_profile:
        user.owner_profile.saved_address = location
        user.owner_profile.saved_latitude = latitude
        user.owner_profile.saved_longitude = longitude

    db.session.add(job)
    db.session.commit()
    flash("Job posted.")
    return redirect(url_for("owner_dashboard"))


@app.route("/api/geocode/reverse")
@login_required
def geocode_reverse():
    """Reverse-geocode latitude & longitude using OpenStreetMap Nominatim."""
    lat = request.args.get("lat", "").strip()
    lon = request.args.get("lon", "").strip()
    if not lat or not lon:
        return jsonify({"error": "Missing coordinates"}), 400
    try:
        float(lat)
        float(lon)
    except ValueError:
        return jsonify({"error": "Invalid coordinates"}), 400

    url = f"https://nominatim.openstreetmap.org/reverse?format=jsonv2&lat={quote(lat)}&lon={quote(lon)}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "TempWork-Marketplace/1.0 (contact@tempwork.app)"},
    )
    try:
        with urllib.request.urlopen(req, timeout=6) as response:
            data = json.loads(response.read().decode("utf-8"))
            return jsonify({
                "address": data.get("display_name", ""),
                "lat": float(data.get("lat", lat)),
                "lon": float(data.get("lon", lon)),
            })
    except Exception as error:
        return jsonify({"error": f"Geocoding service unavailable: {str(error)}"}), 502


@app.route("/api/geocode/search")
@login_required
def geocode_search():
    """Forward-geocode address or area query using OpenStreetMap Nominatim."""
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify({"error": "Missing query"}), 400

    url = f"https://nominatim.openstreetmap.org/search?format=jsonv2&limit=5&q={quote(q)}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "TempWork-Marketplace/1.0 (contact@tempwork.app)"},
    )
    try:
        with urllib.request.urlopen(req, timeout=6) as response:
            data = json.loads(response.read().decode("utf-8"))
            results = [
                {
                    "display_name": item.get("display_name", ""),
                    "lat": float(item["lat"]) if item.get("lat") else None,
                    "lon": float(item["lon"]) if item.get("lon") else None,
                }
                for item in data[:5]
            ]
            return jsonify({"results": results})
    except Exception as error:
        return jsonify({"error": f"Search service unavailable: {str(error)}"}), 502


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
        application.status = "accepted" if action == "accept" else "rejected"
        if action == "accept":
            job.slots_filled += 1
            if job.slots_filled == job.slots_needed:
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
        flash(f"Application {application.status}.")
    return redirect(url_for("owner_dashboard"))


@app.route("/jobs/<int:job_id>/complete", methods=["POST"])
@login_required
def complete_job(job_id):
    """Let the posting owner close a fully staffed job as completed."""
    job = db.get_or_404(Job, job_id)
    if job.owner_id != current_user().id:
        flash("You can only complete jobs that you posted.")
    elif job.status == "completed":
        flash("This job is already completed.")
    elif job.status == "filled":
        pass  # always allow completing a filled job
    elif job.slots_filled > 0 and job.date_needed <= date.today():
        pass  # allow completing a partially-filled job after the date has passed
    else:
        flash("This job cannot be completed yet. It must be fully filled, or partially filled with the scheduled date passed.")
        return redirect(url_for("owner_dashboard"))
    if job.status != "completed":
        job.status = "completed"
        for application in job.applications:
            if application.status != "accepted":
                continue
            if Payment.query.filter_by(
                application_id=application.id, payment_type="remaining"
            ).first():
                continue
            advance_payment = Payment.query.filter_by(
                application_id=application.id, payment_type="advance"
            ).first()
            adv_amount = advance_payment.amount if advance_payment else advance_amount(job.pay)
            rem_amount = job.pay - adv_amount
            db.session.add(
                Payment(
                    job_id=job.id,
                    application_id=application.id,
                    amount=rem_amount,
                    payment_type="remaining",
                )
            )
        db.session.commit()
        flash("Job marked as completed.")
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
        flash("Payment confirmed as received.")
    return redirect(url_for("view_payment", payment_id=payment.id))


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
        db.session.commit()
        flash(f"{profile.user.name} is now verified.")
    elif action == "reject":
        profile.verification_status = "unverified"
        db.session.commit()
        flash(f"{profile.user.name}'s verification was rejected.")
    else:
        flash("Invalid verification action.")
    return redirect(url_for("admin_verifications"))


@app.route("/admin/uploads/<filename>")
@admin_required
def admin_upload(filename):
    """Serve an uploaded ID document to admins only."""
    safe_name = secure_filename(filename)
    if safe_name != filename:
        abort(404)
    return send_from_directory(app.config["UPLOAD_FOLDER"], filename)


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
    app.run(debug=True)
