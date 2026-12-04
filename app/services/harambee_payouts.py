"""
app/services/harambee_payouts.py
================================
Automated M-Pesa B2C / Paybill / Till settlement, pledge reminder sweeps,
deadline closing alerts, and APScheduler integration for the Harambee module.

---------------------------------------------------------------------------
KENYAN REGULATORY & LEGAL COMPLIANCE NOTES (FOR PRODUCTION DEPLOYMENT):
1. Public Collections Act (Cap 106, Laws of Kenya):
   Public fundraising appeals open to the general public may require a
   Public Collection Licence / permit from the County Commissioner / Chief
   or relevant authority unless specifically exempted (e.g., private family/
   church/institutional welfare collections). Platform terms & creator KYC
   verification require organizers to upload supporting permits/letters.
2. Data Protection Act (2019, Kenya - ODPC):
   - Minimal PII storage with explicit donor consent & Anonymous/Hidden-Amount
     options on every contribution.
   - Public M-Pesa receipts are strictly masked (e.g., SJK89***2L).
   - Private creator/donor emails & phones are stripped from public payloads.
3. National Payment System Act / CBK Compliance:
   All mobile money collection (STK Push) and settlement (B2C / Paybill B2B)
   MUST execute exclusively through licensed Payment Service Providers (PSPs)
   or CBK-licensed aggregators / Safaricom Daraja APIs (or licensed card/
   diaspora aggregators like Flutterwave / Stripe / Pesapal) rather than
   holding unregulated pooled balances.
---------------------------------------------------------------------------
"""

import os
import secrets
import logging
from datetime import datetime, timedelta, timezone

from app.payments import initiate_b2c_payout, initiate_b2b_payout, format_phone_number
from app.services.harambee_db import (
    get_rtdb_client,
    get_campaign_record,
    list_campaign_records,
    list_contribution_records,
    update_campaign_fields,
    update_contribution_fields,
    tx_commit_disbursement,
    parse_utc_datetime,
    HarambeeValidationError,
)
from app.services.harambee_notifications import (
    send_harambee_disbursement_confirmation_email,
    send_harambee_target_or_deadline_alert_email,
    send_harambee_pledge_reminder_email,
    send_kenyan_sms,
)

logger = logging.getLogger(__name__)
EAT = timezone(timedelta(hours=3))

PLATFORM_FEE_PCT = float(os.getenv("HARAMBEE_PLATFORM_FEE_PCT", "0.0"))

_scheduler_started = False


