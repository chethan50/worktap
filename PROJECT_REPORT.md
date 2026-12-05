# WorkTap (formerly TempWork) — Detailed Project Report

*Prepared 5 December 2026 from a full read of the `fast` folder: source, templates, tests, git history and the local database.*

---

## 1. Executive summary

**WorkTap** is a Flask web marketplace that connects local businesses ("owners" / hirers) with temporary workers for two kinds of work:

1. **On-site daily shifts**: urgent, same-day staff replacements with 4-digit OTP check-in and check-out.
2. **Multi-day projects / micro-gigs**: tasks done on-site or remotely, where workers can attach a short pitch.

One account can act as both hirer and worker. The app matches workers to jobs by distance, coordinates direct UPI payments without holding money (30% advance + 70% on completion), verifies worker government IDs through an admin queue, and supports two-way star reviews after a job.

| Item | Status |
|---|---|
| Stage | Working MVP / prototype, running locally |
| Automated verification (`verify_build.py`) | **Passes**. Run today: "ALL WORKTAP FEATURES, AUDIT FIXES, AND REGRESSION TESTS PASSED SUCCESSFULLY!" |
| Production readiness | **Not yet.** See §9 (security) and §10 (scalability/ops) |
| Version control | 3 commits. **19 files hold uncommitted changes (+2,515 / −790 lines)** made since the last commit on 2026-12-01 |

---

## 2. Technology stack

| Layer | Technology |
|---|---|
| Language | Python 3.11.9 (local `.venv`) |
| Web framework | Flask 3.1.3, Werkzeug 3.1.8, Jinja2 3.1.6 |
| ORM / database | Flask-SQLAlchemy 3.1.1 / SQLAlchemy 2.0.52; SQLite (`instance/tempwork.db`), overridable via `DATABASE_URL` |
| Security | Flask-WTF 1.3.0 (`CSRFProtect`), Werkzeug password hashing |
| Config | python-dotenv (`.env`, template in `.env.example`) |
| QR codes | `segno` 1.6.6 (server-side inline SVG) |
| Frontend | Jinja templates, Tailwind CSS (CDN), Lucide icons (CDN), Google Fonts (Inter, Plus Jakarta Sans), custom `static/app.css` |
| Geocoding | OpenStreetMap Nominatim, proxied through the app's `/api/geocode/*` endpoints |
| Payments | UPI deep links (`upi://pay?...`). Non-custodial: nothing passes through the platform |

---

## 3. Codebase layout

```
fast/
├── app.py                 1,048 lines  App setup, startup migrations, helpers, all 25 routes
├── models.py                182 lines  7 SQLAlchemy models
├── verify_build.py          663 lines  End-to-end verification script (Flask test client, in-memory DB)
├── PROGRESS.md                         Dated development log (Aug–Oct 2026)
├── requirements.txt                    15 pinned dependencies
├── .env.example                        SECRET_KEY, ADMIN_EMAILS
├── static/app.css           608 lines  Design tokens, badges, star ratings, OTP pills, etc.
├── templates/ (14 files)  ~2,700 lines
│   ├── base.html, _macros.html         Layout, nav, footer, shared macros
│   ├── index.html                      Public landing page
│   ├── signup.html, login.html, choose_role.html
│   ├── complete_worker_profile.html, complete_owner_profile.html
│   ├── dashboard_worker.html  (560)    Job feed, filters, applications, OTP entry, payments
│   ├── dashboard_owner.html   (209)    Posted jobs, applicants, OTPs, payments
│   ├── post_job.html          (940)    Job form + location search/GPS/manual JS
│   ├── payment.html, review.html, admin_verifications.html
└── instance/                           (gitignored) SQLite DBs + uploads/ for ID documents
```

Total hand-written code is about **5,200 lines**. It is a single-module Flask app: all routes live in `app.py` and there are no blueprints.

---

## 4. Data model

