# TempWork progress log

This living log records meaningful project changes in plain language. Add a dated entry at the end of every development session so future readers can quickly understand how TempWork evolved.

## 2026-08-30

- Built email/password authentication with hashed passwords, login sessions, logout, and a reusable login-required route pattern.
- Added flexible owner and worker profiles, so one account can hire or work without a permanently stored role.
- Added job posting, worker applications, owner accept/reject controls, slot counting, job completion, and worker earnings from accepted completed jobs.
- Added shared Jinja template inheritance through `base.html`, plus templates for account, profile, role-choice, and dashboard flows.
- Added a plain-CSS interface with cards, forms, buttons, status labels, and mobile-aware layout rules.
- Moved job posting to its own page so reviewing applications or completing jobs no longer interrupts a partially completed post-job form.

## 2026-08-30 — marketplace UI and location matching

- Added a public landing page with a clear introduction and account actions for logged-out visitors.
- Restructured worker and owner dashboards with marketplace job cards, category filters, status badges, stronger empty states, and clearer applicant sections.
- Added optional latitude/longitude storage for worker profiles and jobs, including browser location-permission buttons on both relevant forms.
- Added Haversine distance matching so open jobs sort by distance and appear in nearby, within-15-km, or other-job groups.
- Added a guarded SQLite startup migration so existing local databases receive the new coordinate columns without a reset.

## 2026-08-30 — job posting options and interface polish

- Strengthened job-page location capture with form-scoped JavaScript, unique coordinate fields, and an on-page success message showing the saved coordinates.
- Added one shared category list for owner posting and worker filtering, plus matching category icons in job cards.
- Added duration presets and a custom hours/days/weeks option; every posted job now stores one readable duration string.
- Added a guarded SQLite migration for the new job duration column, preserving existing local jobs with a fallback value.
- Added the Inter typeface, a TempWork wordmark, softer depth and hover transitions, and a more spacious landing-page hero treatment.

## 2026-08-30 — Tailwind interface and reviews

- Rebuilt the shared layout and core pages with Tailwind CDN utilities, responsive card grids, modern navigation, marketplace job cards, forms, filters, and empty states; the old stylesheet is no longer linked.
- Retained and re-verified the job-post location capture, shared job category source, and readable duration support.
- Added completed-job reviews with 1–5 star ratings, optional comments, participant-only authorization, duplicate prevention, and received-rating badges.

## 2026-09-08 — verified geolocation/reviews and consumer-grade UI polish

- Verified end-to-end that Haversine distance grouping (nearby / within 15 km / other), owner and worker review flows, average rating display, and duplicate-review blocking all work correctly without backend changes.
- Fixed a bug in the worker profile location button where undefined JavaScript variables prevented coordinates from being saved when using “Use my current location.”
- Overhauled the interface across every page: Lucide icons via CDN, shared Jinja macros and `static/app.css` for star ratings, distance pills, category badges, and status chips.
- Redesigned the worker dashboard with colour-coded job-group sections, prominent pay and distance badges, interactive category filters, and a highlighted earnings card.
- Polished the owner dashboard applicant cards with avatar initials, filled/outline star ratings, and clearer accept/reject actions; rebuilt the review form with hover/click star selection and rating labels.
- Improved landing, auth, role-choice, profile, and post-job pages for consistent spacing, mobile responsiveness, sticky navigation, and a footer.

## 2026-09-12 — UPI payments, worker ID verification, pagination, and filter polish

- Added a non-custodial UPI payment interface: `upi_id` column on `OwnerProfile`, automated 30% advance `Payment` creation upon accepting an application, and remaining payment creation upon job completion.
- Built a dedicated payment coordination page (`/payments/<payment_id>`) generating direct UPI deep links and QR codes via client-side JavaScript, with "Mark as Sent" (owner) and "Confirm Received" (worker) state transitions.
- Added payment tracking cards on both dashboards: quick links to pay advance/remaining on the owner dashboard, pending/sent payment action blocks on the worker dashboard, and separate display of confirmed UPI totals versus completed earnings with non-custodial disclaimers.
- Added basic worker government ID verification: file uploads stored safely in `instance/uploads/` (gitignored), verification statuses (`unverified`, `pending`, `verified`), an admin review page (`/admin/verifications`) with approve/reject actions protected by `ADMIN_EMAILS`, and a `✓ Verified` badge displayed across applicant and profile views.
- Cleaned up obsolete stylesheet references, enhanced category filtering to cleanly toggle distance-group headers and display an empty-state message when all jobs are filtered out, formatted all rupee amounts with thousands separators (`₹1,000`), and added server-side job list pagination with a "Load more jobs" button.
- Verified test coverage with `verify_build.py`, ensuring all new features and existing auth, geolocation grouping, and review flows operate without regressions.

## 2026-09-12 — job posting form UX overhaul

