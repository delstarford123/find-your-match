"""Digital Harambee Flask Blueprint (Kenyan Community Fundraising Module).

Provides guest-first fundraising pages (/harambee, /create, /h/<slug>),
Daraja M-Pesa STK Push checkout & callback auto-lock, Pledge Now Pay Later,
Diaspora multi-currency payments, WhatsApp poster PNG & list generators,
Committee Guarantor OTP verification, Creator Edit/Re-Open, Accountability Wall,
and automated/cron Disbursement endpoints.
"""

from __future__ import annotations

import os
import secrets
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from app.payments import check_payment_status, format_phone_number, initiate_stk_push
from app.services.harambee_db import (
    CAMPAIGN_CATEGORIES,
    CURRENCY_TO_KES,
    HarambeeGatekeeperError,
    HarambeeValidationError,
    convert_to_kes,
    create_campaign_record,
    get_campaign_record,
    get_checkout_index,
    get_contribution_record,
    get_rtdb_client,
    list_campaign_records,
    list_contribution_records,
    mask_mpesa_receipt,
    save_checkout_index,
    serialize_campaign_for_ui,
    tx_approve_guarantor,
    tx_complete_contribution,
    tx_edit_and_reopen_campaign,
    tx_mark_contribution_failed,
    tx_validate_and_create_contribution,
    update_campaign_fields,
    update_contribution_fields,
)
from app.services.harambee_notifications import (
    generate_harambee_poster_png,
    generate_harambee_whatsapp_list,
    send_harambee_contribution_receipt_email,
    send_harambee_creator_welcome_email,
    send_harambee_guarantor_approval_email,
    send_harambee_target_or_deadline_alert_email,
    send_kenyan_sms,
)
from app.services.harambee_payouts import disburse_campaign, run_harambee_scheduled_jobs

harambee_bp = Blueprint("harambee", __name__)


def _is_super_admin() -> bool:
    """Return True if current Flask session belongs to an administrator."""
    return bool(
        session.get("is_admin")
        or session.get("is_super_admin")
        or session.get("role") in ("admin", "super_admin")
    )


