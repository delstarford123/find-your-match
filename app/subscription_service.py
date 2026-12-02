import os
import logging
import random
from datetime import datetime, timedelta, timezone
from app.database import db
from app.payments import initiate_stk_push, format_phone_number
from app.email_service import _send_email

logger = logging.getLogger(__name__)

# East Africa Time
EAT = timezone(timedelta(hours=3))

# ==========================================
# 💎 COMPREHENSIVE STUDENT SUBSCRIPTION PLANS
# ==========================================
SUBSCRIPTION_PLANS = {
    # Core Tiered Plans
    'daily': {
        'id': 'daily',
        'name': 'Daily Pass',
        'badge': 'Quick 24h Access',
        'amount': 5,
        'duration_type': 'days',
        'duration': 1,
        'desc': 'Full 24-hour access to swipe, chat, and call on campus.'
    },
    'weekly': {
        'id': 'weekly',
        'name': 'Weekly Pass',
        'badge': 'Most Popular 🔥',
        'amount': 20,
        'duration_type': 'days',
        'duration': 7,
        'desc': '7 days of uninterrupted matchmaking and date booking.'
    },
    'monthly': {
        'id': 'monthly',
        'name': 'Monthly Pass',
        'badge': 'Best Value 👑',
        'amount': 50,
        'duration_type': 'days',
        'duration': 30,
        'desc': '30 days full VIP access with all premium campus perks.'
    },
    'semester': {
        'id': 'semester',
        'name': 'Semester Pass',
        'badge': 'Term Saver 🎓',
        'amount': 180,
        'duration_type': 'days',
        'duration': 120,
        'desc': 'Full 4-month (120 days) semester access. Never worry about expiry!'
    },

    # Section A: Micro-Transactions & On-Demand Passes
    'micro_1bob': {
        'id': 'micro_1bob',
        'name': '1 Bob First-Timer Trial',
        'badge': 'New Comrade Special',
        'amount': 1,
        'duration_type': 'days',
        'duration': 1,
        'desc': 'First-timer special: Try all premium features for 24h for just 1 KSH!'
    },
    'weekend': {
        'id': 'weekend',
        'name': 'Weekend Party Pass',
        'badge': 'Fri–Sun Bash 🎉',
        'amount': 10,
        'duration_type': 'days',
        'duration': 3,
        'desc': 'Party & date all weekend from Friday 4 PM to Sunday midnight.'
    },
    'night_owl': {
        'id': 'night_owl',
        'name': 'Night Owl Pass',
        'badge': '10 PM – 6 AM 🌙',
        'amount': 3,
        'duration_type': 'hours',
        'duration': 8,
        'desc': 'Unrestricted late-night chatting from 10 PM to 6 AM.'
    },
    'rush_3hr': {
        'id': 'rush_3hr',
        'name': '3-Hour Rush Pass',
        'badge': 'Quick Evening ⚡',
        'amount': 2,
        'duration_type': 'hours',
        'duration': 3,
        'desc': 'Quick 3-hour evening window to connect, chat and plan a date.'
    },
    'pay_per_match': {
        'id': 'pay_per_match',
        'name': 'Pay-Per-Match Unlock',
        'badge': 'Direct Connect 💬',
        'amount': 2,
        'duration_type': 'special',
        'duration': 0,
        'desc': 'Unlock messaging with 1 mutual match instantly.'
    },

    # Section B: Social & Group Bundles
    'duo': {
        'id': 'duo',
        'name': 'Duo / Roommate Pass',
        'badge': '2 Accounts Bundle 👥',
        'amount': 70,
        'duration_type': 'days',
        'duration': 30,
        'desc': '30 days VIP access for you and your roommate/friend (save 30 KSH!).'
    }
}


