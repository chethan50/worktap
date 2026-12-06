"""Personal-data handling for WorkTap (India's Digital Personal Data Protection Act, 2023).

- Consent: the policy version each person accepted, and when.
- Access: a JSON export of everything stored about a person.
- Erasure: account deletion anonymises the person. Jobs, payments, ratings and
  dispute records stay so the other side's history and legally required
  transaction records still add up, but they no longer identify the person.
- Retention: ID documents and licences are deleted a fixed time after review;
  old codes, notifications and audit entries are purged.
- Accountability: an append-only audit log of sensitive actions.
"""

import os
import secrets
from datetime import timedelta

from flask import has_request_context, request
from werkzeug.utils import secure_filename

from models import (
    Application, AuditLog, Dispute, Job, Notification, Payment, Review, VerificationCode, WorkerCredential,
    WorkerProfile, db, utc_now,
)

# Bump when the privacy policy or terms change materially: everyone is asked to accept again.
POLICY_VERSION = "2026-12-06"
MIN_AGE = 18


def _days(name, default):
    return timedelta(days=int(os.environ.get(name, str(default)) or default))


ID_DOCUMENT_RETENTION = _days("ID_DOCUMENT_RETENTION_DAYS", 30)
NOTIFICATION_RETENTION = _days("NOTIFICATION_RETENTION_DAYS", 180)
AUDIT_LOG_RETENTION = _days("AUDIT_LOG_RETENTION_DAYS", 365)
USED_CODE_RETENTION = timedelta(days=1)


def grievance_contact():
    """Grievance officer details shown in the policy (DPDP section 8(10))."""
    return {
        "name": os.environ.get("GRIEVANCE_OFFICER_NAME", "").strip() or "WorkTap Grievance Officer",
        "email": os.environ.get("GRIEVANCE_EMAIL", "").strip() or "privacy@worktap.example",
        "address": os.environ.get("GRIEVANCE_ADDRESS", "").strip(),
        "operator": os.environ.get("DATA_FIDUCIARY_NAME", "").strip() or "WorkTap",
    }


# ---------------------------------------------------------------------------
# Audit log
# ---------------------------------------------------------------------------
def audit(action, actor=None, target_type=None, target_id=None, detail=None, commit=False):
    """Record a sensitive action. Pass actor=None for the system or command line."""
    ip = None
    if has_request_context():
        ip = (request.remote_addr or "")[:45] or None
    db.session.add(AuditLog(
        actor_id=getattr(actor, "id", None), action=action, target_type=target_type, target_id=target_id,
        detail=(detail or "")[:255] or None, ip_address=ip,
    ))
    if commit:
        db.session.commit()


# ---------------------------------------------------------------------------
# Consent
# ---------------------------------------------------------------------------
def needs_consent(user):
    return user.consent_version != POLICY_VERSION


def record_consent(user):
    user.consent_version = POLICY_VERSION
    user.consent_at = utc_now()


# ---------------------------------------------------------------------------
# Account deletion
# ---------------------------------------------------------------------------
ACTIVE_JOB_STATUSES = ("open", "filled")


def deletion_blockers(user):
    """Reasons the account can't be deleted yet (unfinished work, money or disputes)."""
    blockers = []
    hired = Application.query.join(Job).filter(
        Application.worker_id == user.id, Application.status == "accepted", Job.status.in_(ACTIVE_JOB_STATUSES)
    ).count()
    if hired:
        blockers.append(f"You're hired for {hired} job(s) that haven't finished. Finish them, or ask the owner to cancel.")
    staffed = Job.query.filter(
        Job.owner_id == user.id, Job.status.in_(ACTIVE_JOB_STATUSES),
        Job.applications.any(Application.status == "accepted"),
    ).count()
    if staffed:
        blockers.append(f"You have {staffed} job(s) with hired workers. Complete or cancel them first.")
    unsettled = Payment.query.join(Application, Payment.application_id == Application.id).join(
        Job, Payment.job_id == Job.id
    ).filter(
        Payment.status.in_(("pending", "sent")),
        db.or_(Application.worker_id == user.id, Job.owner_id == user.id),
    ).count()
    if unsettled:
        blockers.append(f"{unsettled} UPI payment(s) aren't settled yet. Send or confirm them first.")
    disputes = Dispute.query.filter(
        Dispute.status == "open", db.or_(Dispute.raised_by_id == user.id, Dispute.against_id == user.id)
    ).count()
    if disputes:
        blockers.append(f"{disputes} dispute(s) involving you are still open. They must be resolved first.")
    return blockers


