"""Verification script for payments, verification, pagination, and bug fixes."""

from datetime import date, timedelta
import os
import re

# Configure an isolated in-memory SQLite database before importing app so
# instance/tempwork.db is never modified or dropped during test runs.
# Set WORKTAP_TEST_DATABASE_URL to run every suite against PostgreSQL instead
# (its tables are dropped and recreated).
os.environ["DATABASE_URL"] = os.environ.get("WORKTAP_TEST_DATABASE_URL", "sqlite:///:memory:")
os.environ.pop("REDIS_URL", None)  # limiter tests opt in to Redis explicitly

from app import (
    MAX_OTP_ATTEMPTS,
    advance_amount,
    app,
    build_upi_link,
    format_inr,
    remaining_amount,
    worker_reliability,
)
from models import Application, Job, OwnerProfile, Payment, Review, User, WorkerProfile, db
from privacy import POLICY_VERSION as CURRENT_POLICY_VERSION


def reset_db():
    db.drop_all()
    db.create_all()


_phone_counter = [9000000000]


def create_user(name, email, password="pass123", phone_verified=True):
    _phone_counter[0] += 1
    user = User(name=name, email=email, phone=f"+91{_phone_counter[0]}", phone_verified=phone_verified,
                consent_version=CURRENT_POLICY_VERSION)
    user.set_password(password)
    db.session.add(user)
    db.session.flush()
    return user


def get_csrf(client, path=None):
    # Tests share one app context, so Flask-WTF would reuse a token cached in `g`
    # from another client's session. Drop it so each client gets its own.
    from flask import g
    g.pop("csrf_token", None)
    if path and not path.endswith(("/apply", "/complete", "/mark-sent", "/confirm", "/approve", "/reject")):
        resp = client.get(path)
        match = re.search(r'name="csrf_token"\s+value="([^"]+)"', resp.get_data(as_text=True))
        if match:
            return match.group(1)
    for try_path in ["/complete-profile/worker", "/complete-profile/owner", "/dashboard/owner", "/dashboard/worker", "/login"]:
        resp = client.get(try_path)
        match = re.search(r'name="csrf_token"\s+value="([^"]+)"', resp.get_data(as_text=True))
        if match:
            return match.group(1)
    return ""


def logout(client):
    """Log out through the CSRF-protected POST endpoint (GET is no longer allowed)."""
    token = get_csrf(client, "/choose-role")
    return client.post("/logout", data={"csrf_token": token})


def post_with_csrf(client, url, data=None, follow_redirects=False, fetch_path=None):
    payload = dict(data or {})
    if "csrf_token" not in payload:
        payload["csrf_token"] = get_csrf(client, fetch_path or url)
    return client.post(url, data=payload, follow_redirects=follow_redirects)