def disburse_campaign(db_client, slug: str, force: bool = False, allow_without_guarantors: bool = False) -> dict:
    """
    Executes M-Pesa B2C / B2B Paybill / Till disbursement for an eligible campaign,
    records a disbursement under `harambee/disbursements/`, sets `status = "DISBURSED"`,
    and emails confirmation to the creator and committee guarantors.
    """
    camp = get_campaign_record(db_client, slug)
    if not camp:
        raise HarambeeValidationError(f"Campaign '{slug}' not found.")

    status = str(camp.get("status") or "").upper()
    if status == "DISBURSED":
        return {"success": False, "slug": slug, "status": "ALREADY_DISBURSED"}

    now_utc = datetime.now(timezone.utc)
    deadline_dt = parse_utc_datetime(camp.get("deadline"))
    if not force and now_utc < deadline_dt and status != "TARGET_REACHED":
        return {"success": False, "slug": slug, "status": "DEADLINE_NOT_REACHED"}

    current_amt = float(camp.get("current_amount") or 0.0)
    if current_amt <= 0:
        update_campaign_fields(db_client, slug, {"status": "EXPIRED"})
        return {"success": True, "slug": slug, "status": "EXPIRED_ZERO_BALANCE", "amount_disbursed": 0.0}

    guarantors = camp.get("guarantors") or []
    required_approvals = min(2, len(guarantors))
    approved_count = sum(1 for g in guarantors if isinstance(g, dict) and g.get("approved"))
    if not allow_without_guarantors and required_approvals > 0 and approved_count < required_approvals:
        return {
            "success": False,
            "slug": slug,
            "status": "AWAITING_GUARANTORS",
            "approved": approved_count,
            "required": required_approvals,
        }

    platform_fee = round(current_amt * (PLATFORM_FEE_PCT / 100.0), 2)
    net_amount = round(max(0.0, current_amt - platform_fee), 2)
    if net_amount < 10:
        return {"success": False, "slug": slug, "status": "BELOW_MPESA_MINIMUM", "amount": net_amount}

    payout_method = camp.get("payout_method") or {}
    p_type = str(payout_method.get("type") or "mpesa_phone").lower()
    dest = str(payout_method.get("phone_or_paybill") or "").strip()
    acc_ref = str(payout_method.get("account_reference") or slug[:12]).strip()

    if p_type == "paybill":
        payout_res = initiate_b2b_payout(
            receiver_shortcode=dest,
            amount=net_amount,
            command_id="BusinessPayBill",
            remarks=f"Harambee {slug[:10]}",
            account_reference=acc_ref,
        )
        payout_label = f"Paybill {dest} (Acc: {acc_ref})"
    elif p_type == "till":
        payout_res = initiate_b2b_payout(
            receiver_shortcode=dest,
            amount=net_amount,
            command_id="BusinessBuyGoods",
            remarks=f"Harambee {slug[:10]}",
            account_reference=slug[:12],
        )
        payout_label = f"Till {dest}"
    else:
        fmt_phone = format_phone_number(dest)
        payout_res = initiate_b2c_payout(
            phone_number=fmt_phone or dest,
            amount=net_amount,
            command_id="BusinessPayment",
            remarks=f"Harambee {slug[:10]}",
            occasion="HarambeePayout",
        )
        payout_label = f"M-Pesa {fmt_phone or dest}"

    if not payout_res.get("success"):
        return {
            "success": False,
            "slug": slug,
            "status": "MPESA_GATEWAY_ERROR",
            "error": payout_res.get("error", "Payout initiation failed"),
        }

    b2c_ref = payout_res.get("ConversationID") or payout_res.get("OriginatorConversationID") or f"HRM_{secrets.token_hex(5).upper()}"
    disb_id = f"disb_{slug}_{secrets.token_hex(4)}"

    disb_doc = {
        "id": disb_id,
        "campaign_slug": slug,
        "campaign_title": camp.get("title", ""),
        "gross_amount": round(current_amt, 2),
        "amount_disbursed": net_amount,
        "platform_fee": platform_fee,
        "payout_type": p_type,
        "payout_target": payout_label,
        "mpesa_b2c_ref": b2c_ref,
    }

    committed = tx_commit_disbursement(db_client, slug, disb_doc)
    if committed is None:
        return {"success": False, "slug": slug, "status": "ALREADY_DISBURSED"}

    recipients = [camp.get("creator_email")]
    for g in guarantors:
        if isinstance(g, dict) and g.get("email"):
            recipients.append(g.get("email"))
    try:
        send_harambee_disbursement_confirmation_email(recipients, camp, committed)
    except Exception as e:
        logger.warning(f"Disbursement email error for {slug}: {e}")

    return {
        "success": True,
        "slug": slug,
        "status": "DISBURSED",
        "disbursement_id": disb_id,
        "amount_disbursed": net_amount,
        "platform_fee": platform_fee,
        "mpesa_b2c_ref": b2c_ref,
        "payout_target": payout_label,
    }


