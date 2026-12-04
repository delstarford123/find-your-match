"""
app/services/harambee_notifications.py
======================================
Email notifications (SMTP / Flask-Mail / SendGrid), automated SMS helper,
Kenyan WhatsApp list formatter, and Pillow + QR Code WhatsApp poster generator
for the Harambee module.
"""

import os
import io
import html
import logging
import smtplib
import ssl
import textwrap
from datetime import datetime, timezone, timedelta
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.utils import formataddr, formatdate, make_msgid

import requests
import qrcode
from PIL import Image, ImageDraw, ImageFont

from app.payments import format_phone_number

logger = logging.getLogger(__name__)
EAT = timezone(timedelta(hours=3))


def get_base_url() -> str:
    return (os.getenv("BASE_URL") or "https://www.findyourmatch.co.ke").rstrip("/")


def dispatch_harambee_email(recipient_email: str, subject: str, text_content: str, html_content: str) -> bool:
    """
    Sends email using MAIL_SERVER, MAIL_PORT, MAIL_USERNAME, MAIL_PASSWORD, and
    MAIL_DEFAULT_SENDER (falling back to app.email_service._send_email or SendGrid if configured).
    """
    if not recipient_email or "@" not in str(recipient_email):
        return False

    sendgrid_key = (os.getenv("SENDGRID_API_KEY") or "").strip()
    default_sender = (
        os.getenv("MAIL_DEFAULT_SENDER")
        or os.getenv("MAIL_USERNAME")
        or "noreply@findyourmatch.co.ke"
    ).strip('"\'')

    # 1. Optional SendGrid HTTP API if explicitly configured
    if sendgrid_key:
        try:
            sg_res = requests.post(
                "https://api.sendgrid.com/v3/mail/send",
                headers={
                    "Authorization": f"Bearer {sendgrid_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "personalizations": [{"to": [{"email": recipient_email}], "subject": subject}],
                    "from": {"email": default_sender, "name": "Harambee Kenya"},
                    "content": [
                        {"type": "text/plain", "value": text_content},
                        {"type": "text/html", "value": html_content},
                    ],
                },
                timeout=15,
            )
            if 200 <= sg_res.status_code < 300:
                logger.info(f"Sent Harambee SendGrid email '{subject}' to {recipient_email}")
                return True
            logger.warning(f"SendGrid returned {sg_res.status_code}: {sg_res.text[:200]}")
        except Exception as sg_err:
            logger.warning(f"SendGrid error: {sg_err}")

    # 2. If MAIL_DEFAULT_SENDER is distinct or using standard SMTP env vars
    smtp_server = (os.getenv("MAIL_SERVER") or "mail.findyourmatch.co.ke").strip('"\'')
    smtp_user = (os.getenv("MAIL_USERNAME") or default_sender).strip('"\'')
    smtp_pass = (os.getenv("MAIL_PASSWORD") or "").strip('"\'')
    try:
        smtp_port = int(str(os.getenv("MAIL_PORT", 465)).strip('"\''))
    except (ValueError, TypeError):
        smtp_port = 465

    if os.getenv("MAIL_DEFAULT_SENDER") and smtp_user and smtp_pass:
        try:
            msg = MIMEMultipart("alternative")
            msg["Subject"] = subject
            msg["From"] = formataddr(("Harambee Kenya", default_sender))
            msg["To"] = recipient_email
            msg["Date"] = formatdate(localtime=True)
            msg["Message-ID"] = make_msgid(domain="findyourmatch.co.ke")
            msg.attach(MIMEText(text_content, "plain", "utf-8"))
            msg.attach(MIMEText(html_content, "html", "utf-8"))

            context = ssl._create_unverified_context()
            if smtp_port == 465:
                with smtplib.SMTP_SSL(smtp_server, smtp_port, context=context, timeout=12) as server:
                    server.login(smtp_user, smtp_pass)
                    server.send_message(msg)
            else:
                with smtplib.SMTP(smtp_server, smtp_port, timeout=12) as server:
                    server.starttls(context=context)
                    server.login(smtp_user, smtp_pass)
                    server.send_message(msg)
            return True
        except Exception as e:
            logger.warning(f"Harambee direct SMTP send fell back: {e}")

    # 3. Delegate to shared app.email_service (includes Firebase queue retry!)
    try:
        from app.email_service import _send_email
        return _send_email(recipient_email, subject, text_content, html_content, sender_name="Harambee Kenya")
    except Exception as e:
        logger.error(f"Failed dispatching Harambee email: {e}")
        return False


