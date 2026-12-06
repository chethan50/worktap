# WorkTap — Roadmap to the best part-time jobs app

*Written 5 December 2026, after the hardening release. Items are ordered by how much they help real users, then by how much effort they take.*

WorkTap already does the hardest part well: two-sided hiring with OTP attendance and direct UPI payments. To beat general job boards across **all** fields, it needs three more things:
- **trust**: real identity, fair disputes, safety
- **reach**: notifications, mobile, local languages
- **fit for each field**: pay models, credentials and schedules that differ by trade

---

## Phase 1 — Launch-ready (next 2–4 weeks)

| # | Improvement | Why it matters |
|---|---|---|
| 1 | ✅ *Done 2026-12-05 (phone OTP at signup; email verified by code from Alert settings).* **Email + phone OTP verification** at signup (SMS via MSG91/Twilio, email via SES/Resend) | Stops fake accounts and is the base for every notification. Most Indian part-time workers rely on phone, not email. |
| 2 | ✅ *Done 2026-12-05 (in-app, SMS, WhatsApp, email, 2-hour reminders).* **Notifications**: SMS/WhatsApp/email for new applicant, accepted, shift reminder (2 h before), payment marked sent | Without them, urgent same-day shifts go unfilled because nobody is watching the dashboard. |
| 3 | ✅ *Done 2026-12-05.* **Password reset** via email/SMS link | No recovery flow exists today. |
| 4 | ✅ *Done 2026-12-06.* **No-show and dispute handling**: owner marks a hired worker as no-show (blocks their remaining payment, affects Show-Up score); either side can raise a dispute that reaches the admin queue | Today a job completed after its date creates a remaining payment even when nobody checked in. |
| 5 | ✅ *Done 2026-12-06 (Alembic migrations, PostgreSQL 17 via psycopg 3, gunicorn/Waitress, Caddy HTTPS, Redis-shared rate limits, daily backups, `/healthz`, Docker Compose stack).* **PostgreSQL + Flask-Migrate**, WSGI server, HTTPS, Redis-backed rate limits, nightly backups | Moves from a local prototype to something that can safely hold real users' data. |
| 6 | **Build Tailwind** instead of loading the CDN script, pin Lucide icons, add a Content-Security-Policy | Faster pages on 3G/4G phones and fewer supply-chain risks. |
| 7 | ✅ *Done 2026-12-06 (18+ consent with versioned policy and re-consent, privacy policy and terms, JSON data export, account deletion by anonymisation, 30-day ID/licence retention, audit log; legal text still needs a lawyer's review).* **Privacy**: consent at signup, privacy policy, account deletion, ID-document retention limit (e.g. delete 30 days after verification), audit log of admin views | Required under India's DPDP Act 2023 because the app stores government IDs and locations. |

## Phase 2 — Fit every field (1–3 months)

| # | Improvement | Why it matters |
|---|---|---|
| 8 | ✅ *Done 2026-12-06 (fixed, hourly with optional 1.5×/2× overtime, daily, piece-rate with owner-named unit; actual units and tips settled at completion). Milestone payments are still to do.* **Flexible pay models**: per shift, per hour, per day, per task/milestone, piece-rate; optional tips and overtime | A tutor (hourly), a delivery rider (per drop), a designer (milestone) and a banquet server (per shift) can't all use one "pay per slot" field. |
| 9 | ✅ *Done 2026-12-06 (per-category defaults and detail fields for all 29 categories; 14 licence/certificate types with worker upload, admin review and an apply gate).* **Field-specific job templates and requirements**: e.g. driving needs a licence type, healthcare a nursing registration, security a PSARA certificate, food a FSSAI card; tutoring takes subject and grade | Owners post faster, and workers see only jobs they qualify for. |
| 10 | **Skills and credentials on profiles**: a tag-based skill list, uploaded certificates with admin verification, portfolio links/photos, languages spoken | Replaces today's free-text "skills" so matching can work. |
| 11 | **Smart matching**: rank jobs by distance + skills + availability + rating; "Recommended for you"; notify the top matches when an urgent shift is posted | The main reason someone picks this app over a classifieds site. |
| 12 | **Availability calendar** (weekly slots and blocked dates), plus **recurring jobs** (every weekend, Mon–Fri evenings) | Students and second-job workers are the core part-time audience, and their time is fixed around classes and main jobs. |
| 13 | **Map view** of nearby jobs, and commute time instead of straight-line distance | Workers decide by how long it takes to get there, not by kilometres. |
| 14 | **In-app chat** between owner and accepted workers (phone numbers hidden until hired) | Fewer calls, and safer for workers. |
| 15 | **Search filters**: pay range, date, time of day, distance radius, verified owners only, women-only/safe workplace tags | Lets workers find the right job in large markets. |

## Phase 3 — Scale and stand out (3–6 months)

| # | Improvement | Why it matters |
|---|---|---|
| 16 | **Mobile app / installable PWA** with push notifications and offline check-in | Most target users are phone-first. A PWA reuses the current Flask frontend. |
| 17 | **Local languages**: Hindi, Kannada, Tamil, Telugu, Marathi and Bengali, plus voice-assisted job posting | Opens the app to blue-collar workers and small shop owners. |
| 18 | **Optional escrow** through a licensed payment aggregator (Razorpay Route / Cashfree Payouts): owner pre-funds, money is released automatically on End OTP | Guaranteed payment is the biggest trust signal for workers. Keep direct UPI as the free option. |
| 19 | **Geofenced check-in** (OTP + GPS within ~200 m of the job) and photo proof for remote tasks | Harder to fake attendance than a code alone. |
| 20 | **Business accounts**: multiple managers, multiple locations, worker favourites/"rehire" lists, bulk shift posting, invoices with GST | Brings in restaurants, retail chains and event agencies, which post the most shifts. |
| 21 | **Worker benefits**: earnings statements (useful for loans/ITR), upskilling badges, referral bonuses | Keeps good workers on the app. |
| 22 | **Admin console**: user moderation, report/flag jobs, fraud signals (duplicate IDs, many cancellations), analytics (fill rate, time-to-fill, no-show rate) | Running a marketplace safely needs this from day one of real growth. |
| 23 | **Engineering**: split `app.py` into blueprints, convert `verify_build.py` to pytest with GitHub Actions CI, test the JS (Playwright), error monitoring (Sentry) | Keeps the team moving quickly as features pile up. |

---

## Suggested next build order

1. Phone OTP signup + password reset (1, 3)
2. Notifications (2)
3. No-show/dispute flow (4)
4. ✅ Flexible pay models + field templates (8, 9)
5. ✅ Postgres/migrations/deployment (5); next a a public pilot in one city with 2–3 fields (e.g. hospitality, events, tutoring)