def _remove_file(upload_dir, filename):
    if filename:
        path = os.path.join(upload_dir, secure_filename(filename))
        if os.path.isfile(path):
            os.remove(path)


def anonymise_user(user, upload_dir):
    """Erase a person's personal data and close their open listings/applications.

    Call only when deletion_blockers(user) is empty. The caller commits.
    """
    now = utc_now()
    # Close what's still open so nobody waits on a deleted account.
    for job in Job.query.filter(Job.owner_id == user.id, Job.status.in_(ACTIVE_JOB_STATUSES)).all():
        job.status = "cancelled"
        for application in job.applications:
            if application.status == "pending":
                application.status = "rejected"
    for application in Application.query.filter_by(worker_id=user.id, status="pending").all():
        application.status = "withdrawn"
    for application in Application.query.filter_by(worker_id=user.id).all():
        application.pitch = None

    profile = user.worker_profile
    if profile is not None:
        _remove_file(upload_dir, profile.id_document_filename)
        profile.id_document_filename = None
        profile.bio = profile.skills = profile.availability = ""
        profile.latitude = profile.longitude = None
        profile.upi_id = None
    business = user.owner_profile
    if business is not None:
        business.business_name = "Deleted business"
        business.business_type = ""
        business.address = ""
        business.upi_id = business.saved_address = None
        business.saved_latitude = business.saved_longitude = None
    for credential in WorkerCredential.query.filter_by(user_id=user.id).all():
        _remove_file(upload_dir, credential.document_filename)
        db.session.delete(credential)
    for review in Review.query.filter_by(reviewer_id=user.id).all():
        review.comment = None  # free text may describe other people; the star rating stays
    for notification in Notification.query.filter_by(user_id=user.id).all():
        db.session.delete(notification)  # cascades to queued SMS/WhatsApp/email deliveries
    VerificationCode.query.filter_by(user_id=user.id).delete(synchronize_session=False)

    user.name = "Deleted user"
    user.email = f"deleted-{user.id}@deleted.invalid"
    user.phone = None
    user.phone_verified = user.email_verified = False
    user.set_password(secrets.token_urlsafe(32))  # nobody knows it: the account can't be used
    user.is_admin = False
    user.notify_sms = user.notify_whatsapp = user.notify_email = False
    user.session_version = (user.session_version or 0) + 1
    user.deleted_at = now
    audit("account_deleted", actor=None, target_type="user", target_id=user.id)


# ---------------------------------------------------------------------------
# Data export (right to access)
# ---------------------------------------------------------------------------
def _iso(value):
    return value.isoformat() if value is not None else None