- Fixed custom duration UX: removed the separate Amount number input and Unit dropdown that previously confused owners with the Pay field. Replaced them with a single free-text input labeled "Custom duration" (`placeholder="e.g. 2.5 hours, 3 days"`) that stores the user's natural duration string directly as `Job.duration`. Corrected show/hide styling so it only appears when "Custom" is selected and is completely hidden otherwise.
- Fixed category "Other" support: selecting "Other" in the Category dropdown now dynamically reveals a custom category text input labeled "Specify category" (`placeholder="e.g. Landscaping, Photography"`), storing the typed value directly as `Job.category` instead of the literal word "Other".
- Unified and redesigned Job Location into one comprehensive control:
  - Replaced the separate text input and coordinates block with a single location section offering three clear options: "Search location", "Use current location", and conditionally "Use saved address" (only rendered if the owner has a previously saved address).
  - Integrated OpenStreetMap's Nominatim forward-geocoding search (`/api/geocode/search`) displaying up to 5 clickable suggestions with addresses and map coordinates.
  - Integrated browser GPS geolocation with OpenStreetMap's Nominatim reverse-geocoding (`/api/geocode/reverse`) to automatically convert coordinates into a human-readable address with descriptive User-Agent headers compliant with OSM policy.
  - Added a "Save this address for future job posts? (Yes/No)" prompt upon confirming an address via search or GPS, persisting `saved_address`, `saved_latitude`, and `saved_longitude` to `OwnerProfile` through a guarded SQLite startup migration.
- Hardened authentication against stale sessions: updated `current_user()` and `@login_required` to verify that the logged-in user actually exists in the database, clearing invalid cookies and redirecting to login rather than raising an `AttributeError` when accessing user profile relations.
- Maintained distance calculations and map coordinate compatibility for worker dashboard distance matching.
- Verified automated and regression tests via `verify_build.py`.

## 2026-10-11 — critical bug audit and security/correctness fixes

- **Bug 1 — Inverted UPI payment flow**:
  - Added nullable `upi_id` column to `WorkerProfile` with guarded SQLite startup migration in `app.py`.
  - Added UPI ID input with an explanatory note to `templates/complete_worker_profile.html` and updated `/complete-profile/worker` to save it.
  - Corrected `build_upi_link` so the `pa` (payee address) parameter always targets the worker's UPI ID, never the owner's, in both advance and remaining payment flows.
  - Updated `/payments/<payment_id>` and `payment.html` to display a clear notice when a worker has not added their UPI ID yet, prompting them to update their profile rather than generating a broken payment link.
- **Bug 2 — Partially-filled job completion**:
  - Updated `complete_job` and the owner dashboard completion button so a job can be marked "completed" if it is fully "filled" OR if `slots_filled > 0` and the shift's `date_needed` has passed.
  - Restricted remaining payment generation strictly to workers whose application status is `accepted`, preventing payments for unfilled slots.
  - Maintained review authorization exclusively for the job owner and accepted workers.
- **Bug 3 — Geocoding failure & manual text fallback**:
  - Added a dedicated manual location mode ("Type manually") and fallback prompt on `templates/post_job.html`.
  - If Nominatim geocoding search yields no results, times out, or fails due to network issues, a clear message is displayed with a one-click button to use the typed text directly without coordinates.
  - Updated distance matching in `app.py` so jobs without coordinates seamlessly sort under "Other" distances without errors.
  - Ensured form submission is never blocked when location text has been entered.
- **Bug 4 — Self-application and self-review loophole**:
  - In `apply_to_job`, added an explicit check rejecting applications where `current_user().id == job.owner_id` with flash message "You cannot apply to your own job."
  - In `leave_review`, confirmed and hardened checks preventing an owner or worker from reviewing themselves (`reviewee_id == user.id`).
- **Bug 7 — Admin verifications configuration**:
  - Updated `ADMIN_EMAILS` in `app.py` to parse comma-separated emails from `os.environ.get("ADMIN_EMAILS", "")`, stripping whitespace and falling back to empty if unset.
  - Created `.env.example` documenting `ADMIN_EMAILS=` and `SECRET_KEY=`.
- **Bug 8 — Missing CSRF protection**:
  - Added Flask-WTF CSRF protection (`CSRFProtect(app)`).
  - Added hidden CSRF token inputs (`{{ csrf_token() }}`) to all POST forms across all templates (`login.html`, `signup.html`, `complete_owner_profile.html`, `complete_worker_profile.html`, `post_job.html`, `dashboard_owner.html`, `dashboard_worker.html`, `payment.html`, `review.html`, `admin_verifications.html`).
  - Updated `login_required` and `logout` in `app.py` to use `session.pop("user_id", None)` to preserve the CSRF session token across auth flows.
  - Verified that POST requests without CSRF token are blocked with 400 Bad Request, while authorized POST actions succeed.