def _public_campaign_url(slug: str) -> str:
    """Return absolute external URL for /h/<slug>."""
    base = (os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if base:
        return f"{base}/h/{slug}"
    try:
        return url_for("harambee.campaign_detail", slug=slug, _external=True)
    except RuntimeError:
        return f"https://findyourmatch.ke/h/{slug}"


def _poster_url(slug: str) -> str:
    """Return absolute external URL for /harambee/poster/<slug>.png."""
    base = (os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if base:
        return f"{base}/harambee/poster/{slug}.png"
    try:
        return url_for("harambee.campaign_poster", slug=slug, _external=True)
    except RuntimeError:
        return f"https://findyourmatch.ke/harambee/poster/{slug}.png"


def _mpesa_callback_url() -> str:
    """Return configured Daraja callback URL or derive from PUBLIC_BASE_URL / request."""
    explicit = (os.getenv("HARAMBEE_MPESA_CALLBACK_URL") or "").strip()
    if explicit:
        return explicit
    base = (os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if base:
        return f"{base}/mpesa/callback"
    try:
        return url_for("harambee.mpesa_callback", _external=True)
    except RuntimeError:
        return "https://findyourmatch.ke/mpesa/callback"


def _verify_creator_access(campaign: Dict[str, Any], token_param: Optional[str]) -> bool:
    """Verify either creator token matches or caller is a Super Admin / logged-in owner."""
    if _is_super_admin():
        return True
    expected = (campaign.get("creator_token") or "").strip()
    if token_param and expected and secrets.compare_digest(token_param.strip(), expected):
        return True
    uid = session.get("user_id")
    if uid and campaign.get("creator_id") and str(uid) == str(campaign.get("creator_id")):
        return True
    return False


def _load_contributions(db_client: Any, slug: str, limit: int = 200) -> List[Dict[str, Any]]:
    """Load and format contributions from RTDB for public ledger & WhatsApp list."""
    docs = list_contribution_records(db_client, slug)
    items: List[Dict[str, Any]] = []
    for d in docs:
        status = (d.get("status") or "").upper()
        if status not in ("COMPLETED", "PLEDGED"):
            continue
        ts = d.get("timestamp")
        if hasattr(ts, "timestamp"):
            sort_key = ts.timestamp()
            iso_ts = ts.isoformat()
        elif isinstance(ts, datetime):
            sort_key = ts.timestamp()
            iso_ts = ts.isoformat()
        else:
            iso_ts = str(ts or "")
            try:
                sort_key = datetime.fromisoformat(iso_ts.replace("Z", "+00:00")).timestamp()
            except Exception:
                sort_key = 0.0

        is_anon = bool(d.get("is_anonymous"))
        hide_amt = bool(d.get("hide_amount"))
        raw_name = (d.get("donor_name") or "Well-wisher").strip() or "Well-wisher"
        display_name = "Anonymous Well-wisher" if is_anon else raw_name
        amount_kes = float(d.get("amount_kes") or d.get("amount") or 0.0)
        display_amount = "Hidden" if hide_amt else f"KES {amount_kes:,.0f}"
        receipt = d.get("mpesa_receipt") or ""
        masked = mask_mpesa_receipt(receipt) if receipt else ("PLEDGE" if status == "PLEDGED" else "CARD")

        items.append(
            {
                "id": d.get("id", ""),
                "donor_name": raw_name,
                "display_name": display_name,
                "is_anonymous": is_anon,
                "hide_amount": hide_amt,
                "amount": float(d.get("amount") or amount_kes),
                "currency": d.get("currency") or "KES",
                "amount_kes": amount_kes,
                "display_amount": display_amount,
                "mpesa_receipt_masked": masked,
                "message": d.get("message") or "",
                "subgroup": d.get("subgroup") or "",
                "is_pledge": bool(d.get("is_pledge")),
                "pledge_due_date": str(d.get("pledge_due_date") or ""),
                "pledge_paid": bool(d.get("pledge_paid")),
                "is_recurring": bool(d.get("is_recurring")),
                "recurring_interval": d.get("recurring_interval") or "",
                "status": status,
                "timestamp_iso": iso_ts,
                "_sort_key": sort_key,
            }
        )

    items.sort(key=lambda x: x["_sort_key"], reverse=True)
    for it in items:
        it.pop("_sort_key", None)
    return items[:limit]


def _extract_callback_metadata(item: Dict[str, Any]) -> Dict[str, Any]:
    """Parse Daraja CallbackMetadata Name/Value pairs into a flat dict."""
    out: Dict[str, Any] = {}
    meta = item.get("CallbackMetadata", {}) if isinstance(item, dict) else {}
    for entry in meta.get("Item", []) if isinstance(meta, dict) else []:
        name = entry.get("Name")
        if name:
            out[name] = entry.get("Value")
    return out


# ---------------------------------------------------------------------------
# HTML Page Routes
# ---------------------------------------------------------------------------

@harambee_bp.route("/harambee", methods=["GET"])
def harambee_home():
    """Digital Harambee Hub page with Featured, Emergency Fast-Track & Category filters."""
    db_client = get_rtdb_client()
    category_filter = (request.args.get("category") or "").strip()
    tab_filter = (request.args.get("tab") or "all").strip().lower()
    search_q = (request.args.get("q") or "").strip().lower()

    campaigns: List[Dict[str, Any]] = []
    stats = {"active_count": 0, "total_raised_kes": 0.0, "verified_count": 0, "emergency_count": 0}

    try:
        for raw in list_campaign_records(db_client):
            c = serialize_campaign_for_ui(raw, include_secrets=False)
            stats["total_raised_kes"] += float(c.get("current_amount") or 0.0)
            if c.get("status") == "ACTIVE":
                stats["active_count"] += 1
            if c.get("verification", {}).get("status") == "VERIFIED":
                stats["verified_count"] += 1
            if c.get("is_emergency") and c.get("status") == "ACTIVE":
                stats["emergency_count"] += 1

            if category_filter and c.get("category", "").lower() != category_filter.lower():
                continue
            if tab_filter == "emergency" and not c.get("is_emergency"):
                continue
            if tab_filter == "verified" and c.get("verification", {}).get("status") != "VERIFIED":
                continue
            if tab_filter == "completed" and c.get("status") not in ("TARGET_REACHED", "DISBURSED"):
                continue
            if search_q:
                hay = f"{c.get('title','')} {c.get('story','')} {c.get('category','')}".lower()
                if search_q not in hay:
                    continue
            campaigns.append(c)
    except Exception as exc:
        current_app.logger.warning("Harambee RTDB query fallback: %s", exc)

    # Sort: ACTIVE emergency first, then ACTIVE by urgency/progress, then others
    def _rank(item: Dict[str, Any]) -> Tuple[int, int, float]:
        status_rank = 0 if item.get("status") == "ACTIVE" else 1
        emerg_rank = 0 if item.get("is_emergency") else 1
        return (status_rank, emerg_rank, -float(item.get("current_amount") or 0.0))

    campaigns.sort(key=_rank)

    return render_template(
        "harambee_index.html",
        campaigns=campaigns,
        categories=CAMPAIGN_CATEGORIES,
        active_category=category_filter,
        active_tab=tab_filter,
        search_q=search_q,
        stats=stats,
    )


@harambee_bp.route("/harambee/create", methods=["GET"])
@harambee_bp.route("/create", methods=["GET"])
def create_campaign_page():
    """Render the Start a Harambee creation page."""
    return render_template(
        "harambee_create.html",
        categories=CAMPAIGN_CATEGORIES,
    )


@harambee_bp.route("/h/<slug>", methods=["GET"])
def campaign_detail(slug: str):
    """Guest-first Harambee detail page (/h/<slug>) with live ledger & OpenGraph."""
    db_client = get_rtdb_client()
    raw = get_campaign_record(db_client, slug)
    if not raw:
        abort(404)

    token_param = (request.args.get("token") or "").strip()
    is_creator = _verify_creator_access(raw, token_param)
    is_admin = _is_super_admin()

    campaign = serialize_campaign_for_ui(raw, include_secrets=False)
    contributions = _load_contributions(db_client, slug)
    public_url = _public_campaign_url(slug)
    poster_url = _poster_url(slug)
    whatsapp_list = generate_harambee_whatsapp_list(campaign, contributions, public_url)

    pledges = [c for c in contributions if c.get("status") == "PLEDGED" and not c.get("pledge_paid")]
    pledges_total = sum(float(p.get("amount_kes") or 0.0) for p in pledges)

    return render_template(
        "harambee_detail.html",
        campaign=campaign,
        contributions=contributions,
        pledges=pledges,
        pledges_total=pledges_total,
        whatsapp_list=whatsapp_list,
        public_url=public_url,
        poster_url=poster_url,
        is_creator=is_creator,
        is_admin=is_admin,
        creator_token=token_param if is_creator else "",
        currency_rates=CURRENCY_TO_KES,
    )


@harambee_bp.route("/harambee/poster/<slug>.png", methods=["GET"])
def campaign_poster(slug: str):
    """Dynamically generate downloadable WhatsApp Status poster PNG with QR code."""
    db_client = get_rtdb_client()
    raw = get_campaign_record(db_client, slug)
    if not raw:
        abort(404)
    campaign = serialize_campaign_for_ui(raw, include_secrets=False)
    png_bytes = generate_harambee_poster_png(campaign, _public_campaign_url(slug))
    return Response(
        png_bytes,
        mimetype="image/png",
        headers={
            "Content-Disposition": f'inline; filename="harambee-{slug}.png"',
            "Cache-Control": "public, max-age=120",
        },
    )


# ---------------------------------------------------------------------------
# Campaign Creation & Management APIs
# ---------------------------------------------------------------------------

@harambee_bp.route("/api/harambee/create", methods=["POST"])
def api_create_campaign():
    """Create a new Harambee campaign in Firebase RTDB and notify creator + guarantors."""
    payload = request.get_json(silent=True)
    if payload is None:
        payload = request.form.to_dict()

    if session.get("user_id") and not payload.get("creator_id"):
        payload["creator_id"] = str(session.get("user_id"))

    db_client = get_rtdb_client()
    try:
        campaign = create_campaign_record(db_client, payload)
    except HarambeeValidationError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        current_app.logger.exception("Failed creating harambee campaign: %s", exc)
        return jsonify({"ok": False, "error": "Could not create campaign right now."}), 500

    slug = campaign["slug"]
    creator_token = campaign.get("creator_token", "")
    guarantor_otps = campaign.get("guarantor_otps") or []
    public_url = _public_campaign_url(slug)
    manage_url = f"{public_url}?token={creator_token}"

    # Creator welcome email with private manage token
    creator_email = (campaign.get("creator_email") or "").strip()
    if creator_email:
        try:
            send_harambee_creator_welcome_email(
                creator_email=creator_email,
                creator_name=campaign.get("creator_name") or payload.get("creator_name") or "Organiser",
                campaign=campaign,
            )
        except Exception as exc:
            current_app.logger.warning("Creator welcome email failed: %s", exc)

    # Guarantor OTP approval emails
    for g in guarantor_otps:
        gid = g.get("id")
        otp_code = g.get("otp")
        if g.get("email") and otp_code:
            try:
                send_harambee_guarantor_approval_email(
                    guarantor_email=g["email"],
                    guarantor_name=g.get("name") or "Committee Member",
                    guarantor_role=g.get("role") or "Guarantor",
                    guarantor_id=gid,
                    otp_code=otp_code,
                    campaign=campaign,
                )
            except Exception as exc:
                current_app.logger.warning("Guarantor approval email failed: %s", exc)

    return jsonify(
        {
            "ok": True,
            "slug": slug,
            "public_url": public_url,
            "manage_url": manage_url,
            "creator_token": creator_token,
            "campaign": serialize_campaign_for_ui(campaign, include_secrets=False),
        }
    ), 201


@harambee_bp.route("/api/edit/<slug>", methods=["POST", "PATCH"])
def api_edit_campaign(slug: str):
    """Rule 3: Creator Editing & Re-Opening (/api/edit/<slug>).

    Allows updating target_amount (> current_amount) and deadline (> now).
    Automatically transitions TARGET_REACHED / EXPIRED back to ACTIVE when valid.
    """
    payload = request.get_json(silent=True) or request.form.to_dict()
    db_client = get_rtdb_client()
    raw = get_campaign_record(db_client, slug)
    if not raw:
        return jsonify({"ok": False, "error": "Harambee campaign not found."}), 404

    token = (payload.get("creator_token") or request.headers.get("X-Creator-Token") or "").strip()
    if not _verify_creator_access(raw, token):
        return jsonify({"ok": False, "error": "Unauthorized. Valid creator link token required."}), 403

    try:
        updated = tx_edit_and_reopen_campaign(
            db_client,
            slug,
            new_target=payload.get("target_amount"),
            new_deadline=payload.get("deadline"),
            creator_token=token or None,
            is_admin=_is_super_admin(),
        )
    except (HarambeeValidationError, HarambeeGatekeeperError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        current_app.logger.exception("Error editing campaign %s: %s", slug, exc)
        return jsonify({"ok": False, "error": "Failed to update campaign."}), 500

    return jsonify({"ok": True, "campaign": serialize_campaign_for_ui(updated, include_secrets=False)})


@harambee_bp.route("/api/harambee/<slug>/update", methods=["POST"])
def api_post_campaign_update(slug: str):
    """Append a story update (with optional YouTube/TikTok video appeal URL)."""
    payload = request.get_json(silent=True) or request.form.to_dict()
    db_client = get_rtdb_client()
    raw = get_campaign_record(db_client, slug)
    if not raw:
        return jsonify({"ok": False, "error": "Campaign not found."}), 404
    token = (payload.get("creator_token") or request.headers.get("X-Creator-Token") or "").strip()
    if not _verify_creator_access(raw, token):
        return jsonify({"ok": False, "error": "Unauthorized."}), 403

    title = (payload.get("title") or "").strip()
    body = (payload.get("body") or "").strip()
    video_url = (payload.get("video_url") or "").strip()
    if not title and not body:
        return jsonify({"ok": False, "error": "Update title or message is required."}), 400

    updates = list(raw.get("updates") or [])
    updates.insert(
        0,
        {
            "id": secrets.token_hex(4),
            "title": title or "Campaign Progress Update",
            "body": body,
            "video_url": video_url,
            "created_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    update_campaign_fields(db_client, slug, {"updates": updates[:30]})
    return jsonify({"ok": True, "updates": updates[:30]})


@harambee_bp.route("/api/harambee/<slug>/accountability", methods=["POST"])
def api_post_accountability(slug: str):
    """Post-Harambee Accountability Wall: upload proof-of-payment receipt URL & notes."""
    payload = request.get_json(silent=True) or request.form.to_dict()
    db_client = get_rtdb_client()
    raw = get_campaign_record(db_client, slug)
    if not raw:
        return jsonify({"ok": False, "error": "Campaign not found."}), 404
    token = (payload.get("creator_token") or request.headers.get("X-Creator-Token") or "").strip()
    if not _verify_creator_access(raw, token):
        return jsonify({"ok": False, "error": "Unauthorized."}), 403

    proof_url = (payload.get("proof_receipt_url") or "").strip()
    notes = (payload.get("proof_notes") or payload.get("accountability_notes") or "").strip()
    if not proof_url:
        return jsonify({"ok": False, "error": "Please provide a receipt image/document URL."}), 400

    update_campaign_fields(
        db_client,
        slug,
        {
            "proof_receipt_url": proof_url,
            "proof_notes": notes,
            "accountability_notes": notes,
            "accountability_posted_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    return jsonify({"ok": True, "proof_receipt_url": proof_url, "proof_notes": notes})


@harambee_bp.route("/api/harambee/<slug>/guarantor-approve", methods=["POST"])
def api_approve_guarantor(slug: str):
    """Verify Committee Guarantor approval using the 6-digit OTP sent to their email."""
    payload = request.get_json(silent=True) or request.form.to_dict()
    guarantor_id = (payload.get("guarantor_id") or "").strip()
    otp_code = (payload.get("otp_code") or "").strip()
    if not guarantor_id or not otp_code:
        return jsonify({"ok": False, "error": "Guarantor ID and OTP code are required."}), 400

    db_client = get_rtdb_client()
    try:
        approval_res = tx_approve_guarantor(db_client, slug, guarantor_id, otp_code)
    except PermissionError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 403
    except HarambeeValidationError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        current_app.logger.exception("Guarantor approval error: %s", exc)
        return jsonify({"ok": False, "error": "Could not verify guarantor."}), 500

    return jsonify({"ok": True, **approval_res})


@harambee_bp.route("/api/harambee/<slug>/verify", methods=["POST"])
def api_verify_campaign_docs(slug: str):
    """Super Admin verifies uploaded medical/school/chief documentation for the green badge."""
    if not _is_super_admin():
        return jsonify({"ok": False, "error": "Super Admin access required."}), 403
    payload = request.get_json(silent=True) or {}
    status = (payload.get("status") or "VERIFIED").upper()
    if status not in ("UNVERIFIED", "PENDING", "VERIFIED"):
        return jsonify({"ok": False, "error": "Invalid verification status."}), 400
    db_client = get_rtdb_client()
    raw = get_campaign_record(db_client, slug)
    if not raw:
        return jsonify({"ok": False, "error": "Campaign not found."}), 404
    verif = dict(raw.get("verification") or {})
    verif["status"] = status
    if payload.get("doc_notes"):
        verif["doc_notes"] = str(payload["doc_notes"]).strip()
    verif["reviewed_at"] = datetime.now(timezone.utc).isoformat()
    update_campaign_fields(db_client, slug, {"verification": verif})
    return jsonify({"ok": True, "verification": verif})


# ---------------------------------------------------------------------------
# Contributions: M-Pesa STK Push, Callback, Pledges & Diaspora
# ---------------------------------------------------------------------------

@harambee_bp.route("/api/harambee/<slug>/contribute", methods=["POST"])
def api_contribute_mpesa(slug: str):
    """Rule 1 Gatekeeper + Daraja M-Pesa STK Push initiation."""
    payload = request.get_json(silent=True) or request.form.to_dict()
    db_client = get_rtdb_client()

    raw_phone = (payload.get("donor_phone") or payload.get("phone") or "").strip()
    formatted_phone = format_phone_number(raw_phone)
    if not formatted_phone or len(formatted_phone) < 12 or not formatted_phone.startswith("254"):
        return jsonify({"ok": False, "error": "Enter a valid Kenyan M-Pesa phone number (e.g. 0712345678)."}), 400

    try:
        amount_float = float(payload.get("amount") or 0)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Enter a valid contribution amount in KES."}), 400
    if amount_float < 10:
        return jsonify({"ok": False, "error": "Minimum M-Pesa Harambee contribution is KES 10."}), 400

    contrib_payload = {
        "donor_name": (payload.get("donor_name") or "").strip() or "Well-wisher",
        "is_anonymous": bool(payload.get("is_anonymous")),
        "hide_amount": bool(payload.get("hide_amount")),
        "donor_phone": formatted_phone,
        "donor_email": (payload.get("donor_email") or "").strip(),
        "amount": amount_float,
        "currency": "KES",
        "message": (payload.get("message") or "").strip(),
        "subgroup": (payload.get("subgroup") or "").strip(),
        "is_pledge": False,
        "is_recurring": bool(payload.get("is_recurring")),
        "recurring_interval": (payload.get("recurring_interval") or "").strip(),
    }

    try:
        contrib_doc = tx_validate_and_create_contribution(db_client, slug, contrib_payload)
        contrib_id = contrib_doc["id"]
        campaign_title = contrib_doc.get("campaign_title") or slug
    except (HarambeeGatekeeperError, HarambeeValidationError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        current_app.logger.exception("Gatekeeper error on %s: %s", slug, exc)
        return jsonify({"ok": False, "error": "Unable to validate campaign right now."}), 500

    callback_url = _mpesa_callback_url()
    account_ref = f"HRM-{slug[:10].upper()}"
    stk_res = initiate_stk_push(
        phone_number=formatted_phone,
        amount=int(round(amount_float)),
        account_reference=account_ref,
        callback_url=callback_url,
        transaction_desc="Harambee Support",
    )

    if not isinstance(stk_res, dict) or stk_res.get("error") or not stk_res.get("CheckoutRequestID"):
        tx_mark_contribution_failed(db_client, slug, contrib_id, reason=str((stk_res or {}).get("error") or "STK init failed"))
        err_msg = (stk_res or {}).get("error") or "Could not send M-Pesa prompt. Please try again or use USSD."
        return jsonify({"ok": False, "error": err_msg}), 502

    checkout_id = stk_res["CheckoutRequestID"]
    update_contribution_fields(db_client, slug, contrib_id, {"checkout_request_id": checkout_id})
    save_checkout_index(
        db_client,
        checkout_id,
        {
            "campaign_slug": slug,
            "contrib_id": contrib_id,
            "amount_kes": amount_float,
            "created_at": datetime.now(timezone.utc).isoformat(),
        },
    )

    return jsonify(
        {
            "ok": True,
            "contrib_id": contrib_id,
            "checkout_request_id": checkout_id,
            "customer_message": stk_res.get("CustomerMessage")
            or "M-Pesa PIN prompt sent to your phone. Enter your PIN to complete.",
            "campaign_title": campaign_title,
        }
    )


@harambee_bp.route("/api/harambee/<slug>/payment-status/<contrib_id>", methods=["GET"])
def api_payment_status(slug: str, contrib_id: str):
    """Poll contribution payment status and fall back to Daraja STK Query if callback is delayed."""
    db_client = get_rtdb_client()
    data = get_contribution_record(db_client, slug, contrib_id)
    if not data:
        return jsonify({"ok": False, "error": "Contribution not found."}), 404

    status = (data.get("status") or "PENDING").upper()

    if status == "PENDING" and data.get("checkout_request_id"):
        stk_status = check_payment_status(data["checkout_request_id"])
        st = (stk_status or {}).get("status")
        if st == "PAID":
            receipt = f"STK{data['checkout_request_id'][-7:].upper()}"
            _finalize_completed_contribution(db_client, slug, contrib_id, receipt, float(data.get("amount_kes") or 0.0))
            status = "COMPLETED"
        elif st in ("CANCELED", "FAILED"):
            tx_mark_contribution_failed(db_client, slug, contrib_id, reason=stk_status.get("result_desc") or st)
            status = "FAILED"

    camp_raw = get_campaign_record(db_client, slug)
    camp_data = serialize_campaign_for_ui(camp_raw, include_secrets=False) if camp_raw else {}
    return jsonify(
        {
            "ok": True,
            "status": status,
            "mpesa_receipt_masked": mask_mpesa_receipt(data.get("mpesa_receipt") or ""),
            "campaign": camp_data,
        }
    )


def _finalize_completed_contribution(
    fs: Any,
    slug: str,
    contrib_id: str,
    mpesa_receipt: str,
    paid_amount_kes: Optional[float] = None,
) -> Dict[str, Any]:
    """Run transactional completion + post-commit receipt email, Thank-You SMS & Target Reached alert."""
    result = tx_complete_contribution(
        fs,
        slug=slug,
        contrib_id=contrib_id,
        mpesa_receipt=mpesa_receipt,
        paid_amount_kes=paid_amount_kes,
    )
    if result.get("already_completed"):
        return result

    campaign = result.get("campaign") or {}
    contribution = result.get("contribution") or {}
    public_url = _public_campaign_url(slug)
    manage_url = f"{public_url}?token={campaign.get('creator_token', '')}"

    # 1. Contribution receipt email
    donor_email = (contribution.get("donor_email") or "").strip()
    if donor_email:
        try:
            send_harambee_contribution_receipt_email(
                donor_email=donor_email,
                donor_name=contribution.get("donor_name") or "Well-wisher",
                campaign={**campaign, "public_url": public_url},
                contribution=contribution,
            )
        except Exception as exc:
            current_app.logger.warning("Receipt email failed: %s", exc)

    # 2. Automated Thank-You SMS
    donor_phone = (contribution.get("donor_phone") or "").strip()
    if donor_phone:
        try:
            amt = float(contribution.get("amount_kes") or 0.0)
            msg = (
                f"Asante {contribution.get('donor_name', 'Friend')}! "
                f"Your KES {amt:,.0f} support for '{campaign.get('title', 'Harambee')}' "
                f"(Ref: {mpesa_receipt}) is received. God bless!"
            )
            send_kenyan_sms(donor_phone, msg)
        except Exception as exc:
            current_app.logger.warning("Thank-you SMS failed: %s", exc)

    # 3. Rule 2: Target Reached notification to Creator
    if result.get("target_just_reached") and campaign.get("creator_email"):
        try:
            send_harambee_target_or_deadline_alert_email(
                creator_email=campaign["creator_email"],
                creator_name=campaign.get("creator_name") or "Organiser",
                campaign={**campaign, "public_url": public_url},
                alert_type="target_reached",
                manage_url=manage_url,
            )
        except Exception as exc:
            current_app.logger.warning("Target reached alert failed: %s", exc)

    return result


@harambee_bp.route("/mpesa/callback", methods=["POST"])
def mpesa_callback():
    """Rule 2: Daraja STK Callback handler with transactional Auto-Lock on Target Reached."""
    body = request.get_json(silent=True) or {}
    stk = (body.get("Body") or {}).get("stkCallback") or body.get("stkCallback") or {}
    checkout_id = (stk.get("CheckoutRequestID") or "").strip()
    result_code = stk.get("ResultCode")

    if not checkout_id:
        return jsonify({"ResultCode": 0, "ResultDesc": "Accepted (missing CheckoutRequestID)"}), 200

    db_client = get_rtdb_client()
    idx = get_checkout_index(db_client, checkout_id)
    if not idx:
        return jsonify({"ResultCode": 0, "ResultDesc": "Checkout not registered in Harambee"}), 200

    slug = idx.get("campaign_slug")
    contrib_id = idx.get("contrib_id")
    if not slug or not contrib_id:
        return jsonify({"ResultCode": 0, "ResultDesc": "Invalid index"}), 200

    if str(result_code) == "0":
        meta = _extract_callback_metadata(stk)
        receipt = str(meta.get("MpesaReceiptNumber") or f"MP{checkout_id[-8:].upper()}")
        paid_amt = meta.get("Amount")
        try:
            paid_kes = float(paid_amt) if paid_amt is not None else None
        except (TypeError, ValueError):
            paid_kes = None

        try:
            _finalize_completed_contribution(db_client, slug, contrib_id, receipt, paid_kes)
        except Exception as exc:
            current_app.logger.exception("Error completing Harambee callback %s: %s", checkout_id, exc)
            return jsonify({"ResultCode": 1, "ResultDesc": "Processing error"}), 500
    else:
        tx_mark_contribution_failed(
            db_client,
            slug,
            contrib_id,
            reason=str(stk.get("ResultDesc") or f"ResultCode={result_code}"),
        )

    return jsonify({"ResultCode": 0, "ResultDesc": "Processed successfully"}), 200


@harambee_bp.route("/api/harambee/<slug>/pledge", methods=["POST"])
def api_record_pledge(slug: str):
    """Pledge Now, Pay Later endpoint with due date for automated reminders."""
    payload = request.get_json(silent=True) or request.form.to_dict()
    db_client = get_rtdb_client()

    due_date = (payload.get("pledge_due_date") or "").strip()
    if not due_date:
        return jsonify({"ok": False, "error": "Please select a promise date for your pledge."}), 400
    try:
        amount = float(payload.get("amount") or 0)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Invalid pledge amount."}), 400
    if amount < 50:
        return jsonify({"ok": False, "error": "Minimum Harambee pledge is KES 50."}), 400

    phone = format_phone_number((payload.get("donor_phone") or "").strip())
    if not phone and not (payload.get("donor_email") or "").strip():
        return jsonify({"ok": False, "error": "Provide a phone number or email for pledge reminders."}), 400

    pledge_payload = {
        "donor_name": (payload.get("donor_name") or "").strip() or "Well-wisher",
        "is_anonymous": bool(payload.get("is_anonymous")),
        "hide_amount": bool(payload.get("hide_amount")),
        "donor_phone": phone,
        "donor_email": (payload.get("donor_email") or "").strip(),
        "amount": amount,
        "currency": "KES",
        "message": (payload.get("message") or "").strip(),
        "subgroup": (payload.get("subgroup") or "").strip(),
        "is_pledge": True,
        "pledge_due_date": due_date,
    }

    try:
        contrib_doc = tx_validate_and_create_contribution(db_client, slug, pledge_payload)
        contrib_id = contrib_doc["id"]
    except (HarambeeGatekeeperError, HarambeeValidationError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    return jsonify({"ok": True, "contrib_id": contrib_id, "message": "Pledge recorded on the Harambee list!"})


@harambee_bp.route("/api/harambee/<slug>/diaspora-pay", methods=["POST"])
def api_diaspora_pay(slug: str):
    """Diaspora Card/PayPal contribution in USD/GBP/EUR with live FX conversion to KES."""
    payload = request.get_json(silent=True) or request.form.to_dict()
    db_client = get_rtdb_client()

    currency = (payload.get("currency") or "USD").upper()
    if currency not in CURRENCY_TO_KES:
        return jsonify({"ok": False, "error": f"Unsupported currency: {currency}"}), 400
    try:
        raw_amount = float(payload.get("amount") or 0)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Invalid diaspora amount."}), 400
    if raw_amount <= 0:
        return jsonify({"ok": False, "error": "Amount must be greater than zero."}), 400

    amount_kes = convert_to_kes(raw_amount, currency)
    provider = (payload.get("provider") or "flutterwave").lower()
    simulate_immediate = bool(payload.get("simulate_test_payment")) and not os.getenv("STRIPE_SECRET_KEY") and not os.getenv("FLUTTERWAVE_SECRET_KEY")

    contrib_payload = {
        "donor_name": (payload.get("donor_name") or "").strip() or "Diaspora Well-wisher",
        "is_anonymous": bool(payload.get("is_anonymous")),
        "hide_amount": bool(payload.get("hide_amount")),
        "donor_phone": (payload.get("donor_phone") or "").strip(),
        "donor_email": (payload.get("donor_email") or "").strip(),
        "amount": raw_amount,
        "currency": currency,
        "amount_kes": amount_kes,
        "message": (payload.get("message") or "").strip(),
        "subgroup": (payload.get("subgroup") or "").strip(),
        "is_pledge": False,
        "is_recurring": bool(payload.get("is_recurring")),
        "recurring_interval": (payload.get("recurring_interval") or "").strip(),
    }

    try:
        contrib_doc = tx_validate_and_create_contribution(db_client, slug, contrib_payload)
        contrib_id = contrib_doc["id"]
    except (HarambeeGatekeeperError, HarambeeValidationError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    # Hook for live Flutterwave / Stripe checkout URL creation when API keys are set
    flw_key = (os.getenv("FLUTTERWAVE_SECRET_KEY") or "").strip()
    stripe_key = (os.getenv("STRIPE_SECRET_KEY") or "").strip()

    if provider == "flutterwave" and flw_key:
        tx_ref = f"FLW-{slug[:8].upper()}-{contrib_id[:8]}"
        update_contribution_fields(db_client, slug, contrib_id, {"diaspora_tx_ref": tx_ref, "provider": "flutterwave"})
        return jsonify(
            {
                "ok": True,
                "mode": "gateway_redirect",
                "provider": "flutterwave",
                "tx_ref": tx_ref,
                "amount": raw_amount,
                "currency": currency,
                "amount_kes": amount_kes,
                "contrib_id": contrib_id,
            }
        )

    if provider == "stripe" and stripe_key:
        tx_ref = f"STR-{slug[:8].upper()}-{contrib_id[:8]}"
        update_contribution_fields(db_client, slug, contrib_id, {"diaspora_tx_ref": tx_ref, "provider": "stripe"})
        return jsonify(
            {
                "ok": True,
                "mode": "gateway_redirect",
                "provider": "stripe",
                "tx_ref": tx_ref,
                "amount": raw_amount,
                "currency": currency,
                "amount_kes": amount_kes,
                "contrib_id": contrib_id,
            }
        )

    if simulate_immediate or (os.getenv("FLASK_ENV") != "production" and payload.get("confirm_demo", True)):
        receipt = f"DSP{secrets.token_hex(4).upper()}"
        result = _finalize_completed_contribution(db_client, slug, contrib_id, receipt, amount_kes)
        return jsonify(
            {
                "ok": True,
                "mode": "completed",
                "contrib_id": contrib_id,
                "receipt": receipt,
                "amount_kes": amount_kes,
                "campaign": serialize_campaign_for_ui(result.get("campaign") or {}, include_secrets=False),
            }
        )

    return jsonify(
        {
            "ok": False,
            "error": "Diaspora Card/PayPal gateway keys (STRIPE_SECRET_KEY or FLUTTERWAVE_SECRET_KEY) are not configured.",
        }
    ), 501


@harambee_bp.route("/api/harambee/diaspora-webhook", methods=["POST"])
def api_diaspora_webhook():
    """Webhook receiver for Stripe / Flutterwave card settlements."""
    secret = (os.getenv("DIASPORA_WEBHOOK_SECRET") or "").strip()
    if secret:
        sig = (request.headers.get("verif-hash") or request.headers.get("X-Webhook-Secret") or "").strip()
        if not secrets.compare_digest(sig, secret):
            return jsonify({"ok": False, "error": "Invalid signature"}), 403

    payload = request.get_json(silent=True) or {}
    slug = (payload.get("campaign_slug") or "").strip()
    contrib_id = (payload.get("contrib_id") or "").strip()
    receipt = (payload.get("receipt") or f"DSP{secrets.token_hex(4).upper()}").strip()
    if not slug or not contrib_id:
        return jsonify({"ok": False, "error": "Missing slug or contrib_id"}), 400

    db_client = get_rtdb_client()
    result = _finalize_completed_contribution(db_client, slug, contrib_id, receipt, payload.get("amount_kes"))
    return jsonify({"ok": True, "result": {"status": (result.get("campaign") or {}).get("status")}})


# ---------------------------------------------------------------------------
# Disbursements & Scheduled Jobs
# ---------------------------------------------------------------------------

@harambee_bp.route("/api/harambee/<slug>/disburse", methods=["POST"])
def api_disburse_campaign(slug: str):
    """Super Admin manual trigger for M-Pesa B2B Paybill / B2C payout."""
    if not _is_super_admin():
        return jsonify({"ok": False, "error": "Super Admin authorization required."}), 403
    payload = request.get_json(silent=True) or {}
    db_client = get_rtdb_client()
    try:
        disbursement = disburse_campaign(
            db_client,
            slug=slug,
            force=bool(payload.get("force")),
            allow_without_guarantors=bool(payload.get("allow_without_guarantors")),
        )
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    if not disbursement.get("success"):
        return jsonify({"ok": False, "error": disbursement.get("error") or disbursement.get("status"), **disbursement}), 400
    return jsonify({"ok": True, "disbursement": disbursement})


@harambee_bp.route("/api/harambee/cron/settle", methods=["GET", "POST"])
def api_cron_settle():
    """Rule 4: Protected endpoint for Cloud Scheduler / cron-job.org / APScheduler."""
    expected = (os.getenv("CRON_SECRET_KEY") or "").strip()
    provided = (
        request.headers.get("X-Cron-Secret")
        or request.args.get("key")
        or (request.get_json(silent=True) or {}).get("key")
        or ""
    ).strip()
    if not _is_super_admin():
        if not expected or not secrets.compare_digest(provided, expected):
            return jsonify({"ok": False, "error": "Forbidden: invalid cron key."}), 403

    db_client = get_rtdb_client()
    summary = run_harambee_scheduled_jobs(db_client)
    return jsonify({"ok": True, "summary": summary})
