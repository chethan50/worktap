"""Notification engine: in-app alerts, queued SMS/WhatsApp/email, and shift reminders.

Every alert is stored as an in-app Notification. Copies for each channel the
user has switched on are queued as NotificationDelivery rows and sent by
`dispatch_pending()`, either straight away (NOTIFY_DELIVERY=inline, default) or
by the background scheduler / `flask notify-worker` (NOTIFY_DELIVERY=queue).
Rows are claimed atomically, so several processes can share the queue safely.
"""

import os
import re
from datetime import datetime, timedelta

from flask import current_app
from sqlalchemy import or_, update

import notifications
from models import Application, Job, Notification, NotificationDelivery, User, db, utc_now

MAX_DELIVERY_ATTEMPTS = 3
RETRY_BACKOFF = (timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=30))
REMINDER_LEAD = timedelta(hours=2)
FLEXIBLE_REMINDER_HOUR = 9  # tasks without a start time get a reminder at 09:00 local on the day


def delivery_mode():
    return os.environ.get("NOTIFY_DELIVERY", "inline").strip().lower() or "inline"


def local_offset():
    """UTC offset of the marketplace's local time (job dates/times are local). Default IST."""
    raw = os.environ.get("APP_UTC_OFFSET", "+05:30").strip()
    match = re.fullmatch(r"([+-])(\d{1,2}):?(\d{2})", raw)
    if not match:
        return timedelta(hours=5, minutes=30)
    sign = -1 if match.group(1) == "-" else 1
    return sign * timedelta(hours=int(match.group(2)), minutes=int(match.group(3)))


def local_now():
    return utc_now() + local_offset()


def base_url():
    return os.environ.get("APP_BASE_URL", "http://localhost:5000").rstrip("/")


def user_channels(user):
    """External channels this user has switched on and can actually receive."""
    channels = []
    if user.phone and user.phone_verified:
        if user.notify_sms:
            channels.append(("sms", user.phone))
        if user.notify_whatsapp:
            channels.append(("whatsapp", user.phone))
    if user.notify_email and user.email_verified:
        channels.append(("email", user.email))
    return channels


def notify(user, kind, title, body, link=None, commit=True):
    """Create an in-app notification for `user` and queue copies on their channels."""
    if user is None:
        return None
    notification = Notification(user_id=user.id, kind=kind, title=title[:150], body=body, link=link)
    db.session.add(notification)
    for channel, destination in user_channels(user):
        notification.deliveries.append(NotificationDelivery(channel=channel, destination=destination))
    if commit:
        db.session.commit()
        if delivery_mode() == "inline" and notification.deliveries:
            dispatch_pending(ids=[delivery.id for delivery in notification.deliveries])
    return notification


def render_text(notification):
    link = f" {base_url()}{notification.link}" if notification.link else ""
    text = f"WorkTap: {notification.title}. {notification.body}{link}"
    return text if len(text) <= 480 else text[:477] + "..."


def _send(delivery):
    notification = delivery.notification
    if delivery.channel == "sms":
        notifications.send_sms(delivery.destination, render_text(notification))
    elif delivery.channel == "whatsapp":
        notifications.send_whatsapp(delivery.destination, render_text(notification))
    elif delivery.channel == "email":
        link = f"\n\nOpen WorkTap: {base_url()}{notification.link}" if notification.link else ""
        footer = "\n\nYou can change which alerts you get at " + base_url() + "/account/notifications"
        notifications.send_email(delivery.destination, f"WorkTap: {notification.title}", notification.body + link + footer)
    else:
        raise notifications.DeliveryError(f"Unknown channel {delivery.channel}")