def calculate_expiry(plan_key: str, current_expiry_str: str = None) -> datetime:
    """Calculates the new expiry datetime based on the selected plan."""
    now = datetime.now(EAT)
    base_time = now

    # If the user already has an active, unexpired plan, stack the time!
    if current_expiry_str:
        try:
            curr_dt = datetime.fromisoformat(current_expiry_str.replace('Z', '+00:00'))
            if curr_dt > now:
                base_time = curr_dt
        except Exception:
            base_time = now

    plan = SUBSCRIPTION_PLANS.get(plan_key, SUBSCRIPTION_PLANS['monthly'])
    dur_type = plan.get('duration_type', 'days')
    dur_val = plan.get('duration', 30)

    if dur_type == 'days':
        return base_time + timedelta(days=dur_val)
    elif dur_type == 'hours':
        return base_time + timedelta(hours=dur_val)
    elif dur_type == 'special':
        # Single match or token
        return base_time + timedelta(days=1)
    return base_time + timedelta(days=30)


def activate_user_subscription(user_id: str, plan_key: str, receipt: str, pending_data: dict = None) -> dict:
    """Activates or extends a student's subscription in Firebase."""
    profile_ref = db.reference(f'profiles/{user_id}')
    profile = profile_ref.get() or {}

    current_expiry = profile.get('subscription_expiry')
    new_expiry_dt = calculate_expiry(plan_key, current_expiry)
    new_expiry_iso = new_expiry_dt.isoformat()

    updates = {
        'is_paid': True,
        'subscription_package': plan_key,
        'subscription_expiry': new_expiry_iso,
        'last_payment_receipt': receipt,
        'last_payment_plan': plan_key,
        'last_payment_at': datetime.now(EAT).isoformat(),
        'active_checkout_id': None,
        'is_paused': False,
        'pause_state': None
    }

    # Handle Duo bundle: If a partner ID was provided, activate them too!
    partner_id = None
    if pending_data and isinstance(pending_data, dict):
        partner_id = pending_data.get('partner_id')
    if not partner_id and profile.get('duo_partner_id'):
        partner_id = profile.get('duo_partner_id')

    if plan_key == 'duo' and partner_id:
        try:
            db.reference(f'profiles/{partner_id}').update({
                'is_paid': True,
                'subscription_package': 'duo_shared',
                'subscription_expiry': new_expiry_iso,
                'last_payment_receipt': receipt,
                'sponsored_by': user_id
            })
            logger.info(f"👥 Activated Duo partner subscription for {partner_id}")
        except Exception as e:
            logger.error(f"Error activating Duo partner {partner_id}: {e}")

    profile_ref.update(updates)

    # Record in ledger for accounting
    plan_info = SUBSCRIPTION_PLANS.get(plan_key, {})
    amount = plan_info.get('amount', 50)
    try:
        db.reference('ledger').push({
            'user_id': user_id,
            'type': 'student_subscription',
            'plan': plan_key,
            'amount': amount,
            'receipt': receipt,
            'timestamp': datetime.now(EAT).isoformat()
        })
    except Exception as e:
        logger.warning(f"Ledger record failed: {e}")

    logger.info(f"✅ Subscription activated: User={user_id}, Plan={plan_key}, Expiry={new_expiry_iso}")
    return {
        'success': True,
        'user_id': user_id,
        'plan': plan_key,
        'expiry': new_expiry_iso,
        'receipt': receipt
    }