def _wrap_email_shell(header_bg: str, badge_text: str, heading: str, body_html: str, cta_url: str = "", cta_label: str = "") -> str:
    base_url = get_base_url()
    cta_block = ""
    if cta_url and cta_label:
        cta_block = f"""
        <div style="text-align:center;margin:26px 0 10px;">
            <a href="{html.escape(cta_url)}" style="display:inline-block;background:{header_bg};color:#ffffff;padding:13px 28px;border-radius:10px;text-decoration:none;font-weight:800;font-size:15px;">
                {html.escape(cta_label)}
            </a>
        </div>"""
    return f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"></head>
<body style="margin:0;padding:20px;background:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;color:#0f172a;">
  <div style="max-width:600px;margin:0 auto;background:#ffffff;border-radius:18px;overflow:hidden;box-shadow:0 10px 30px rgba(15,23,42,0.08);border:1px solid #e2e8f0;">
    <div style="background:{header_bg};padding:26px 24px;text-align:center;color:#ffffff;">
      <div style="display:inline-block;background:rgba(255,255,255,0.18);padding:4px 12px;border-radius:999px;font-size:11px;font-weight:800;letter-spacing:0.6px;margin-bottom:8px;">
        {html.escape(badge_text)}
      </div>
      <h1 style="margin:0;font-size:22px;font-weight:900;">{html.escape(heading)}</h1>
    </div>
    <div style="padding:26px 24px;font-size:15px;line-height:1.6;">
      {body_html}
      {cta_block}
    </div>
    <div style="background:#f8fafc;padding:16px 24px;border-top:1px solid #e2e8f0;text-align:center;font-size:12px;color:#64748b;">
      Digital Harambee Kenya &bull; <a href="{base_url}/harambee" style="color:#0f766e;">harambee portal</a>
    </div>
  </div>