def dispatch_pending(ids=None, limit=100):
    """Send due deliveries. Returns the number sent successfully."""
    now = utc_now()
    query = NotificationDelivery.query.filter(
        NotificationDelivery.status == "pending", NotificationDelivery.next_attempt_at <= now
    )
    if ids is not None:
        query = query.filter(NotificationDelivery.id.in_(ids))
    candidates = [row.id for row in query.order_by(NotificationDelivery.id).limit(limit).all()]
    sent = 0
    for delivery_id in candidates:
        claimed = db.session.execute(
            update(NotificationDelivery)
            .where(NotificationDelivery.id == delivery_id, NotificationDelivery.status == "pending")
            .values(status="sending", attempts=NotificationDelivery.attempts + 1, next_attempt_at=now)
            .execution_options(synchronize_session=False)
        ).rowcount
        db.session.commit()
        if not claimed:
            continue  # another worker took it
        delivery = db.session.get(NotificationDelivery, delivery_id)
        db.session.refresh(delivery)
        try:
            _send(delivery)
        except Exception as error:  # provider errors, missing keys, network
            delivery.last_error = str(error)[:255]
            if delivery.attempts >= MAX_DELIVERY_ATTEMPTS:
                delivery.status = "failed"
            else:
                delivery.status = "pending"
                delivery.next_attempt_at = utc_now() + RETRY_BACKOFF[min(delivery.attempts - 1, len(RETRY_BACKOFF) - 1)]
            current_app.logger.warning("Notification delivery %s via %s failed: %s", delivery.id, delivery.channel, error)
        else:
            delivery.status = "sent"
            delivery.sent_at = utc_now()
            delivery.last_error = None
            sent += 1
        db.session.commit()
    return sent


def recover_stuck_deliveries(older_than=timedelta(minutes=10)):
    """Put back deliveries left 'sending' by a crashed process."""
    cutoff = utc_now() - older_than
    db.session.execute(
        update(NotificationDelivery)
        .where(NotificationDelivery.status == "sending", NotificationDelivery.next_attempt_at < cutoff)
        .values(status="pending")
        .execution_options(synchronize_session=False)
    )
    db.session.commit()


def shift_start(job):
    """Local datetime the job starts, or 09:00 on the day for flexible tasks."""
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", (job.start_time or "").strip())
    if match and int(match.group(1)) < 24 and int(match.group(2)) < 60:
        return datetime.combine(job.date_needed, datetime.min.time()).replace(
            hour=int(match.group(1)), minute=int(match.group(2))
        )
    return datetime.combine(job.date_needed, datetime.min.time()).replace(hour=FLEXIBLE_REMINDER_HOUR)


def send_due_reminders(now_local=None):
    """Remind hired workers ~2 hours before their shift. Returns how many were sent."""
    now_local = now_local or local_now()
    today = now_local.date()
    candidates = (
        Application.query.join(Job, Application.job_id == Job.id)
        .filter(
            Application.status == "accepted",
            Application.shift_stage == "hired",
            Application.reminder_sent_at.is_(None),
            Job.status.in_(["open", "filled"]),
            or_(Job.date_needed == today, Job.date_needed == today + timedelta(days=1)),
        )
        .all()
    )
    sent = 0
    for application in candidates:
        job = application.job
        start = shift_start(job)
        if not (start - REMINDER_LEAD <= now_local < start):
            continue
        claimed = db.session.execute(
            update(Application)
            .where(Application.id == application.id, Application.reminder_sent_at.is_(None))
            .values(reminder_sent_at=utc_now())
            .execution_options(synchronize_session=False)
        ).rowcount
        db.session.commit()
        if not claimed:
            continue
        when = "today" if job.start_time in (None, "", "Flexible") else f"at {job.start_time}"
        notify(
            application.worker,
            "shift_reminder",
            f"Reminder: {job.title} starts {when}",
            f"{job.location}. Ask the owner for your Start OTP when you arrive.",
            link="/dashboard/worker",
        )
        sent += 1
    return sent


def run_scheduled_work():
    """One scheduler tick: retry/send queued deliveries and send due reminders."""
    recover_stuck_deliveries()
    reminders = send_due_reminders()
    sent = dispatch_pending()
    return reminders, sent


def unread_count(user_id):
    return Notification.query.filter_by(user_id=user_id, read_at=None).count()


__all__ = [
    "dispatch_pending", "local_now", "notify", "run_scheduled_work", "send_due_reminders",
    "unread_count", "user_channels", "User",
]