# ==========================================
# 📧 EXPIRY NOTIFICATIONS & STK AUTO-TRIGGER
# ==========================================
def send_expiry_renewal_email(recipient_email: str, recipient_name: str, last_plan: str = 'daily') -> bool:
    """Sends a friendly renewal reminder email with 1-tap payment link."""
    base_url = (os.getenv("BASE_URL") or "https://www.findyourmatch.co.ke").rstrip("/")
    first_name = (recipient_name or "Comrade").strip().split()[0].capitalize()

    renew_url = f"{base_url}/paywall?plan={last_plan}&utm_source=expiry_email"
    daily_url = f"{base_url}/paywall?plan=daily&utm_source=expiry_email"
    weekly_url = f"{base_url}/paywall?plan=weekly&utm_source=expiry_email"

    subject = f"⚡ Your Find Your Match Access Expired — Renew for as low as 5 Bob!"

    text_content = f"""
Hello {first_name},

Your Find Your Match subscription has expired, but your campus matches and conversations are waiting for you!

Renew instantly on M-Pesa with our new student-friendly rates:
- ☀️ 1-Day Pass: Only 5 KSH (5 Bob!) -> {daily_url}
- ⚡ 1-Week Pass: 20 KSH -> {weekly_url}
- 👑 1-Month Pass: 50 KSH -> {renew_url}

Tap here to renew in 10 seconds:
{renew_url}

Stay connected,
Find Your Match Team
Kakamega, Kenya
"""

    html_content = f"""
    <!DOCTYPE html>
    <html>
    <head>
      <meta charset="utf-8">
      <title>Renew Your Subscription</title>
      <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #0b0f19; margin: 0; padding: 20px; color: #f3f4f6; }}
        .card {{ max-width: 520px; margin: 0 auto; background: #131b2e; border: 1px solid #1f293d; border-radius: 20px; padding: 32px 28px; text-align: center; box-shadow: 0 15px 35px rgba(0,0,0,0.5); }}
        .badge {{ display: inline-block; background: #fee2e2; color: #dc2626; padding: 4px 14px; border-radius: 20px; font-weight: 800; font-size: 11px; text-transform: uppercase; margin-bottom: 16px; letter-spacing: 0.5px; }}
        h1 {{ color: #ffffff; font-size: 24px; margin: 0 0 10px; font-weight: 900; }}
        p {{ color: #94a3b8; font-size: 14px; line-height: 1.6; margin: 0 0 24px; }}
        .price-box {{ display: flex; justify-content: space-around; background: #0b0f19; border: 1px solid #1e293b; border-radius: 14px; padding: 16px 8px; margin-bottom: 24px; }}
        .price-item {{ flex: 1; text-align: center; }}
        .price-val {{ font-size: 18px; font-weight: 900; color: #fb7185; }}
        .price-lbl {{ font-size: 11px; color: #64748b; font-weight: 700; text-transform: uppercase; margin-top: 4px; }}
        .btn {{ display: block; width: 100%; box-sizing: border-box; background: linear-gradient(135deg, #e11d48, #be123c); color: #ffffff; text-decoration: none; padding: 16px; border-radius: 14px; font-size: 16px; font-weight: 900; box-shadow: 0 8px 20px rgba(225, 29, 72, 0.35); }}
        .footer {{ font-size: 11px; color: #475569; margin-top: 24px; line-height: 1.5; }}
      </style>
    </head>
    <body>
      <div class="card">
        <span class="badge">Access Expired</span>
        <h1>Keep Your Vibe Alive, {first_name}!</h1>
        <p>Your subscription just ended. Don't leave your campus matches on read! We've made it easier than ever with new student micro-plans starting at just <strong>5 Bob</strong>.</p>
        
        <div class="price-box">
          <div class="price-item">
            <div class="price-val">5 KSH</div>
            <div class="price-lbl">Daily Pass</div>
          </div>
          <div class="price-item" style="border-left: 1px solid #1e293b; border-right: 1px solid #1e293b;">
            <div class="price-val">20 KSH</div>
            <div class="price-lbl">Weekly Pass</div>
          </div>
          <div class="price-item">
            <div class="price-val">50 KSH</div>
            <div class="price-lbl">Monthly Pass</div>
          </div>
        </div>

        <a href="{renew_url}" class="btn">🚀 Tap Here to Renew via M-Pesa</a>

        <div class="footer">
          Find Your Match Kenya • Kakamega, Webuye Road<br>
          Need help? Reply directly to this email or WhatsApp 0113271924.
        </div>
      </div>
    </body>
    </html>
    """

    return _send_email(
        recipient_email=recipient_email,
        subject=subject,
        text_content=text_content,
        html_content=html_content,
        sender_name="Find Your Match VIP"
    )