- Verified test coverage with updated `verify_build.py`.

## 2026-12-05 — security hardening, correctness fixes and broader job coverage

- **Admin access** is now an explicit `is_admin` flag granted with `flask --app app make-admin EMAIL`. The old `ADMIN_EMAILS` setting was removed: signup doesn't verify email, so anyone could register an admin address first.
- **OTP brute-force protection**: check-in locks after 5 wrong codes; owners see "Check-in locked" and can issue new codes. Codes are compared in constant time.
- **Login and signup protection**: 5 failed logins per account/IP lock for 15 minutes; signup is rate limited, needs an 8+ character password and no longer reveals which emails are registered.
- **Secrets and debug**: no hard-coded session secret (random key stored in `instance/secret_key` if `SECRET_KEY` is unset); debug mode is opt-in through `FLASK_DEBUG`; HttpOnly/SameSite session cookies.
- **Logout** is a CSRF-protected POST.
- **UPI IDs** are validated and URL-encoded in payment links.
- **Geocoding proxy** caches results, respects Nominatim's 1 request/second limit, validates input, and no longer leaks internal error text.
- **Rejected ID documents** are deleted from disk.
- **Correctness**: atomic slot claiming (no overfilled jobs); jobs complete only once the work date arrives or all hired workers verified attendance; pagination happens in SQL with a capped limit; owner/worker dashboards no longer run one query per applicant or job; "On-Time" relabelled "Show-Up" because it measures check-ins; deprecated `datetime.utcnow` replaced.
- **New features**: owners can cancel jobs (before any payment is sent), workers can withdraw pending applications, and categories expanded from 10 to 29 fields (healthcare, driving, security, care work, creative, finance, agriculture, manufacturing and more) with matching smart suggestions.
- Added `README.md`, refreshed `.env.example`, and a second test suite (`run_hardening_tests`) covering every fix above.

## 2026-12-05 — phone OTP verification and password reset

- Signup now asks for a mobile number (Indian numbers can be typed without +91; others need their country code) and sends a 6-digit SMS code. Nothing in the app works until the number is verified; existing accounts are asked to add and verify a number at their next login.
- Log in with email **or** verified phone number.
- New "Forgot password?" flow: a reset code goes to the verified phone (and email when SMTP is set up). The response is identical whether or not an account exists, and a successful reset signs out every other session (`session_version`).
- Codes: 6 digits, 10-minute expiry, 5 wrong attempts, 60-second resend cooldown, 5 sends per hour, stored as HMAC hashes, single use. An unverified claim on a number never blocks its real owner, and changing a verified number needs the current password.
- New `notifications.py` with console (dev), Twilio and MSG91 SMS backends plus SMTP email, using only the standard library.
- New pages: verify phone, change number, forgot password, reset password. Third test suite (`run_phone_and_reset_tests`) covers all of the above, including a stubbed Twilio request.

## 2026-12-05 — notifications: in-app, SMS, WhatsApp and email

- New in-app inbox with an unread badge on a bell icon; opening the inbox marks alerts read, and links inside alerts only go to pages within WorkTap.
- 13 events now send alerts: new application, accepted, not selected, withdrawn, checked in, finished, job cancelled, job completed (with remaining payment and review link), payment sent, payment confirmed, ID verified/rejected, and shift reminders 2 hours before start (09:00 local for flexible tasks).
- Alert settings page: SMS (default on), WhatsApp (default off), email (default on, but only delivered after the new email verification code step). Also links to change the mobile number.
- `alerts.py` engine: deliveries are queued per channel, claimed atomically (safe with several processes), retried 3 times with 1/5/30-minute backoff, and recovered if a process crashes mid-send. Runs inline by default or as a queue with `flask --app app notify-worker`; a background thread handles reminders and retries every minute.
- WhatsApp added to `notifications.py` (console and Twilio backends).
- Fourth test suite (`run_notification_tests`) covers every event, channels and preferences, the inbox, link safety, email verification, retries, queue mode, the worker command, reminder timing and the Twilio WhatsApp request.

## 2026-12-06 — no-shows, owner-confirmed attendance and disputes

- Closed the payment loophole: a job can only be completed once each hired worker's attendance is settled (OTP check-in/out, owner "Confirm attended", or "Mark no-show"). Remaining payments are created only for workers who attended.
- No-shows: owners can record one 30 minutes after the start for workers who never checked in. The unsent advance is voided, the slot reopens as URGENT on the work day, the worker is notified with a dispute link, and a no-show worker can no longer use the End OTP.
- Show-Up score now counts only recorded no-shows as misses (workers aren't penalised while an owner hasn't settled attendance); workers with only misses show "⚠ N missed".
- Disputes: either side can report a problem within 14 days of the work date, with role-specific reasons (including unsafe workplace, with an emergency-number reminder). The other party and admins are notified; one open dispute per person per hire; raisers can withdraw.
- Admin disputes queue with facts on record (attendance, payments, reliability, contacts), tabs shared with ID verifications, and an open-dispute badge in the nav. Upholding a contested no-show restores attendance and the advance and remaining payment records.
- Fifth test suite (`run_no_show_and_dispute_tests`); legacy completion tests now settle attendance first.