def run_tests():
    app.config["TESTING"] = True
    with app.app_context():
        # Tests drop every table: only ever run them against memory or an explicit test database.
        if "WORKTAP_TEST_DATABASE_URL" in os.environ:
            assert db.engine.url.database and "test" in db.engine.url.render_as_string(hide_password=False).lower(), (
                "WORKTAP_TEST_DATABASE_URL must name a throwaway test database (include 'test' in it)")
        else:
            assert app.config["SQLALCHEMY_DATABASE_URI"] == "sqlite:///:memory:"
            assert str(db.engine.url) == "sqlite:///:memory:", (
                f"Refusing to run tests against non-memory database: {db.engine.url}"
            )
        reset_db()
        admin_email = "admin@test.com"

        client = app.test_client()

        # ---------------------------------------------------------
        # WorkTap Branding & Landing Page Verification
        # ---------------------------------------------------------
        home_resp = client.get("/")
        assert home_resp.status_code == 200
        home_html = home_resp.get_data(as_text=True)
        assert "WorkTap" in home_html, "Landing page must use WorkTap branding"
        assert "TempWork" not in home_html, "Landing page should not contain legacy TempWork branding"

        # ---------------------------------------------------------
        # Bug 8: CSRF Protection Verification
        # ---------------------------------------------------------
        # Direct POST without CSRF token must be rejected with 400 Bad Request
        csrf_block_resp = client.post("/login", data={"email": "nobody@test.com", "password": "pass"})
        assert csrf_block_resp.status_code == 400, "POST without CSRF token must return 400 Bad Request"

        # ---------------------------------------------------------
        # Seed users and profiles
        # ---------------------------------------------------------
        owner = create_user("Owner One", "owner@test.com")
        worker = create_user("Worker One", "worker@test.com")
        admin_user = create_user("Admin", admin_email)
        admin_user.is_admin = True

        db.session.add(
            OwnerProfile(
                user_id=owner.id,
                business_name="Biz",
                business_type="Retail",
                address="123 Main",
                upi_id="owner@upi",
            )
        )
        # Worker initially without UPI ID
        db.session.add(
            WorkerProfile(
                user_id=worker.id,
                bio="Ready to work",
                skills="Retail, Delivery",
                availability="Weekends",
                latitude=12.9716,
                longitude=77.5946,
                upi_id=None,
            )
        )
        job = Job(
            owner_id=owner.id,
            title="Test Job",
            description="Desc",
            category="Retail",
            duration="1 day",
            pay=1000,
            slots_needed=1,
            location="Bengaluru",
            latitude=12.975,
            longitude=77.6,
            date_needed=date.today(),
            start_time="09:00",
            end_time="17:00",
        )
        db.session.add(job)
        db.session.commit()

        # ---------------------------------------------------------
        # Bug 4: Self-application and self-review loophole
        # ---------------------------------------------------------
        post_with_csrf(client, "/login", data={"email": "owner@test.com", "password": "pass123"})
        self_apply_resp = post_with_csrf(client, f"/jobs/{job.id}/apply", follow_redirects=True)
        assert b"You cannot apply to your own job" in self_apply_resp.get_data()
        assert Application.query.filter_by(job_id=job.id, worker_id=owner.id).first() is None
        logout(client)

        # ---------------------------------------------------------
        # Bug 1: Worker sets upi_id on profile form
        # ---------------------------------------------------------
        post_with_csrf(client, "/login", data={"email": "worker@test.com", "password": "pass123"})
        # Update worker profile with upi_id
        save_prof_resp = post_with_csrf(
            client,
            "/complete-profile/worker",
            data={
                "bio": "Experienced retail worker",
                "skills": "Retail, Cashier",
                "availability": "Everyday",
                "upi_id": "worker@upi",
            },
            follow_redirects=True,
        )
        assert save_prof_resp.status_code == 200
        w_profile = WorkerProfile.query.filter_by(user_id=worker.id).first()
        assert w_profile.upi_id == "worker@upi", f"Expected worker@upi, got {w_profile.upi_id}"

        # Apply to job
        post_with_csrf(client, f"/jobs/{job.id}/apply")
        logout(client)

        # Owner accepts application -> advance payment created
        post_with_csrf(client, "/login", data={"email": "owner@test.com", "password": "pass123"})
        app_obj = Application.query.filter_by(job_id=job.id, worker_id=worker.id).first()
        assert app_obj is not None
        post_with_csrf(client, f"/applications/{app_obj.id}/accept")
        advance = Payment.query.filter_by(payment_type="advance").first()
        assert advance is not None
        assert advance.amount == advance_amount(1000) == 300
        assert advance.status == "pending"

        # ---------------------------------------------------------
        # Bug 1: Verify UPI link targets worker's UPI ID & uses WorkTap note
        # ---------------------------------------------------------
        upi_link = build_upi_link(worker, advance.amount, advance.payment_type)
        assert "pa=worker@upi" in upi_link
        assert "owner@upi" not in upi_link
        assert "tn=WorkTap" in upi_link, f"Expected WorkTap UPI note, got {upi_link}"

        resp = client.get(f"/payments/{advance.id}")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "worker@upi" in html
        assert "Mark as Sent" in html
        assert "<svg" in html, "Payment page must render inline server-generated SVG QR code"
        assert "cdn.jsdelivr.net/npm/qrcode" not in html, "Broken external QR CDN script must not be used"
        assert f"pa={w_profile.upi_id}" in html or "worker@upi" in html

        # Verify missing UPI ID displays clear explanatory message
        w_profile.upi_id = None
        db.session.commit()
        resp_missing = client.get(f"/payments/{advance.id}")
        html_missing = resp_missing.get_data(as_text=True)
        assert "has not added a UPI ID to their worker profile yet" in html_missing
        assert "Open UPI payment link" not in html_missing

        # Restore worker UPI ID
        w_profile.upi_id = "worker@upi"
        db.session.commit()

        # Mark sent -> worker confirms
        post_with_csrf(client, f"/payments/{advance.id}/mark-sent")
        advance = db.session.get(Payment, advance.id)
        assert advance.status == "sent"
        logout(client)

        post_with_csrf(client, "/login", data={"email": "worker@test.com", "password": "pass123"})
        resp = client.get(f"/payments/{advance.id}")
        assert b"Confirm Received" in resp.get_data()
        post_with_csrf(client, f"/payments/{advance.id}/confirm")
        assert db.session.get(Payment, advance.id).status == "confirmed"

        # ---------------------------------------------------------
        # Complete job -> remaining payment
        # ---------------------------------------------------------
        logout(client)
        post_with_csrf(client, "/login", data={"email": "owner@test.com", "password": "pass123"})
        # Attendance must be settled before completion; the shift is moved into the past so it has started.
        job.date_needed = date.today() - timedelta(days=1)
        db.session.commit()
        blocked_completion = post_with_csrf(client, f"/jobs/{job.id}/complete", follow_redirects=True)
        assert b"Settle attendance first" in blocked_completion.get_data()
        assert Payment.query.filter_by(payment_type="remaining").first() is None
        post_with_csrf(client, f"/applications/{app_obj.id}/confirm-attendance")
        assert db.session.get(Application, app_obj.id).attendance_method == "owner"
        post_with_csrf(client, f"/jobs/{job.id}/complete")
        remaining = Payment.query.filter_by(payment_type="remaining").first()
        assert remaining is not None
        assert remaining.amount == remaining_amount(1000) == 700

        # Remaining payment UPI link also targets WORKER
        rem_link = build_upi_link(worker, remaining.amount, remaining.payment_type)
        assert "pa=worker@upi" in rem_link

        # ---------------------------------------------------------
        # Bug 2: Partially-filled jobs completion
        # ---------------------------------------------------------
        partial_job = Job(
            owner_id=owner.id,
            title="Shift with 2 slots needed",
            description="Shift happened with 1 worker",
            category="Retail",
            duration="1 day",
            pay=800,
            slots_needed=2,
            slots_filled=0,
            location="Market",
            date_needed=date.today() - timedelta(days=1),  # Past date
            start_time="09:00",
            end_time="17:00",
            status="open",
        )
        db.session.add(partial_job)
        db.session.commit()

        # Worker applies and owner accepts (1 of 2 slots filled)
        logout(client)
        post_with_csrf(client, "/login", data={"email": "worker@test.com", "password": "pass123"})
        post_with_csrf(client, f"/jobs/{partial_job.id}/apply")
        logout(client)

        post_with_csrf(client, "/login", data={"email": "owner@test.com", "password": "pass123"})
        p_app = Application.query.filter_by(job_id=partial_job.id, worker_id=worker.id).first()
        post_with_csrf(client, f"/applications/{p_app.id}/accept")
        db.session.refresh(partial_job)
        assert partial_job.slots_filled == 1
        assert partial_job.status == "open"  # partially filled, not 'filled'

        # Date has passed: owner confirms attendance by hand, then completes
        post_with_csrf(client, f"/applications/{p_app.id}/confirm-attendance")
        comp_resp = post_with_csrf(client, f"/jobs/{partial_job.id}/complete", follow_redirects=True)
        assert b"Job marked as completed" in comp_resp.get_data()
        db.session.refresh(partial_job)
        assert partial_job.status == "completed"

        # Verify remaining payments were generated ONLY for accepted application, NOT unfilled slot
        partial_remaining = Payment.query.filter_by(job_id=partial_job.id, payment_type="remaining").all()
        assert len(partial_remaining) == 1
        assert partial_remaining[0].application_id == p_app.id

        # ---------------------------------------------------------
        # Bug 3: Geocoding fallback & text location handling
        # ---------------------------------------------------------
        # Post job with free text location and no coordinates
        manual_job_data = {
            "title": "Warehouse Helper",
            "description": "Stock shelves",
            "category": "Retail",
            "pay": "600",
            "slots_needed": "1",
            "duration_choice": "1 day",
            "location": "Near Metro Pillar 140, MG Road",
            "latitude": "",
            "longitude": "",
            "date_needed": str(date.today()),
            "start_time": "10:00",
            "end_time": "18:00",
        }
        res_manual = post_with_csrf(client, "/dashboard/owner/post-job", data=manual_job_data, follow_redirects=True)
        assert res_manual.status_code == 200
        man_job = Job.query.filter_by(title="Warehouse Helper").first()
        assert man_job is not None
        assert man_job.location == "Near Metro Pillar 140, MG Road"
        assert man_job.latitude is None
        assert man_job.longitude is None

        # Verify worker dashboard cleanly handles job with no coordinates in "other"
        logout(client)
        post_with_csrf(client, "/login", data={"email": "worker@test.com", "password": "pass123"})
        w_dash = client.get("/dashboard/worker")
        assert w_dash.status_code == 200
        assert "Warehouse Helper" in w_dash.get_data(as_text=True)

        # ---------------------------------------------------------
        # Reviews and self-review protection
        # ---------------------------------------------------------
        # Owner reviews worker for first completed job
        logout(client)
        post_with_csrf(client, "/login", data={"email": "owner@test.com", "password": "pass123"})
        post_with_csrf(
            client,
            f"/jobs/{job.id}/review",
            data={"reviewee_id": worker.id, "rating": "5"},
            follow_redirects=True,
        )
        assert Review.query.filter_by(job_id=job.id, reviewer_id=owner.id).count() == 1

        # Attempting self review must be blocked
        self_rev_resp = post_with_csrf(
            client,
            f"/jobs/{job.id}/review",
            data={"reviewee_id": owner.id, "rating": "5"},
            follow_redirects=True,
        )
        assert b"You cannot review yourself" in self_rev_resp.get_data()

        # ---------------------------------------------------------
        # Bug 7: Admin verification route and .env.example
        # ---------------------------------------------------------
        assert os.path.exists(".env.example"), ".env.example file must exist"
        with open(".env.example", "r", encoding="utf-8") as f:
            env_content = f.read()
            assert "SECRET_KEY=" in env_content
            assert "make-admin" in env_content, ".env.example must explain how to grant admin rights"

        profile = WorkerProfile.query.filter_by(user_id=worker.id).first()
        profile.verification_status = "pending"
        profile.id_document_filename = "test.png"
        db.session.commit()

        logout(client)
        post_with_csrf(client, "/login", data={"email": admin_email, "password": "pass123"})
        resp = client.get("/admin/verifications")
        assert resp.status_code == 200
        post_with_csrf(client, f"/admin/verifications/{profile.id}/approve")
        assert db.session.get(WorkerProfile, profile.id).verification_status == "verified"

        # Non-admin blocked from admin page
        logout(client)
        post_with_csrf(client, "/login", data={"email": "worker@test.com", "password": "pass123"})
        non_admin_resp = client.get("/admin/verifications")
        assert non_admin_resp.status_code in [302, 403, 404]

        # ---------------------------------------------------------
        # INR formatting & pagination
        # ---------------------------------------------------------
        assert format_inr(1000) == "1,000"

        # ---------------------------------------------------------
        # WorkTap: Shift vs Multi-Day Task, Remote Tasks, Pitch,
        # 4-Digit Start & End OTP Handshake, and Reliability Score
        # ---------------------------------------------------------
        fresh_worker = create_user("Fresh Worker", "fresh@test.com")
        db.session.add(
            WorkerProfile(
                user_id=fresh_worker.id,
                bio="Full-stack dev & hospitality helper",
                skills="Hospitality, Software/IT",
                availability="Immediate",
                upi_id="fresh@upi",
            )
        )
        db.session.commit()

        # Brand new worker has "New Talent" reliability badge
        fresh_rel = worker_reliability(fresh_worker.id)
        assert fresh_rel["count"] == 0
        assert fresh_rel["label"] == "New Talent"

        # Owner profile page renders cleanly without unused upi_id input
        logout(client)
        post_with_csrf(client, "/login", data={"email": "owner@test.com", "password": "pass123"})
        owner_prof_resp = client.get("/complete-profile/owner")
        assert owner_prof_resp.status_code == 200
        owner_prof_html = owner_prof_resp.get_data(as_text=True)
        assert 'name="upi_id"' not in owner_prof_html, "Unused owner upi_id input should be removed"
        assert "Worker Mode" in owner_prof_html and "Hirer Mode" in owner_prof_html

        # ---------------------------------------------------------
        # Stage 3: Zero-bias placeholders & blank type-ahead category
        # ---------------------------------------------------------
        post_page_resp = client.get("/dashboard/owner/post-job")
        assert post_page_resp.status_code == 200
        post_page_html = post_page_resp.get_data(as_text=True)
        assert 'placeholder="Enter role or task title"' in post_page_html
        assert 'placeholder="Describe duties, timing, dress code, or deliverables..."' in post_page_html
        assert "Urgent hotel banquet server" not in post_page_html
        assert 'id="category-input"' in post_page_html
        assert 'value=""' in post_page_html
        assert 'id="category-choice"' not in post_page_html, "Legacy pre-selected category <select> should be removed"

        # Custom category string works directly via the blank type-ahead field
        custom_cat_resp = post_with_csrf(
            client,
            "/dashboard/owner/post-job",
            data={
                "job_mode": "task",
                "is_remote": "1",
                "title": "Product Photo Retouching",
                "description": "Color-correct 25 product photos.",
                "category": "Photography",
                "pay": "1500",
                "slots_needed": "1",
                "duration_choice": "2 days",
                "location": "",
                "date_needed": str(date.today() + timedelta(days=3)),
            },
            follow_redirects=True,
        )
        assert custom_cat_resp.status_code == 200
        photo_job = Job.query.filter_by(title="Product Photo Retouching").first()
        assert photo_job is not None and photo_job.category == "Photography"

        # Owner posts (A) Urgent On-Site Shift for today (auto-urgent)
        urgent_shift_resp = post_with_csrf(
            client,
            "/dashboard/owner/post-job",
            data={
                "job_mode": "shift",
                "title": "Urgent Hotel Replacement Server",
                "description": "Cover banquet dinner service today.",
                "category": "Hospitality",
                "pay": "1000",
                "slots_needed": "1",
                "duration_choice": "1 day",
                "location": "Grand Plaza Hotel, Indiranagar",
                "date_needed": str(date.today()),
                "start_time": "17:00",
                "end_time": "23:00",
            },
            follow_redirects=True,
        )
        assert urgent_shift_resp.status_code == 200
        urgent_shift = Job.query.filter_by(title="Urgent Hotel Replacement Server").first()
        assert urgent_shift is not None
        assert urgent_shift.job_mode == "shift"
        assert urgent_shift.is_urgent is True, "Same-day shift should auto-set is_urgent=True"
        assert urgent_shift.is_remote is False

        # Owner posts (B) Remote Multi-Day Task (no physical location or coordinates required)
        remote_task_resp = post_with_csrf(
            client,
            "/dashboard/owner/post-job",
            data={
                "job_mode": "task",
                "is_remote": "1",
                "title": "Build WorkTap Landing Component",
                "description": "Deliver responsive HTML/CSS component in 3 days.",
                "category": "Software/IT",
                "detail_tech_stack": "HTML, CSS",
                "pay": "4500",
                "slots_needed": "1",
                "duration_choice": "Custom",
                "custom_duration": "3 days",
                "location": "",
                "date_needed": str(date.today() + timedelta(days=2)),
                "start_time": "",
                "end_time": "",
            },
            follow_redirects=True,
        )
        assert remote_task_resp.status_code == 200
        remote_task = Job.query.filter_by(title="Build WorkTap Landing Component").first()
        assert remote_task is not None
        assert remote_task.job_mode == "task"
        assert remote_task.is_remote is True
        assert remote_task.is_urgent is False
        assert remote_task.location == "Remote"
        assert remote_task.latitude is None and remote_task.longitude is None
        assert remote_task.start_time == "Flexible"

        # ---------------------------------------------------------
        # Stage 3: Own-job "Your Listing" guardrail on Worker Dashboard
        # ---------------------------------------------------------
        owner_as_worker_html = client.get("/dashboard/worker").get_data(as_text=True)
        assert "Your Listing" in owner_as_worker_html
        assert f'action="/jobs/{urgent_shift.id}/apply"' not in owner_as_worker_html, (
            "Owner's own shift should not render an Apply form on Worker Dashboard"
        )

        # ---------------------------------------------------------
        # Stage 3: Incomplete worker profile banner & guardrails
        # ---------------------------------------------------------
        create_user("No Profile User", "noprofile@test.com")
        db.session.commit()
        logout(client)
        post_with_csrf(client, "/login", data={"email": "noprofile@test.com", "password": "pass123"})
        no_prof_html = client.get("/dashboard/worker").get_data(as_text=True)
        assert "Complete your worker profile to apply for shifts" in no_prof_html
        assert "Complete Profile to Apply" in no_prof_html
        assert f'action="/jobs/{urgent_shift.id}/apply"' not in no_prof_html
        # Direct POST without worker profile redirects cleanly to /complete-profile/worker
        direct_apply_resp = post_with_csrf(client, f"/jobs/{urgent_shift.id}/apply")
        assert direct_apply_resp.status_code == 302
        assert "/complete-profile/worker" in direct_apply_resp.headers["Location"]

        # Fresh worker (with NO GPS coordinates) sees badges, search, quick filters, and tailored apply UI
        logout(client)
        post_with_csrf(client, "/login", data={"email": "fresh@test.com", "password": "pass123"})
        w_html = client.get("/dashboard/worker").get_data(as_text=True)
        assert "WorkTap" in w_html
        assert 'id="job-search-input"' in w_html
        assert "Photography" in w_html, "Custom category should appear in worker dashboard filter chips"
        assert "Urgent Hotel Replacement Server" in w_html
        assert "Build WorkTap Landing Component" in w_html
        assert "URGENT • TODAY" in w_html
        assert "On-Site Shift" in w_html
        assert "Multi-Day Task" in w_html
        assert "Remote micro-gigs &amp; tasks" in w_html or "Remote micro-gigs & tasks" in w_html
        for quick_chip in ("Urgent Today", "On-Site Shifts", "Multi-Day / Remote"):
            assert quick_chip in w_html, f"Missing quick filter chip: {quick_chip}"

        # Tailored apply UX: 1-tap apply (no pitch input) on On-Site Shifts, pitch box on Multi-Day Tasks
        assert f'id="pitch-{urgent_shift.id}"' not in w_html, "On-Site Shift should keep fast 1-tap Apply"
        assert f'id="pitch-{remote_task.id}"' in w_html, "Multi-Day Task should include optional pitch field"

        # Fast 1-tap apply on On-Site Shift + pitch apply on Multi-Day Task
        post_with_csrf(client, f"/jobs/{urgent_shift.id}/apply")
        shift_app = Application.query.filter_by(job_id=urgent_shift.id, worker_id=fresh_worker.id).first()
        assert shift_app is not None
        assert shift_app.pitch is None

        # After applying, shift card shows "Applied ✓" instead of a duplicate Apply button
        w_after_apply_html = client.get("/dashboard/worker").get_data(as_text=True)
        assert "Applied ✓" in w_after_apply_html
        assert f'action="/jobs/{urgent_shift.id}/apply"' not in w_after_apply_html

        post_with_csrf(
            client,
            f"/jobs/{remote_task.id}/apply",
            data={"pitch": "4 years frontend Tailwind & Flask experience — portfolio ready."},
        )
        task_app = Application.query.filter_by(job_id=remote_task.id, worker_id=fresh_worker.id).first()
        assert task_app is not None
        assert task_app.pitch == "4 years frontend Tailwind & Flask experience — portfolio ready."

        # Owner sees New Talent badge & task pitch, accepts shift -> auto-generates 4-digit start_otp & end_otp + 30% advance
        logout(client)
        post_with_csrf(client, "/login", data={"email": "owner@test.com", "password": "pass123"})
        owner_before_accept = client.get("/dashboard/owner").get_data(as_text=True)
        assert "New Talent" in owner_before_accept
        assert "4 years frontend Tailwind" in owner_before_accept

        post_with_csrf(client, f"/applications/{shift_app.id}/accept")
        db.session.refresh(shift_app)
        assert shift_app.status == "accepted"
        assert shift_app.start_otp is not None and len(shift_app.start_otp) == 4 and shift_app.start_otp.isdigit()
        assert shift_app.end_otp is not None and len(shift_app.end_otp) == 4 and shift_app.end_otp.isdigit()
        assert shift_app.start_otp != shift_app.end_otp
        assert shift_app.shift_stage == "hired"

        shift_advance = Payment.query.filter_by(application_id=shift_app.id, payment_type="advance").first()
        assert shift_advance is not None and shift_advance.amount == 300

        owner_after_accept = client.get("/dashboard/owner").get_data(as_text=True)
        assert shift_app.start_otp in owner_after_accept
        assert shift_app.end_otp in owner_after_accept

        # Owner marks 30% advance UPI payment as sent
        post_with_csrf(client, f"/payments/{shift_advance.id}/mark-sent")
        assert db.session.get(Payment, shift_advance.id).status == "sent"

        # Worker verifies Start OTP -> checked_in, confirms 30% advance UPI, verifies End OTP -> completed
        logout(client)
        post_with_csrf(client, "/login", data={"email": "fresh@test.com", "password": "pass123"})

        # Wrong Start OTP rejected
        wrong_otp = "0000" if shift_app.start_otp != "0000" else "9999"
        wrong_resp = post_with_csrf(
            client,
            f"/applications/{shift_app.id}/verify-otp",
            data={"otp_type": "start", "otp": wrong_otp},
            follow_redirects=True,
        )
        assert b"Incorrect Start OTP" in wrong_resp.get_data()
        db.session.refresh(shift_app)
        assert shift_app.shift_stage == "hired"

        # End OTP cannot skip Start OTP
        skip_resp = post_with_csrf(
            client,
            f"/applications/{shift_app.id}/verify-otp",
            data={"otp_type": "end", "otp": shift_app.end_otp},
            follow_redirects=True,
        )
        assert b"verify your Start OTP first" in skip_resp.get_data()

        # Valid Start OTP transitions hired -> checked_in
        start_resp = post_with_csrf(
            client,
            f"/applications/{shift_app.id}/verify-otp",
            data={"otp_type": "start", "otp": shift_app.start_otp},
            follow_redirects=True,
        )
        assert b"Start OTP verified" in start_resp.get_data()
        db.session.refresh(shift_app)
        assert shift_app.shift_stage == "checked_in"

        # Worker confirms receipt of 30% advance UPI payment
        post_with_csrf(client, f"/payments/{shift_advance.id}/confirm")
        assert db.session.get(Payment, shift_advance.id).status == "confirmed"

        # Valid End OTP transitions checked_in -> completed
        end_resp = post_with_csrf(
            client,
            f"/applications/{shift_app.id}/verify-otp",
            data={"otp_type": "end", "otp": shift_app.end_otp},
            follow_redirects=True,
        )
        assert b"Attendance verified" in end_resp.get_data()
        db.session.refresh(shift_app)
        assert shift_app.shift_stage == "completed"

        # Reliability badge updates to proven score ("✓ 1 Shift • 100% Show-Up")
        proven_rel = worker_reliability(fresh_worker.id)
        assert proven_rel["count"] == 1
        assert proven_rel["pct"] == 100
        assert proven_rel["label"] == "✓ 1 Shift • 100% Show-Up"

        # Owner completes shift (triggers remaining 70% UPI = ₹700) and leaves 5-star review for worker
        logout(client)
        post_with_csrf(client, "/login", data={"email": "owner@test.com", "password": "pass123"})
        owner_verified_html = client.get("/dashboard/owner").get_data(as_text=True)
        assert "✓ 1 Shift • 100% Show-Up" in owner_verified_html
        post_with_csrf(client, f"/jobs/{urgent_shift.id}/complete")
        rem_payment = Payment.query.filter_by(application_id=shift_app.id, payment_type="remaining").first()
        assert rem_payment is not None and rem_payment.amount == 700

        post_with_csrf(
            client,
            f"/jobs/{urgent_shift.id}/review",
            data={"reviewee_id": fresh_worker.id, "rating": "5", "comment": "Punctual and professional!"},
        )
        assert Review.query.filter_by(job_id=urgent_shift.id, reviewer_id=owner.id, reviewee_id=fresh_worker.id).count() == 1

        # Worker leaves mutual 5-star review for owner
        logout(client)
        post_with_csrf(client, "/login", data={"email": "fresh@test.com", "password": "pass123"})
        post_with_csrf(
            client,
            f"/jobs/{urgent_shift.id}/review",
            data={"reviewee_id": owner.id, "rating": "5", "comment": "Clear OTP check-in and fast UPI payout!"},
        )
        assert Review.query.filter_by(job_id=urgent_shift.id, reviewer_id=fresh_worker.id, reviewee_id=owner.id).count() == 1

        print("ALL WORKTAP FEATURES, AUDIT FIXES, AND REGRESSION TESTS PASSED SUCCESSFULLY!")