```
User ─┬─ 1:1 ─ OwnerProfile   (business_name, type, address, saved_address/lat/lon, upi_id*)
      ├─ 1:1 ─ WorkerProfile  (bio, skills, availability, lat/lon, upi_id, id_document, verification_status)
      ├─ 1:N ─ Job            (as owner)
      ├─ 1:N ─ Application    (as worker)
      └─ 1:N ─ Review         (as reviewer / reviewee)

Job ─┬─ 1:N ─ Application  (status, pitch, start_otp, end_otp, shift_stage)  UNIQUE(job, worker)
     ├─ 1:N ─ Payment      (amount, payment_type advance|remaining, status pending|sent|confirmed)
     └─ 1:N ─ Review       (rating 1–5, comment)  UNIQUE(job, reviewer, reviewee)
```
\* `OwnerProfile.upi_id` is no longer used. Payments go to the worker's UPI ID, and the tests assert that the owner form no longer shows this field.

**Key state machines**

| Entity | States |
|---|---|
| Job.status | `open` → `filled` (all slots taken) → `completed` |
| Application.status | `pending` → `accepted` / `rejected` |
| Application.shift_stage | `hired` → `checked_in` (Start OTP) → `completed` (End OTP) |
| Payment.status | `pending` → `sent` (owner) → `confirmed` (worker) |
| WorkerProfile.verification_status | `unverified` → `pending` (upload) → `verified` / back to `unverified` (admin) |

**Schema evolution:** there is no Alembic. On every startup, `app.py` runs a guarded SQLite routine. It reads `PRAGMA table_info` and issues `ALTER TABLE ADD COLUMN` for any columns that are missing. This works locally but only on SQLite.

**Local data snapshot (`instance/tempwork.db`):** 4 users, 2 owner profiles, 2 worker profiles, 4 jobs, 3 applications, 4 payments, 1 review, and 1 uploaded ID document (PDF).

---

## 5. Feature inventory

### 5.1 Accounts and roles
- Email/password signup and login with hashed passwords. The session stores only `user_id`.
- `login_required` re-checks that the user still exists, which handles stale cookies. `admin_required` checks the email against `ADMIN_EMAILS` from the environment.
- Roles are not fixed: the user picks Worker Mode or Hirer Mode on `/choose-role`.

### 5.2 Owner (hirer) flow
- Business profile (`/complete-profile/owner`).
- **Job posting** (`/dashboard/owner/post-job`):
  - Mode: *On-Site Daily Shift* or *Multi-Day Project / Task*.
  - Category: 10 built-in categories, or "Other" with free text (e.g. "Photography").
  - Duration: 7 presets or free-text custom.
  - Remote toggle. Remote jobs get location "Remote" and no coordinates.
  - Urgency: set automatically when the date is today, or set manually.
  - Location in one control with four modes: **search** (Nominatim), **current GPS location** (reverse-geocoded), **saved address**, or **type manually** (fallback when geocoding fails).
  - Optional "save this address for future posts".
- **Applicant review**:
  - Accept or reject, with slot counting.
  - Accepting generates distinct random **Start/End OTPs** with `secrets` and creates a **30% advance payment** record.
  - Applicant cards show avatar initials, average rating, reliability badge, pitch and verified badge.
- **Completing a job** is allowed when:
  - the job is fully filled, or
  - it is partly filled and the date has passed, or
  - every accepted worker has verified attendance.

  On completion, **70% remaining payments** are created, only for accepted workers.

### 5.3 Worker flow
- Profile: bio, skills, availability, optional GPS coordinates, **UPI ID**, optional **government ID upload** (PNG/JPG/GIF/WEBP/PDF, 5 MB max, random UUID filename).
- **Job feed**:
  - Jobs are sorted by Haversine distance and grouped into *Nearby (<5 km)*, *Within 15 km*, *Remote*, and *Other*. Urgent jobs rank first within equal distance.
  - Category chips include custom categories, plus quick filters and a search box.
  - "Load more" pagination shows 20 jobs per page.
