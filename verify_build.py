"""Verification script for payments, verification, pagination, and bug fixes."""

from datetime import date, timedelta
import os
import re

# Configure an isolated in-memory SQLite database before importing app so
# instance/tempwork.db is never modified or dropped during test runs.
os.environ["DATABASE_URL"] = "sqlite:///:memory:"

from app import ADMIN_EMAILS, advance_amount, app, build_upi_link, format_inr, remaining_amount
from models import Application, Job, OwnerProfile, Payment, Review, User, WorkerProfile, db


def reset_db():
    db.drop_all()
    db.create_all()


def create_user(name, email, password="pass123"):
    user = User(name=name, email=email)
    user.set_password(password)
    db.session.add(user)
    db.session.flush()
    return user


def get_csrf(client, path=None):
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


def post_with_csrf(client, url, data=None, follow_redirects=False, fetch_path=None):
    payload = dict(data or {})
    if "csrf_token" not in payload:
        payload["csrf_token"] = get_csrf(client, fetch_path or url)
    return client.post(url, data=payload, follow_redirects=follow_redirects)


def run_tests():
    app.config["TESTING"] = True
    with app.app_context():
        assert app.config["SQLALCHEMY_DATABASE_URI"] == "sqlite:///:memory:"
        assert str(db.engine.url) == "sqlite:///:memory:", (
            f"Refusing to run tests against non-memory database: {db.engine.url}"
        )
        reset_db()
        admin_email = "admin@test.com"
        ADMIN_EMAILS.add(admin_email)

        # ---------------------------------------------------------
        # Bug 8: CSRF Protection Verification
        # ---------------------------------------------------------
        client = app.test_client()
        # Direct POST without CSRF token must be rejected with 400 Bad Request
        csrf_block_resp = client.post("/login", data={"email": "nobody@test.com", "password": "pass"})
        assert csrf_block_resp.status_code == 400, "POST without CSRF token must return 400 Bad Request"

        # ---------------------------------------------------------
        # Seed users and profiles
        # ---------------------------------------------------------
        owner = create_user("Owner One", "owner@test.com")
        worker = create_user("Worker One", "worker@test.com")
        create_user("Admin", admin_email)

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
        client.get("/logout")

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
        client.get("/logout")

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
        # Bug 1: Verify UPI link targets worker's UPI ID, NOT owner's
        # ---------------------------------------------------------
        upi_link = build_upi_link(worker, advance.amount, advance.payment_type)
        assert "pa=worker@upi" in upi_link
        assert "owner@upi" not in upi_link

        resp = client.get(f"/payments/{advance.id}")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "worker@upi" in html
        assert "Mark as Sent" in html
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
        client.get("/logout")

        post_with_csrf(client, "/login", data={"email": "worker@test.com", "password": "pass123"})
        resp = client.get(f"/payments/{advance.id}")
        assert b"Confirm Received" in resp.get_data()
        post_with_csrf(client, f"/payments/{advance.id}/confirm")
        assert db.session.get(Payment, advance.id).status == "confirmed"

        # ---------------------------------------------------------
        # Complete job -> remaining payment
        # ---------------------------------------------------------
        client.get("/logout")
        post_with_csrf(client, "/login", data={"email": "owner@test.com", "password": "pass123"})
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
        client.get("/logout")
        post_with_csrf(client, "/login", data={"email": "worker@test.com", "password": "pass123"})
        post_with_csrf(client, f"/jobs/{partial_job.id}/apply")
        client.get("/logout")

        post_with_csrf(client, "/login", data={"email": "owner@test.com", "password": "pass123"})
        p_app = Application.query.filter_by(job_id=partial_job.id, worker_id=worker.id).first()
        post_with_csrf(client, f"/applications/{p_app.id}/accept")
        db.session.refresh(partial_job)
        assert partial_job.slots_filled == 1
        assert partial_job.status == "open"  # partially filled, not 'filled'

        # Since date_needed has passed and slots_filled > 0, owner can mark completed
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
        client.get("/logout")
        post_with_csrf(client, "/login", data={"email": "worker@test.com", "password": "pass123"})
        w_dash = client.get("/dashboard/worker")
        assert w_dash.status_code == 200
        assert "Warehouse Helper" in w_dash.get_data(as_text=True)

        # ---------------------------------------------------------
        # Reviews and self-review protection
        # ---------------------------------------------------------
        # Owner reviews worker for first completed job
        client.get("/logout")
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
            assert "ADMIN_EMAILS=" in env_content

        profile = WorkerProfile.query.filter_by(user_id=worker.id).first()
        profile.verification_status = "pending"
        profile.id_document_filename = "test.png"
        db.session.commit()

        client.get("/logout")
        post_with_csrf(client, "/login", data={"email": admin_email, "password": "pass123"})
        resp = client.get("/admin/verifications")
        assert resp.status_code == 200
        post_with_csrf(client, f"/admin/verifications/{profile.id}/approve")
        assert db.session.get(WorkerProfile, profile.id).verification_status == "verified"

        # Non-admin blocked from admin page
        client.get("/logout")
        post_with_csrf(client, "/login", data={"email": "worker@test.com", "password": "pass123"})
        non_admin_resp = client.get("/admin/verifications")
        assert non_admin_resp.status_code in [302, 403, 404]

        # ---------------------------------------------------------
        # INR formatting & pagination
        # ---------------------------------------------------------
        assert format_inr(1000) == "1,000"

        ADMIN_EMAILS.discard(admin_email)
        print("ALL AUDIT FIXES AND REGRESSION TESTS PASSED SUCCESSFULLY!")


if __name__ == "__main__":
    run_tests()