def run_hardening_tests():
    """Regression tests for the December 2026 security and correctness fixes."""
    import app as app_module
    from app import build_upi_link, login_ip_limiter, login_limiter, signup_limiter

    app.config["TESTING"] = True
    with app.app_context():
        reset_db()
        for limiter in (login_limiter, login_ip_limiter, signup_limiter):
            limiter.clear()
        client = app.test_client()

        # S4: no hard-coded, guessable session secret
        assert app.config["SECRET_KEY"] != "tempwork-development-secret"
        assert len(app.config["SECRET_KEY"]) >= 32

        # S8: logout only via POST (GET would allow cross-site logout)
        assert client.get("/logout").status_code == 405

        # S3/S7: password policy and non-revealing duplicate message on signup
        short = post_with_csrf(client, "/signup", data={"name": "Shorty", "email": "short@test.com", "phone": "9811111111", "password": "abc", "consent": "1"},
                               follow_redirects=True, fetch_path="/signup")
        assert b"at least 8 characters" in short.get_data()
        assert User.query.filter_by(email="short@test.com").first() is None
        ok = post_with_csrf(client, "/signup", data={"name": "Asha", "email": "asha@test.com", "phone": "9822222222", "password": "longpassword1", "consent": "1"},
                            follow_redirects=True, fetch_path="/signup")
        assert b"Account created" in ok.get_data()
        asha = User.query.filter_by(email="asha@test.com").first()
        asha.phone_verified = True
        db.session.commit()
        logout(client)
        dup = post_with_csrf(client, "/signup", data={"name": "Asha2", "email": "asha@test.com", "phone": "9833333333", "password": "longpassword1", "consent": "1"},
                             follow_redirects=True, fetch_path="/signup")
        assert b"already registered" not in dup.get_data()
        assert b"couldn&#39;t create an account" in dup.get_data() or b"couldn't create an account" in dup.get_data()

        # S1: signing up with any email never grants admin; only the CLI does
        assert User.query.filter_by(email="asha@test.com").first().is_admin is False
        post_with_csrf(client, "/login", data={"email": "asha@test.com", "password": "longpassword1"}, fetch_path="/login")
        assert client.get("/admin/verifications").status_code == 302
        runner = app.test_cli_runner()
        result = runner.invoke(args=["make-admin", "ASHA@test.com"])
        assert result.exit_code == 0 and "now an admin" in result.output, result.output
        assert client.get("/admin/verifications").status_code == 200
        assert runner.invoke(args=["make-admin", "nobody@test.com"]).exit_code != 0
        runner.invoke(args=["make-admin", "asha@test.com", "--revoke"])
        assert client.get("/admin/verifications").status_code == 302
        logout(client)

        # S3: login lockout after repeated failures, even with the right password afterwards
        for _ in range(5):
            post_with_csrf(client, "/login", data={"email": "asha@test.com", "password": "wrong-pass"}, fetch_path="/login")
        locked = post_with_csrf(client, "/login", data={"email": "asha@test.com", "password": "longpassword1"},
                                follow_redirects=True, fetch_path="/login")
        assert b"Too many failed login attempts" in locked.get_data()
        login_limiter.clear()
        login_ip_limiter.clear()

        # Seed an owner, two workers and jobs
        owner = create_user("Owner Two", "owner2@test.com")
        worker = create_user("Worker Two", "worker2@test.com")
        other = create_user("Worker Three", "worker3@test.com")
        db.session.add(OwnerProfile(user_id=owner.id, business_name="Cafe", business_type="Food", address="1 Road"))
        db.session.add(WorkerProfile(user_id=worker.id, bio="b", skills="s", availability="a", upi_id="worker2@okaxis"))
        db.session.add(WorkerProfile(user_id=other.id, bio="b", skills="s", availability="a"))
        future_job = Job(owner_id=owner.id, title="Future Shift", description="d", category="Hospitality",
                         pay=1000, slots_needed=1, location="X", date_needed=date.today() + timedelta(days=3),
                         start_time="09:00", end_time="17:00")
        cancel_job = Job(owner_id=owner.id, title="Cancel Me", description="d", category="Retail",
                         pay=500, slots_needed=2, location="Y", date_needed=date.today() + timedelta(days=2),
                         start_time="09:00", end_time="17:00")
        db.session.add_all([future_job, cancel_job])
        db.session.commit()

        # S9: UPI IDs are validated and crafted values can't inject link parameters
        post_with_csrf(client, "/login", data={"email": "worker2@test.com", "password": "pass123"}, fetch_path="/login")
        bad_upi = post_with_csrf(client, "/complete-profile/worker",
                                 data={"bio": "b", "skills": "s", "availability": "a", "upi_id": "evil@upi&am=1"},
                                 follow_redirects=True)
        assert b"valid UPI ID" in bad_upi.get_data()
        assert db.session.get(User, worker.id).worker_profile.upi_id == "worker2@okaxis"
        crafted = db.session.get(User, other.id)
        crafted.worker_profile.upi_id = "evil@upi&am=1"
        assert build_upi_link(crafted, 100, "advance") is None
        crafted.worker_profile.upi_id = None
        db.session.commit()

        # Worker applies to both jobs, withdraws nothing yet
        post_with_csrf(client, f"/jobs/{future_job.id}/apply")
        post_with_csrf(client, f"/jobs/{cancel_job.id}/apply")
        logout(client)
        post_with_csrf(client, "/login", data={"email": "worker3@test.com", "password": "pass123"}, fetch_path="/login")
        post_with_csrf(client, f"/jobs/{future_job.id}/apply")
        post_with_csrf(client, f"/jobs/{cancel_job.id}/apply")
        # Withdraw a pending application
        other_cancel_app = Application.query.filter_by(job_id=cancel_job.id, worker_id=other.id).first()
        wd = post_with_csrf(client, f"/applications/{other_cancel_app.id}/withdraw", follow_redirects=True)
        assert b"Application withdrawn" in wd.get_data()
        assert db.session.get(Application, other_cancel_app.id).status == "withdrawn"
        logout(client)

        # Owner accepts worker2 on the 1-slot future job; a second accept is refused (no overfill)
        post_with_csrf(client, "/login", data={"email": "owner2@test.com", "password": "pass123"}, fetch_path="/login")
        app_w2 = Application.query.filter_by(job_id=future_job.id, worker_id=worker.id).first()
        app_w3 = Application.query.filter_by(job_id=future_job.id, worker_id=other.id).first()
        post_with_csrf(client, f"/applications/{app_w2.id}/accept")
        over = post_with_csrf(client, f"/applications/{app_w3.id}/accept", follow_redirects=True)
        assert b"filled and cannot accept" in over.get_data()
        db.session.refresh(future_job)
        assert future_job.slots_filled == 1 and future_job.status == "filled"
        assert db.session.get(Application, app_w3.id).status == "pending"

        # Correctness: a filled job dated in the future can't be completed before work happens
        early = post_with_csrf(client, f"/jobs/{future_job.id}/complete", follow_redirects=True)
        assert b"Settle attendance first" in early.get_data()
        assert db.session.get(Job, future_job.id).status == "filled"
        assert Payment.query.filter_by(job_id=future_job.id, payment_type="remaining").count() == 0
        logout(client)

        # S2: OTP brute force is locked after MAX_OTP_ATTEMPTS wrong guesses
        post_with_csrf(client, "/login", data={"email": "worker2@test.com", "password": "pass123"}, fetch_path="/login")
        db.session.refresh(app_w2)
        wrong = "0000" if app_w2.start_otp != "0000" else "1111"
        for _ in range(MAX_OTP_ATTEMPTS):
            post_with_csrf(client, f"/applications/{app_w2.id}/verify-otp", data={"otp_type": "start", "otp": wrong})
        blocked = post_with_csrf(client, f"/applications/{app_w2.id}/verify-otp",
                                 data={"otp_type": "start", "otp": app_w2.start_otp}, follow_redirects=True)
        assert b"locked" in blocked.get_data()
        db.session.refresh(app_w2)
        assert app_w2.shift_stage == "hired"
        assert app_w2.otp_failed_attempts == MAX_OTP_ATTEMPTS
        logout(client)

        # Owner issues new codes, which unlocks check-in
        post_with_csrf(client, "/login", data={"email": "owner2@test.com", "password": "pass123"}, fetch_path="/login")
        old_start = app_w2.start_otp
        owner_html = client.get("/dashboard/owner").get_data(as_text=True)
        assert "Check-in locked" in owner_html
        post_with_csrf(client, f"/applications/{app_w2.id}/reset-otp")
        db.session.refresh(app_w2)
        assert app_w2.otp_failed_attempts == 0
        assert len(app_w2.start_otp) == 4 and app_w2.start_otp != app_w2.end_otp
        logout(client)
        post_with_csrf(client, "/login", data={"email": "worker2@test.com", "password": "pass123"}, fetch_path="/login")
        ok_start = post_with_csrf(client, f"/applications/{app_w2.id}/verify-otp",
                                  data={"otp_type": "start", "otp": app_w2.start_otp}, follow_redirects=True)
        assert b"Start OTP verified" in ok_start.get_data(), old_start
        logout(client)

        # Cancel job: allowed while only pending payments exist; pending payments are removed
        post_with_csrf(client, "/login", data={"email": "owner2@test.com", "password": "pass123"}, fetch_path="/login")
        app_cancel = Application.query.filter_by(job_id=cancel_job.id, worker_id=worker.id).first()
        post_with_csrf(client, f"/applications/{app_cancel.id}/accept")
        assert Payment.query.filter_by(job_id=cancel_job.id).count() == 1
        cancelled = post_with_csrf(client, f"/jobs/{cancel_job.id}/cancel", follow_redirects=True)
        assert b"Job cancelled" in cancelled.get_data()
        assert db.session.get(Job, cancel_job.id).status == "cancelled"
        assert db.session.get(Application, app_cancel.id).status == "cancelled"
        assert db.session.get(Application, other_cancel_app.id).status == "withdrawn"
        assert Payment.query.filter_by(job_id=cancel_job.id).count() == 0
        # A job with a payment already marked sent can't be cancelled
        adv = Payment.query.filter_by(application_id=app_w2.id, payment_type="advance").first()
        post_with_csrf(client, f"/payments/{adv.id}/mark-sent")
        refused = post_with_csrf(client, f"/jobs/{future_job.id}/cancel", follow_redirects=True)
        assert b"already sent" in refused.get_data()
        assert db.session.get(Job, future_job.id).status == "filled"
        assert "Cancel job" not in client.get("/dashboard/owner").get_data(as_text=True).split("Future Shift", 1)[1].split("Applicants", 1)[0]
        logout(client)

        # Pagination: oversized limits are capped instead of loading everything
        post_with_csrf(client, "/login", data={"email": "worker3@test.com", "password": "pass123"}, fetch_path="/login")
        assert client.get("/dashboard/worker?limit=999999").status_code == 200
        assert client.get("/dashboard/worker?limit=-5").status_code == 200

        # S6: geocoding validates input and never leaks internal error text
        assert client.get("/api/geocode/reverse?lat=abc&lon=1").status_code == 400
        assert client.get("/api/geocode/reverse?lat=95&lon=1").status_code == 400
        original_urlopen = app_module.urllib.request.urlopen

        def failing_urlopen(*args, **kwargs):
            raise OSError("secret-internal-host:1234 refused")

        app_module.urllib.request.urlopen = failing_urlopen
        app_module.geocode_limiter.clear()
        try:
            failed = client.get("/api/geocode/search?q=uniquequery123")
        finally:
            app_module.urllib.request.urlopen = original_urlopen
        assert failed.status_code == 502
        assert "secret-internal-host" not in failed.get_data(as_text=True)
        logout(client)

        # S10: rejecting an ID verification deletes the stored document
        doc_name = "deadbeefcafebabe.png"
        doc_path = os.path.join(app.config["UPLOAD_FOLDER"], doc_name)
        with open(doc_path, "wb") as handle:
            handle.write(b"fake")
        profile = db.session.get(User, other.id).worker_profile
        profile.id_document_filename = doc_name
        profile.verification_status = "pending"
        admin = create_user("Admin Two", "admin2@test.com")
        admin.is_admin = True
        db.session.commit()
        post_with_csrf(client, "/login", data={"email": "admin2@test.com", "password": "pass123"}, fetch_path="/login")
        post_with_csrf(client, f"/admin/verifications/{profile.id}/reject", fetch_path="/admin/verifications")
        assert not os.path.exists(doc_path)
        assert db.session.get(WorkerProfile, profile.id).id_document_filename is None
        logout(client)

    print("ALL HARDENING TESTS PASSED SUCCESSFULLY!")