</body>
</html>"""


def send_harambee_creator_welcome_email(creator_email: str, creator_name: str, campaign: dict) -> bool:
    slug = campaign.get("slug", "")
    title = campaign.get("title", "Harambee")
    token = campaign.get("creator_token", "")
    base_url = get_base_url()
    public_url = f"{base_url}/h/{slug}"
    manage_url = f"{base_url}/h/{slug}?token={token}"
    target = float(campaign.get("target_amount") or 0)

    subject = f"Your Harambee '{title}' is Live! (Creator Management Link)"
    text = textwrap.dedent(f"""\
        Hello {creator_name},

        Your Harambee "{title}" is now LIVE with a target of KES {target:,.0f}!
        Share Link (for Donors & WhatsApp): {public_url}
        Private Creator Manage Link (Edit target/deadline, post updates, upload proof): {manage_url}
        USSD Fallback: {campaign.get('ussd_code', '*384*1234#')}

        Keep your Private Creator Link safe — anyone with it can update target/deadline.
    """)
    body = f"""
        <p>Hello <strong>{html.escape(creator_name)}</strong>,</p>
        <p>Your digital Harambee <strong>{html.escape(title)}</strong> (Target: <strong>KES {target:,.0f}</strong>) is now live!</p>
        <div style="background:#f0fdf4;border:1px solid #86efac;border-radius:12px;padding:14px 16px;margin:16px 0;">
          <p style="margin:4px 0;"><strong>Public Share Link:</strong> <a href="{html.escape(public_url)}">{html.escape(public_url)}</a></p>
          <p style="margin:4px 0;"><strong>Private Creator Manage Link:</strong> <a href="{html.escape(manage_url)}">{html.escape(manage_url)}</a></p>
          <p style="margin:4px 0;"><strong>USSD Dial String:</strong> <code>{html.escape(str(campaign.get('ussd_code', '*384*1234#')))}</code></p>
        </div>
        <p style="font-size:13px;color:#475569;">Bookmark your Private Creator Link to edit target/deadline, post story updates, or upload post-Harambee fee receipts.</p>
    """
    html_msg = _wrap_email_shell("linear-gradient(135deg,#047857,#0f172a)", "HARAMBEE LIVE", "Campaign Published!", body, manage_url, "Open Creator Controls")
    return dispatch_harambee_email(creator_email, subject, text, html_msg)


def send_harambee_contribution_receipt_email(donor_email: str, donor_name: str, campaign: dict, contribution: dict) -> bool:
    slug = campaign.get("slug", "")
    title = campaign.get("title", "Harambee")
    base_url = get_base_url()
    public_url = f"{base_url}/h/{slug}"
    amt_kes = float(contribution.get("amount_kes") or 0)
    receipt = contribution.get("mpesa_receipt") or contribution.get("id") or "CONFIRMED"
    subgroup = contribution.get("subgroup") or ""

    subject = f"Thank You! Receipt {receipt} for '{title}'"
    text = textwrap.dedent(f"""\
        Asante sana {donor_name},

        Your contribution of KES {amt_kes:,.2f} to "{title}" has been received!
        Receipt / M-Pesa Code: {receipt}
        {f'Team / Sub-group: {subgroup}' if subgroup else ''}
        Campaign Progress: KES {float(campaign.get('current_amount') or 0):,.0f} of KES {float(campaign.get('target_amount') or 0):,.0f}

        View Live Ledger: {public_url}
    """)
    body = f"""
        <p>Asante sana <strong>{html.escape(donor_name)}</strong>,</p>
        <p>Thank you for standing with <strong>{html.escape(title)}</strong>. Your contribution has been verified and recorded on the live public ledger.</p>
        <div style="background:#f8fafc;border:1px solid #cbd5e1;border-radius:12px;padding:16px;margin:16px 0;">
          <p style="margin:4px 0;"><strong>Amount Contributed:</strong> KES {amt_kes:,.2f}</p>
          <p style="margin:4px 0;"><strong>M-Pesa / Payment Code:</strong> <code>{html.escape(str(receipt))}</code></p>
          {f'<p style="margin:4px 0;"><strong>Committee / Group:</strong> {html.escape(subgroup)}</p>' if subgroup else ''}
          <p style="margin:4px 0;"><strong>Campaign Raised So Far:</strong> KES {float(campaign.get('current_amount') or 0):,.0f} / KES {float(campaign.get('target_amount') or 0):,.0f}</p>
        </div>
    """
    html_msg = _wrap_email_shell("linear-gradient(135deg,#047857,#065f46)", "CONTRIBUTION RECEIPT", "Asante Sana!", body, public_url, "View Live Harambee")
    return dispatch_harambee_email(donor_email, subject, text, html_msg)


def send_harambee_target_or_deadline_alert_email(creator_email: str, creator_name: str, campaign: dict, alert_type: str, manage_url: str = "") -> bool:
    slug = campaign.get("slug", "")
    title = campaign.get("title", "Harambee")
    base_url = get_base_url()
    if not manage_url:
        token = campaign.get("creator_token", "")
        manage_url = f"{base_url}/h/{slug}?token={token}" if token else f"{base_url}/h/{slug}"

    if alert_type == "target_reached":
        subject = f"Target Reached! '{title}' Hit KES {float(campaign.get('target_amount') or 0):,.0f}"
        headline = "Target Amount Reached!"
        summary = "Your Harambee reached 100% of its target and has been automatically locked from further contributions. Need to raise more? You can increase the target or extend the deadline using your Creator link below."
    else:
        subject = f"Deadline Approaching for '{title}'"
        headline = "Harambee Deadline Closing Soon"
        summary = "Your Harambee deadline is closing within 24 hours. Once the deadline passes, automated settlement will disburse collected funds to your verified payout destination unless you extend the deadline."

    text = f"Hello {creator_name},\n\n{summary}\n\nManage / Edit Target or Deadline: {manage_url}\nCurrent Raised: KES {float(campaign.get('current_amount') or 0):,.0f} / KES {float(campaign.get('target_amount') or 0):,.0f}"
    body = f"""
        <p>Hello <strong>{html.escape(creator_name)}</strong>,</p>
        <p>{html.escape(summary)}</p>
        <div style="background:#fffbeb;border:1px solid #fcd34d;border-radius:12px;padding:14px 16px;margin:16px 0;">
          <p style="margin:4px 0;"><strong>Raised:</strong> KES {float(campaign.get('current_amount') or 0):,.0f} / KES {float(campaign.get('target_amount') or 0):,.0f}</p>
          <p style="margin:4px 0;"><strong>Status:</strong> {html.escape(str(campaign.get('status')))}</p>
        </div>
    """
    html_msg = _wrap_email_shell("linear-gradient(135deg,#d97706,#92400e)", "CAMPAIGN ALERT", headline, body, manage_url, "Manage Target / Deadline")
    return dispatch_harambee_email(creator_email, subject, text, html_msg)


def send_harambee_disbursement_confirmation_email(recipients: list, campaign: dict, disbursement: dict) -> int:
    slug = campaign.get("slug", "")
    title = campaign.get("title", "Harambee")
    base_url = get_base_url()
    token = campaign.get("creator_token", "")
    proof_url = f"{base_url}/h/{slug}?token={token}#accountability" if token else f"{base_url}/h/{slug}#accountability"

    amt = float(disbursement.get("amount_disbursed") or 0)
    fee = float(disbursement.get("platform_fee") or 0)
    target_dest = disbursement.get("payout_target") or ""
    ref = disbursement.get("mpesa_b2c_ref") or "PROCESSED"

    subject = f"Disbursement Confirmed: KES {amt:,.0f} for '{title}'"
    text = textwrap.dedent(f"""\
        Harambee Disbursement Notice for "{title}"

        Amount Disbursed: KES {amt:,.2f}
        Platform Fee: KES {fee:,.2f}
        Destination: {target_dest}
        M-Pesa Reference: {ref}

        Accountability Step: Upload the paid fee slip / hospital receipt on the campaign page: {proof_url}
    """)
    body = f"""
        <p>Funds raised for <strong>{html.escape(title)}</strong> have been disbursed.</p>
        <div style="background:#f0fdf4;border:1px solid #86efac;border-radius:12px;padding:16px;margin:16px 0;">
          <p style="margin:4px 0;"><strong>Amount Disbursed:</strong> KES {amt:,.2f}</p>
          <p style="margin:4px 0;"><strong>Platform Fee:</strong> KES {fee:,.2f}</p>
          <p style="margin:4px 0;"><strong>Payout Destination:</strong> {html.escape(str(target_dest))}</p>
          <p style="margin:4px 0;"><strong>M-Pesa B2C/Paybill Ref:</strong> <code>{html.escape(str(ref))}</code></p>
        </div>
        <p><strong>Next Step (Accountability Wall):</strong> Please upload the paid school/hospital receipt photo so donors see the impact.</p>
    """
    html_msg = _wrap_email_shell("linear-gradient(135deg,#0284c7,#0f172a)", "DISBURSEMENT SENT", "Funds Disbursed Successfully", body, proof_url, "Upload Proof Receipt")

    sent = 0
    seen = set()
    for em in recipients:
        clean = str(em or "").strip().lower()
        if clean and "@" in clean and clean not in seen:
            seen.add(clean)
            if dispatch_harambee_email(clean, subject, text, html_msg):
                sent += 1
    return sent


def send_harambee_pledge_reminder_email(donor_email: str, donor_name: str, campaign: dict, pledge: dict) -> bool:
    slug = campaign.get("slug", "")
    title = campaign.get("title", "Harambee")
    base_url = get_base_url()
    pay_url = f"{base_url}/h/{slug}?pledge={pledge.get('id', '')}"
    amt_kes = float(pledge.get("amount_kes") or pledge.get("amount") or 0)
    due = pledge.get("pledge_due_date") or "soon"

    subject = f"Friendly Pledge Reminder: KES {amt_kes:,.0f} for '{title}'"
    text = f"Hello {donor_name},\n\nGentle reminder of your Harambee pledge of KES {amt_kes:,.0f} for \"{title}\" (promised date: {due}).\nPay securely in 1 tap via M-Pesa: {pay_url}"
    body = f"""
        <p>Hello <strong>{html.escape(donor_name)}</strong>,</p>
        <p>This is a gentle reminder of your kind Harambee pledge of <strong>KES {amt_kes:,.0f}</strong> towards <strong>{html.escape(title)}</strong> (promised date: <strong>{html.escape(str(due))}</strong>).</p>
        <p>You can fulfill your pledge instantly with one-tap M-Pesa STK Push using the button below.</p>
    """
    html_msg = _wrap_email_shell("linear-gradient(135deg,#7c3aed,#4c1d95)", "PLEDGE REMINDER", "Complete Your Harambee Pledge", body, pay_url, f"Pay KES {amt_kes:,.0f} via M-Pesa")
    return dispatch_harambee_email(donor_email, subject, text, html_msg)


def send_harambee_guarantor_approval_email(guarantor_email: str, guarantor_name: str, guarantor_role: str, guarantor_id: str, otp_code: str, campaign: dict) -> bool:
    slug = campaign.get("slug", "")
    title = campaign.get("title", "Harambee")
    base_url = get_base_url()
    approve_url = f"{base_url}/h/{slug}?guarantor_id={guarantor_id}#guarantor-approve"

    subject = f"Committee Co-Sign Request: Approve '{title}' (OTP: {otp_code})"
    text = textwrap.dedent(f"""\
        Hello {guarantor_name} ({guarantor_role}),

        You have been listed as a Committee Guarantor for the Harambee "{title}" (Target: KES {float(campaign.get('target_amount') or 0):,.0f}).
        Before funds can be disbursed, guarantors verify authenticity with their OTP.

        Your Guarantor Approval OTP: {otp_code}
        Approve here: {approve_url}
    """)
    body = f"""
        <p>Hello <strong>{html.escape(guarantor_name)}</strong> ({html.escape(guarantor_role)}),</p>
        <p>You were named as a committee guarantor for <strong>{html.escape(title)}</strong>. Co-signer approval is required before funds are released.</p>
        <div style="text-align:center;background:#eff6ff;border:1px solid #93c5fd;border-radius:12px;padding:18px;margin:18px 0;">
          <div style="font-size:12px;color:#1e40af;font-weight:800;margin-bottom:6px;">GUARANTOR VERIFICATION OTP</div>
          <div style="font-size:28px;font-weight:900;letter-spacing:6px;color:#1d4ed8;">{html.escape(str(otp_code))}</div>
        </div>
    """
    html_msg = _wrap_email_shell("linear-gradient(135deg,#1d4ed8,#0f172a)", "GUARANTOR CO-SIGN", "Verify & Approve Harambee", body, approve_url, "Approve with OTP")
    return dispatch_harambee_email(guarantor_email, subject, text, html_msg)


def send_kenyan_sms(phone: str, message: str) -> dict:
    """
    Sends automated Thank-You SMS / Pledge reminder SMS using Twilio (from .env)
    or Africa's Talking if configured; fails gracefully if SMS sender is not active.
    """
    fmt = format_phone_number(phone)
    if not fmt or len(fmt) != 12:
        return {"sent": False, "provider": "none", "reason": "invalid_phone"}

    # 1. Africa's Talking (common in Kenya)
    at_key = (os.getenv("AT_API_KEY") or "").strip()
    at_user = (os.getenv("AT_USERNAME") or "sandbox").strip()
    if at_key:
        try:
            url = "https://api.sandbox.africastalking.com/version1/messaging" if at_user == "sandbox" else "https://api.africastalking.com/version1/messaging"
            res = requests.post(
                url,
                headers={"apiKey": at_key, "Accept": "application/json"},
                data={"username": at_user, "to": f"+{fmt}", "message": message[:160]},
                timeout=10,
            )
            if 200 <= res.status_code < 300:
                return {"sent": True, "provider": "africastalking"}
        except Exception as e:
            logger.warning(f"Africa's Talking SMS error: {e}")

    # 2. Twilio (only if TWILIO_FROM_NUMBER is configured alongside SID/token)
    tw_sid = (os.getenv("TWILIO_ACCOUNT_SID") or os.getenv("AUTH_SID") or "").strip()
    tw_tok = (os.getenv("TWILIO_AUTH_TOKEN") or os.getenv("AUTH_TOKEN") or "").strip()
    tw_from = (os.getenv("TWILIO_FROM_NUMBER") or "").strip()
    if tw_sid and tw_tok and tw_from:
        try:
            from twilio.rest import Client
            client = Client(tw_sid, tw_tok)
            msg = client.messages.create(body=message[:160], from_=tw_from, to=f"+{fmt}")
            return {"sent": True, "provider": "twilio", "sid": msg.sid}
        except Exception as e:
            logger.warning(f"Twilio SMS fallback warning: {e}")

    logger.info(f"📱 SMS log (carrier sender not configured): To=+{fmt} | Msg={message}")
    return {"sent": False, "provider": "log_only", "phone": f"+{fmt}"}


def generate_harambee_whatsapp_list(campaign: dict, contributions: list, public_url: str) -> str:
    """Generates classic Kenyan WhatsApp-ready contribution & balance list."""
    title = str(campaign.get("title") or "Harambee").upper()
    target = float(campaign.get("target_amount") or 0)
    current = float(campaign.get("current_amount") or 0)
    balance = max(0.0, target - current)

    lines = [f"🙏 *HARAMBEE FOR {title}*", ""]
    paid_list = []
    pledged_list = []
    idx = 1

    for c in contributions:
        st = str(c.get("status") or "").upper()
        if st not in ("COMPLETED", "PLEDGED"):
            continue
        name = "Anonymous" if c.get("is_anonymous") else (c.get("donor_name") or "Well-wisher")
        if c.get("hide_amount"):
            amt_txt = "Amount Hidden"
        else:
            amt_txt = f"KES {float(c.get('amount_kes') or 0):,.0f}"

        if st == "COMPLETED":
            paid_list.append(float(c.get("amount_kes") or 0))
            lines.append(f"{idx}. {name} - {amt_txt} [Paid ✅]")
        else:
            pledged_list.append(float(c.get("amount_kes") or 0))
            due = c.get("pledge_due_date") or "TBD"
            lines.append(f"{idx}. {name} - {amt_txt} [Pledged 🤝 - {due}]")
        idx += 1

    if idx == 1:
        lines.append("Be the first to contribute and lead the blessings!")

    payout = campaign.get("payout_method") or {}
    lines.append("")
    lines.append("━━━━━━━━━━━━━━━")
    lines.append(f"✅ Raised: *KES {current:,.0f}* | 🤝 Pledged: *KES {sum(pledged_list):,.0f}*")
    lines.append(f"🎯 Target: *KES {target:,.0f}* | ⚖️ Balance: *KES {balance:,.0f}*")
    if payout.get("type") == "paybill":
        lines.append(f"🏦 Direct Paybill: *{payout.get('phone_or_paybill')}* | Acc: *{payout.get('account_reference')}*")
    lines.append(f"📲 M-Pesa One-Tap & USSD ({campaign.get('ussd_code', '*384*1234#')}):")
    lines.append(public_url)
    return "\n".join(lines)


def _load_font(size: int, bold: bool = False):
    candidates = [
        "C:/Windows/Fonts/arialbd.ttf" if bold else "C:/Windows/Fonts/arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                pass
    return ImageFont.load_default()


def generate_harambee_poster_png(campaign: dict, public_url: str) -> bytes:
    """
    Dynamically generates a shareable 1080x1350 WhatsApp Status PNG flyer using Pillow + qrcode,
    displaying campaign title, category, progress bar, beneficiary photo/avatar, M-Pesa/USSD info, and QR code.
    """
    W, H = 1080, 1350
    img = Image.new("RGB", (W, H), "#064E3B")
    draw = ImageDraw.Draw(img)

    # Background accents (Kenyan flag palette: green, crimson, gold, dark slate)
    draw.rectangle([0, 0, W, 210], fill="#022C22")
    draw.rectangle([0, 210, W, 224], fill="#DC2626")
    draw.rectangle([0, 224, W, 236], fill="#F59E0B")
    draw.rounded_rectangle([54, 270, W - 54, H - 54], radius=36, fill="#FFFFFF")

    f_badge = _load_font(28, bold=True)
    f_title = _load_font(46, bold=True)
    f_big = _load_font(54, bold=True)
    f_med = _load_font(32, bold=True)
    f_body = _load_font(26, bold=False)
    f_small = _load_font(22, bold=False)

    cat = str(campaign.get("category") or "Harambee").upper()
    verif = ((campaign.get("verification") or {}).get("status") or "UNVERIFIED").upper()
    draw.text((64, 58), f"HARAMBEE KENYA  •  {cat}", fill="#34D399", font=f_badge)
    draw.text((64, 108), "DIGITAL COMMUNITY FUNDRAISING", fill="#FFFFFF", font=_load_font(42, bold=True))

    if verif == "VERIFIED":
        draw.rounded_rectangle([W - 330, 50, W - 54, 104], radius=24, fill="#10B981")
        draw.text((W - 306, 62), "✓ VERIFIED CAUSE", fill="#FFFFFF", font=_load_font(24, bold=True))

    # Optional beneficiary circular photo / monogram
    photo_loaded = None
    photo_url = str(campaign.get("beneficiary_photo_url") or "")
    if photo_url.startswith("http"):
        try:
            r = requests.get(photo_url, timeout=4)
            if r.status_code == 200 and r.content:
                photo_loaded = Image.open(io.BytesIO(r.content)).convert("RGB").resize((170, 170))
        except Exception:
            photo_loaded = None

    if photo_loaded:
        mask = Image.new("L", (170, 170), 0)
        ImageDraw.Draw(mask).ellipse([0, 0, 170, 170], fill=255)
        img.paste(photo_loaded, (96, 305), mask)
    else:
        draw.ellipse([96, 305, 266, 475], fill="#ECFDF5", outline="#10B981", width=6)
        initials = "".join(w[0].upper() for w in str(campaign.get("title") or "H").split()[:2]) or "H"
        draw.text((146, 355), initials, fill="#047857", font=_load_font(62, bold=True))

    # Wrapped title next to avatar
    wrapped_title = textwrap.wrap(str(campaign.get("title") or "Community Harambee"), width=24)[:3]
    y_t = 315
    for line in wrapped_title:
        draw.text((295, y_t), line, fill="#0F172A", font=f_title)
        y_t += 56

    # Story excerpt
    y_s = 505
    story_lines = textwrap.wrap(str(campaign.get("story") or ""), width=54)[:3]
    for line in story_lines:
        draw.text((96, y_s), line, fill="#475569", font=f_body)
        y_s += 36

    # Progress bar & amounts
    current = float(campaign.get("current_amount") or 0)
    target = float(campaign.get("target_amount") or 1)
    pct = min(1.0, max(0.0, current / target))
    draw.rounded_rectangle([96, 650, W - 96, 815], radius=24, fill="#F0FDF4", outline="#BBF7D0", width=3)
    draw.text((130, 674), f"RAISED: KES {current:,.0f}", fill="#047857", font=f_big)
    draw.text((130, 742), f"Target: KES {target:,.0f}   ({pct*100:.1f}% Complete)", fill="#334155", font=f_med)

    bar_x0, bar_y0, bar_x1, bar_y1 = 96, 845, W - 96, 882
    draw.rounded_rectangle([bar_x0, bar_y0, bar_x1, bar_y1], radius=18, fill="#E2E8F0")
    fill_x1 = max(bar_x0 + 36, int(bar_x0 + (bar_x1 - bar_x0) * pct)) if pct > 0 else bar_x0
    if pct > 0:
        draw.rounded_rectangle([bar_x0, bar_y0, fill_x1, bar_y1], radius=18, fill="#10B981")

    # QR Code + Payment Box
    qr = qrcode.QRCode(version=2, box_size=8, border=2)
    qr.add_data(public_url)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="#0F172A", back_color="#FFFFFF").convert("RGB").resize((260, 260))
    img.paste(qr_img, (96, 930))

    payout = campaign.get("payout_method") or {}
    px = 390
    draw.text((px, 935), "HOW TO SUPPORT (MPESA / CARD):", fill="#B91C1C", font=f_med)
    draw.text((px, 988), "1. Scan QR Code or visit link below", fill="#1E293B", font=f_body)
    draw.text((px, 1028), "2. One-Tap M-Pesa STK Push (No charges)", fill="#1E293B", font=f_body)
    if payout.get("type") == "paybill":
        draw.text((px, 1072), f"Direct Paybill: {payout.get('phone_or_paybill')} | Acc: {payout.get('account_reference')}", fill="#047857", font=f_body)
    else:
        draw.text((px, 1072), f"Payout Verified: {payout.get('type', 'mpesa').upper()}", fill="#047857", font=f_body)
    draw.text((px, 1116), f"USSD Offline: {campaign.get('ussd_code', '*384*1234#')}", fill="#334155", font=f_med)
    draw.text((px, 1166), f"Deadline: {campaign.get('deadline_eat', '')}", fill="#64748B", font=f_small)

    draw.text((96, 1228), public_url[:78], fill="#0284C7", font=f_small)

    out = io.BytesIO()
    img.save(out, format="PNG")
    out.seek(0)
    return out.getvalue()