def run_harambee_scheduled_jobs(db_client=None) -> dict:
    """
    Runs periodic Harambee checks against Firebase RTDB:
      1. Deadline & Target Payout settlement when current_timestamp >= deadline
         and status in ["ACTIVE", "TARGET_REACHED"].
      2. Deadline Closing Alert (< 24h left) to creators.
      3. Automated Pledge Reminder Emails + SMS before/on pledge_due_date.
    """
    db_client = db_client or get_rtdb_client()
    now_utc = datetime.now(timezone.utc)

    summary = {
        "checked_campaigns": 0,
        "disbursed": [],
        "expired_zero": [],
        "awaiting_guarantors": [],
        "deadline_alerts_sent": 0,
        "pledge_reminders_sent": 0,
        "errors": [],
    }

    for camp in list_campaign_records(db_client):
        status_val = str(camp.get("status") or "").upper()
        if status_val not in ("ACTIVE", "TARGET_REACHED"):
            continue
        summary["checked_campaigns"] += 1
        slug = camp["slug"]
        deadline_dt = parse_utc_datetime(camp.get("deadline"))

        try:
            # 1. Past deadline -> trigger automated settlement
            if now_utc >= deadline_dt:
                res = disburse_campaign(db_client, slug, force=False)
                st = res.get("status")
                if st == "DISBURSED":
                    summary["disbursed"].append(res)
                elif st == "EXPIRED_ZERO_BALANCE":
                    summary["expired_zero"].append(slug)
                elif st == "AWAITING_GUARANTORS":
                    summary["awaiting_guarantors"].append(slug)
            # 2. Deadline closing within 24h -> notify creator once
            elif status_val == "ACTIVE" and (deadline_dt - now_utc) <= timedelta(hours=24) and not camp.get("deadline_alert_sent"):
                if camp.get("creator_email"):
                    send_harambee_target_or_deadline_alert_email(
                        camp["creator_email"],
                        camp.get("creator_name", "Organizer"),
                        camp,
                        alert_type="deadline_closing",
                    )
                    update_campaign_fields(db_client, slug, {"deadline_alert_sent": True})
                    summary["deadline_alerts_sent"] += 1

            # 3. Pledge reminders for active/reached campaigns
            for pledge in list_contribution_records(db_client, slug):
                if str(pledge.get("status") or "").upper() != "PLEDGED":
                    continue
                if pledge.get("pledge_paid") or pledge.get("pledge_reminder_sent"):
                    continue
                due_str = pledge.get("pledge_due_date")
                if not due_str:
                    continue
                try:
                    due_dt = parse_utc_datetime(due_str)
                except Exception:
                    continue
                if (due_dt - now_utc) <= timedelta(hours=24):
                    reminded = False
                    if pledge.get("donor_email"):
                        reminded = send_harambee_pledge_reminder_email(
                            pledge["donor_email"],
                            pledge.get("donor_name", "Friend"),
                            camp,
                            pledge,
                        )
                    if pledge.get("donor_phone"):
                        sms_txt = (
                            f"Hi {pledge.get('donor_name', 'Friend')}, friendly reminder of your KES "
                            f"{float(pledge.get('amount_kes') or 0):,.0f} Harambee pledge for {camp.get('title', 'Harambee')[:30]}. "
                            f"Due: {str(due_str)[:10]}."
                        )
                        send_kenyan_sms(pledge["donor_phone"], sms_txt)
                        reminded = True
                    if reminded:
                        update_contribution_fields(db_client, slug, pledge["id"], {"pledge_reminder_sent": True})
                        summary["pledge_reminders_sent"] += 1
        except Exception as err:
            logger.error(f"Scheduled Harambee check error on {slug}: {err}")
            summary["errors"].append(f"{slug}: {err}")

    return summary


def init_harambee_scheduler(app=None):
    """
    Optionally starts an APScheduler BackgroundScheduler when ENABLE_HARAMBEE_SCHEDULER=true.
    Under shared Passenger/multi-worker WSGI, prefer calling /api/harambee/cron/settle via Cloud Scheduler / cPanel Cron.
    """
    global _scheduler_started
    if _scheduler_started:
        return None
    if os.getenv("ENABLE_HARAMBEE_SCHEDULER", "false").strip().lower() not in ("true", "1", "yes"):
        return None

    try:
        from apscheduler.schedulers.background import BackgroundScheduler
        scheduler = BackgroundScheduler(timezone=EAT)
        scheduler.add_job(
            func=run_harambee_scheduled_jobs,
            trigger="interval",
            minutes=15,
            id="harambee_settlement_and_reminders",
            replace_existing=True,
        )
        scheduler.start()
        _scheduler_started = True
        logger.info("⏰ Harambee APScheduler started (15-min interval).")
        return scheduler
    except Exception as e:
        logger.warning(f"Could not start Harambee APScheduler: {e}")
        return None