def run_phone_and_reset_tests():
    """Phone OTP signup, login gate, number changes and password reset."""
    import app as app_module
    import notifications
    from app import CODE_MAX_ATTEMPTS, forgot_limiter, login_ip_limiter, login_limiter, mask_phone, normalize_phone, signup_limiter
    from models import VerificationCode, utc_now

    app.config["TESTING"] = True
    with app.app_context():
        reset_db()
        for limiter in (login_limiter, login_ip_limiter, signup_limiter, forgot_limiter):
            limiter.clear()
        notifications.OUTBOX.clear()
        client = app.test_client()

        def last_sms(to):
            messages = [m for m in notifications.OUTBOX if m["channel"] == "sms" and m["to"] == to and m.get("otp")]
            assert messages, f"No SMS sent to {to}"
            return messages[-1]["otp"]

        def age_codes(user_id, seconds=120):
            for record in VerificationCode.query.filter_by(user_id=user_id).all():
                record.created_at = record.created_at - timedelta(seconds=seconds)
            db.session.commit()

        # Phone normalisation
        assert normalize_phone("98765 43210") == "+919876543210"
        assert normalize_phone("098765-43210") == "+919876543210"
        assert normalize_phone("+91 98765 43210") == "+919876543210"
        assert normalize_phone("919876543210") == "+919876543210"
        assert normalize_phone("+1 415 555 2671") == "+14155552671"
        assert normalize_phone("12345") is None
        assert normalize_phone("5876543210") is None  # Indian mobiles start with 6-9
        assert normalize_phone("98765abc10") is None
        assert mask_phone("+919876543210").endswith("3210") and "98765" not in mask_phone("+919876543210")

        # Signup needs a valid phone
        no_phone = post_with_csrf(client, "/signup", data={"name": "Kiran", "email": "kiran@test.com", "phone": "", "password": "longpassword1", "consent": "1"},
                                  fetch_path="/signup")
        assert no_phone.status_code == 400 and b"complete every field" in no_phone.get_data()
        bad_phone = post_with_csrf(client, "/signup", data={"name": "Kiran", "email": "kiran@test.com", "phone": "12345", "password": "longpassword1", "consent": "1"},
                                   fetch_path="/signup")
        assert b"valid mobile number" in bad_phone.get_data()
        assert b'value="kiran@test.com"' in bad_phone.get_data(), "Signup form should keep typed values after an error"

        # Valid signup: logged in, SMS sent, but gated until verified
        resp = post_with_csrf(client, "/signup", data={"name": "Kiran", "email": "kiran@test.com", "phone": "98765 43210", "password": "longpassword1", "consent": "1"},
                              fetch_path="/signup")
        assert resp.status_code == 302 and resp.headers["Location"].endswith("/verify-phone")
        kiran = User.query.filter_by(email="kiran@test.com").first()
        assert kiran.phone == "+919876543210" and kiran.phone_verified is False
        first_code = last_sms("+919876543210")
        assert len(first_code) == 6 and first_code.isdigit()
        stored = VerificationCode.query.filter_by(user_id=kiran.id).first()
        assert stored.code_hash != first_code and first_code not in stored.code_hash, "Codes must be stored hashed"
        gated = client.get("/choose-role")
        assert gated.status_code == 302 and "/verify-phone" in gated.headers["Location"]
        assert client.get("/dashboard/worker").status_code == 302
        assert client.get("/verify-phone").status_code == 200

        # Resend has a cooldown
        cooldown = post_with_csrf(client, "/verify-phone/resend", fetch_path="/verify-phone", follow_redirects=True)
        assert b"Please wait" in cooldown.get_data()

        # Wrong codes are limited; after the limit even the right code fails
        wrong = "000000" if first_code != "000000" else "111111"
        for attempt in range(CODE_MAX_ATTEMPTS):
            r = post_with_csrf(client, "/verify-phone", data={"code": wrong}, follow_redirects=True)
        assert b"Too many wrong codes" in r.get_data()
        r = post_with_csrf(client, "/verify-phone", data={"code": first_code}, follow_redirects=True)
        assert b"Too many wrong codes" in r.get_data()
        assert db.session.get(User, kiran.id).phone_verified is False

        # Request a new code after the cooldown; the old code is now dead
        age_codes(kiran.id)
        post_with_csrf(client, "/verify-phone/resend", fetch_path="/verify-phone")
        second_code = last_sms("+919876543210")
        if second_code != first_code:
            r = post_with_csrf(client, "/verify-phone", data={"code": first_code}, follow_redirects=True)
            assert b"incorrect" in r.get_data() or b"invalid" in r.get_data()

        # Expired codes are rejected
        record = VerificationCode.query.filter_by(user_id=kiran.id, consumed_at=None).first()
        real_expiry = record.expires_at
        record.expires_at = utc_now() - timedelta(seconds=1)
        db.session.commit()
        r = post_with_csrf(client, "/verify-phone", data={"code": second_code}, follow_redirects=True)
        assert b"expired" in r.get_data()
        record.expires_at = real_expiry
        db.session.commit()

        # Correct code verifies the phone and opens the app
        r = post_with_csrf(client, "/verify-phone", data={"code": second_code}, follow_redirects=True)
        assert b"Phone number verified" in r.get_data()
        assert db.session.get(User, kiran.id).phone_verified is True
        assert client.get("/choose-role").status_code == 200
        # The same code can't be used twice (e.g. to verify again)
        assert VerificationCode.query.filter_by(user_id=kiran.id, consumed_at=None).count() == 0
        logout(client)

        # A verified number can't be claimed by a new signup (non-revealing message)
        dup = post_with_csrf(client, "/signup", data={"name": "Other", "email": "other@test.com", "phone": "+919876543210", "password": "longpassword1", "consent": "1"},
                             fetch_path="/signup")
        assert dup.status_code == 400 and b"couldn&#39;t create an account" in dup.get_data()
        assert User.query.filter_by(email="other@test.com").first() is None

        # An unverified claim does not block the real owner of a number
        squatter = create_user("Squatter", "squat@test.com", phone_verified=False)
        squatter.phone = "+919812345678"
        db.session.commit()
        owner_signup = post_with_csrf(client, "/signup", data={"name": "Real Owner", "email": "real@test.com", "phone": "9812345678", "password": "longpassword1", "consent": "1"},
                                      fetch_path="/signup")
        assert owner_signup.status_code == 302
        assert db.session.get(User, squatter.id).phone is None
        assert User.query.filter_by(email="real@test.com").first().phone == "+919812345678"
        logout(client)

        # Login works with the verified phone number as well as email
        r = post_with_csrf(client, "/login", data={"identifier": "98765 43210", "password": "longpassword1"}, fetch_path="/login")
        assert r.status_code == 302 and r.headers["Location"].endswith("/choose-role")
        logout(client)
        # ...but not with an unverified number
        r = post_with_csrf(client, "/login", data={"identifier": "9812345678", "password": "longpassword1"},
                           fetch_path="/login", follow_redirects=True)
        assert b"Incorrect email/phone or password" in r.get_data()

        # Existing accounts without a phone are asked to add one after login
        legacy = User(name="Legacy", email="legacy@test.com")
        legacy.set_password("pass12345")
        db.session.add(legacy)
        db.session.commit()
        post_with_csrf(client, "/login", data={"email": "legacy@test.com", "password": "pass12345"}, fetch_path="/login")
        r = client.get("/choose-role")
        assert r.status_code == 302 and "/account/phone" in r.headers["Location"]
        r = post_with_csrf(client, "/account/phone", data={"phone": "9876543210"}, follow_redirects=True)
        assert b"already linked to another account" in r.get_data()
        post_with_csrf(client, "/account/phone", data={"phone": "7012345678"})
        post_with_csrf(client, "/verify-phone", data={"code": last_sms("+917012345678")})
        assert db.session.get(User, legacy.id).phone_verified is True
        # Changing a verified number needs the current password
        r = post_with_csrf(client, "/account/phone", data={"phone": "7012345679", "password": "wrong"}, follow_redirects=True)
        assert b"current password" in r.get_data()
        assert db.session.get(User, legacy.id).phone == "+917012345678"
        logout(client)

        # Password reset: same response for unknown accounts, and nothing is sent
        sent_before = len(notifications.OUTBOX)
        r = post_with_csrf(client, "/forgot-password", data={"identifier": "ghost@test.com"}, fetch_path="/forgot-password", follow_redirects=True)
        assert b"If an account matches" in r.get_data()
        assert len(notifications.OUTBOX) == sent_before
        bad = post_with_csrf(client, "/reset-password", data={"code": "123456", "password": "newpassword9", "confirm_password": "newpassword9"},
                             fetch_path="/reset-password", follow_redirects=True)
        assert b"invalid or has expired" in bad.get_data()

        # Kiran is logged in on a second device; reset must sign that session out
        other_device = app.test_client()
        post_with_csrf(other_device, "/login", data={"identifier": "kiran@test.com", "password": "longpassword1"}, fetch_path="/login")
        assert other_device.get("/choose-role").status_code == 200

        r = post_with_csrf(client, "/forgot-password", data={"identifier": "+91 98765 43210"}, fetch_path="/forgot-password", follow_redirects=True)
        assert b"If an account matches" in r.get_data()
        reset_code = last_sms("+919876543210")
        assert any(m["channel"] == "email" and m["to"] == "kiran@test.com" for m in notifications.OUTBOX[-2:])
        mismatch = post_with_csrf(client, "/reset-password", data={"code": reset_code, "password": "newpassword9", "confirm_password": "different99"},
                                  follow_redirects=True)
        assert b"don&#39;t match" in mismatch.get_data()
        done = post_with_csrf(client, "/reset-password", data={"code": reset_code, "password": "newpassword9", "confirm_password": "newpassword9"},
                              follow_redirects=True)
        assert b"Password updated" in done.get_data()
        kiran = db.session.get(User, kiran.id)
        assert kiran.check_password("newpassword9") and not kiran.check_password("longpassword1")
        other_device_resp = other_device.get("/choose-role")
        assert other_device_resp.status_code == 302 and "/login" in other_device_resp.headers["Location"], "Old sessions must be signed out"
        # Reset codes are single-use
        post_with_csrf(client, "/forgot-password", data={"identifier": "kiran@test.com"}, fetch_path="/forgot-password")
        reuse = post_with_csrf(client, "/reset-password", data={"code": reset_code, "password": "another999", "confirm_password": "another999"},
                               follow_redirects=True)
        assert b"Password updated" not in reuse.get_data()
        r = post_with_csrf(client, "/login", data={"identifier": "kiran@test.com", "password": "newpassword9"}, fetch_path="/login")
        assert r.headers["Location"].endswith("/choose-role")
        logout(client)

        # Twilio backend builds the right request (no network: urlopen is stubbed)
        captured = {}

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return b'{"sid": "SM123"}'

        def fake_urlopen(request, timeout=None):
            captured["url"], captured["data"], captured["headers"] = request.full_url, request.data, dict(request.headers)
            return FakeResponse()

        env_backup = dict(os.environ)
        original = notifications.urllib.request.urlopen
        os.environ.update({"SMS_BACKEND": "twilio", "TWILIO_ACCOUNT_SID": "AC123", "TWILIO_AUTH_TOKEN": "tok", "TWILIO_FROM_NUMBER": "+15550001111"})
        notifications.urllib.request.urlopen = fake_urlopen
        try:
            notifications.send_sms("+919876543210", "hello", otp="123456")
        finally:
            notifications.urllib.request.urlopen = original
            os.environ.clear()
            os.environ.update(env_backup)
        assert captured["url"] == "https://api.twilio.com/2010-04-01/Accounts/AC123/Messages.json"
        assert b"To=%2B919876543210" in captured["data"] and b"From=%2B15550001111" in captured["data"]
        assert captured["headers"]["Authorization"].startswith("Basic ")

        # A failing provider doesn't crash signup; the user can resend later
        def broken_send(*args, **kwargs):
            raise notifications.DeliveryError("down")

        original_send = app_module.notifications.send_sms
        app_module.notifications.send_sms = broken_send
        try:
            r = post_with_csrf(client, "/signup", data={"name": "Neha", "email": "neha@test.com", "phone": "9900990099", "password": "longpassword1", "consent": "1"},
                               fetch_path="/signup", follow_redirects=True)
        finally:
            app_module.notifications.send_sms = original_send
        assert b"couldn&#39;t send the code" in r.get_data()
        logout(client)

    print("ALL PHONE VERIFICATION AND PASSWORD RESET TESTS PASSED SUCCESSFULLY!")