- **Applying**:
  - Shifts use a one-tap apply. Tasks accept an optional pitch.
  - The app blocks self-application, duplicate applications, applying to closed jobs, and applying without a profile.
- **Attendance**: the worker enters the Start OTP, then the End OTP, which the owner provides on site. The order is enforced.
- **Earnings**: the dashboard shows "earned on paper" (completed accepted jobs) separately from "confirmed UPI received".
- **Reliability badge**: "New Talent", or "✓ N Shifts • X% On-Time", computed from checked-in or completed shifts against missed past shifts.

### 5.4 Payments (non-custodial UPI)
- `/payments/<id>` builds a `upi://pay` link and an inline **SVG QR code**. The payee (`pa`) is always the **worker's** UPI ID; the tests confirm the earlier inverted-payee bug is fixed.
- If the worker has no UPI ID, the page shows a notice instead of a broken link.
- Owner clicks **Mark as Sent**, then the worker clicks **Confirm Received**. Only participants can view a payment.

### 5.5 Trust and safety
- Admin ID verification queue (`/admin/verifications`). Documents are served only to admins through `/admin/uploads/<filename>`, with filename sanitisation.
- ✓ Verified badge on applicant and profile views.
- Reviews open only after completion, only for participants, once per direction, with no self-review. Ratings run 1–5 and are averaged into badges.
- CSRF tokens on every POST form. The tests assert that a POST without a token returns 400.

---

## 6. Route map (25 routes)

| Area | Routes |
|---|---|
| Public / auth | `GET /`, `GET,POST /signup`, `GET,POST /login`, `GET /logout`, `GET /choose-role` |
| Profiles | `GET,POST /complete-profile/worker`, `GET,POST /complete-profile/owner` |
| Worker | `GET /dashboard/worker`, `POST /jobs/<id>/apply`, `POST /applications/<id>/verify-otp` |
| Owner | `GET /dashboard/owner`, `GET,POST /dashboard/owner/post-job`, `POST /applications/<id>/<accept\|reject>`, `POST /jobs/<id>/complete` |
| Geocoding API | `GET /api/geocode/search?q=`, `GET /api/geocode/reverse?lat=&lon=` (login required) |
| Payments | `GET /payments/<id>`, `POST /payments/<id>/mark-sent`, `POST /payments/<id>/confirm` |
| Admin | `GET /admin/verifications`, `POST /admin/verifications/<id>/<approve\|reject>`, `GET /admin/uploads/<filename>` |
| Reviews | `GET,POST /jobs/<id>/review` |

---

## 7. Development history

| Date | Milestone (from `PROGRESS.md` and git) |
|---|---|
| 2026-08-15 | Initial Flask app; email auth and marketplace workflows (commits `61a12ca`, `b37f3ae`) |
| 2026-08-30 | Flexible roles, job posting and applications, Haversine distance grouping, categories, durations, Tailwind redesign, reviews |
| 2026-09-08 | Geolocation and review flows verified, worker-location JS bug fixed, Lucide icons, shared macros, UI overhaul |
| 2026-09-12 | UPI payments, ID verification and admin page, pagination, ₹ formatting; job form UX overhaul (custom duration/category, unified location with Nominatim), stale-session hardening |
| 2026-10-11 | Bug audit: payee direction fixed, partial-fill completion, manual location fallback, self-apply/self-review blocks, `ADMIN_EMAILS` from env, CSRF protection |
| 2026-12-01 | Commit `cbbe19b` "verified TempWork baseline with engineering safety nets" |
| After 12-01 (uncommitted) | **Rebrand TempWork → WorkTap**; shift vs task modes, urgent and remote jobs, pitch field, **OTP check-in/out**, reliability badges, server-side SVG QR (replacing a broken CDN QR script), search and quick-filter chips, test suite expanded by about 325 lines |