## 2026-12-06 — flexible pay and per-field requirements

- Pay types: fixed, hourly (optional 1.5×/2× overtime past the expected hours), daily and piece-rate with an owner-named unit. The posting form switches fields by pay type and shows a live estimate; `Job.pay` keeps the per-person estimate so advances and existing screens still work.
- Completion settlement page: owners enter actual hours/units and a tip per attended worker; remaining payment = max(0, earned − advance) + tip (no record when nothing more is due). Worker earnings use settled pay plus tips and exclude no-shows.
- `fields.py` holds per-category rules for all 29 categories: suggested pay type and unit, required detail fields (validated server-side) and licences to pre-tick. Job cards show details and licence chips.
- Worker licences and certificates (14 types): upload with reference and expiry, admin review queue with notes, rejected files deleted, expired ones ignored. Applying is blocked until required documents are uploaded; owners see each applicant's status.
- Sixth test suite (`run_flexible_pay_and_credential_tests`).

## 2026-12-06 — PostgreSQL, migrations and production deployment

- Flask-Migrate/Alembic owns the schema (`migrations/versions/0001_initial_schema.py`). Pending migrations run at startup for SQLite; production runs `flask db upgrade` on deploy. Older local SQLite databases are patched once and stamped. Verified: upgrade, `db check`, downgrade and upgrade again on SQLite and PostgreSQL.
- PostgreSQL support with psycopg 3 (`postgres://` URLs are normalised), with pre-ping on pooled connections. All seven test suites pass on PostgreSQL 16 and Redis, as well as in-memory SQLite.
- Rate limits moved to `ratelimit.py`. With `REDIS_URL` they're shared through Redis sorted sets, with an in-memory fallback if Redis is down.
- Production serving: `wsgi.py` (gunicorn) and `serve.py` (Waitress on Windows). `TRUST_PROXY_HOPS` enables ProxyFix. `FORCE_HTTPS` adds redirects, HSTS and Secure cookies. Security headers are set on every response. `APP_ENV=production` refuses unsafe settings.
- `flask backup-db`: gzipped online SQLite copy or a `pg_dump` custom-format dump, plus an uploads archive and rotation. A PostgreSQL backup was restored into a fresh database to confirm it works.
- `/healthz` reports database and Redis status.
- Docker Compose stack: PostgreSQL 17, Redis, gunicorn web (migrates on start), notification worker, daily backup loop, and Caddy with automatic HTTPS. Tested locally end to end: HTTP→HTTPS, HSTS, signup over HTTPS stored in PostgreSQL, and backups.
- Fixed: a HEAD request to any form page (login, signup, password reset…) ran the POST handler without CSRF checks. On login it counted as a failed attempt toward the lockout.
- Seventh test suite (`run_deployment_tests`).

## 2026-12-06 — privacy and DPDP compliance

- Consent at signup: 18+ confirmation, agreement to the Terms and Privacy Policy, and a short notice of what's collected and why. The accepted policy version and time are stored. Existing users (and everyone, after a policy change) see a one-time consent page, with an option to delete the account instead.
- Public `/privacy` (purposes, sharing, retention, DPDP rights, grievance officer from env) and `/terms` pages, linked in the footer.
- "Your data" page: JSON export of everything stored about the person (the other side's dispute text excluded), and account deletion. Deletion requires the password and typing DELETE, and is blocked while hires, UPI payments or disputes are unfinished. It anonymises the person (contact details, profile, UPI, location, documents, review comments, alerts and pitches erased; open listings cancelled; pending applications withdrawn). Completed jobs, payments and ratings stay as "Deleted user". The freed phone number can be reused.
- Retention: approved ID and licence documents are deleted after 30 days, while "verified" stays. Expired codes, old alerts and old audit entries are purged hourly by the scheduler, or with `flask purge-expired-data`. Migration 0002 starts the clock for workers verified before this change.
- Audit log (`audit_logs`, admin page with filter): document views (now only for files that belong to a record, served with `Cache-Control: no-store`), ID and licence decisions, dispute decisions, admin grants, exports, deletions and purges.
- Migration `0002`. Fixed startup migration handling for `python -m flask db` and for databases left empty after `downgrade base`. A fresh SQLite database now gets its schema from migrations only.
- Eighth test suite (`run_privacy_tests`). All eight suites pass on SQLite and PostgreSQL 17.