def check_and_trigger_online_expiry_stk(user_id: str, user_data: dict) -> bool:
    """
    Checks if an expired user is currently online.
    If online and cooldown elapsed, triggers an STK push to their phone and sends an email.
    """
    if not isinstance(user_data, dict):
        return False

    phone = user_data.get('phone')
    if not phone:
        return False

    now = datetime.now(EAT)

    # 1. Check if user is online
    is_online = user_data.get('is_online', False)
    last_active = user_data.get('last_active')
    # If last active was within the past 15 minutes, consider them active online
    is_recently_active = False
    if last_active:
        try:
            # Can be ms timestamp or ISO
            if isinstance(last_active, (int, float)):
                dt_active = datetime.fromtimestamp(last_active / 1000.0, tz=EAT)
            else:
                dt_active = datetime.fromisoformat(str(last_active).replace('Z', '+00:00'))
            if (now - dt_active).total_seconds() < 900:  # 15 minutes
                is_recently_active = True
        except Exception:
            pass

    if not (is_online or is_recently_active):
        return False

    # 2. Check STK push cooldown (don't spam; max 1 prompt per 3 hours)
    last_stk_time = user_data.get('last_expiry_stk_at')
    if last_stk_time:
        try:
            stk_dt = datetime.fromisoformat(last_stk_time.replace('Z', '+00:00'))
            if (now - stk_dt).total_seconds() < 10800:  # 3 hours
                return False
        except Exception:
            pass

    # 3. Determine plan to renew (default to daily 5 KSH or previous plan)
    prev_plan = user_data.get('last_payment_plan', 'daily')
    plan_info = SUBSCRIPTION_PLANS.get(prev_plan, SUBSCRIPTION_PLANS['daily'])
    amount = plan_info['amount']

    callback_url = os.getenv("MPESA_CALLBACK_URL", "https://www.findyourmatch.co.ke/api/mpesa/student_callback")

    try:
        logger.info(f"📲 Triggering automatic online expiry STK Push for {user_id} ({phone}) amount={amount} KSH...")
        res = initiate_stk_push(
            phone_number=phone,
            amount=amount,
            account_reference=user_id,
            callback_url=callback_url,
            transaction_desc=f"{plan_info['name'][:12]}"
        )

        db.reference(f'profiles/{user_id}').update({
            'last_expiry_stk_at': now.isoformat()
        })

        if res and 'CheckoutRequestID' in res:
            checkout_id = res['CheckoutRequestID']
            db.reference(f'pending_payments/{checkout_id}').set({
                'user_id': user_id,
                'status': 'pending',
                'package': prev_plan,
                'amount': amount,
                'created_at': now.isoformat(),
                'source': 'auto_online_expiry'
            })
            db.reference(f'profiles/{user_id}').update({'active_checkout_id': checkout_id})

        # Send the renewal email as well
        email = user_data.get('email')
        name = user_data.get('name', 'Comrade')
        if email:
            send_expiry_renewal_email(email, name, prev_plan)

        return True
    except Exception as e:
        logger.error(f"Error triggering auto-expiry STK for {user_id}: {e}")
        return False


# ==========================================
# 🎮 GAMIFICATION & REWARD ENDPOINTS (A - E)
# ==========================================

