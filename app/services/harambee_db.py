"""
app/services/harambee_db.py
===========================
Firebase Realtime Database (RTDB) layer and atomic `.transaction()` operations
for the Kenyan Digital Harambee (community fundraising) module.

Uses the project's existing `.env` Realtime Database configuration:
  - FIREBASE_DB_URL / FIREBASE_DATABASE_URL
  - FIREBASE_STORAGE_BUCKET

RTDB Node Paths:
  - harambee/campaigns/{slug}
  - harambee/contributions/{slug}/{contrib_id}
  - harambee/disbursements/{disb_id}
  - harambee/checkouts/{checkout_id}
"""

import os
import re
import hmac
import hashlib
import secrets
import logging
from datetime import datetime, timedelta, timezone
from firebase_admin import db as rtdb

from app.database import initialize_firebase

logger = logging.getLogger(__name__)

EAT = timezone(timedelta(hours=3))

CAMPAIGN_CATEGORIES = [
    "Medical",
    "School Fees",
    "Funeral",
    "Wedding/Ruracio",
    "Community Project",
    "Emergency",
]

VALID_PAYOUT_TYPES = ("mpesa_phone", "paybill", "till")
VALID_CAMPAIGN_STATUSES = ("ACTIVE", "TARGET_REACHED", "EXPIRED", "DISBURSED")

# Currency FX rates to KES (override via HARAMBEE_FX_USD / HARAMBEE_FX_GBP / HARAMBEE_FX_EUR)
CURRENCY_TO_KES = {
    "KES": 1.0,
    "USD": float(os.getenv("HARAMBEE_FX_USD", "129.5")),
    "GBP": float(os.getenv("HARAMBEE_FX_GBP", "164.0")),
    "EUR": float(os.getenv("HARAMBEE_FX_EUR", "139.0")),
}


class HarambeeValidationError(ValueError):
    """Raised when campaign input or edit rules fail validation."""


class HarambeeGatekeeperError(PermissionError):
    """Raised when a contribution violates ACTIVE / deadline / target gates."""


class LiveRtdbClient:
    """Thin wrapper over firebase_admin.db.reference for uniform access & testing."""

    def reference(self, path: str = "/"):
        initialize_firebase()
        clean = str(path or "").strip("/")
        return rtdb.reference(clean) if clean else rtdb.reference()


_custom_rtdb_client = None


def set_rtdb_client(client):
    """Allows tests or custom dependency injection to supply an RTDB client."""
    global _custom_rtdb_client
    _custom_rtdb_client = client


def get_rtdb_client():
    """Returns the injected test RTDB client or the live Firebase Realtime Database wrapper."""
    if _custom_rtdb_client is not None:
        return _custom_rtdb_client
    initialize_firebase()
    return LiveRtdbClient()


# Backward-compatible aliases
set_firestore_client = set_rtdb_client
get_firestore_client = get_rtdb_client


def parse_utc_datetime(value) -> datetime:
    """Normalizes datetime or ISO string to timezone-aware UTC datetime."""
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if hasattr(value, "to_datetime"):
        dt = value.to_datetime()
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    raw = str(value).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=EAT)
    return dt.astimezone(timezone.utc)


def mask_mpesa_receipt(receipt: str) -> str:
    """Masks M-Pesa receipt codes for public transparency (e.g., SJK894XY2L -> SJK89***2L)."""
    if not receipt:
        return "PENDING"
    clean = re.sub(r"[^A-Za-z0-9]", "", str(receipt).upper())
    if len(clean) <= 5:
        return clean[:2] + "***"
    return f"{clean[:5]}***{clean[-2:]}"