def run_notification_tests():
    """In-app alerts, SMS/WhatsApp/email delivery, preferences, retries and reminders."""
    from datetime import datetime as dt
    import alerts
    import notifications
    from models import Notification, NotificationDelivery, utc_now
    from app import login_ip_limiter, login_limiter

    app.config["TESTING"] = True
    os.environ["APP_BASE_URL"] = "https://worktap.example"
    with app.app_context():
        reset_db()
        login_limiter.clear()
        login_ip_limiter.clear()
        notifications.OUTBOX.clear()
        client = app.test_client()

        def outbox(channel, to):
            return [m for m in notifications.OUTBOX if m["channel"] == channel and m["to"] == to and not m.get("otp")]

        def login(email):
            logout(client)
            post_with_csrf(client, "/login", data={"email": email, "password": "pass123"}, fetch_path="/login")

        owner = create_user("Neha Owner", "neha@test.com")
        owner.email_verified = True
        owner.notify_whatsapp = True
        worker = create_user("Arjun Worker", "arjun@test.com")
        db.session.add(OwnerProfile(user_id=owner.id, business_name="Chai Point", business_type="Cafe", address="MG Road"))
        db.session.add(WorkerProfile(user_id=worker.id, bio="b", skills="s", availability="a", upi_id="arjun@okhdfc"))
        job = Job(owner_id=owner.id, title="Weekend barista", description="d", category="Food & Kitchen", pay=1000,
                  slots_needed=1, location="MG Road", date_needed=date.today(), start_time="18:00", end_time="22:00")
        db.session.add(job)
        db.session.commit()

        # 1. New application -> owner gets in-app + SMS + WhatsApp + email (all switched on and verified)
        login("arjun@test.com")
        post_with_csrf(client, f"/jobs/{job.id}/apply", fetch_path="/dashboard/worker")
        note = Notification.query.filter_by(user_id=owner.id, kind="new_application").one()
        assert "Weekend barista" in note.title and "Arjun Worker" in note.body
        assert {d.channel: d.status for d in note.deliveries} == {"sms": "sent", "whatsapp": "sent", "email": "sent"}
        sms = outbox("sms", owner.phone)[-1]["body"]
        assert sms.startswith("WorkTap: New applicant") and "https://worktap.example/dashboard/owner" in sms
        assert outbox("whatsapp", owner.phone) and outbox("email", "neha@test.com")

        # 2. Accept -> worker alerted by SMS only (email unverified, WhatsApp off by default)
        login("neha@test.com")
        application = Application.query.filter_by(job_id=job.id, worker_id=worker.id).one()
        post_with_csrf(client, f"/applications/{application.id}/accept")
        hired = Notification.query.filter_by(user_id=worker.id, kind="application_accepted").one()
        assert "You're hired" in hired.title and "₹300" in hired.body
        assert [d.channel for d in hired.deliveries] == ["sms"]
        assert not outbox("email", "arjun@test.com") and not outbox("whatsapp", worker.phone)

        # 3. Bell shows unread count; opening the inbox marks everything read
        login("arjun@test.com")
        page = client.get("/dashboard/worker").get_data(as_text=True)
        assert "data-unread-count>1<" in page
        inbox = client.get("/notifications").get_data(as_text=True)
        assert "You&#39;re hired: Weekend barista" in inbox or "You're hired: Weekend barista" in inbox
        assert alerts.unread_count(worker.id) == 0
        assert "data-unread-count" not in client.get("/dashboard/worker").get_data(as_text=True)

        # Opening a notification follows only internal links, and only your own
        evil = Notification(user_id=worker.id, kind="x", title="t", body="b", link="//evil.example/phish")
        db.session.add(evil)
        db.session.commit()
        r = client.get(f"/notifications/{evil.id}/open")
        assert r.status_code == 302 and "evil.example" not in r.headers["Location"]
        assert client.get(f"/notifications/{note.id}/open").status_code == 404  # owner's notification
        assert client.get(f"/notifications/{hired.id}/open").headers["Location"].endswith("/dashboard/worker")

        # 4. Check-in / check-out alert the owner
        db.session.refresh(application)
        post_with_csrf(client, f"/applications/{application.id}/verify-otp", data={"otp_type": "start", "otp": application.start_otp},
                       fetch_path="/dashboard/worker")
        post_with_csrf(client, f"/applications/{application.id}/verify-otp", data={"otp_type": "end", "otp": application.end_otp},
                       fetch_path="/dashboard/worker")
        kinds = [n.kind for n in Notification.query.filter_by(user_id=owner.id).all()]
        assert "worker_checked_in" in kinds and "worker_checked_out" in kinds

        # 5. Email verification, then preferences: worker switches SMS off and email on
        post_with_csrf(client, "/account/email/send-code", fetch_path="/account/notifications")
        email_code = re.search(r"\b(\d{6})\b", [m for m in notifications.OUTBOX if m["to"] == "arjun@test.com"][-1]["body"]).group(1)
        r = post_with_csrf(client, "/account/email/verify", data={"code": email_code}, follow_redirects=True)
        assert b"Email verified" in r.get_data()
        assert db.session.get(User, worker.id).email_verified is True
        settings_html = client.get("/account/notifications").get_data(as_text=True)
        assert 'name="notify_sms"' in settings_html and "Change number" in settings_html
        post_with_csrf(client, "/account/notifications", data={"notify_email": "on"})
        w = db.session.get(User, worker.id)
        assert (w.notify_sms, w.notify_whatsapp, w.notify_email) == (False, False, True)

        # 6. Payment sent -> worker now alerted by email only; confirmed -> owner alerted
        login("neha@test.com")
        advance = Payment.query.filter_by(application_id=application.id, payment_type="advance").one()
        sms_before = len(outbox("sms", worker.phone))
        post_with_csrf(client, f"/payments/{advance.id}/mark-sent", fetch_path=f"/payments/{advance.id}")
        sent_note = Notification.query.filter_by(user_id=worker.id, kind="payment_sent").one()
        assert [d.channel for d in sent_note.deliveries] == ["email"]
        assert len(outbox("sms", worker.phone)) == sms_before
        assert "₹300" in outbox("email", "arjun@test.com")[-1]["subject"]
        login("arjun@test.com")
        post_with_csrf(client, f"/payments/{advance.id}/confirm", fetch_path=f"/payments/{advance.id}")
        assert Notification.query.filter_by(user_id=owner.id, kind="payment_confirmed").count() == 1

        # 7. Completion -> worker told about the remaining payment, linked to the review page
        login("neha@test.com")
        post_with_csrf(client, f"/jobs/{job.id}/complete")
        done = Notification.query.filter_by(user_id=worker.id, kind="job_completed").one()
        assert "₹700" in done.body and done.link == f"/jobs/{job.id}/review"

        # 8. Cancelling a job alerts pending applicants
        job2 = Job(owner_id=owner.id, title="Event usher", description="d", category="Event Staff", pay=800, slots_needed=2,
                   location="Palace Grounds", date_needed=date.today() + timedelta(days=3), start_time="10:00", end_time="18:00")
        db.session.add(job2)
        db.session.commit()
        login("arjun@test.com")
        post_with_csrf(client, f"/jobs/{job2.id}/apply", fetch_path="/dashboard/worker")
        login("neha@test.com")
        post_with_csrf(client, f"/jobs/{job2.id}/cancel")
        assert Notification.query.filter_by(user_id=worker.id, kind="job_cancelled").count() == 1

        # 9. Failed deliveries retry with backoff, then give up after MAX_DELIVERY_ATTEMPTS
        def broken(*args, **kwargs):
            raise notifications.DeliveryError("provider down")

        original_sms = notifications.send_sms
        notifications.send_sms = broken
        try:
            flaky = alerts.notify(owner, "test", "Flaky", "body")
            delivery = [d for d in flaky.deliveries if d.channel == "sms"][0]
            db.session.refresh(delivery)
            assert delivery.status == "pending" and delivery.attempts == 1 and "provider down" in delivery.last_error
            assert delivery.next_attempt_at > utc_now()
            assert alerts.dispatch_pending(ids=[delivery.id]) == 0  # not due yet
            for _ in range(2):
                delivery.next_attempt_at = utc_now() - timedelta(seconds=1)
                db.session.commit()
                alerts.dispatch_pending(ids=[delivery.id])
                db.session.refresh(delivery)
            assert delivery.status == "failed" and delivery.attempts == alerts.MAX_DELIVERY_ATTEMPTS
            flaky2 = alerts.notify(owner, "test", "Flaky again", "body")
            delivery2 = [d for d in flaky2.deliveries if d.channel == "sms"][0]
        finally:
            notifications.send_sms = original_sms
        delivery2.next_attempt_at = utc_now() - timedelta(seconds=1)
        db.session.commit()
        assert alerts.dispatch_pending(ids=[delivery2.id]) == 1
        db.session.refresh(delivery2)
        assert delivery2.status == "sent" and delivery2.last_error is None

        # 10. Queue mode: nothing is sent in the request; the worker command sends it
        os.environ["NOTIFY_DELIVERY"] = "queue"
        try:
            queued = alerts.notify(owner, "test", "Queued", "body")
            assert {d.status for d in queued.deliveries} == {"pending"}
            result = app.test_cli_runner().invoke(args=["notify-worker", "--once"])
            assert result.exit_code == 0, result.output
            assert {db.session.get(NotificationDelivery, d.id).status for d in queued.deliveries} == {"sent"}
        finally:
            os.environ.pop("NOTIFY_DELIVERY", None)

        # 11. Shift reminders: ~2 hours before start, once only; flexible tasks at 09:00 on the day
        reminder_worker = create_user("Ravi Reminder", "ravi@test.com")
        db.session.add(WorkerProfile(user_id=reminder_worker.id, bio="b", skills="s", availability="a"))
        tomorrow = date.today() + timedelta(days=1)
        shift = Job(owner_id=owner.id, title="Morning stock count", description="d", category="Retail", pay=600, slots_needed=1,
                    location="Forum Mall", date_needed=tomorrow, start_time="10:30", end_time="14:00", status="filled")
        task = Job(owner_id=owner.id, title="Flyer design", description="d", category="Design & Creative", job_mode="task",
                   pay=1500, slots_needed=1, location="Remote", is_remote=True, date_needed=tomorrow,
                   start_time="Flexible", end_time="Flexible", status="filled")
        db.session.add_all([shift, task])
        db.session.flush()
        shift_app = Application(job_id=shift.id, worker_id=reminder_worker.id, status="accepted", start_otp="1234", end_otp="5678")
        task_app = Application(job_id=task.id, worker_id=reminder_worker.id, status="accepted", start_otp="2345", end_otp="6789")
        db.session.add_all([shift_app, task_app])
        db.session.commit()

        at = lambda hh, mm, day=tomorrow: dt.combine(day, dt.min.time()).replace(hour=hh, minute=mm)
        assert alerts.send_due_reminders(at(6, 0)) == 0          # too early for both
        assert alerts.send_due_reminders(at(7, 15)) == 1         # task: 09:00 minus 2 h window
        assert alerts.send_due_reminders(at(8, 45)) == 1         # shift: 10:30 minus 2 h window
        assert alerts.send_due_reminders(at(9, 0)) == 0          # never twice
        reminders = Notification.query.filter_by(user_id=reminder_worker.id, kind="shift_reminder").all()
        assert len(reminders) == 2
        assert any("starts at 10:30" in n.title for n in reminders) and any("starts today" in n.title for n in reminders)
        assert alerts.send_due_reminders(at(10, 0, day=tomorrow + timedelta(days=1))) == 0

        # Default local offset is IST and malformed values fall back to it
        os.environ["APP_UTC_OFFSET"] = "+05:30"
        assert alerts.local_offset() == timedelta(hours=5, minutes=30)
        os.environ["APP_UTC_OFFSET"] = "nonsense"
        assert alerts.local_offset() == timedelta(hours=5, minutes=30)
        os.environ.pop("APP_UTC_OFFSET", None)

        # 12. WhatsApp via Twilio uses the whatsapp: address prefix
        captured = {}
        original_post = notifications._post
        env_backup = dict(os.environ)
        notifications._post = lambda url, data, headers, timeout=10: captured.update(url=url, data=data) or {}
        os.environ.update({"WHATSAPP_BACKEND": "twilio", "TWILIO_ACCOUNT_SID": "AC9", "TWILIO_AUTH_TOKEN": "t",
                           "TWILIO_WHATSAPP_FROM": "+14155238886"})
        try:
            notifications.send_whatsapp("+919800000001", "hi")
        finally:
            notifications._post = original_post
            os.environ.clear()
            os.environ.update(env_backup)
        assert b"To=whatsapp%3A%2B919800000001" in captured["data"] and b"From=whatsapp%3A%2B14155238886" in captured["data"]
        logout(client)

    os.environ.pop("APP_BASE_URL", None)
    print("ALL NOTIFICATION TESTS PASSED SUCCESSFULLY!")