**Note:** `PROGRESS.md` stops at 2026-10-11. It does not describe the WorkTap rebrand, the OTP attendance flow, shift/task modes or reliability badges.

---

## 8. Testing and quality

- **`verify_build.py`** is a single end-to-end script using Flask's test client against an isolated `sqlite:///:memory:` DB. The live DB is never touched. It covers branding, CSRF blocking, self-apply blocking, the UPI payee direction, advance/remaining amounts (300/700 on ₹1,000), the payment state machine, the QR SVG, missing-UPI handling, partial-fill completion, manual location, review rules, admin verification, ₹ formatting, the reliability badge, form placeholders, custom category, urgent/remote/task posting, owner-as-worker view, the profile gate, the pitch field, OTP generation and verification, and more.
- **Result today:** all assertions pass (exit 0).
- **Gaps:**
  - It is one long procedural script rather than pytest tests, so the first failure stops everything and you get no per-test report.
  - There is no coverage measurement, linting or CI.
  - The JavaScript in `post_job.html` and `dashboard_worker.html` (geocoding, filters) has no tests.

---

## 9. Security review

Findings are ordered by severity.

| # | Severity | Finding | Where | Recommendation |
|---|---|---|---|---|
| S1 | **High** | **Admin takeover through unverified email.** Admin status means "email is in `ADMIN_EMAILS`", but signup never verifies email ownership. If an admin address hasn't registered yet, anyone can sign up with it and become admin, which exposes all uploaded government IDs. | `signup`, `admin_required` | Add email verification, or flag admins in the DB / seed them before launch |
| S2 | **High** | **OTP brute force.** Check-in OTPs are 4 digits (10,000 combinations) and `verify_shift_otp` has no attempt limit. An accepted worker could script "check-in" and "attendance verified" without the owner. | `verify_shift_otp` | Lock after about 5 failed attempts, and log attempts |
| S3 | **High** | **No rate limiting on login/signup**, so password guessing is unlimited. There is also no password policy. | `login`, `signup` | Flask-Limiter; minimum password length |
| S4 | Medium | **Hard-coded fallback `SECRET_KEY`** (`tempwork-development-secret`, also in `.env.example`). If `.env` is missing in production, anyone can forge session cookies. | `app.py:28` | Refuse to start without `SECRET_KEY` outside debug |
| S5 | Medium | `app.run(debug=True)` in `__main__`. The Werkzeug debugger allows remote code execution if exposed. | `app.py:1048` | Drive it from env; use gunicorn/waitress in production |
| S6 | Medium | **Geocoding proxy is unthrottled.** Any logged-in user can relay unlimited calls to Nominatim, whose usage policy allows at most 1 request/second. The User-Agent contact `contact@worktap.app` is a placeholder. Raw exception text goes back to the client. | `/api/geocode/*` | Cache plus throttle; real contact address; generic error messages |
| S7 | Low | **Account enumeration.** Signup says "That email address is already registered". | `signup` | Generic message |
| S8 | Low | `GET /logout` can be triggered cross-site, logging the user out. | `logout` | Make it POST + CSRF |
| S9 | Low | `upi_id` is inserted into the UPI link without URL-encoding or format validation, so extra `&param=` values could be injected into the link. | `build_upi_link` | Validate `^[\w.\-]+@[\w]+$`; `quote()` it |
| S10 | Low | ID documents are sensitive personal data (PII). They have no retention or deletion policy, no encryption at rest, and the admin rejection path leaves the file on disk. | uploads | Delete on reject, add a retention policy, consider encrypted object storage |
| S11 | Info | Tailwind **Play CDN** and `lucide@latest` (unpinned) load in production pages, which creates a supply-chain risk and slows page loads. | `base.html` | Build Tailwind; pin and self-host icons; add SRI |