def export_user_data(user):
    """Everything WorkTap stores about a person, as JSON-ready data."""
    profile, business = user.worker_profile, user.owner_profile
    data = {
        "exported_at": _iso(utc_now()) + "Z",
        "account": {
            "name": user.name, "email": user.email, "email_verified": user.email_verified,
            "phone": user.phone, "phone_verified": user.phone_verified, "created_at": _iso(user.created_at),
            "consent": {"policy_version": user.consent_version, "accepted_at": _iso(user.consent_at)},
            "notification_preferences": {"sms": user.notify_sms, "whatsapp": user.notify_whatsapp, "email": user.notify_email},
        },
        "worker_profile": None if profile is None else {
            "bio": profile.bio, "skills": profile.skills, "availability": profile.availability,
            "latitude": profile.latitude, "longitude": profile.longitude, "upi_id": profile.upi_id,
            "id_verification_status": profile.verification_status, "id_verified_at": _iso(profile.verified_at),
            "id_document_on_file": bool(profile.id_document_filename),
        },
        "business_profile": None if business is None else {
            "business_name": business.business_name, "business_type": business.business_type,
            "address": business.address, "saved_address": business.saved_address,
            "saved_latitude": business.saved_latitude, "saved_longitude": business.saved_longitude,
        },
        "licences_and_certificates": [
            {"type": c.credential_type, "reference": c.reference, "expires_on": _iso(c.expires_on), "status": c.status,
             "review_note": c.review_note, "uploaded_at": _iso(c.created_at), "document_on_file": bool(c.document_filename)}
            for c in WorkerCredential.query.filter_by(user_id=user.id).all()
        ],
        "jobs_posted": [
            {"id": j.id, "title": j.title, "category": j.category, "status": j.status, "date": _iso(j.date_needed),
             "location": j.location, "pay": j.pay, "pay_type": j.pay_type, "created_at": _iso(j.created_at)}
            for j in Job.query.filter_by(owner_id=user.id).order_by(Job.id).all()
        ],
        "applications": [
            {"job_id": a.job_id, "job_title": a.job.title, "status": a.status, "shift_stage": a.shift_stage,
             "pitch": a.pitch, "applied_at": _iso(a.applied_at), "attendance": a.attendance_method,
             "actual_units": a.actual_units, "final_amount": a.final_amount, "tip": a.tip_amount}
            for a in Application.query.filter_by(worker_id=user.id).order_by(Application.id).all()
        ],
        "payments": [
            {"job_id": p.job_id, "type": p.payment_type, "amount": p.amount, "status": p.status,
             "created_at": _iso(p.created_at), "role": "worker" if p.application.worker_id == user.id else "owner"}
            for p in Payment.query.join(Application, Payment.application_id == Application.id)
            .join(Job, Payment.job_id == Job.id)
            .filter(db.or_(Application.worker_id == user.id, Job.owner_id == user.id)).order_by(Payment.id).all()
        ],
        "reviews_written": [
            {"job_id": r.job_id, "rating": r.rating, "comment": r.comment, "created_at": _iso(r.created_at)}
            for r in Review.query.filter_by(reviewer_id=user.id).all()
        ],
        "reviews_received": [
            {"job_id": r.job_id, "rating": r.rating, "comment": r.comment, "created_at": _iso(r.created_at)}
            for r in Review.query.filter_by(reviewee_id=user.id).all()
        ],
        "disputes": [
            {"id": d.id, "reason": d.reason, "description": d.description if d.raised_by_id == user.id else None,
             "raised_by_you": d.raised_by_id == user.id, "status": d.status, "resolution_note": d.resolution_note,
             "created_at": _iso(d.created_at)}
            for d in Dispute.query.filter(db.or_(Dispute.raised_by_id == user.id, Dispute.against_id == user.id)).all()
        ],
        "notifications": [
            {"title": n.title, "body": n.body, "created_at": _iso(n.created_at), "read_at": _iso(n.read_at)}
            for n in Notification.query.filter_by(user_id=user.id).order_by(Notification.id).all()
        ],
    }
    return data


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------
def purge_expired_data(upload_dir, now=None):
    """Delete data past its retention period. Returns counts per kind. Commits."""
    now = now or utc_now()
    counts = {"id_documents": 0, "credential_documents": 0, "codes": 0, "notifications": 0, "audit_entries": 0}

    id_cutoff = now - ID_DOCUMENT_RETENTION
    for profile in WorkerProfile.query.filter(
        WorkerProfile.verification_status == "verified", WorkerProfile.verified_at.isnot(None),
        WorkerProfile.verified_at < id_cutoff, WorkerProfile.id_document_filename.isnot(None),
    ).all():
        _remove_file(upload_dir, profile.id_document_filename)
        profile.id_document_filename = None
        counts["id_documents"] += 1
    for credential in WorkerCredential.query.filter(
        WorkerCredential.status == "verified", WorkerCredential.reviewed_at.isnot(None),
        WorkerCredential.reviewed_at < id_cutoff, WorkerCredential.document_filename.isnot(None),
    ).all():
        _remove_file(upload_dir, credential.document_filename)
        credential.document_filename = None
        counts["credential_documents"] += 1

    counts["codes"] = VerificationCode.query.filter(
        VerificationCode.expires_at < now - USED_CODE_RETENTION
    ).delete(synchronize_session=False)
    old_notifications = Notification.query.filter(Notification.created_at < now - NOTIFICATION_RETENTION).all()
    for notification in old_notifications:
        db.session.delete(notification)
    counts["notifications"] = len(old_notifications)
    counts["audit_entries"] = AuditLog.query.filter(
        AuditLog.created_at < now - AUDIT_LOG_RETENTION
    ).delete(synchronize_session=False)

    if counts["id_documents"] or counts["credential_documents"]:
        audit("documents_purged", detail=f"{counts['id_documents']} ID, {counts['credential_documents']} licence documents "
                                         f"past {ID_DOCUMENT_RETENTION.days}-day retention")
    db.session.commit()
    return counts