def run_no_show_and_dispute_tests():
    """No-show records, owner-confirmed attendance, completion gating and disputes."""
    from datetime import datetime as dt
    import alerts
    from models import Dispute, Notification
    from app import login_ip_limiter, login_limiter

    app.config["TESTING"] = True
    with app.app_context():
        reset_db()
        login_limiter.clear()
        login_ip_limiter.clear()
        client = app.test_client()

        def login(email):
            logout(client)
            post_with_csrf(client, "/login", data={"email": email, "password": "pass123"}, fetch_path="/login")

        def kinds(user):
            return [n.kind for n in Notification.query.filter_by(user_id=user.id).all()]

        owner = create_user("Owner N", "ownern@test.com")
        anil = create_user("Anil", "anil@test.com")
        bina = create_user("Bina", "bina@test.com")
        admin = create_user("Admin N", "adminn@test.com")
        admin.is_admin = True
        db.session.add(OwnerProfile(user_id=owner.id, business_name="Hotel", business_type="Hospitality", address="X"))
        for person in (anil, bina):
            db.session.add(WorkerProfile(user_id=person.id, bio="b", skills="s", availability="a", upi_id=f"{person.name.lower()}@okicici"))

        def make_job(title, day, start="10:00", end="18:00", slots=1):
            job = Job(owner_id=owner.id, title=title, description="d", category="Hospitality", pay=1000, slots_needed=slots,
                      location="Hotel", date_needed=day, start_time=start, end_time=end)
            db.session.add(job)
            db.session.commit()
            return job

        def hire(job, worker):
            login(worker.email)
            post_with_csrf(client, f"/jobs/{job.id}/apply", fetch_path="/dashboard/worker")
            login("ownern@test.com")
            application = Application.query.filter_by(job_id=job.id, worker_id=worker.id).one()
            post_with_csrf(client, f"/applications/{application.id}/accept")
            db.session.refresh(application)
            return application

        past = make_job("Banquet (yesterday)", date.today() - timedelta(days=1))
        future = make_job("Banquet (next week)", date.today() + timedelta(days=7))
        old = make_job("Old gig", date.today() - timedelta(days=20))
        app_past = hire(past, anil)
        app_future = hire(future, anil)
        app_old = hire(old, bina)

        # Too early: no-show and confirmation both need the shift to have started
        r = post_with_csrf(client, f"/applications/{app_future.id}/no-show", follow_redirects=True)
        assert b"30 minutes after the shift starts" in r.get_data()
        r = post_with_csrf(client, f"/applications/{app_future.id}/confirm-attendance", follow_redirects=True)
        assert b"once the shift has started" in r.get_data()
        html = client.get("/dashboard/owner").get_data(as_text=True)
        assert f"/applications/{app_past.id}/no-show" in html and f"/applications/{app_future.id}/no-show" not in html
        assert f"/applications/{app_past.id}/confirm-attendance" in html

        # Only the job's owner can record a no-show
        login("bina@test.com")
        post_with_csrf(client, f"/applications/{app_past.id}/no-show", fetch_path="/dashboard/worker")
        assert db.session.get(Application, app_past.id).shift_stage == "hired"

        # Record a no-show on yesterday's shift: unsent advance voided, slot freed (not reopened: day is over)
        login("ownern@test.com")
        assert Payment.query.filter_by(application_id=app_past.id, status="pending").count() == 1
        r = post_with_csrf(client, f"/applications/{app_past.id}/no-show", follow_redirects=True)
        assert b"marked as a no-show" in r.get_data() and b"unsent advance payment was cancelled" in r.get_data()
        db.session.refresh(app_past)
        db.session.refresh(past)
        assert app_past.shift_stage == "no_show" and app_past.no_show_marked_at is not None
        assert Payment.query.filter_by(application_id=app_past.id).count() == 0
        assert past.slots_filled == 0 and past.status == "filled"
        assert "no_show_recorded" in kinds(anil)
        rel = worker_reliability(anil.id)
        assert rel["missed"] == 1 and rel["label"] == "⚠ 1 missed • 0% Show-Up"
        # Can't be settled twice
        r = post_with_csrf(client, f"/applications/{app_past.id}/confirm-attendance", follow_redirects=True)
        assert b"already settled" in r.get_data()

        # A no-show worker can't sneak in attendance with the End OTP
        login("anil@test.com")
        r = post_with_csrf(client, f"/applications/{app_past.id}/verify-otp", data={"otp_type": "end", "otp": app_past.end_otp},
                           fetch_path="/dashboard/worker", follow_redirects=True)
        assert b"recorded a no-show" in r.get_data()
        assert db.session.get(Application, app_past.id).shift_stage == "no_show"
        worker_html = client.get("/dashboard/worker").get_data(as_text=True)
        assert "No-show recorded by the owner" in worker_html and "I was there" in worker_html

        # Same-day no-show reopens the slot as URGENT for a replacement (clock pinned to 11:00 local)
        real_local_now = alerts.local_now
        pinned = dt.combine(date.today(), dt.min.time()).replace(hour=11)
        alerts.local_now = lambda: pinned
        try:
            today_job = make_job("Lunch service", pinned.date(), start="10:00", end="15:00")
            app_today = hire(today_job, bina)
            db.session.refresh(today_job)
            assert today_job.status == "filled"
            r = post_with_csrf(client, f"/applications/{app_today.id}/no-show", follow_redirects=True)
            assert b"open again as URGENT" in r.get_data()
            db.session.refresh(today_job)
            assert today_job.status == "open" and today_job.is_urgent and today_job.slots_filled == 0
            # ...but at 10:20 (inside the 30-minute grace) it would have been refused
            alerts.local_now = lambda: pinned.replace(hour=10, minute=20)
            other_today = make_job("Lunch service 2", pinned.date(), start="10:00", end="15:00")
            app_other = hire(other_today, anil)
            r = post_with_csrf(client, f"/applications/{app_other.id}/no-show", follow_redirects=True)
            assert b"30 minutes after" in r.get_data()
        finally:
            alerts.local_now = real_local_now

        # Completing a job where the only hire was a no-show: allowed, no remaining payment, worker told how to dispute
        r = post_with_csrf(client, f"/jobs/{past.id}/complete", follow_redirects=True)
        assert b"Job marked as completed" in r.get_data()
        assert Payment.query.filter_by(application_id=app_past.id, payment_type="remaining").count() == 0
        assert "job_completed_no_show" in kinds(anil)

        # Disputes: outsiders can't open one; reasons depend on role; descriptions must be meaningful
        login("bina@test.com")
        r = client.get(f"/applications/{app_past.id}/dispute")
        assert r.status_code == 302
        login("anil@test.com")
        form = client.get(f"/applications/{app_past.id}/dispute").get_data(as_text=True)
        assert re.search(r'value="no_show_contested"[^>]* checked>', form), "Contesting the no-show should be preselected"
        assert 'value="misconduct"' not in form
        r = post_with_csrf(client, f"/applications/{app_past.id}/dispute", data={"reason": "no_show_contested", "description": "too short"},
                           follow_redirects=True)
        assert b"20 to 2,000 characters" in r.get_data()
        story = "I arrived at 9:50, the manager Ravi let me in and I served until 6pm. Staff can confirm."
        r = post_with_csrf(client, f"/applications/{app_past.id}/dispute", data={"reason": "no_show_contested", "description": story},
                           follow_redirects=True)
        assert b"Dispute submitted" in r.get_data()
        dispute = Dispute.query.filter_by(application_id=app_past.id).one()
        assert dispute.status == "open" and dispute.raised_by_id == anil.id and dispute.against_id == owner.id
        assert "dispute_raised" in kinds(owner) and "dispute_admin" in kinds(admin)
        r = client.get(f"/applications/{app_past.id}/dispute", follow_redirects=True)
        assert b"already have an open dispute" in r.get_data()
        assert "Dispute open" in client.get("/dashboard/worker").get_data(as_text=True)

        # Owners can't use worker-only reasons
        login("ownern@test.com")
        r = post_with_csrf(client, f"/applications/{app_past.id}/dispute", data={"reason": "no_show_contested", "description": story},
                           follow_redirects=True)
        assert b"Choose what the problem is" in r.get_data()
        assert "Dispute open" in client.get("/dashboard/owner").get_data(as_text=True)

        # Window: disputes close 14 days after the work date
        login("bina@test.com")
        r = client.get(f"/applications/{app_old.id}/dispute", follow_redirects=True)
        assert b"within 14 days" in r.get_data()

        # Admin queue: only admins; resolution needs a note
        assert client.get("/admin/disputes").status_code == 302
        login("adminn@test.com")
        queue = client.get("/admin/disputes").get_data(as_text=True)
        assert "Banquet (yesterday)" in queue and "I arrived at 9:50" in queue and "No-Show" in queue
        assert "Disputes" in client.get("/admin/verifications").get_data(as_text=True)
        r = post_with_csrf(client, f"/admin/disputes/{dispute.id}/resolve", data={"outcome": "upheld", "note": ""},
                           fetch_path="/admin/disputes", follow_redirects=True)
        assert b"short note" in r.get_data()
        assert db.session.get(Dispute, dispute.id).status == "open"

        # Upholding a contested no-show restores attendance and makes both payments due
        r = post_with_csrf(client, f"/admin/disputes/{dispute.id}/resolve",
                           data={"outcome": "upheld", "note": "Two staff members confirmed Anil worked the shift."},
                           fetch_path="/admin/disputes", follow_redirects=True)
        assert b"no-show record was removed" in r.get_data()
        db.session.refresh(app_past)
        dispute = db.session.get(Dispute, dispute.id)
        assert dispute.status == "upheld" and dispute.resolved_by_id == admin.id
        assert app_past.shift_stage == "completed" and app_past.attendance_method == "admin"
        pays = {p.payment_type: p.amount for p in Payment.query.filter_by(application_id=app_past.id).all()}
        assert pays == {"advance": 300, "remaining": 700}
        assert kinds(anil).count("dispute_resolved") == 1 and kinds(owner).count("dispute_resolved") == 1
        assert worker_reliability(anil.id)["count"] == 1
        r = post_with_csrf(client, f"/admin/disputes/{dispute.id}/resolve", data={"outcome": "rejected", "note": "again"},
                           fetch_path="/admin/disputes", follow_redirects=True)
        assert b"already closed" in r.get_data()

        # A rejected dispute changes nothing
        login("ownern@test.com")
        post_with_csrf(client, f"/applications/{app_today.id}/dispute",
                       data={"reason": "misconduct", "description": "Worker was rude to guests at the start of service."})
        owner_dispute = Dispute.query.filter_by(raised_by_id=owner.id).one()
        login("adminn@test.com")
        post_with_csrf(client, f"/admin/disputes/{owner_dispute.id}/resolve",
                       data={"outcome": "rejected", "note": "No evidence provided."}, fetch_path="/admin/disputes")
        assert db.session.get(Dispute, owner_dispute.id).status == "rejected"
        assert db.session.get(Application, app_today.id).shift_stage == "no_show"

        # Withdrawing: only the raiser, only while open
        login("anil@test.com")
        post_with_csrf(client, f"/applications/{app_future.id}/dispute",
                       data={"reason": "job_misrepresented", "description": "Listing said 6 hours but owner now says 10 hours."})
        mine = Dispute.query.filter_by(application_id=app_future.id).one()
        login("ownern@test.com")
        post_with_csrf(client, f"/disputes/{mine.id}/withdraw")
        assert db.session.get(Dispute, mine.id).status == "open"
        login("anil@test.com")
        r = post_with_csrf(client, f"/disputes/{mine.id}/withdraw", fetch_path="/dashboard/worker", follow_redirects=True)
        assert b"Dispute withdrawn" in r.get_data()
        assert db.session.get(Dispute, mine.id).status == "withdrawn"
        logout(client)

    print("ALL NO-SHOW AND DISPUTE TESTS PASSED SUCCESSFULLY!")


def run_flexible_pay_and_credential_tests():
    """Pay types, overtime, tips, per-field details and licence/certificate gating."""
    import io
    import json
    import fields
    from models import Notification, WorkerCredential
    from app import login_ip_limiter, login_limiter

    app.config["TESTING"] = True
    with app.app_context():
        reset_db()
        login_limiter.clear()
        login_ip_limiter.clear()
        client = app.test_client()

        def login(email):
            logout(client)
            post_with_csrf(client, "/login", data={"email": email, "password": "pass123"}, fetch_path="/login")

        # --- Pay maths ------------------------------------------------------------
        class J:  # minimal stand-in for a Job
            def __init__(self, **kw):
                self.pay, self.pay_type, self.pay_rate, self.estimated_units, self.overtime_multiplier, self.pay_unit = (
                    kw.get("pay", 0), kw["pay_type"], kw.get("rate"), kw.get("units"), kw.get("ot"), kw.get("unit"))
        assert fields.settled_amount(J(pay_type="fixed", pay=900), 3) == 900
        assert fields.settled_amount(J(pay_type="hourly", rate=200, units=8), 10) == 2000
        assert fields.settled_amount(J(pay_type="hourly", rate=200, units=8, ot=1.5), 10) == 2200
        assert fields.settled_amount(J(pay_type="hourly", rate=200, units=8, ot=1.5), 6) == 1200
        assert fields.settled_amount(J(pay_type="per_unit", rate=35, units=20, unit="delivery"), 27) == 945
        assert fields.unit_label(J(pay_type="per_unit", unit="delivery"), plural=True) == "deliveries"
        assert fields.unit_label(J(pay_type="daily"), plural=True) == "days"

        owner = create_user("Owner F", "ownerf@test.com")
        ravi = create_user("Ravi", "ravi@test.com")
        sita = create_user("Sita", "sita@test.com")
        admin = create_user("Admin F", "adminf@test.com")
        admin.is_admin = True
        db.session.add(OwnerProfile(user_id=owner.id, business_name="Academy", business_type="Education", address="X"))
        for person in (ravi, sita):
            db.session.add(WorkerProfile(user_id=person.id, bio="b", skills="s", availability="a", upi_id=f"{person.name.lower()}@okicici"))
        db.session.commit()

        # --- Posting: validation of pay settings and field details ----------------
        login("ownerf@test.com")
        base = {
            "job_mode": "shift", "title": "Evening maths tutor", "description": "Help two students with algebra.",
            "category": "Tutoring/Education", "slots_needed": "1", "duration_choice": "1 day",
            "location": "Jayanagar, Bengaluru", "date_needed": str(date.today() + timedelta(days=3)),
            "start_time": "17:00", "end_time": "19:00",
        }
        tutoring = dict(base, pay_type="hourly", pay_rate="300", estimated_units="2",
                        detail_subject="Maths", detail_grade="Class 9–10", detail_teaching_mode="At student's home",
                        required_credentials=["teaching_qualification", "bogus_cert"])

        def post(data):
            return post_with_csrf(client, "/dashboard/owner/post-job", data=data, follow_redirects=True).get_data(as_text=True)

        assert "Subject is required for Tutoring/Education jobs." in post({k: v for k, v in tutoring.items() if k != "detail_subject"})
        assert "Choose a valid option for Class / level." in post(dict(tutoring, detail_grade="PhD"))
        post(dict(tutoring, pay_type="weekly"))
        post(dict(tutoring, pay_rate="0"))
        post(dict(tutoring, overtime_multiplier="3"))
        post(dict(tutoring, pay_type="per_unit"))  # per_unit without a unit name
        assert Job.query.count() == 0, "invalid pay/detail settings must not create a job"

        post(dict(tutoring, overtime_multiplier="1.5"))
        tutor_job = Job.query.filter_by(title="Evening maths tutor").one()
        assert (tutor_job.pay_type, tutor_job.pay_rate, tutor_job.estimated_units, tutor_job.overtime_multiplier) == ("hourly", 300, 2, 1.5)
        assert tutor_job.pay == 600, "pay stores the per-person estimate"
        assert json.loads(tutor_job.details) == {"subject": "Maths", "grade": "Class 9–10", "teaching_mode": "At student's home"}
        assert tutor_job.required_credentials == "teaching_qualification", "unknown credential keys are dropped"

        post(dict(base, title="Parcel drops", category="Delivery", pay_type="per_unit", pay_rate="40", estimated_units="25",
                  pay_unit="delivery", detail_vehicle="Bicycle"))
        drops = Job.query.filter_by(title="Parcel drops").one()
        assert (drops.pay, drops.pay_unit, drops.required_credentials) == (1000, "delivery", None)

        post(dict(base, title="Fixed banquet", category="Hospitality", pay="900"))
        assert Job.query.filter_by(title="Fixed banquet").one().pay_type == "fixed"

        html = client.get("/dashboard/owner").get_data(as_text=True)
        assert "₹300<span" in html and "/hour" in html and "Subject:" in html

        # --- Credential gate on applying --------------------------------------------
        login("ravi@test.com")
        html = client.get("/dashboard/worker").get_data(as_text=True)
        assert "Upload Teaching qual. to apply" in html and 'pay-amount">300</span><span class="pay-unit">/hour' in html
        r = post_with_csrf(client, f"/jobs/{tutor_job.id}/apply", fetch_path="/dashboard/worker", follow_redirects=True)
        assert "This job needs: Teaching qualification" in r.get_data(as_text=True)
        assert Application.query.filter_by(job_id=tutor_job.id).count() == 0

        def upload(data, filename="cert.png"):
            payload = dict(data)
            payload["document"] = (io.BytesIO(b"\x89PNG fake"), filename)
            payload["csrf_token"] = get_csrf(client, "/account/credentials")
            return client.post("/account/credentials", data=payload, content_type="multipart/form-data",
                               follow_redirects=True).get_data(as_text=True)

        assert "Choose which licence" in upload({"credential_type": "nope"})
        assert "already expired" in upload({"credential_type": "teaching_qualification",
                                            "expires_on": str(date.today() - timedelta(days=1))})
        assert "PNG, JPG" in upload({"credential_type": "teaching_qualification"}, filename="cert.exe")
        assert WorkerCredential.query.count() == 0
        assert "Teaching qualification" in upload({"credential_type": "teaching_qualification", "reference": "BED-123"})
        credential = WorkerCredential.query.filter_by(user_id=ravi.id).one()
        assert credential.status == "pending" and credential.document_filename
        stored_path = os.path.join(app.config["UPLOAD_FOLDER"], credential.document_filename)
        assert os.path.isfile(stored_path)

        post_with_csrf(client, f"/jobs/{tutor_job.id}/apply", fetch_path="/dashboard/worker")
        assert Application.query.filter_by(job_id=tutor_job.id, worker_id=ravi.id).count() == 1, "pending credential allows applying"

        # Sita uploads one too; she can't touch Ravi's, and non-admins can't review
        login("sita@test.com")
        upload({"credential_type": "teaching_qualification"})
        sita_cred = WorkerCredential.query.filter_by(user_id=sita.id).one()
        post_with_csrf(client, f"/account/credentials/{credential.id}/delete", fetch_path="/account/credentials")
        assert db.session.get(WorkerCredential, credential.id) is not None
        assert client.get("/admin/credentials").status_code in (302, 403, 404)

        login("ownerf@test.com")
        html = client.get("/dashboard/owner").get_data(as_text=True)
        assert "Teaching qual. · in review" in html

        # Admin approves Ravi's, rejects Sita's (file deleted)
        login("adminf@test.com")
        html = client.get("/admin/credentials").get_data(as_text=True)
        assert "BED-123" in html and "Licences" in html
        post_with_csrf(client, f"/admin/credentials/{credential.id}/approve", fetch_path="/admin/credentials")
        sita_path = os.path.join(app.config["UPLOAD_FOLDER"], sita_cred.document_filename)
        post_with_csrf(client, f"/admin/credentials/{sita_cred.id}/reject", data={"note": "Blurry photo."}, fetch_path="/admin/credentials")
        db.session.refresh(credential)
        db.session.refresh(sita_cred)
        assert credential.status == "verified" and sita_cred.status == "rejected"
        assert sita_cred.document_filename is None and not os.path.exists(sita_path)
        assert Notification.query.filter_by(user_id=ravi.id, kind="credential_verified").count() == 1
        rejected = Notification.query.filter_by(user_id=sita.id, kind="credential_rejected").one()
        assert "Blurry photo." in rejected.body

        # Rejected credential no longer counts: Sita is still blocked
        login("sita@test.com")
        post_with_csrf(client, f"/jobs/{tutor_job.id}/apply", fetch_path="/dashboard/worker")
        assert Application.query.filter_by(job_id=tutor_job.id, worker_id=sita.id).count() == 0
        # Ravi removes his document; file goes with it
        login("ravi@test.com")
        assert "✓ Verified" in client.get("/account/credentials").get_data(as_text=True)
        post_with_csrf(client, f"/account/credentials/{credential.id}/delete", fetch_path="/account/credentials")
        assert db.session.get(WorkerCredential, credential.id) is None and not os.path.exists(stored_path)

        # --- Completion: actual units, overtime and tips -----------------------------
        def past_job(title, **pay):
            job = Job(owner_id=owner.id, title=title, description="d", category="Retail", slots_needed=1,
                      location="Shop", date_needed=date.today() - timedelta(days=1), start_time="09:00", end_time="17:00", **pay)
            db.session.add(job)
            db.session.commit()
            return job

        def hire_and_attend(job, worker):
            login(worker.email)
            post_with_csrf(client, f"/jobs/{job.id}/apply", fetch_path="/dashboard/worker")
            login("ownerf@test.com")
            application = Application.query.filter_by(job_id=job.id, worker_id=worker.id).one()
            post_with_csrf(client, f"/applications/{application.id}/accept")
            post_with_csrf(client, f"/applications/{application.id}/confirm-attendance")
            db.session.refresh(application)
            assert application.shift_stage == "completed"
            return application

        hourly = past_job("Stock count", pay=1600, pay_type="hourly", pay_rate=200, estimated_units=8, overtime_multiplier=1.5)
        application = hire_and_attend(hourly, ravi)
        assert Payment.query.filter_by(application_id=application.id, payment_type="advance").one().amount == 480

        html = client.get(f"/jobs/{hourly.id}/complete").get_data(as_text=True)
        assert f'name="units_{application.id}"' in html and f'name="tip_{application.id}"' in html
        assert hourly.status != "completed", "GET must not complete the job"

        r = post_with_csrf(client, f"/jobs/{hourly.id}/complete", data={f"units_{application.id}": "10", f"tip_{application.id}": "-5"},
                           fetch_path=f"/jobs/{hourly.id}/complete", follow_redirects=True)
        assert "Tips can be" in r.get_data(as_text=True)
        r = post_with_csrf(client, f"/jobs/{hourly.id}/complete", data={f"units_{application.id}": "abc"},
                           fetch_path=f"/jobs/{hourly.id}/complete", follow_redirects=True)
        assert "Enter numbers" in r.get_data(as_text=True)
        db.session.refresh(hourly)
        assert hourly.status != "completed"

        post_with_csrf(client, f"/jobs/{hourly.id}/complete", data={f"units_{application.id}": "10", f"tip_{application.id}": "100"},
                       fetch_path=f"/jobs/{hourly.id}/complete")
        db.session.refresh(hourly)
        db.session.refresh(application)
        assert hourly.status == "completed"
        assert (application.actual_units, application.final_amount, application.tip_amount) == (10, 2200, 100)
        remaining = Payment.query.filter_by(application_id=application.id, payment_type="remaining").one()
        assert remaining.amount == 2200 - 480 + 100
        done = Notification.query.filter_by(user_id=ravi.id, kind="job_completed").order_by(Notification.id.desc()).first()
        assert "Settled for 10 hours: ₹2,200" in done.body and "₹100 tip" in done.body

        # Per-unit job where fewer units were done than the advance covers: nothing more due
        piece = past_job("Leaflet drops", pay=1000, pay_type="per_unit", pay_rate=50, estimated_units=20, pay_unit="drop")
        piece_app = hire_and_attend(piece, ravi)
        post_with_csrf(client, f"/jobs/{piece.id}/complete", data={f"units_{piece_app.id}": "4"}, fetch_path=f"/jobs/{piece.id}/complete")
        db.session.refresh(piece_app)
        assert piece_app.final_amount == 200
        assert Payment.query.filter_by(application_id=piece_app.id, payment_type="remaining").count() == 0

        # Plain POST (no settlement fields) on a fixed job settles as agreed
        fixed = past_job("Shelf fill", pay=900)
        fixed_app = hire_and_attend(fixed, sita)
        post_with_csrf(client, f"/jobs/{fixed.id}/complete")
        db.session.refresh(fixed_app)
        assert fixed_app.final_amount == 900 and fixed_app.tip_amount == 0
        assert Payment.query.filter_by(application_id=fixed_app.id, payment_type="remaining").one().amount == 630

        # Earnings reflect settled pay + tips
        login("ravi@test.com")
        html = client.get("/dashboard/worker").get_data(as_text=True)
        assert "2,500" in html, "earnings = 2,200 + 100 tip + 200"

    print("ALL FLEXIBLE PAY AND CREDENTIAL TESTS PASSED SUCCESSFULLY!")