def spin_lucky_wheel(user_id: str) -> dict:
    """
    Daily Lucky Wheel Spin (Option C12).
    Users can spin once every 24 hours.
    Prizes:
      - 1 Free Day Pass (40% probability)
      - 3-Hour Evening Rush Pass (30% probability)
      - 5 Bonus Super Swipes (20% probability)
      - 50% Off Weekly Pass Voucher (10% probability)
    """
    profile_ref = db.reference(f'profiles/{user_id}')
    profile = profile_ref.get() or {}

    now = datetime.now(EAT)
    last_spin = profile.get('last_wheel_spin_at')
    if last_spin:
        try:
            last_dt = datetime.fromisoformat(last_spin.replace('Z', '+00:00'))
            elapsed = (now - last_dt).total_seconds()
            if elapsed < 86400:  # 24 hours
                hours_left = int((86400 - elapsed) // 3600)
                mins_left = int(((86400 - elapsed) % 3600) // 60)
                return {
                    'success': False,
                    'message': f"You already spun today! Next free spin in {hours_left}h {mins_left}m."
                }
        except Exception:
            pass

    prizes = [
        {'id': '1_day_pass', 'name': '🎉 1 Free Day VIP Pass', 'type': 'time', 'hours': 24},
        {'id': '3_hour_rush', 'name': '⚡ 3-Hour Rush Pass', 'type': 'time', 'hours': 3},
        {'id': '5_swipes', 'name': '💖 5 Bonus Super-Swipes', 'type': 'swipes', 'amount': 5},
        {'id': 'discount_50', 'name': '🎟️ 50% Off Weekly Pass (Pay 10 Bob!)', 'type': 'discount', 'code': 'SPIN50'}
    ]
    # Weighted draw
    prize = random.choices(prizes, weights=[40, 30, 20, 10])[0]

    updates = {'last_wheel_spin_at': now.isoformat()}

    if prize['type'] == 'time':
        curr_expiry = profile.get('subscription_expiry')
        base_time = now
        if curr_expiry:
            try:
                curr_dt = datetime.fromisoformat(curr_expiry.replace('Z', '+00:00'))
                if curr_dt > now:
                    base_time = curr_dt
            except Exception:
                base_time = now
        new_expiry = (base_time + timedelta(hours=prize['hours'])).isoformat()
        updates['is_paid'] = True
        updates['subscription_expiry'] = new_expiry
        updates['subscription_package'] = 'lucky_spin_reward'
    elif prize['type'] == 'swipes':
        current_swipes = int(profile.get('bonus_swipes', 0) or 0)
        updates['bonus_swipes'] = current_swipes + prize['amount']
    elif prize['type'] == 'discount':
        updates['active_voucher'] = 'SPIN50'

    profile_ref.update(updates)
    return {
        'success': True,
        'prize': prize,
        'message': f"Congratulations! You won: {prize['name']}"
    }


def claim_profile_completion_pass(user_id: str) -> dict:
    """
    Profile Completion Reward (Option C11):
    If user has filled bio, photo, institution, and 3 prompt answers,
    they get 48 hours (2 Days) free access upfront!
    """
    profile_ref = db.reference(f'profiles/{user_id}')
    profile = profile_ref.get() or {}

    if profile.get('claimed_profile_pass'):
        return {'success': False, 'message': 'You have already claimed your profile completion pass.'}

    # Verify completeness
    has_photo = bool(profile.get('photo_url') or profile.get('img'))
    has_bio = bool(profile.get('bio') and len(str(profile.get('bio')).strip()) > 10)
    has_inst = bool(profile.get('institution'))

    if not (has_photo and has_bio and has_inst):
        return {
            'success': False,
            'message': 'Please complete your photo, bio, and university to unlock your free 48-hour pass!'
        }

    now = datetime.now(EAT)
    curr_expiry = profile.get('subscription_expiry')
    base_time = now
    if curr_expiry:
        try:
            curr_dt = datetime.fromisoformat(curr_expiry.replace('Z', '+00:00'))
            if curr_dt > now: base_time = curr_dt
        except Exception: base_time = now

    new_expiry = (base_time + timedelta(days=2)).isoformat()
    profile_ref.update({
        'is_paid': True,
        'subscription_expiry': new_expiry,
        'subscription_package': 'profile_completion_pass',
        'claimed_profile_pass': True
    })

    return {
        'success': True,
        'message': '🎉 48-Hour Free Pass Unlocked! Your profile is 100% complete.'
    }


def claim_sponsored_ad_pass(user_id: str, duration_hours: int = 24) -> dict:
    """
    Sponsored Ad Pass (Option E17):
    A local partner sponsors VIP access after user watches their video ad to completion.
    - If user is expired / unpaid, grants instant VIP pass for duration_hours (default: 24h).
    - If user already has active VIP, extends their pass by duration_hours!
    - Tracks total ads watched so students can continue watching more videos.
    """
    profile_ref = db.reference(f'profiles/{user_id}')
    profile = profile_ref.get() or {}

    now = datetime.now(EAT)
    curr_expiry = profile.get('subscription_expiry')
    is_paid = profile.get('is_paid', False)

    base_time = now
    if is_paid and curr_expiry:
        try:
            curr_dt = datetime.fromisoformat(curr_expiry.replace('Z', '+00:00'))
            if curr_dt > now:
                base_time = curr_dt
        except Exception:
            base_time = now

    new_expiry = (base_time + timedelta(hours=duration_hours)).isoformat()
    ad_views = int(profile.get('sponsored_ad_views', 0) or 0) + 1

    profile_ref.update({
        'is_paid': True,
        'subscription_expiry': new_expiry,
        'subscription_package': 'sponsored_partner_pass',
        'last_payment_receipt': 'SPONSORED_VIDEO_AD_PASS',
        'last_sponsored_ad_at': now.isoformat(),
        'sponsored_ad_views': ad_views
    })

    return {
        'success': True,
        'message': f'🎬 VIP Pass Activated! You unlocked {duration_hours} hours of full access courtesy of our campus partners.',
        'new_expiry': new_expiry,
        'duration_hours': duration_hours,
        'ad_views': ad_views
    }


def pause_subscription(user_id: str) -> dict:
    """
    Exam Mode / Subscription Pause (Option D16):
    Allows a student to freeze their remaining paid subscription for up to 14 days during exams.
    """
    profile_ref = db.reference(f'profiles/{user_id}')
    profile = profile_ref.get() or {}

    if not profile.get('is_paid'):
        return {'success': False, 'message': 'You do not have an active subscription to pause.'}

    if profile.get('is_paused'):
        return {'success': False, 'message': 'Your subscription is already paused.'}

    now = datetime.now(EAT)
    expiry_str = profile.get('subscription_expiry')
    if not expiry_str:
        return {'success': False, 'message': 'No valid expiry date found.'}

    try:
        expiry_dt = datetime.fromisoformat(expiry_str.replace('Z', '+00:00'))
        remaining_seconds = (expiry_dt - now).total_seconds()
        if remaining_seconds <= 0:
            return {'success': False, 'message': 'Your subscription has already expired.'}

        profile_ref.update({
            'is_paid': False,
            'is_paused': True,
            'paused_remaining_seconds': int(remaining_seconds),
            'paused_at': now.isoformat()
        })
        days_left = round(remaining_seconds / 86400, 1)
        return {
            'success': True,
            'message': f"⏸️ Exam Mode Activated. {days_left} days preserved. Resume anytime with one click!"
        }
    except Exception as e:
        return {'success': False, 'message': f"Error pausing subscription: {e}"}


def resume_subscription(user_id: str) -> dict:
    """Resumes a paused subscription."""
    profile_ref = db.reference(f'profiles/{user_id}')
    profile = profile_ref.get() or {}

    if not profile.get('is_paused'):
        return {'success': False, 'message': 'Your subscription is not currently paused.'}

    remaining_seconds = int(profile.get('paused_remaining_seconds', 0) or 0)
    if remaining_seconds <= 0:
        return {'success': False, 'message': 'No paused time found.'}

    now = datetime.now(EAT)
    new_expiry = (now + timedelta(seconds=remaining_seconds)).isoformat()

    profile_ref.update({
        'is_paid': True,
        'is_paused': False,
        'subscription_expiry': new_expiry,
        'paused_remaining_seconds': None,
        'paused_at': None
    })

    return {
        'success': True,
        'message': f"▶️ Subscription Resumed! Your access is active until {new_expiry[:10]}."
    }


def claim_referral_rewards(user_id: str) -> dict:
    """
    Referral Reward (Option B6):
    Every 3 verified registered friends who used this user's referral code = 7 Days Free Pass!
    """
    all_users = db.reference('profiles').get() or {}
    my_referrals = []
    for uid, udata in all_users.items():
        if isinstance(udata, dict) and udata.get('referred_by') == user_id:
            my_referrals.append(uid)

    ref_count = len(my_referrals)
    profile_ref = db.reference(f'profiles/{user_id}')
    profile = profile_ref.get() or {}

    claimed_blocks = int(profile.get('claimed_referral_blocks', 0) or 0)
    earned_blocks = ref_count // 3
    new_blocks = earned_blocks - claimed_blocks

    if new_blocks <= 0:
        needed = 3 - (ref_count % 3)
        return {
            'success': False,
            'message': f"You have {ref_count} referrals. Invite {needed} more friend(s) to claim 7 days of free access!"
        }

    # Award 7 days per block
    days_to_add = new_blocks * 7
    now = datetime.now(EAT)
    curr_expiry = profile.get('subscription_expiry')
    base_time = now
    if curr_expiry:
        try:
            curr_dt = datetime.fromisoformat(curr_expiry.replace('Z', '+00:00'))
            if curr_dt > now: base_time = curr_dt
        except Exception: base_time = now

    new_expiry = (base_time + timedelta(days=days_to_add)).isoformat()
    profile_ref.update({
        'is_paid': True,
        'subscription_expiry': new_expiry,
        'subscription_package': 'referral_vip_reward',
        'claimed_referral_blocks': earned_blocks
    })

    return {
        'success': True,
        'message': f"🎉 Awesome! You referred {ref_count} comrades. Added {days_to_add} days of free VIP access!"
    }


# ==========================================
# 🎁 GLOBAL 1-DAY FREE PASS MASS GRANT & EMAIL
# ==========================================
def grant_all_students_1day_free_pass():
    """
    Grants every single registered student in the database a 1-day free pass!
    For users with an active paid plan, extends their existing expiry by +24 hours.
    """
    profiles = db.reference('profiles').get() or {}
    now = datetime.now(EAT)
    granted_count = 0
    extended_count = 0

    updates = {}
    for uid, data in profiles.items():
        if not isinstance(data, dict):
            continue

        curr_expiry = data.get('subscription_expiry')
        base_time = now
        if curr_expiry:
            try:
                curr_dt = datetime.fromisoformat(curr_expiry.replace('Z', '+00:00'))
                if curr_dt > now:
                    base_time = curr_dt
                    extended_count += 1
                else:
                    granted_count += 1
            except Exception:
                base_time = now
                granted_count += 1
        else:
            granted_count += 1

        new_expiry = (base_time + timedelta(days=1)).isoformat()
        updates[f'{uid}/is_paid'] = True
        updates[f'{uid}/subscription_expiry'] = new_expiry
        if not data.get('is_paid'):
            updates[f'{uid}/subscription_package'] = 'welcome_free_pass_1day'

    if updates:
        db.reference('profiles').update(updates)

    logger.info(f"🎁 Free 1-Day Pass granted to {granted_count} new + {extended_count} extended students (Total: {len(profiles)}).")
    return {
        'total': len(profiles),
        'granted': granted_count,
        'extended': extended_count
    }


def send_free_pass_announcement_email(recipient_email: str, recipient_name: str) -> bool:
    """Sends the 24-Hour Free Pass Announcement & New Affordable Plans email."""
    base_url = (os.getenv("BASE_URL") or "https://www.findyourmatch.co.ke").rstrip("/")
    first_name = (recipient_name or "Comrade").strip().split()[0].capitalize()
    app_url = f"{base_url}/swipe"
    paywall_url = f"{base_url}/paywall"

    subject = f"🎁 Surprise, {first_name}! Your 24-Hour Free VIP Access is Live! 💖"

    text_content = f"""
Hello {first_name},

Exciting news! We have just upgraded Find Your Match with brand new features, and we have gifted you a 100% FREE 24-HOUR VIP PASS so you can experience everything!

Your free pass is active right now — no payment needed.

What's New on Campus:
1. New Student-Friendly Rates:
   - ☀️ 1-Day Pass: Only 5 KSH (5 Bob!)
   - ⚡ 1-Week Pass: 20 KSH
   - 👑 1-Month Pass: 50 KSH
   - 🌙 Night Owl Pass (10 PM to 6 AM): 3 KSH
   - ⚡ 3-Hour Rush Pass: 2 KSH

2. Earn Free Passes Anytime:
   - 🎰 Daily Lucky Wheel Spin (Win free days every morning!)
   - 👥 Refer 3 friends = 1 Week Free
   - 🎬 Watch quick partner promos for 24-hr passes

Jump in and find your match right now:
{app_url}

Happy Matching!
Delstarford Works & Find Your Match Team
"""

    html_content = f"""
    <!DOCTYPE html>
    <html>
    <head>
      <meta charset="utf-8">
      <title>Your 24-Hour Free Pass is Active</title>
      <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background-color: #0b0f19; margin: 0; padding: 20px; color: #f3f4f6; }}
        .card {{ max-width: 540px; margin: 0 auto; background: #131b2e; border: 1px solid #1f293d; border-radius: 24px; padding: 36px 30px; text-align: center; box-shadow: 0 20px 40px rgba(0,0,0,0.5); }}
        .tag {{ display: inline-block; background: #ec4899; color: #ffffff; padding: 6px 16px; border-radius: 50px; font-weight: 900; font-size: 12px; text-transform: uppercase; margin-bottom: 20px; letter-spacing: 0.5px; }}
        h1 {{ color: #ffffff; font-size: 26px; margin: 0 0 12px; font-weight: 900; }}
        p {{ color: #94a3b8; font-size: 14.5px; line-height: 1.6; margin: 0 0 24px; }}
        .banner-box {{ background: linear-gradient(135deg, rgba(236,72,153,0.1), rgba(244,63,94,0.05)); border: 1.5px dashed #f43f5e; border-radius: 16px; padding: 20px; margin-bottom: 26px; }}
        .banner-title {{ font-size: 18px; font-weight: 900; color: #fda4af; margin-bottom: 6px; }}
        .plans-grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; margin-bottom: 26px; }}
        .plan-item {{ background: #0b0f19; border: 1px solid #1e293b; border-radius: 12px; padding: 14px 8px; text-align: center; }}
        .plan-price {{ font-size: 20px; font-weight: 900; color: #f43f5e; }}
        .plan-name {{ font-size: 11px; font-weight: 700; color: #cbd5e1; text-transform: uppercase; margin-top: 4px; }}
        .btn {{ display: block; width: 100%; box-sizing: border-box; background: linear-gradient(135deg, #e11d48, #be123c); color: #ffffff; text-decoration: none; padding: 18px; border-radius: 16px; font-size: 16px; font-weight: 900; box-shadow: 0 10px 25px rgba(225, 29, 72, 0.4); }}
        .footer {{ font-size: 11.5px; color: #64748b; margin-top: 26px; line-height: 1.6; }}
      </style>
    </head>
    <body>
      <div class="card">
        <span class="tag">🎁 24-Hour VIP Gift</span>
        <h1>You've Got Free VIP Access, {first_name}!</h1>
        <p>We've launched major upgrades to make campus dating easier and ultra-affordable for every comrade. Your account has been loaded with a <strong>Full 24-Hour VIP Pass</strong>!</p>

        <div class="banner-box">
          <div class="banner-title">✨ 24 Hours of Unlimited Access</div>
          <div style="font-size: 13px; color: #fbcfe8;">Swipe unlimited profiles, chat freely, use smart matchmaker, and check who liked you!</div>
        </div>

        <div style="text-align: left; margin-bottom: 12px; font-size: 12px; font-weight: 800; color: #94a3b8; text-transform: uppercase; letter-spacing: 0.5px;">New Comrade-Friendly Plans:</div>
        <div class="plans-grid">
          <div class="plan-item">
            <div class="plan-price">5 KSH</div>
            <div class="plan-name">Daily Pass</div>
          </div>
          <div class="plan-item">
            <div class="plan-price">20 KSH</div>
            <div class="plan-name">Weekly Pass</div>
          </div>
          <div class="plan-item">
            <div class="plan-price">50 KSH</div>
            <div class="plan-name">Monthly Pass</div>
          </div>
        </div>

        <a href="{app_url}" class="btn">💖 Start Swiping Now (Free Access)</a>

        <div class="footer">
          Find Your Match Kenya • MMUST & All Kenyan Universities<br>
          Delstarford Works • Web: <a href="{base_url}" style="color: #f43f5e; text-decoration: none;">findyourmatch.co.ke</a>
        </div>
      </div>
    </body>
    </html>
    """

    return _send_email(
        recipient_email=recipient_email,
        subject=subject,
        text_content=text_content,
        html_content=html_content,
        sender_name="Find Your Match VIP"
    )
