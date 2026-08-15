"""Routes and application setup for the TempWork marketplace."""

import os
from datetime import datetime
from functools import wraps

from flask import Flask, flash, redirect, render_template, request, session, url_for

from models import Application, Job, OwnerProfile, User, WorkerProfile, db

app = Flask(__name__)

# Sessions are signed with this secret. Set SECRET_KEY in .env for a real app;
# the fallback is only convenient while learning locally.
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "tempwork-development-secret")
app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///tempwork.db"
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

# Attach the shared ORM object to this Flask application.
db.init_app(app)

# Create missing tables on startup. create_all does not update existing tables,
# so schema changes require a migration or a fresh local database (see README-style note below).
with app.app_context():
    db.create_all()


def login_required(view):
    """Redirect anonymous visitors before they can run a protected route.

    The decorator wraps a route function. Every time that route is requested,
    it first checks the signed session cookie for user_id. Reuse @login_required
    on future pages that should only be visible to logged-in users.
    """

    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if session.get("user_id") is None:
            flash("Please log in to continue.")
            return redirect(url_for("login"))
        return view(*args, **kwargs)

    return wrapped_view


def current_user():
    """Look up the logged-in User from the id stored in the session."""
    return db.session.get(User, session["user_id"])


@app.route("/")
def home():
    """Send visitors to a useful starting point based on login state."""
    return redirect(url_for("choose_role" if session.get("user_id") else "login"))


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
    session.clear()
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
    if not bio or not skills or not availability:
        flash("Please complete every profile field.")
        return redirect(url_for("complete_worker_profile"))
    if profile is None:
        profile = WorkerProfile(user_id=user.id, bio=bio, skills=skills, availability=availability)
        db.session.add(profile)
    else:
        profile.bio, profile.skills, profile.availability = bio, skills, availability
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
    if not business_name or not business_type or not address:
        flash("Please complete every profile field.")
        return redirect(url_for("complete_owner_profile"))
    if profile is None:
        profile = OwnerProfile(user_id=user.id, business_name=business_name,
                               business_type=business_type, address=address)
        db.session.add(profile)
    else:
        profile.business_name, profile.business_type, profile.address = business_name, business_type, address
    db.session.commit()
    flash("Owner profile saved.")
    return redirect(url_for("owner_dashboard"))


@app.route("/dashboard/worker")
@login_required
def worker_dashboard():
    """Show open work and earnings from the user's completed accepted jobs."""
    user = current_user()
    open_jobs = Job.query.filter_by(status="open").order_by(Job.created_at.desc()).all()
    total_earnings = (
        db.session.query(db.func.coalesce(db.func.sum(Job.pay), 0))
        .join(Application, Application.job_id == Job.id)
        .filter(Application.worker_id == user.id,
                Application.status == "accepted", Job.status == "completed")
        .scalar()
    )
    return render_template("dashboard_worker.html", user=user, open_jobs=open_jobs,
                           total_earnings=total_earnings)


@app.route("/jobs/<int:job_id>/apply", methods=["POST"])
@login_required
def apply_to_job(job_id):
    """Allow a worker to apply once, but never to a filled/non-open job."""
    user = current_user()
    job = db.get_or_404(Job, job_id)
    if user.worker_profile is None:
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


@app.route("/dashboard/owner", methods=["GET", "POST"])
@login_required
def owner_dashboard():
    """Show an owner's jobs and create a job from the posting form."""
    user = current_user()
    if request.method == "POST":
        if user.owner_profile is None:
            flash("Complete your owner profile before posting a job.")
            return redirect(url_for("complete_owner_profile"))
        try:
            job = Job(
                owner_id=user.id,
                title=request.form["title"].strip(), description=request.form["description"].strip(),
                category=request.form["category"].strip(), pay=int(request.form["pay"]),
                slots_needed=int(request.form["slots_needed"]), location=request.form["location"].strip(),
                date_needed=datetime.strptime(request.form["date_needed"], "%Y-%m-%d").date(),
                start_time=request.form["start_time"], end_time=request.form["end_time"],
            )
            if not all([job.title, job.description, job.category, job.location]) or job.pay < 0 or job.slots_needed < 1:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            flash("Provide all job details. Pay must be zero or more and slots must be at least one.")
        else:
            db.session.add(job)
            db.session.commit()
            flash("Job posted.")
        return redirect(url_for("owner_dashboard"))

    jobs = Job.query.filter_by(owner_id=user.id).order_by(Job.created_at.desc()).all()
    return render_template("dashboard_owner.html", user=user, jobs=jobs)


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
        # This prevents overfilling even if two people try to accept at once.
        flash("This job is filled and cannot accept more applicants.")
    else:
        application.status = "accepted" if action == "accept" else "rejected"
        if action == "accept":
            job.slots_filled += 1
            if job.slots_filled == job.slots_needed:
                job.status = "filled"
        db.session.commit()
        flash(f"Application {application.status}.")
    return redirect(url_for("owner_dashboard"))


if __name__ == "__main__":
    # Debug mode is useful locally but must be disabled before production.
    app.run(debug=True)