def slugify_campaign_title(title: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", str(title or "").lower()).strip("-")
    if not base:
        base = "harambee"
    return base[:48]


def _hash_otp(otp: str) -> str:
    return hashlib.sha256(str(otp).strip().encode("utf-8")).hexdigest()


def convert_to_kes(amount: float, currency: str) -> float:
    curr = str(currency or "KES").strip().upper()
    rate = CURRENCY_TO_KES.get(curr, 1.0)
    return round(float(amount) * rate, 2)


def generate_ussd_code(slug: str) -> str:
    """Generates a deterministic 4-digit campaign extension on *384*1234#<ext>#."""
    short_num = int(hashlib.sha256(slug.encode("utf-8")).hexdigest()[:4], 16) % 9000 + 1000
    base_prefix = os.getenv("HARAMBEE_USSD_PREFIX", "*384*1234")
    return f"{base_prefix}*{short_num}#"


# ---------------------------------------------------------------------------
# RTDB Repository Helpers
# ---------------------------------------------------------------------------

def get_campaign_record(db_client, slug: str) -> dict | None:
    data = db_client.reference(f"harambee/campaigns/{slug}").get()
    if isinstance(data, dict):
        data.setdefault("slug", slug)
        return data
    return None


def list_campaign_records(db_client) -> list:
    raw = db_client.reference("harambee/campaigns").get()
    if not isinstance(raw, dict):
        return []
    out = []
    for slug, camp in raw.items():
        if isinstance(camp, dict):
            item = dict(camp)
            item.setdefault("slug", slug)
            out.append(item)
    return out


def update_campaign_fields(db_client, slug: str, updates: dict) -> None:
    payload = dict(updates or {})
    payload.setdefault("updated_at", datetime.now(timezone.utc).isoformat())
    db_client.reference(f"harambee/campaigns/{slug}").update(payload)


def get_contribution_record(db_client, slug: str, contrib_id: str) -> dict | None:
    data = db_client.reference(f"harambee/contributions/{slug}/{contrib_id}").get()
    if isinstance(data, dict):
        data.setdefault("id", contrib_id)
        return data
    return None


def list_contribution_records(db_client, slug: str) -> list:
    raw = db_client.reference(f"harambee/contributions/{slug}").get()
    if not isinstance(raw, dict):
        return []
    out = []
    for cid, doc in raw.items():
        if isinstance(doc, dict):
            item = dict(doc)
            item.setdefault("id", cid)
            out.append(item)
    return out


def update_contribution_fields(db_client, slug: str, contrib_id: str, updates: dict) -> None:
    db_client.reference(f"harambee/contributions/{slug}/{contrib_id}").update(dict(updates or {}))


def save_checkout_index(db_client, checkout_id: str, payload: dict) -> None:
    db_client.reference(f"harambee/checkouts/{checkout_id}").set(dict(payload or {}))


def get_checkout_index(db_client, checkout_id: str) -> dict | None:
    data = db_client.reference(f"harambee/checkouts/{checkout_id}").get()
    return data if isinstance(data, dict) else None


def save_disbursement_record(db_client, disb_id: str, payload: dict) -> None:
    db_client.reference(f"harambee/disbursements/{disb_id}").set(dict(payload or {}))


def list_disbursement_records(db_client) -> list:
    raw = db_client.reference("harambee/disbursements").get()
    if not isinstance(raw, dict):
        return []
    out = []
    for did, doc in raw.items():
        if isinstance(doc, dict):
            item = dict(doc)
            item.setdefault("id", did)
            out.append(item)
    return out


# ---------------------------------------------------------------------------
# Core Operations & Atomic Transactions
# ---------------------------------------------------------------------------

def create_campaign_record(db_client, data: dict) -> dict:
    """
    Validates and creates a new Harambee campaign under `harambee/campaigns/{slug}` in Firebase RTDB.
    Generates guarantor OTP tokens for committee co-sign verification and returns created payload
    alongside plaintext guarantor OTPs for initial email notification.
    """
    title = (data.get("title") or "").strip()
    if len(title) < 4:
        raise HarambeeValidationError("Campaign title must be at least 4 characters.")

    category = (data.get("category") or "Community Project").strip()
    if category not in CAMPAIGN_CATEGORIES:
        category = "Community Project"

    story = (data.get("story") or "").strip()
    if len(story) < 10:
        raise HarambeeValidationError("Please provide a short story explaining this Harambee.")

    try:
        target_amount = float(data.get("target_amount") or 0)
    except (TypeError, ValueError):
        raise HarambeeValidationError("Target amount must be a valid number.")
    if target_amount < 100:
        raise HarambeeValidationError("Minimum Harambee target is KES 100.")

    deadline_dt = parse_utc_datetime(data.get("deadline"))
    now_utc = datetime.now(timezone.utc)
    if deadline_dt <= now_utc:
        raise HarambeeValidationError("Campaign deadline must strictly be in the future.")

    payout_in = data.get("payout_method") or {}
    payout_type = str(payout_in.get("type") or "mpesa_phone").strip().lower()
    if payout_type not in VALID_PAYOUT_TYPES:
        raise HarambeeValidationError("Payout type must be 'mpesa_phone', 'paybill', or 'till'.")
    payout_dest = str(payout_in.get("phone_or_paybill") or "").strip()
    if not payout_dest:
        raise HarambeeValidationError("Payout phone, Paybill, or Till number is required.")
    account_ref = str(payout_in.get("account_reference") or "").strip()
    institution_name = str(payout_in.get("institution_name") or "").strip()
    if payout_type == "paybill" and not account_ref:
        raise HarambeeValidationError("Account / Admission / Inpatient reference number is required for Paybill payouts.")

    # Unique slug resolution
    requested_slug = slugify_campaign_title(data.get("slug") or title)
    slug = requested_slug
    if get_campaign_record(db_client, slug) is not None:
        slug = f"{requested_slug}-{secrets.token_hex(2)}"

    # Guarantors with secure OTPs
    raw_guarantors = data.get("guarantors") or []
    guarantors_stored = []
    guarantors_email_otps = []
    for idx, g in enumerate(raw_guarantors[:5]):
        if not isinstance(g, dict):
            continue
        g_name = (g.get("name") or "").strip()
        g_email = (g.get("email") or "").strip().lower()
        g_phone = (g.get("phone") or "").strip()
        g_role = (g.get("role") or f"Committee Member {idx + 1}").strip()
        if not g_name or not g_email:
            continue
        otp = str(secrets.randbelow(900000) + 100000)
        g_id = f"g_{secrets.token_hex(4)}"
        guarantors_stored.append({
            "id": g_id,
            "name": g_name,
            "email": g_email,
            "phone": g_phone,
            "role": g_role,
            "approved": False,
            "otp_hash": _hash_otp(otp),
            "approved_at": None,
        })
        guarantors_email_otps.append({
            "id": g_id,
            "name": g_name,
            "email": g_email,
            "role": g_role,
            "otp": otp,
        })

    # Milestones
    milestones_stored = []
    for m in (data.get("milestones") or [])[:8]:
        if not isinstance(m, dict):
            continue
        m_title = (m.get("title") or "").strip()
        try:
            m_amt = float(m.get("amount") or 0)
        except (TypeError, ValueError):
            continue
        if m_title and m_amt > 0:
            milestones_stored.append({
                "title": m_title,
                "amount": m_amt,
                "reached": False,
            })
    milestones_stored.sort(key=lambda x: x["amount"])

    # Sub-groups (teams/committees)
    subgroups_stored = []
    seen_suffixes = set()
    for sg in (data.get("subgroups") or [])[:12]:
        if isinstance(sg, str):
            sg_name = sg.strip()
        elif isinstance(sg, dict):
            sg_name = (sg.get("name") or "").strip()
        else:
            continue
        if not sg_name:
            continue
        suffix = slugify_campaign_title(sg_name)[:24]
        if suffix in seen_suffixes:
            continue
        seen_suffixes.add(suffix)
        subgroups_stored.append({
            "name": sg_name,
            "slug_suffix": suffix,
            "raised_amount": 0.0,
        })

    # Verification status
    doc_notes = (data.get("doc_notes") or "").strip()
    doc_url = (data.get("doc_url") or "").strip()
    verif_status = "PENDING" if (doc_notes or doc_url) else "UNVERIFIED"

    creator_token = secrets.token_urlsafe(18)
    video_url = (data.get("video_url") or "").strip()
    initial_updates = []
    if video_url:
        initial_updates.append({
            "id": f"upd_{secrets.token_hex(4)}",
            "title": "Campaign Appeal Video",
            "body": "Official story appeal uploaded by the campaign organizer.",
            "video_url": video_url,
            "created_at": now_utc.isoformat(),
        })

    is_emergency = bool(data.get("is_emergency")) or category == "Emergency" or ((deadline_dt - now_utc) <= timedelta(hours=48))
    now_iso = now_utc.isoformat()
    deadline_iso = deadline_dt.isoformat()

    doc_payload = {
        "slug": slug,
        "creator_id": (data.get("creator_id") or f"guest_{secrets.token_hex(6)}").strip(),
        "creator_email": (data.get("creator_email") or "").strip().lower(),
        "creator_name": (data.get("creator_name") or "Campaign Organizer").strip(),
        "creator_token": creator_token,
        "title": title,
        "category": category,
        "story": story,
        "beneficiary_photo_url": (data.get("beneficiary_photo_url") or "/static/img/icon-512.png").strip(),
        "target_amount": round(target_amount, 2),
        "current_amount": 0.0,
        "pledged_amount": 0.0,
        "deadline": deadline_iso,
        "payout_method": {
            "type": payout_type,
            "phone_or_paybill": payout_dest,
            "account_reference": account_ref,
            "institution_name": institution_name,
        },
        "status": "ACTIVE",
        "is_emergency": is_emergency,
        "guarantors": guarantors_stored,
        "milestones": milestones_stored,
        "subgroups": subgroups_stored,
        "updates": initial_updates,
        "verification": {
            "status": verif_status,
            "doc_notes": doc_notes,
            "doc_url": doc_url,
        },
        "proof_receipt_url": "",
        "proof_notes": "",
        "ussd_code": generate_ussd_code(slug),
        "target_alert_sent": False,
        "deadline_alert_sent": False,
        "created_at": now_iso,
        "updated_at": now_iso,
    }

    db_client.reference(f"harambee/campaigns/{slug}").set(doc_payload)

    result = dict(doc_payload)
    result["deadline_iso"] = deadline_iso
    result["guarantor_otps"] = guarantors_email_otps
    return result


def tx_validate_and_create_contribution(db_client, slug: str, payload: dict) -> dict:
    """
    Rule 1 (Contribution Gatekeeper):
    Inside a Firebase RTDB optimistic transaction, strictly validates:
      - status == "ACTIVE"
      - now < deadline
      - current_amount < target_amount
    Creates the PENDING or PLEDGED contribution record in `harambee/contributions/{slug}/{contrib_id}`.
    """
    is_pledge = bool(payload.get("is_pledge"))
    currency = str(payload.get("currency") or "KES").strip().upper()
    raw_amount = float(payload.get("amount") or 0)
    if raw_amount <= 0:
        raise HarambeeValidationError("Contribution amount must be greater than zero.")
    amount_kes = convert_to_kes(raw_amount, currency)
    if amount_kes < 1:
        raise HarambeeValidationError("Minimum contribution is KES 1.")

    now_utc = datetime.now(timezone.utc)
    camp_ref = db_client.reference(f"harambee/campaigns/{slug}")
    captured_camp = {}

    def _gatekeeper_tx(camp):
        if not isinstance(camp, dict):
            raise HarambeeValidationError("Harambee campaign not found.")
        status = str(camp.get("status") or "").upper()
        deadline_dt = parse_utc_datetime(camp.get("deadline"))
        current_amt = float(camp.get("current_amount") or 0.0)
        target_amt = float(camp.get("target_amount") or 0.0)

        if status == "DISBURSED":
            raise HarambeeGatekeeperError("Funds for this Harambee have already been disbursed.")
        if status == "TARGET_REACHED" or current_amt >= target_amt:
            raise HarambeeGatekeeperError("Target amount has already been reached! No further contributions are accepted unless reopened by the creator.")
        if status == "EXPIRED" or now_utc >= deadline_dt:
            raise HarambeeGatekeeperError("This Harambee deadline has passed. Contributions are closed.")
        if status != "ACTIVE":
            raise HarambeeGatekeeperError(f"Campaign is currently {status} and cannot accept contributions.")

        updated = dict(camp)
        if is_pledge:
            updated["pledged_amount"] = round(float(camp.get("pledged_amount") or 0.0) + amount_kes, 2)
            updated["updated_at"] = now_utc.isoformat()
        captured_camp.clear()
        captured_camp.update(updated)
        return updated

    camp_ref.transaction(_gatekeeper_tx)

    contrib_id = f"cnt_{secrets.token_hex(8)}"
    is_anon = bool(payload.get("is_anonymous"))
    raw_name = (payload.get("donor_name") or "").strip()
    donor_name = "Anonymous" if is_anon else (raw_name or "Well-wisher")
    now_iso = now_utc.isoformat()

    contrib_doc = {
        "id": contrib_id,
        "donor_name": donor_name,
        "is_anonymous": is_anon,
        "hide_amount": bool(payload.get("hide_amount")),
        "donor_phone": (payload.get("donor_phone") or "").strip(),
        "donor_email": (payload.get("donor_email") or "").strip().lower(),
        "amount": round(raw_amount, 2),
        "currency": currency,
        "amount_kes": round(amount_kes, 2),
        "mpesa_receipt": (payload.get("mpesa_receipt") or "").strip(),
        "message": (payload.get("message") or "").strip()[:300],
        "subgroup": (payload.get("subgroup") or "").strip(),
        "is_pledge": is_pledge,
        "pledge_due_date": payload.get("pledge_due_date") or "",
        "pledge_paid": False,
        "pledge_reminder_sent": False,
        "is_recurring": bool(payload.get("is_recurring")),
        "recurring_interval": (payload.get("recurring_interval") or "").strip(),
        "payment_channel": (payload.get("payment_channel") or ("pledge" if is_pledge else "mpesa_stk")).strip(),
        "checkout_request_id": (payload.get("checkout_request_id") or "").strip(),
        "status": "PLEDGED" if is_pledge else "PENDING",
        "timestamp": now_iso,
    }
    db_client.reference(f"harambee/contributions/{slug}/{contrib_id}").set(contrib_doc)

    return {
        **contrib_doc,
        "timestamp_iso": now_iso,
        "campaign_title": captured_camp.get("title"),
        "campaign_slug": slug,
    }


def tx_complete_contribution(db_client, slug: str, contrib_id: str, mpesa_receipt: str, paid_amount_kes: float = None) -> dict:
    """
    Rule 2 (Auto-Lock on Target Reached):
    Inside atomic RTDB transactions:
      1. Atomically claims & marks `harambee/contributions/{slug}/{contrib_id}` COMPLETED (idempotent).
      2. Atomically increments `current_amount`, reached `milestones`, and matching `subgroup` on `harambee/campaigns/{slug}`.
      3. If `current_amount >= target_amount`, sets `status = "TARGET_REACHED"` so no further contributions
         go through unless the creator re-opens via /api/edit/<slug>.
    """
    contrib_ref = db_client.reference(f"harambee/contributions/{slug}/{contrib_id}")
    camp_ref = db_client.reference(f"harambee/campaigns/{slug}")
    now_iso = datetime.now(timezone.utc).isoformat()

    claim_state = {"already_completed": False, "contrib": None}

    def _claim_contrib_tx(contrib):
        if not isinstance(contrib, dict):
            raise HarambeeValidationError("Contribution record not found.")
        if contrib.get("status") == "COMPLETED":
            claim_state["already_completed"] = True
            claim_state["contrib"] = dict(contrib)
            return contrib
        claim_state["already_completed"] = False
        updated_contrib = dict(contrib)
        updated_contrib.update({
            "status": "COMPLETED",
            "mpesa_receipt": mpesa_receipt,
            "pledge_paid": True if contrib.get("is_pledge") else False,
            "completed_at": now_iso,
        })
        claim_state["contrib"] = updated_contrib
        return updated_contrib

    contrib_ref.transaction(_claim_contrib_tx)

    if claim_state["already_completed"]:
        camp = get_campaign_record(db_client, slug) or {}
        return {
            "already_completed": True,
            "target_just_reached": False,
            "campaign": camp,
            "contribution": claim_state["contrib"],
        }

    contrib = claim_state["contrib"]
    amt_kes = float(paid_amount_kes if paid_amount_kes is not None else (contrib.get("amount_kes") or 0.0))
    camp_state = {"target_just_reached": False, "campaign": {}}

    def _update_campaign_tx(camp):
        if not isinstance(camp, dict):
            raise HarambeeValidationError("Campaign record not found.")
        prev_amount = float(camp.get("current_amount") or 0.0)
        target_amount = float(camp.get("target_amount") or 0.0)
        prev_status = str(camp.get("status") or "ACTIVE").upper()

        new_amount = round(prev_amount + amt_kes, 2)
        target_just_reached = (new_amount >= target_amount) and (prev_status != "TARGET_REACHED")
        new_status = "TARGET_REACHED" if (new_amount >= target_amount and prev_status in ("ACTIVE", "TARGET_REACHED")) else prev_status

        updated_milestones = []
        for m in (camp.get("milestones") or []):
            if isinstance(m, dict):
                m_copy = dict(m)
                if new_amount >= float(m_copy.get("amount") or 0):
                    m_copy["reached"] = True
                updated_milestones.append(m_copy)

        subgroup_tag = str(contrib.get("subgroup") or "").strip().lower()
        updated_subgroups = []
        for sg in (camp.get("subgroups") or []):
            if isinstance(sg, dict):
                sg_copy = dict(sg)
                if subgroup_tag and (
                    str(sg_copy.get("slug_suffix") or "").lower() == subgroup_tag
                    or str(sg_copy.get("name") or "").lower() == subgroup_tag
                ):
                    sg_copy["raised_amount"] = round(float(sg_copy.get("raised_amount") or 0.0) + amt_kes, 2)
                updated_subgroups.append(sg_copy)

        pledged_amount = float(camp.get("pledged_amount") or 0.0)
        if contrib.get("is_pledge"):
            pledged_amount = round(max(0.0, pledged_amount - amt_kes), 2)

        updated_camp = dict(camp)
        updated_camp.update({
            "current_amount": new_amount,
            "pledged_amount": pledged_amount,
            "status": new_status,
            "milestones": updated_milestones,
            "subgroups": updated_subgroups,
            "updated_at": now_iso,
        })
        camp_state["target_just_reached"] = target_just_reached
        camp_state["campaign"] = updated_camp
        return updated_camp

    camp_ref.transaction(_update_campaign_tx)

    return {
        "already_completed": False,
        "target_just_reached": camp_state["target_just_reached"],
        "campaign": camp_state["campaign"],
        "contribution": contrib,
    }


def tx_mark_contribution_failed(db_client, slug: str, contrib_id: str, reason: str = "") -> bool:
    contrib_ref = db_client.reference(f"harambee/contributions/{slug}/{contrib_id}")
    state = {"marked": False}

    def _fail_tx(data):
        if not isinstance(data, dict) or data.get("status") == "COMPLETED":
            state["marked"] = False
            return data
        updated = dict(data)
        updated.update({
            "status": "FAILED",
            "failure_reason": str(reason or "Payment cancelled or failed")[:200],
        })
        state["marked"] = True
        return updated

    contrib_ref.transaction(_fail_tx)
    return state["marked"]


def tx_edit_and_reopen_campaign(db_client, slug: str, new_target: float = None, new_deadline=None, creator_token: str = None, is_admin: bool = False) -> dict:
    """
    Rule 3 (Creator Editing & Re-Opening):
    Allows the campaign creator to edit `deadline` (must be strictly in the future)
    and `target_amount` (must be strictly greater than `current_amount`).
    If status was `TARGET_REACHED` or `EXPIRED` and valid edits succeed, sets `status = "ACTIVE"`.
    """
    camp_ref = db_client.reference(f"harambee/campaigns/{slug}")
    now_utc = datetime.now(timezone.utc)

    def _edit_tx(camp):
        if not isinstance(camp, dict):
            raise HarambeeValidationError("Campaign not found.")

        stored_token = str(camp.get("creator_token") or "")
        if not is_admin and (not creator_token or not hmac.compare_digest(stored_token, str(creator_token))):
            raise PermissionError("Invalid creator management token.")

        current_status = str(camp.get("status") or "ACTIVE").upper()
        if current_status == "DISBURSED":
            raise HarambeeValidationError("Cannot reopen or edit a campaign whose funds have already been disbursed.")

        current_amt = float(camp.get("current_amount") or 0.0)
        final_target = float(camp.get("target_amount") or 0.0)
        final_deadline = parse_utc_datetime(camp.get("deadline"))

        if new_target is not None:
            try:
                final_target = float(new_target)
            except (TypeError, ValueError):
                raise HarambeeValidationError("Target amount must be a valid number.")
            if final_target <= current_amt:
                raise HarambeeValidationError(
                    f"New target amount (KES {final_target:,.0f}) must be strictly greater than current raised amount (KES {current_amt:,.0f})."
                )

        if new_deadline is not None:
            final_deadline = parse_utc_datetime(new_deadline)
            if final_deadline <= now_utc:
                raise HarambeeValidationError("New deadline must be strictly in the future.")

        if final_target <= current_amt:
            raise HarambeeValidationError("Target amount must exceed current raised amount to keep campaign active.")
        if final_deadline <= now_utc:
            raise HarambeeValidationError("Deadline must be in the future to reopen campaign.")

        new_status = "ACTIVE" if current_status in ("TARGET_REACHED", "EXPIRED", "ACTIVE") else current_status

        updated = dict(camp)
        updated.update({
            "target_amount": round(final_target, 2),
            "deadline": final_deadline.isoformat(),
            "status": new_status,
            "target_alert_sent": False,
            "deadline_alert_sent": False,
            "updated_at": now_utc.isoformat(),
        })
        return updated

    committed = camp_ref.transaction(_edit_tx)
    committed["deadline_iso"] = committed["deadline"]
    return committed


def tx_approve_guarantor(db_client, slug: str, guarantor_id: str, otp_code: str) -> dict:
    """Verifies guarantor OTP inside an RTDB transaction and marks approved=True."""
    camp_ref = db_client.reference(f"harambee/campaigns/{slug}")
    otp_hashed = _hash_otp(otp_code)
    result_box = {}

    def _approve_tx(camp):
        if not isinstance(camp, dict):
            raise HarambeeValidationError("Campaign not found.")
        guarantors = camp.get("guarantors") or []
        found = False
        new_guarantors = []
        for g in guarantors:
            if not isinstance(g, dict):
                continue
            g_copy = dict(g)
            if g_copy.get("id") == guarantor_id:
                found = True
                if not hmac.compare_digest(str(g_copy.get("otp_hash") or ""), otp_hashed):
                    raise PermissionError("Incorrect guarantor verification OTP.")
                g_copy["approved"] = True
                g_copy["approved_at"] = datetime.now(timezone.utc).isoformat()
            new_guarantors.append(g_copy)

        if not found:
            raise HarambeeValidationError("Guarantor not found on this campaign.")

        updated = dict(camp)
        updated["guarantors"] = new_guarantors
        updated["updated_at"] = datetime.now(timezone.utc).isoformat()
        approved_count = sum(1 for g in new_guarantors if g.get("approved"))
        result_box.update({
            "approved_count": approved_count,
            "total_guarantors": len(new_guarantors),
            "guarantors": new_guarantors,
        })
        return updated

    camp_ref.transaction(_approve_tx)
    return result_box


def tx_commit_disbursement(db_client, slug: str, disb_doc: dict) -> dict | None:
    """Atomically transitions campaign status to DISBURSED and records disbursement entry."""
    camp_ref = db_client.reference(f"harambee/campaigns/{slug}")
    now_iso = datetime.now(timezone.utc).isoformat()
    state = {"already_disbursed": False}

    def _disb_tx(camp):
        if not isinstance(camp, dict):
            raise HarambeeValidationError("Campaign missing during disbursement commit.")
        if str(camp.get("status") or "").upper() == "DISBURSED":
            state["already_disbursed"] = True
            return camp
        state["already_disbursed"] = False
        updated = dict(camp)
        updated.update({
            "status": "DISBURSED",
            "disbursement_id": disb_doc["id"],
            "disbursed_at": now_iso,
            "updated_at": now_iso,
        })
        return updated

    camp_ref.transaction(_disb_tx)
    if state["already_disbursed"]:
        return None
    committed_doc = {**disb_doc, "disbursed_at": now_iso}
    save_disbursement_record(db_client, disb_doc["id"], committed_doc)
    return committed_doc


def serialize_campaign_for_ui(doc_dict: dict, include_secrets: bool = False) -> dict:
    """Prepares a campaign dict safely for Jinja/JSON rendering."""
    c = dict(doc_dict or {})
    now_utc = datetime.now(timezone.utc)
    deadline_dt = parse_utc_datetime(c.get("deadline"))
    remaining_secs = max(0, int((deadline_dt - now_utc).total_seconds()))

    target_amt = float(c.get("target_amount") or 0.0)
    current_amt = float(c.get("current_amount") or 0.0)
    pct = min(100.0, round((current_amt / target_amt) * 100, 1)) if target_amt > 0 else 0.0
    balance_amt = max(0.0, round(target_amt - current_amt, 2))

    c["deadline"] = deadline_dt.isoformat()
    c["deadline_iso"] = deadline_dt.isoformat()
    c["deadline_eat"] = deadline_dt.astimezone(EAT).strftime("%d %b %Y, %I:%M %p EAT")
    c["remaining_seconds"] = remaining_secs
    c["progress_pct"] = pct
    c["balance_amount"] = balance_amt
    c["target_amount"] = target_amt
    c["current_amount"] = current_amt
    c["pledged_amount"] = float(c.get("pledged_amount") or 0.0)

    for ts_key in ("created_at", "updated_at", "disbursed_at"):
        val = c.get(ts_key)
        if val is not None and hasattr(val, "isoformat"):
            c[ts_key] = val.isoformat()

    public_guarantors = []
    for g in (c.get("guarantors") or []):
        if isinstance(g, dict):
            public_guarantors.append({
                "id": g.get("id"),
                "name": g.get("name"),
                "role": g.get("role"),
                "approved": bool(g.get("approved")),
                "approved_at": g.get("approved_at"),
            })
    c["guarantors_public"] = public_guarantors
    c["guarantors_approved_count"] = sum(1 for g in public_guarantors if g["approved"])

    if not include_secrets:
        c.pop("creator_token", None)
        c["guarantors"] = public_guarantors
    return c
