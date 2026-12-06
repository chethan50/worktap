"""Field-specific rules for WorkTap: pay models, credentials and job details.

Part-time work differs by field: a tutor is paid by the hour and needs a subject,
a delivery rider is paid per drop and needs a two-wheeler licence, a nurse needs
a registration. This module is the single place those rules live, so the posting
form, validation, job cards and tests all agree.
"""

import json

# ---------------------------------------------------------------------------
# Pay models
# ---------------------------------------------------------------------------
PAY_TYPES = {
    "fixed": {"label": "Fixed per shift / task", "unit": None},
    "hourly": {"label": "Per hour", "unit": "hour"},
    "daily": {"label": "Per day", "unit": "day"},
    "per_unit": {"label": "Per piece / delivery / item", "unit": None},  # owner names the unit
}
OVERTIME_CHOICES = (None, 1.5, 2.0)
MAX_RATE = 100_000
MAX_UNITS = 10_000
MAX_TIP = 50_000


def round_rupees(value):
    return int(round(value))


def estimated_total(pay_type, rate, units):
    """Estimated pay per worker for a non-fixed job (rate × expected units)."""
    return round_rupees(rate * units)


def settled_amount(job, actual_units):
    """What a worker earned, given the units actually worked/delivered.

    Fixed jobs pay the agreed amount. Hourly jobs pay overtime (rate × multiplier)
    for hours beyond the estimate when the owner set an overtime multiplier.
    """
    if job.pay_type == "fixed" or not job.pay_rate:
        return job.pay
    units = max(0.0, float(actual_units))
    if job.pay_type == "hourly" and job.overtime_multiplier and job.estimated_units:
        normal = min(units, job.estimated_units)
        extra = max(0.0, units - job.estimated_units)
        return round_rupees(normal * job.pay_rate + extra * job.pay_rate * job.overtime_multiplier)
    return round_rupees(units * job.pay_rate)


def unit_label(job, plural=False):
    unit = job.pay_unit or PAY_TYPES.get(job.pay_type, {}).get("unit") or "unit"
    if not plural or unit.endswith("s"):
        return unit
    if unit.endswith("y") and unit[-2:-1] not in "aeiou":
        return unit[:-1] + "ies"  # delivery -> deliveries
    if unit.endswith(("x", "ch", "sh")):
        return unit + "es"
    return unit + "s"


def format_units(value):
    value = float(value or 0)
    return str(int(value)) if value.is_integer() else f"{value:g}"


# ---------------------------------------------------------------------------
# Credentials workers can hold (verified by admins from an uploaded document)
# ---------------------------------------------------------------------------
CREDENTIAL_TYPES = {
    "driving_licence_lmv": {"label": "Driving licence (car / LMV)", "short": "Car licence"},
    "driving_licence_2w": {"label": "Driving licence (two-wheeler)", "short": "2-wheeler licence"},
    "driving_licence_hmv": {"label": "Driving licence (heavy vehicle / HMV)", "short": "HMV licence"},
    "nursing_registration": {"label": "Nursing council registration", "short": "Nursing reg."},
    "medical_registration": {"label": "Medical / allied health registration", "short": "Medical reg."},
    "fssai_food_handler": {"label": "FSSAI food handler (FoSTaC) certificate", "short": "Food handler cert."},
    "psara_security_training": {"label": "PSARA security guard training", "short": "PSARA training"},
    "police_verification": {"label": "Police verification certificate", "short": "Police verification"},
    "first_aid": {"label": "First aid / CPR certificate", "short": "First aid"},
    "electrician_licence": {"label": "Electrician / wireman licence", "short": "Electrician licence"},
    "teaching_qualification": {"label": "Teaching qualification (B.Ed / D.El.Ed / equivalent)", "short": "Teaching qual."},
    "beautician_certificate": {"label": "Beautician / cosmetology certificate", "short": "Beautician cert."},
    "fitness_certification": {"label": "Fitness / yoga instructor certification", "short": "Fitness cert."},
    "forklift_licence": {"label": "Forklift operator certificate", "short": "Forklift cert."},
}


def credential_label(key, short=False):
    info = CREDENTIAL_TYPES.get(key)
    if not info:
        return key
    return info["short"] if short else info["label"]