def run_deployment_tests():
    """Database URLs, migrations, shared rate limits, HTTPS, health checks and backups."""
    import subprocess
    import sys
    import tempfile
    import app as app_module
    import backup
    import ratelimit
    from app import login_ip_limiter, login_limiter

    app.config["TESTING"] = True
    with app.app_context():
        reset_db()
        login_limiter.clear()
        login_ip_limiter.clear()
        client = app.test_client()

        # --- Config helpers -------------------------------------------------------
        saved = os.environ.get("DATABASE_URL")
        for raw, expected in [
            ("postgres://u:p@h:5432/d", "postgresql+psycopg://u:p@h:5432/d"),
            ("postgresql://u:p@h/d", "postgresql+psycopg://u:p@h/d"),
            ("postgresql+psycopg://u@h/d", "postgresql+psycopg://u@h/d"),
            ("", "sqlite:///tempwork.db"),
        ]:
            os.environ["DATABASE_URL"] = raw
            assert app_module.database_url() == expected, raw
        os.environ["DATABASE_URL"] = saved
        os.environ["WT_FLAG"] = "Yes"
        assert app_module.env_flag("WT_FLAG") and not app_module.env_flag("WT_UNSET")
        assert app_module.env_flag("WT_UNSET", default=True)
        os.environ["WT_FLAG"] = "0"
        assert not app_module.env_flag("WT_FLAG", default=True)

        # --- Production settings guard ---------------------------------------------
        old_env, old_secret = app_module.APP_ENV, os.environ.pop("SECRET_KEY", None)
        app_module.APP_ENV = "production"
        try:
            app_module.check_production_settings()
            raise AssertionError("production without SECRET_KEY must refuse to start")
        except RuntimeError as error:
            assert "SECRET_KEY" in str(error)
        os.environ["SECRET_KEY"] = "x" * 64
        app_module.check_production_settings()  # only warnings now
        app_module.APP_ENV = old_env
        os.environ.pop("SECRET_KEY")
        if old_secret:
            os.environ["SECRET_KEY"] = old_secret

        # --- Rate limiter (memory, Redis when available, Redis-down fallback) ------
        def exercise(limiter):
            limiter.clear()
            for _ in range(3):
                assert not limiter.is_blocked("1.2.3.4|a@x.com")
                limiter.hit("1.2.3.4|a@x.com")
            assert limiter.is_blocked("1.2.3.4|a@x.com")
            limiter.hit("5.6.7.8|a@x.com")
            limiter.hit("5.6.7.8|b[1]@x.com")
            limiter.reset_matching("|a@x.com")
            assert not limiter.is_blocked("1.2.3.4|a@x.com")
            limiter.hit("5.6.7.8|b[1]@x.com")
            limiter.hit("5.6.7.8|b[1]@x.com")
            assert limiter.is_blocked("5.6.7.8|b[1]@x.com"), "glob characters in keys must not break matching"
            limiter.clear()
            assert not limiter.is_blocked("5.6.7.8|b[1]@x.com")

        exercise(ratelimit.SlidingWindowLimiter("t_mem", 3, 60))
        assert ratelimit.get_redis() is None

        test_redis = os.environ.get("WORKTAP_TEST_REDIS_URL")
        if test_redis:
            os.environ["REDIS_URL"] = test_redis
            ratelimit._redis_client = None
            shared_a = ratelimit.SlidingWindowLimiter("t_shared", 3, 60)
            shared_b = ratelimit.SlidingWindowLimiter("t_shared", 3, 60)  # e.g. another worker process
            exercise(shared_a)
            for _ in range(3):
                shared_a.hit("k")
            assert shared_b.is_blocked("k") and not shared_b.events, "count must be shared through Redis"
            shared_b.reset("k")
            assert not shared_a.is_blocked("k")
            resp = client.get("/healthz")
            assert resp.get_json()["redis"] == "ok"
            print("  (Redis limiter checks ran against", test_redis.split("@")[-1] + ")")
        else:
            print("  (set WORKTAP_TEST_REDIS_URL to also test the Redis limiter)")

        os.environ["REDIS_URL"] = "redis://127.0.0.1:1/0"  # nothing listens there
        ratelimit._redis_client, ratelimit._redis_disabled_until = None, 0.0
        fallback = ratelimit.SlidingWindowLimiter("t_down", 2, 60)
        fallback.hit("k")
        fallback.hit("k")
        assert fallback.is_blocked("k"), "Redis outage must fall back to in-memory limits, not fail open"
        assert ratelimit.get_redis() is None, "after a failure Redis is skipped for a while"
        resp = client.get("/healthz")
        assert resp.status_code == 200 and resp.get_json()["redis"] == "unavailable"
        os.environ.pop("REDIS_URL")
        ratelimit._redis_client, ratelimit._redis_disabled_until = None, 0.0

        # --- Health check and security headers -------------------------------------
        resp = client.get("/healthz")
        assert resp.status_code == 200 and resp.get_json() == {"status": "ok", "database": "ok", "redis": "not configured"}
        resp = client.get("/login")
        assert resp.headers["X-Frame-Options"] == "DENY" and resp.headers["X-Content-Type-Options"] == "nosniff"
        assert "Strict-Transport-Security" not in resp.headers

        # HEAD must never run form handlers (it skips CSRF and counted as a failed login)
        user = create_user("Head Probe", "head@test.com")
        db.session.commit()
        for _ in range(8):
            assert client.head("/login").status_code == 200
        assert not login_limiter.events and not login_ip_limiter.is_blocked("127.0.0.1")

        # --- HTTPS enforcement --------------------------------------------------------
        app_module.FORCE_HTTPS = True
        try:
            resp = client.get("/login?next=x")
            assert resp.status_code == 301 and resp.headers["Location"] == "https://localhost/login?next=x"
            assert client.get("/healthz").status_code == 200, "health checks stay on plain HTTP for load balancers"
            resp = client.get("/login", base_url="https://localhost")
            assert resp.status_code == 200 and "max-age=31536000" in resp.headers["Strict-Transport-Security"]
        finally:
            app_module.FORCE_HTTPS = False

        # --- Backups --------------------------------------------------------------------
        with tempfile.TemporaryDirectory() as tmp:
            source = os.path.join(tmp, "live.db")
            import sqlite3
            live = sqlite3.connect(source)
            live.execute("create table t (x)")
            live.execute("insert into t values (42)")
            live.commit()
            uploads = os.path.join(tmp, "uploads")
            os.makedirs(uploads)
            open(os.path.join(uploads, "id.png"), "wb").write(b"img")
            dest = os.path.join(tmp, "backups")
            created = []
            for stamp in ("20260101-000000", "20260102-000000", "20260103-000000"):
                backup._timestamp = lambda stamp=stamp: stamp
                made, removed = backup.run_backup(f"sqlite:///{source}", uploads, dest, keep=2)
                created.extend(made)
            live.close()
            names = sorted(os.listdir(dest))
            assert names == ["worktap-db-20260102-000000.sqlite3.gz", "worktap-db-20260103-000000.sqlite3.gz",
                             "worktap-uploads-20260102-000000.tar.gz", "worktap-uploads-20260103-000000.tar.gz"], names
            import gzip
            import tarfile
            restored = os.path.join(tmp, "restored.db")
            with gzip.open(os.path.join(dest, names[1]), "rb") as packed, open(restored, "wb") as out:
                out.write(packed.read())
            check = sqlite3.connect(restored)
            assert check.execute("select x from t").fetchone() == (42,)
            check.close()
            with tarfile.open(os.path.join(dest, names[3])) as archive:
                assert "uploads/id.png" in archive.getnames()
            try:
                backup.run_backup("sqlite:///:memory:", uploads, dest)
                raise AssertionError("in-memory databases can't be backed up")
            except RuntimeError:
                pass

        # --- Migrations match the models (fresh SQLite file, upgrade then autogenerate check)
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, DATABASE_URL=f"sqlite:///{os.path.join(tmp, 'm.db')}", NOTIFY_SCHEDULER="off")
            flask_cli = [sys.executable, "-m", "flask", "--app", "app", "db"]
            here = os.path.dirname(os.path.abspath(__file__))
            for args in (["upgrade"], ["check"], ["downgrade", "base"], ["upgrade"]):
                result = subprocess.run(flask_cli + args, cwd=here, env=env, capture_output=True, text=True)
                assert result.returncode == 0, (args, result.stdout, result.stderr)
            assert "No new upgrade operations detected" in subprocess.run(
                flask_cli + ["check"], cwd=here, env=env, capture_output=True, text=True).stdout

    print("ALL DEPLOYMENT TESTS PASSED SUCCESSFULLY!")