**What is already done well:** hashed passwords, CSRF on every POST, ownership checks on every mutating route, participant-only payment and review access, UUID upload filenames with an extension allow-list and 5 MB cap, admin-only document serving with `secure_filename`, and cryptographically random OTPs.

---

## 10. Correctness, scalability and maintainability observations

1. **Pagination is done in memory.** `worker_dashboard` loads *all* open jobs and slices them in Python. `?limit=` has no upper cap.
2. **N+1 queries:**
   - `owner_dashboard` runs 2 payment queries plus `worker_reliability()` (which itself loops over applications) for every applicant.
   - The worker feed calls `average_rating()` once per job.

   This is fine at demo scale but will slow down quickly as data grows.
3. **Race condition on slots.** `slots_filled += 1` has no row lock, so two simultaneous accepts could overfill a job. This only matters on a multi-worker server or Postgres.
4. **Completing a filled job skips attendance.** A `filled` job can be completed (which creates 70% payments) even when nobody checked in, so OTP attendance doesn't actually gate the money.
5. **Reliability label is misleading.** "X% On-Time" actually measures *check-in rate*, not punctuality.
6. **Migrations** are ad-hoc and SQLite-only. Moving to Postgres via `DATABASE_URL` would skip them. Adopt Flask-Migrate/Alembic.
7. **Naming drift.** The app and UI say **WorkTap**, but the DB file, default secret, `.env.example` header and `PROGRESS.md` still say **TempWork**.
8. **`datetime.utcnow`** is deprecated in Python 3.12+. Use `datetime.now(timezone.utc)`.
9. **Monolithic `app.py`** (1,048 lines). Split it into blueprints (auth, worker, owner, payments, admin, api) and a services module.
10. **Large inline JS** (`post_job.html` is 940 lines). Move it to `static/js/` so it can be tested and cached.
11. **No README.** There are no setup instructions, no list of the environment variables, and no deployment config (WSGI server, Procfile/Dockerfile).
12. **Uncommitted work in a OneDrive folder.** More than 2,500 lines of verified changes are not committed. Commit soon so the history matches the code and the work is protected against sync conflicts.

---

## 11. How to run locally

```powershell
cd C:\Users\cc402\OneDrive\Desktop\fast
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env      # then set SECRET_KEY and ADMIN_EMAILS
python app.py               # http://127.0.0.1:5000
python verify_build.py      # run the verification suite
```

---

## 12. Recommended roadmap

**Immediate (before anyone else uses it)**
1. Commit the current WorkTap changes and update `PROGRESS.md`.
2. Fix S1–S3: email verification or a DB admin flag, an OTP attempt limit, and login rate limiting.
3. Require `SECRET_KEY`, and drive `debug` from the environment.

**Short term (pilot launch)**
4. Add Alembic migrations and Postgres support; a WSGI server and deployment config; a README.
5. Do pagination in SQL and remove the N+1 queries (eager loading, aggregate subqueries).
6. Gate remaining payments on attendance, or label clearly when attendance wasn't verified.
7. Add a geocoding cache and throttle; build Tailwind into a compiled stylesheet instead of the CDN.

**Medium term (product)**
8. Notifications (email/SMS/WhatsApp) for applications, acceptance and payments.
9. Job editing and cancellation, worker withdrawal, and dispute handling.
10. Map view, saved searches, and worker availability calendars.
11. Convert `verify_build.py` to pytest with CI, and add JS tests for the location and filter logic.
12. An ID-document retention policy and a privacy notice suited to Indian data protection rules (DPDP Act).

---

*Overall assessment:* WorkTap is a well-scoped and thoughtfully iterated MVP. Its core workflows (posting, matching, hiring, OTP attendance, UPI coordination, verification, reviews) work end to end and are backed by a passing verification suite. The main work left before a real-user pilot is hardening authentication and admin trust (§9), moving persistence and deployment to production-grade tooling, and committing the substantial unversioned work.