# ---------------------------------------------------------------------------
# Per-field defaults: suggested pay, credentials to pre-tick, and extra details
# ---------------------------------------------------------------------------
# Detail field: (name, label, kind, options-or-placeholder, required)
FIELD_PROFILES = {
    "Hospitality": {"pay_type": "fixed", "credentials": [], "details": [
        ("dress_code", "Dress code", "text", "e.g. black trousers, white shirt", False),
    ]},
    "Food & Kitchen": {"pay_type": "hourly", "credentials": ["fssai_food_handler"], "details": [
        ("cuisine", "Cuisine / station", "text", "e.g. tandoor, prep, dishwashing", False),
    ]},
    "Retail": {"pay_type": "hourly", "credentials": [], "details": []},
    "Sales & Marketing": {"pay_type": "per_unit", "unit": "lead", "credentials": [], "details": [
        ("languages", "Languages needed", "text", "e.g. Hindi, Kannada", False),
    ]},
    "Customer Support": {"pay_type": "hourly", "credentials": [], "details": [
        ("languages", "Languages needed", "text", "e.g. English, Tamil", True),
    ]},
    "Cleaning": {"pay_type": "fixed", "credentials": [], "details": [
        ("supplies", "Cleaning supplies", "select", ["Provided by owner", "Worker brings own"], True),
    ]},
    "Home Services": {"pay_type": "fixed", "credentials": [], "details": [
        ("tools", "Tools", "select", ["Provided by owner", "Worker brings own"], True),
    ]},
    "Construction & Labour": {"pay_type": "daily", "credentials": [], "details": [
        ("safety_gear", "Safety gear", "select", ["Provided by owner", "Worker brings own"], True),
    ]},
    "Warehouse & Logistics": {"pay_type": "hourly", "credentials": [], "details": [
        ("lifting", "Heaviest lifting", "select", ["Up to 10 kg", "Up to 25 kg", "Over 25 kg"], True),
    ]},
    "Delivery": {"pay_type": "per_unit", "unit": "delivery", "credentials": ["driving_licence_2w"], "details": [
        ("vehicle", "Vehicle", "select", ["Worker's own two-wheeler", "Bicycle", "Provided by owner", "On foot"], True),
    ]},
    "Driving": {"pay_type": "daily", "credentials": ["driving_licence_lmv"], "details": [
        ("vehicle_type", "Vehicle to drive", "select", ["Car (manual)", "Car (automatic)", "Tempo / van", "Truck"], True),
    ]},
    "Security": {"pay_type": "daily", "credentials": ["psara_security_training", "police_verification"], "details": [
        ("night_shift", "Night shift", "select", ["No", "Yes"], True),
    ]},
    "Event Staff": {"pay_type": "fixed", "credentials": [], "details": [
        ("dress_code", "Dress code", "text", "e.g. all black", False),
    ]},
    "Healthcare": {"pay_type": "hourly", "credentials": ["nursing_registration"], "details": [
        ("care_setting", "Setting", "select", ["Hospital", "Clinic", "Home care", "Pharmacy", "Lab"], True),
    ]},
    "Elderly & Childcare": {"pay_type": "hourly", "credentials": ["police_verification"], "details": [
        ("care_for", "Caring for", "select", ["Infant (0–2)", "Child (3–12)", "Elderly", "Person with disability"], True),
    ]},
    "Pet Care": {"pay_type": "per_unit", "unit": "visit", "credentials": [], "details": [
        ("pet_type", "Pet", "text", "e.g. 2 dogs, 1 cat", True),
    ]},
    "Beauty & Wellness": {"pay_type": "per_unit", "unit": "client", "credentials": ["beautician_certificate"], "details": [
        ("services", "Services", "text", "e.g. bridal makeup, mehendi", True),
    ]},
    "Fitness & Sports": {"pay_type": "hourly", "credentials": ["fitness_certification"], "details": [
        ("activity", "Activity", "text", "e.g. yoga, swimming coach", True),
    ]},
    "Tutoring/Education": {"pay_type": "hourly", "credentials": [], "details": [
        ("subject", "Subject", "text", "e.g. Maths, Physics, Spoken English", True),
        ("grade", "Class / level", "select", ["Class 1–5", "Class 6–8", "Class 9–10", "Class 11–12", "College", "Adults"], True),
        ("teaching_mode", "Mode", "select", ["At student's home", "Online", "At a centre"], True),
    ]},
    "Software/IT": {"pay_type": "fixed", "credentials": [], "details": [
        ("tech_stack", "Tech stack", "text", "e.g. React, Flask, WordPress", True),
    ]},
    "Hardware/Technical": {"pay_type": "fixed", "credentials": [], "details": []},
    "Design & Creative": {"pay_type": "fixed", "credentials": [], "details": [
        ("deliverables", "Deliverables", "text", "e.g. 1 logo + 3 social posts", True),
    ]},
    "Photography & Video": {"pay_type": "fixed", "credentials": [], "details": [
        ("equipment", "Equipment", "select", ["Worker brings own camera", "Provided by owner"], True),
    ]},
    "Writing & Translation": {"pay_type": "per_unit", "unit": "page", "credentials": [], "details": [
        ("languages", "Languages", "text", "e.g. English → Kannada", True),
    ]},
    "Data Entry & Admin": {"pay_type": "hourly", "credentials": [], "details": []},
    "Accounting & Finance": {"pay_type": "hourly", "credentials": [], "details": [
        ("software", "Software", "text", "e.g. Tally, Excel, Zoho Books", False),
    ]},
    "Agriculture": {"pay_type": "daily", "credentials": [], "details": [
        ("crop", "Crop / task", "text", "e.g. grape harvest, weeding", False),
    ]},
    "Manufacturing": {"pay_type": "per_unit", "unit": "piece", "credentials": [], "details": [
        ("machine", "Machine / process", "text", "e.g. sewing machine, assembly line", False),
    ]},
}


def field_profile(category):
    return FIELD_PROFILES.get(category, {"pay_type": "fixed", "credentials": [], "details": []})


def parse_details(category, form):
    """Read and validate the category's extra detail fields from a submitted form."""
    details = {}
    for name, label, kind, options, required in field_profile(category)["details"]:
        value = form.get(f"detail_{name}", "").strip()
        if kind == "select" and value and value not in options:
            raise ValueError(f"Choose a valid option for {label}.")
        if len(value) > 120:
            raise ValueError(f"{label} is too long.")
        if required and not value:
            raise ValueError(f"{label} is required for {category} jobs.")
        if value:
            details[name] = value
    return details


def detail_items(job):
    """[(label, value)] for display on job cards."""
    try:
        stored = json.loads(job.details) if job.details else {}
    except ValueError:
        return []
    labels = {name: label for name, label, *_ in field_profile(job.category)["details"]}
    return [(labels.get(name, name.replace("_", " ").title()), value) for name, value in stored.items()]


def required_credentials(job):
    return [key for key in (job.required_credentials or "").split(",") if key in CREDENTIAL_TYPES]