def run_privacy_tests():
    """Consent, policy pages, data export, account deletion, retention purge and the audit log."""
    import json
    from datetime import datetime as dt
    import privacy
    from models import AuditLog, Dispute, Notification, VerificationCode, WorkerCredential
    from app import login_ip_limiter, login_limiter, signup_limiter

    app.config["TESTING"] = True
    uploads = app.config["UPLOAD_FOLDER"]
    with app.app_context():
        reset_db()
        for limiter in (login_limiter, login_ip_limiter, signup_limiter):
            limiter.clear()
        client = app.test_client()

        def login(email, password="pass123"):
            logout(client)
            return post_with_csrf(client, "/login", data={"email": email, "password": password}, fetch_path="/login")

        def actions():
            return [entry.action for entry in AuditLog.query.order_by(AuditLog.id).all()]

        def make_file(name):
            path = os.path.join(uploads, name)
            with open(path, "wb") as handle:
                handle.write(b"doc")
            return path

        # --- Policy pages are public; grievance contact is configurable ------------------
        os.environ["GRIEVANCE_EMAIL"] = "grievance@worktap.test"
        for path in ("/privacy", "/terms"):
            resp = client.get(path)
            assert resp.status_code == 200 and "grievance@worktap.test" in resp.get_data(as_text=True), path
        assert "Digital Personal Data Protection Act" in client.get("/privacy").get_data(as_text=True)
        os.environ.pop("GRIEVANCE_EMAIL")

        # --- Signup requires consent and records the version ------------------------------
        signup = {"name": "Nia", "email": "nia@test.com", "phone": "9877700001", "password": "longpassword1"}
        resp = post_with_csrf(client, "/signup", data=signup, fetch_path="/signup")
        assert resp.status_code == 400 and b"18 or older" in resp.get_data()
        assert User.query.filter_by(email="nia@test.com").count() == 0
        assert 'name="consent"' in client.get("/signup").get_data(as_text=True)
        post_with_csrf(client, "/signup", data=dict(signup, consent="1"), fetch_path="/signup")
        nia = User.query.filter_by(email="nia@test.com").one()
        assert nia.consent_version == privacy.POLICY_VERSION and nia.consent_at is not None

        # --- Existing users without consent are asked once, then sent back -----------------
        legacy = create_user("Legacy", "legacy@test.com")
        legacy.consent_version = None
        db.session.commit()
        login("legacy@test.com")
        resp = client.get("/dashboard/worker")
        assert resp.status_code == 302 and "/consent" in resp.headers["Location"]
        assert client.get("/account/privacy").status_code == 200, "your-data page works before consenting"
        post_with_csrf(client, "/consent", data={"next": "/dashboard/worker"}, fetch_path="/consent")
        assert privacy.needs_consent(db.session.get(User, legacy.id)), "unticked box must not record consent"
        resp = post_with_csrf(client, "/consent", data={"consent": "1", "next": "//evil.example/x"}, fetch_path="/consent")
        assert resp.headers["Location"].endswith("/choose-role"), "open redirects are refused"
        assert not privacy.needs_consent(db.session.get(User, legacy.id))
        assert client.get("/dashboard/worker").status_code == 200

        # --- Set up an owner, a worker with documents and history, and an admin ------------
        owner = create_user("Owner P", "ownerp@test.com")
        worker = create_user("Wren", "wren@test.com")
        other = create_user("Otto", "otto@test.com")
        admin = create_user("Admin P", "adminp@test.com")
        admin.is_admin = True
        db.session.add(OwnerProfile(user_id=owner.id, business_name="Cafe", business_type="Food", address="MG Road"))
        id_file = "a" * 32 + ".png"
        cred_file = "b" * 32 + ".pdf"
        make_file(id_file)
        make_file(cred_file)
        profile = WorkerProfile(user_id=worker.id, bio="Barista", skills="coffee", availability="evenings",
                                upi_id="wren@okicici", latitude=12.9, longitude=77.6, id_document_filename=id_file,
                                verification_status="pending")
        db.session.add(profile)
        db.session.add(WorkerProfile(user_id=other.id, bio="b", skills="s", availability="a", upi_id="otto@okicici"))
        db.session.add(WorkerCredential(user_id=worker.id, credential_type="fssai_food_handler",
                                        document_filename=cred_file, status="pending"))
        db.session.commit()

        def job(title, status="open", day=1):
            item = Job(owner_id=owner.id, title=title, description="d", category="Hospitality", pay=1000,
                       slots_needed=1, location="Cafe", date_needed=date.today() + timedelta(days=day),
                       start_time="10:00", end_time="18:00", status=status)
            db.session.add(item)
            db.session.commit()
            return item

        past = job("Last month shift", status="completed", day=-30)
        done_app = Application(job_id=past.id, worker_id=worker.id, status="accepted", shift_stage="completed",
                               pitch="I love coffee")
        db.session.add(done_app)
        db.session.flush()
        db.session.add(Payment(job_id=past.id, application_id=done_app.id, amount=1000, payment_type="remaining",
                               status="confirmed"))
        db.session.add(Review(job_id=past.id, reviewer_id=worker.id, reviewee_id=owner.id, rating=5, comment="Owner P was kind"))
        db.session.add(Review(job_id=past.id, reviewer_id=owner.id, reviewee_id=worker.id, rating=4, comment="Good"))
        open_job = job("Weekend cover")
        db.session.add(Application(job_id=open_job.id, worker_id=worker.id, status="pending", pitch="pick me"))
        db.session.commit()

        # --- Admin document views and reviews are audited --------------------------------
        login("adminp@test.com")
        resp = client.get(f"/admin/uploads/{id_file}")
        assert resp.status_code == 200 and resp.headers["Cache-Control"] == "no-store"
        resp.close()
        assert client.get("/admin/uploads/" + "c" * 32 + ".png").status_code == 404, "unreferenced files aren't served"
        post_with_csrf(client, f"/admin/verifications/{profile.id}/approve", fetch_path="/admin/verifications")
        db.session.refresh(profile)
        assert profile.verification_status == "verified" and profile.verified_at is not None
        credential = WorkerCredential.query.filter_by(user_id=worker.id).one()
        post_with_csrf(client, f"/admin/credentials/{credential.id}/approve", fetch_path="/admin/credentials")
        assert actions() == ["viewed_id_document", "id_verification_approved", "credential_approved"]
        viewed = AuditLog.query.filter_by(action="viewed_id_document").one()
        assert viewed.actor_id == admin.id and viewed.target_id == worker.id and viewed.ip_address
        html = client.get("/admin/audit").get_data(as_text=True)
        assert "viewed id document" in html and "Wren (#" in html
        assert "credential approved" in client.get("/admin/audit?action=credential_approved").get_data(as_text=True)
        login("wren@test.com")
        assert client.get("/admin/audit").status_code == 302

        # --- Export: everything about me, nothing private about others -------------------
        db.session.add(Dispute(application_id=done_app.id, raised_by_id=owner.id, against_id=worker.id,
                               reason="other", description="Owner's private notes", status="rejected"))
        db.session.commit()
        resp = post_with_csrf(client, "/account/export", fetch_path="/account/privacy")
        assert resp.status_code == 200 and "attachment" in resp.headers["Content-Disposition"]
        data = json.loads(resp.get_data(as_text=True))
        assert data["account"]["email"] == "wren@test.com" and data["account"]["consent"]["policy_version"]
        assert data["worker_profile"]["upi_id"] == "wren@okicici" and data["worker_profile"]["id_document_on_file"]
        assert {a["job_title"] for a in data["applications"]} == {"Last month shift", "Weekend cover"}
        assert data["payments"][0]["amount"] == 1000 and data["reviews_written"][0]["comment"] == "Owner P was kind"
        assert data["disputes"][0]["description"] is None, "the other side's dispute text isn't exported"
        assert "data_exported" in actions()

        # --- Deletion is blocked while work or money is outstanding ----------------------
        live = job("Hired shift")
        hired = Application(job_id=live.id, worker_id=worker.id, status="accepted")
        db.session.add(hired)
        db.session.commit()
        assert "can't delete your account yet" in client.get("/account/privacy").get_data(as_text=True)
        resp = post_with_csrf(client, "/account/delete", data={"password": "pass123", "confirm": "DELETE"},
                              fetch_path="/account/privacy", follow_redirects=True)
        assert b"can&#39;t be deleted yet" in resp.get_data() or b"can't be deleted yet" in resp.get_data()
        assert db.session.get(User, worker.id).deleted_at is None
        db.session.delete(hired)
        live.status = "cancelled"
        db.session.commit()
        post_with_csrf(client, "/account/delete", data={"password": "wrong-pass", "confirm": "DELETE"}, fetch_path="/account/privacy")
        post_with_csrf(client, "/account/delete", data={"password": "pass123", "confirm": "nope"}, fetch_path="/account/privacy")
        assert db.session.get(User, worker.id).deleted_at is None

        # --- Deletion anonymises and erases ------------------------------------------------
        alerts_before = Notification.query.filter_by(user_id=worker.id).count()
        assert alerts_before > 0
        resp = post_with_csrf(client, "/account/delete", data={"password": "pass123", "confirm": "delete"}, fetch_path="/account/privacy")
        assert resp.status_code == 302
        gone = db.session.get(User, worker.id)
        assert gone.deleted_at and gone.name == "Deleted user" and gone.email == f"deleted-{worker.id}@deleted.invalid"
        assert gone.phone is None and not gone.check_password("pass123")
        db.session.refresh(profile)
        assert profile.bio == "" and profile.upi_id is None and profile.latitude is None and profile.id_document_filename is None
        assert not os.path.exists(os.path.join(uploads, id_file)) and not os.path.exists(os.path.join(uploads, cred_file))
        assert WorkerCredential.query.filter_by(user_id=worker.id).count() == 0
        assert Notification.query.filter_by(user_id=worker.id).count() == 0
        assert VerificationCode.query.filter_by(user_id=worker.id).count() == 0
        statuses = {a.job.title: (a.status, a.pitch) for a in Application.query.filter_by(worker_id=worker.id)}
        assert statuses == {"Last month shift": ("accepted", None), "Weekend cover": ("withdrawn", None)}
        assert Payment.query.filter_by(application_id=done_app.id).one().amount == 1000, "financial records stay"
        written = Review.query.filter_by(reviewer_id=worker.id).one()
        assert written.rating == 5 and written.comment is None
        assert Review.query.filter_by(reviewee_id=worker.id).one().rating == 4
        assert "account_deleted" in actions()
        assert client.get("/dashboard/worker").status_code == 302, "the deleted user's session ends"
        login("wren@test.com")
        assert client.get("/dashboard/worker").status_code == 302, "can't log back in with the old email"
        # The phone number is free for a new account
        logout(client)
        post_with_csrf(client, "/signup", data={"name": "New Wren", "email": "wren2@test.com", "phone": "+919000000000",
                                                 "password": "longpassword1", "consent": "1"}, fetch_path="/signup")
        assert User.query.filter_by(email="wren2@test.com").count() == 1

        # --- Owner deletion closes open listings ------------------------------------------
        db.session.add(Application(job_id=open_job.id, worker_id=other.id, status="pending"))
        db.session.commit()
        login("ownerp@test.com")
        post_with_csrf(client, "/account/delete", data={"password": "pass123", "confirm": "DELETE"}, fetch_path="/account/privacy")
        db.session.refresh(open_job)
        assert open_job.status == "cancelled"
        assert Application.query.filter_by(job_id=open_job.id, worker_id=other.id).one().status == "rejected"
        assert db.session.get(OwnerProfile, owner.owner_profile.id).business_name == "Deleted business"

        # --- Retention purge -----------------------------------------------------------------
        now = dt(2027, 3, 1, 12, 0)
        keep_file, old_file, old_cred = "d" * 32 + ".png", "e" * 32 + ".png", "f" * 32 + ".png"
        for name in (keep_file, old_file, old_cred):
            make_file(name)
        recent = WorkerProfile.query.filter_by(user_id=other.id).one()
        recent.id_document_filename, recent.verification_status, recent.verified_at = keep_file, "verified", now - timedelta(days=5)
        aged = create_user("Aged", "aged@test.com")
        db.session.add(WorkerProfile(user_id=aged.id, bio="b", skills="s", availability="a", id_document_filename=old_file,
                                     verification_status="verified", verified_at=now - timedelta(days=31)))
        db.session.add(WorkerCredential(user_id=aged.id, credential_type="first_aid", document_filename=old_cred,
                                        status="verified", reviewed_at=now - timedelta(days=40)))
        db.session.add(VerificationCode(user_id=aged.id, purpose="verify_phone", channel="sms", destination="x",
                                        code_hash="h", expires_at=now - timedelta(days=3)))
        db.session.add(VerificationCode(user_id=aged.id, purpose="verify_phone", channel="sms", destination="x",
                                        code_hash="h", expires_at=now + timedelta(minutes=5)))
        db.session.add(Notification(user_id=aged.id, kind="k", title="old", body="b", created_at=now - timedelta(days=200)))
        db.session.add(Notification(user_id=aged.id, kind="k", title="new", body="b", created_at=now - timedelta(days=2)))
        db.session.add(AuditLog(action="ancient", created_at=now - timedelta(days=400)))
        db.session.commit()
        counts = privacy.purge_expired_data(uploads, now=now)
        assert counts["codes"] >= 1 and VerificationCode.query.filter_by(user_id=aged.id).count() == 1, counts
        assert {k: counts[k] for k in ("id_documents", "credential_documents", "notifications", "audit_entries")} == {
            "id_documents": 1, "credential_documents": 1, "notifications": 1, "audit_entries": 1}, counts
        assert not os.path.exists(os.path.join(uploads, old_file)) and not os.path.exists(os.path.join(uploads, old_cred))
        assert os.path.exists(os.path.join(uploads, keep_file))
        aged_profile = WorkerProfile.query.filter_by(user_id=aged.id).one()
        assert aged_profile.id_document_filename is None and aged_profile.verification_status == "verified"
        assert [n.title for n in Notification.query.filter_by(user_id=aged.id)] == ["new"]
        assert "documents_purged" in actions() and "ancient" not in actions()
        os.remove(os.path.join(uploads, keep_file))

        # --- CLI commands are audited / available -------------------------------------------
        runner = app.test_cli_runner()
        result = runner.invoke(args=["make-admin", "aged@test.com"])
        assert result.exit_code == 0 and "admin_granted" in actions()
        result = runner.invoke(args=["purge-expired-data"])
        assert result.exit_code == 0 and "id_documents: 0" in result.output

    print("ALL PRIVACY TESTS PASSED SUCCESSFULLY!")


if __name__ == "__main__":
    run_tests()
    run_hardening_tests()
    run_phone_and_reset_tests()
    run_notification_tests()
    run_no_show_and_dispute_tests()
    run_flexible_pay_and_credential_tests()
    run_deployment_tests()
    run_privacy_tests()
