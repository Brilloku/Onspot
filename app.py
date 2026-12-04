from database import get_db
# pyrefly: ignore [missing-import]
from flask import Flask, render_template, request, session, redirect, url_for, flash, jsonify, Response
import os
import uuid
import secrets
import requests
import time
from datetime import datetime, timedelta
import logging
from functools import wraps
from config import Config
import database
import finoq
import sms
from database import VoucherError

import hmac
import hashlib
import json
import threading
import collections
import re, urllib.parse, html
from werkzeug.security import generate_password_hash, check_password_hash
import psycopg2.extras


app = Flask(__name__)
app.config.from_object(Config)
app.secret_key = Config.SECRET_KEY
# Persist reseller / admin sessions for 7 days (instead of browser-session lifetime)
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=7)
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
if os.environ.get('FLASK_DEBUG', '').lower() not in ('1', 'true', 'yes', 'on') and os.environ.get('SESSION_COOKIE_SECURE', '').lower() not in ('0', 'false', 'no'):
    app.config['SESSION_COOKIE_SECURE'] = True

# Setup logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Initialize DB
with app.app_context():
    database.init_db()

# --- In-memory rate limiter (sliding window) ---
_rl_lock = threading.Lock()
_rl_store = collections.defaultdict(list)

def _rate_limited(key, max_calls=5, window_secs=60):
    """Return True if the key has exceeded max_calls in the last window_secs."""
    now = time.time()
    with _rl_lock:
        _rl_store[key] = [t for t in _rl_store[key] if now - t < window_secs]
        if len(_rl_store[key]) >= max_calls:
            return True
        _rl_store[key].append(now)
    return False

# --- CSRF protection (per-session token, constant-time compare) ---
def _csrf_token():
    token = session.get('_csrf_token')
    if not token:
        token = secrets.token_hex(32)
        session['_csrf_token'] = token
    return token

def _csrf_required():
    token = session.get('_csrf_token')
    submitted = request.form.get('_csrf_token') or request.headers.get('X-CSRF-Token', '')
    return bool(token) and hmac.compare_digest(token, str(submitted))

app.jinja_env.globals['csrf_token'] = _csrf_token

_EXPLICIT_CSRF_ROUTES = frozenset({
    '/admin/login',
    '/reseller/login',
    '/reseller/signup',
    '/reseller/onboarding',
    '/reseller/portal',
})

@app.before_request
def _enforce_csrf_on_admin_and_reseller():
    if request.method not in ('POST', 'PUT', 'PATCH', 'DELETE'):
        return None
    if not (request.path.startswith('/admin/') or request.path.startswith('/reseller/')):
        return None
    if request.path in _EXPLICIT_CSRF_ROUTES:
        return None
    if _csrf_required():
        return None
    if (
        request.is_json
        or request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        or request.headers.get('X-CSRF-Token') is not None
        or 'application/json' in (request.headers.get('Accept') or '')
    ):
        return jsonify({'error': 'Session expired. Please refresh and try again.'}), 400
    flash('Your session expired. Please try again.', 'error')
    return redirect(request.referrer or url_for('admin_login' if request.path.startswith('/admin') else 'reseller_login'))

_MAC_RE = re.compile(r'^([0-9A-Fa-f]{2}[:\-]){5}[0-9A-Fa-f]{2}$')
_HEX_COLOR_RE = re.compile(r'^#[0-9A-Fa-f]{6}$')

def _portal_color_or_default(value):
    return value if isinstance(value, str) and _HEX_COLOR_RE.fullmatch(value) else '#1D9E75'

def _valid_mac(mac):
    return bool(mac and _MAC_RE.match(mac))

def _sanitize_log(value: object) -> str:
    """Neutralize CRLF characters and escape HTML in user‑supplied values before logging.
    Prevents log injection / log forging attacks (CWE‑117).
    """
    # Convert to string then escape special characters, collapse whitespace
    safe = html.escape(str(value))
    return safe.replace('\r', ' ').replace('\n', ' ')

_REFERENCE_PATTERN = re.compile(r'^(sub_|inst_)?[A-Za-z0-9_-]{5,}$')

def _validate_reference(ref: str) -> str:
    """Validate the `reference` parameter used in external calls.
    Allows optional prefixes `sub_` or `inst_` followed by alphanumerics, hyphens or underscores.
    Returns the original reference if valid, otherwise raises `ValueError`.
    """
    if not isinstance(ref, str) or not _REFERENCE_PATTERN.fullmatch(ref):
        raise ValueError('Invalid reference parameter')
    return ref
# --- Nairobi timezone (UTC+3) converter for templates ---
_NAIROBI_OFFSET = timedelta(hours=3)

@app.template_filter('nairobi')
def nairobi_time(value, fmt="%Y-%m-%d %H:%M:%S"):
    """Convert a UTC datetime/string to Nairobi local time (UTC+3)."""
    if value is None:
        return ''
    if isinstance(value, str):
        try:
            value = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return value
    if isinstance(value, datetime):
        return (value + _NAIROBI_OFFSET).strftime(fmt)
    return str(value)

# --- Helpers ---
def _poll_key_matches(provided):
    if not provided or not Config.POLL_SECRET_KEY:
        return False
    return hmac.compare_digest(str(provided), str(Config.POLL_SECRET_KEY))

def require_poll_key(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        key = request.headers.get('X-Poll-Key')
        if not _poll_key_matches(key):
            return jsonify({"error": "Forbidden"}), 403
        return f(*args, **kwargs)
    return decorated_function

def require_admin_session(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not session.get('admin_logged_in'):
            return redirect(url_for('admin_login'))
        return f(*args, **kwargs)
    return decorated_function

def reseller_login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'reseller_id' not in session:
            return redirect(url_for('reseller_login'))
        return f(*args, **kwargs)
    return decorated

# --- Routes ---

@app.route('/admin/login', methods=['GET', 'POST'])
def admin_login():
    if session.get('admin_logged_in'):
        return redirect(url_for('admin'))
    if request.method == 'POST':
        # CSRF protection
        if not _csrf_required():
            flash('Your session expired. Please try again.')
            return render_template('admin_login.html'), 400
        # Rate limit: max 10 login attempts per IP per 10 minutes
        ip_key = f'admin_login_ip:{request.remote_addr or "0.0.0.0"}'
        if _rate_limited(ip_key, max_calls=10, window_secs=600):
            flash('Too many login attempts. Please wait a few minutes and try again.')
            return render_template('admin_login.html'), 429
        password = request.form.get('password', '')
        if hmac.compare_digest(password.encode('utf-8'), Config.ADMIN_PASSWORD.encode('utf-8')):
            session['admin_logged_in'] = True
            session.permanent = True
            return redirect(url_for('admin'))
        flash('Incorrect password. Please try again.')
    return render_template('admin_login.html')

@app.route('/admin/logout')
def admin_logout():
    session.pop('admin_logged_in', None)
    return redirect(url_for('admin_login'))

@app.route('/')
def index():
    ip = request.args.get('ip')
    mac = request.args.get('mac')
    if ip or mac:
        return redirect(url_for('portal', **request.args))
    return render_template('landing.html')

@app.route('/portal')
def portal():
    ip = request.args.get('ip')
    mac = request.args.get('mac')
    router_id = request.args.get('router_id') or request.args.get('router') or session.get('router_id')

    if ip: session['ip'] = ip
    if mac: session['mac'] = mac
    if router_id:
        try:
            router = database.get_router_by_id(int(router_id))
        except (TypeError, ValueError):
            router = None
        if router:
            session['router_id'] = str(router['id'])
            if router.get('reseller_id'):
                session['portal_reseller_id'] = router['reseller_id']
            else:
                session.pop('portal_reseller_id', None)
        else:
            logger.warning("Portal request used unknown router_id: %s", _sanitize_log(router_id))

    # --- Reconnect / router-restart protection ---
    _mac = session.get('mac')
    _router_id = session.get('router_id')
    if _mac:
        try:
            _rid = int(_router_id) if _router_id else None
            existing_session = database.get_existing_session_for_mac(_mac, _rid)
            if existing_session:
                logger.info("Existing session %s found for MAC %s on router %s; sending to success", _sanitize_log(existing_session.get('id')), _sanitize_log(_mac), _sanitize_log(_rid))
                session['plan_name'] = existing_session.get('plan_name') or 'WiFi Plan'
                session['duration'] = existing_session.get('duration_minutes') or 60
                return redirect(url_for('success'))
        except Exception as e:
            logger.error(f"Reconnect session lookup error: {e}")

    # --- Trusted device bypass (runs before any payment or voucher UI) ---
    if _mac:
        try:
            _rid = int(_router_id) if _router_id else None
            if database.is_trusted_device(_mac, _rid):
                logger.info("Trusted device bypass for MAC %s on router %s", _sanitize_log(_mac), _sanitize_log(_rid))
                database.create_trusted_bypass_session(_mac, _rid)
                session['plan_name'] = 'Trusted Device'
                session['duration'] = 1440
                return redirect(url_for('success'))
        except Exception as e:
            logger.error(f"Trusted device check error: {e}")

    if session.get('reference'):
        pending_tx = database.get_transaction_by_reference(session['reference'])
        if not pending_tx or pending_tx.get('status') != 'pending':
            was_failed = pending_tx and pending_tx.get('status') == 'failed'
            session.pop('reference', None)
            if was_failed:
                flash('Payment was cancelled or could not be completed. Please try again.')

    reseller = database.get_reseller_by_id(session.get('portal_reseller_id')) if session.get('portal_reseller_id') else None
    plans = database.get_plans_for_reseller(session.get('portal_reseller_id'))
    portal_color = _portal_color_or_default((reseller or {}).get('portal_primary_color'))
    return render_template('portal.html', plans=plans, portal_reseller=reseller, portal_color=portal_color)

@app.route('/pay/initiate', methods=['POST'])
def pay_initiate():
    gateway = getattr(Config, 'PAYMENT_GATEWAY', 'paystack')
    if gateway == 'finoq' or (getattr(Config, 'FINOQ_CHANNEL_ID', None) and gateway != 'paystack'):
        return pay_finoq_initiate()

    plan_id = request.form.get('plan_id')
    phone = request.form.get('phone', '').strip()

    ip = session.get('ip', '0.0.0.0')
    mac = session.get('mac', '00:00:00:00:00:00')

    plan = database.get_plan_by_id(plan_id)
    if not plan:
        flash("Invalid plan selected")
        return redirect(url_for('portal'))

    if phone.startswith('0'):
        phone_formatted = '+254' + phone[1:]
    elif phone.startswith('+'):
        phone_formatted = phone
    elif phone.startswith('254'):
        phone_formatted = '+' + phone
    else:
        phone_formatted = '+254' + phone

    email = f"{phone_formatted.lstrip('+').replace('+', '')}@onspot.com"
    reference = str(uuid.uuid4())
    amount_kobo = plan['price_kes'] * 100

    reseller_id = session.get('portal_reseller_id')
    router_id = session.get('router_id')

    if reseller_id and not router_id:
        routers = database.get_reseller_routers(reseller_id)
        if routers:
            router_id = routers[0]['id']

    if not database.try_create_transaction(reference, plan['price_kes'], plan_id, phone, email, mac, ip, reseller_id=reseller_id, router_id=router_id):
        flash("You already have a payment in progress. Please check your phone and wait a moment before trying again.")
        return redirect(url_for('portal'))

    headers = {'Authorization': f'Bearer {Config.PAYSTACK_SECRET_KEY}'}
    payload = {
        'email': email,
        'amount': amount_kobo,
        'reference': reference,
        'mobile_money': {
            'phone': phone_formatted,
            'provider': 'mpesa'
        },
        'metadata': {'plan_id': plan_id, 'mac': mac, 'ip': ip, 'phone': phone}
    }

    try:
        resp = requests.post(
            'https://api.paystack.co/charge',
            json=payload,
            headers=headers,
            timeout=30
        )
        data = resp.json()

        charge_status = data.get('data', {}).get('status', '') if data.get('status') else ''
        if data.get('status') and charge_status in ['send_otp', 'send_pin', 'pending', 'success', 'pay_offline']:
            session['reference'] = reference
            session['plan_name'] = plan['name']
            session['duration'] = plan['duration_minutes']
            if charge_status == 'pay_offline':
                flash("STK push sent to your phone. Please enter your M-Pesa PIN to complete payment.", "info")
            return redirect(url_for('portal'))
        else:
            logger.error("Charge error: %s", _sanitize_log(data))
            flash("Payment failed. Please check your phone number and try again.")
    except Exception as e:
        logger.error(f"Charge exception: {e}")
        flash("Something went wrong. Please try again.")

    return redirect(url_for('portal'))

def process_successful_payment(reference, mpesa_receipt=None):
    tx = database.get_transaction_by_reference(reference)
    if tx and database.claim_transaction_success(reference, mpesa_receipt):
        logger.info("Processing successful payment for: %s", _sanitize_log(reference))
        plan = database.get_plan_by_id(tx['plan_id'])
        
        # Generate MikroTik username
        mt_user = tx['mac_address']
        
        # Determine router_id
        router_id = tx.get('router_id')
        try:
            if router_id: router_id = int(router_id)
        except ValueError:
            router_id = None
            
        database.create_pending_session(tx['id'], tx['mac_address'], tx['ip_address'], plan['name'], plan['duration_minutes'], mt_user, router_id=router_id, download_speed_kbps=plan.get('download_speed_kbps', 1024), upload_speed_kbps=plan.get('upload_speed_kbps', 512))

        try:
            database.ensure_transaction_access_code(tx['id'])
        except Exception as e:
            logger.error("Access code generation failed for transaction %s: %s", _sanitize_log(tx['id']), e)

        # Reseller keeps 100% of customer revenue under the flat subscription model.
        reseller_id = tx.get('reseller_id')
        if reseller_id:
            try:
                reseller_id = int(reseller_id)
                reseller = database.get_reseller_by_id(reseller_id)
                if reseller:
                    revenue = tx['amount_kes']
                    if Config.PAYMENT_GATEWAY == 'finoq':
                        provider_fee = finoq.collection_fee(revenue)
                    else:
                        provider_fee = float(revenue) * 0.015
                    net_revenue = float(revenue) - provider_fee
                    database.record_transaction_fee(reference, provider_fee)
                    database.add_reseller_balance(reseller_id, net_revenue)
                    logger.info("Revenue of %s KES (net %s after collection fee) added to reseller %s (ID: %s) balance",
                    _sanitize_log(revenue), _sanitize_log(net_revenue), _sanitize_log(reseller['name']), _sanitize_log(reseller['id']))
            except Exception as e:
                logger.error(f"Error processing reseller revenue: {e}")
                
        return plan
    return None

def process_subscription_success(reference):
    payment = database.get_subscription_payment_by_reference(reference)
    if payment and payment['status'] != 'success':
        database.update_subscription_payment_status(reference, 'success')
        database.update_router_subscription_success(payment['router_id'], payment['payment_type'])
        database.sync_subscription_registry(payment['router_id'])

        # Capture Paystack authorization code for future recurring charges.
        try:
            headers = {'Authorization': f'Bearer {Config.PAYSTACK_SECRET_KEY}'}
            safe_ref = _validate_reference(reference)
            encoded_ref = urllib.parse.quote(safe_ref, safe='')
            resp = requests.get(f'https://api.paystack.co/transaction/verify/{encoded_ref}', headers=headers, timeout=20)
            data = resp.json()
            auth = data.get('data', {}).get('authorization', {})
            auth_code = auth.get('authorization_code')
            customer_code = data.get('data', {}).get('customer', {}).get('customer_code')
            if auth_code:
                database.update_subscription_paystack_codes(payment['router_id'], auth_code=auth_code, customer_code=customer_code)
                logger.info("Stored Paystack auth code for router %s", _sanitize_log(payment['router_id']))
        except Exception as e:
            logger.error(f"Failed to capture Paystack auth code for router {payment['router_id']}: {e}")

        logger.info("Successful %s payment for router %s", _sanitize_log(payment['payment_type']), _sanitize_log(payment['router_id']))
        return True
    return False

@app.route('/pay/callback')
def pay_callback():
    reference = request.args.get('reference') or session.get('reference')
    if not reference:
        return redirect(url_for('error'))

    tx = database.get_transaction_by_reference(reference)
    if not tx:
        tx = database.get_transaction_by_finoq_reference(reference)

    if tx and tx['status'] == 'success':
        plan = database.get_plan_by_id(tx['plan_id'])
        if plan:
            session['plan_name'] = plan['name']
            session['duration'] = plan['duration_minutes']
        if session.get('reference') == tx['paystack_reference']:
            session['paid_reference'] = tx['paystack_reference']
        session.pop('reference', None)
        return redirect(url_for('success'))

    gateway = getattr(Config, 'PAYMENT_GATEWAY', 'paystack')
    if gateway == 'finoq' or (getattr(Config, 'FINOQ_CHANNEL_ID', None) and gateway != 'paystack'):
        if tx and tx['status'] == 'pending':
            flash("Payment is still being processed. Please wait a moment.")
            return redirect(url_for('portal'))
        session.pop('reference', None)
        return redirect(url_for('error'))

    headers = {'Authorization': f'Bearer {Config.PAYSTACK_SECRET_KEY}'}
    try:
        safe_ref = _validate_reference(reference)
        encoded_ref = urllib.parse.quote(safe_ref, safe='')
        resp = requests.get(f'https://api.paystack.co/transaction/verify/{encoded_ref}', headers=headers)
        data = resp.json()

        if data.get('status') and data.get('data', {}).get('status') == 'success':
            if reference.startswith('sub_') or reference.startswith('inst_'):
                process_subscription_success(reference)
                # If the reseller hasn't finished onboarding, send them back to
                # the onboarding flow (setup command) instead of the routers page.
                reseller_id = session.get('reseller_id')
                if reseller_id:
                    reseller = database.get_reseller_by_id(reseller_id)
                    if reseller and not reseller.get('onboarded'):
                        return redirect(url_for('reseller_onboarding', step='2_command'))
                return redirect(url_for('reseller_routers'))
            
            plan = process_successful_payment(reference)
            if not plan:
                tx = database.get_transaction_by_reference(reference)
                if tx:
                    plan = database.get_plan_by_id(tx['plan_id'])

            if plan:
                session['plan_name'] = plan['name']
                session['duration'] = plan['duration_minutes']
            if session.get('reference') == reference:
                session['paid_reference'] = reference
            session.pop('reference', None)
            return redirect(url_for('success'))
        else:
            if reference.startswith('sub_') or reference.startswith('inst_'):
                database.update_subscription_payment_status(reference, 'failed')
            else:
                database.update_transaction_status(reference, 'failed')
            session.pop('reference', None)
    except Exception as e:
        logger.error(f"Verify Exception: {e}")

    return redirect(url_for('error'))

@app.route('/pay/webhook', methods=['POST'])
def pay_webhook():
    payload = request.data
    signature = request.headers.get('x-paystack-signature')

    if not signature: return 'No signature', 400

    computed_signature = hmac.new(
        Config.PAYSTACK_SECRET_KEY.encode('utf-8'),
        payload,
        hashlib.sha512
    ).hexdigest()

    if signature != computed_signature:
        return 'Invalid signature', 400

    event_data = request.json
    event_type = event_data.get('event', '')

    if event_type == 'charge.success':
        reference = event_data.get('data', {}).get('reference')
        if database.get_subscription_payment_by_reference(reference):
            process_subscription_success(reference)
        else:
            process_successful_payment(reference)

    elif event_type == 'charge.failed':
        reference = event_data.get('data', {}).get('reference')
        if reference:
            if database.get_subscription_payment_by_reference(reference):
                database.update_subscription_payment_status(reference, 'failed')
            else:
                database.update_transaction_status(reference, 'failed')

    return 'OK', 200

@app.route('/pay/daraja/callback', methods=['POST'])
def pay_daraja_callback():
    """Safaricom Daraja API STK Push Webhook / Callback Handler."""
    try:
        data = request.get_json(force=True, silent=True) or {}
        logger.info("Daraja callback received (keys: %s)", _sanitize_log(list(data.keys())))
        
        stk_callback = data.get('Body', {}).get('stkCallback', {})
        checkout_request_id = stk_callback.get('CheckoutRequestID')
        result_code = stk_callback.get('ResultCode')
        result_desc = stk_callback.get('ResultDesc')
        
        if not checkout_request_id:
            logger.warning("Daraja callback missing CheckoutRequestID")
            return jsonify({'ResultCode': 1, 'ResultDesc': 'Missing CheckoutRequestID'}), 400
        
        # Check WiFi plan transaction
        tx = database.get_transaction_by_checkout_id(checkout_request_id)
        if tx:
            if result_code == 0:
                items = stk_callback.get('CallbackMetadata', {}).get('Item', [])
                receipt_no = None
                for item in items:
                    if item.get('Name') == 'MpesaReceiptNumber':
                        receipt_no = str(item.get('Value', ''))
                        break
                
                logger.info("Daraja payment successful for transaction %s, receipt %s", _sanitize_log(tx['id']), _sanitize_log(receipt_no))
                database.update_transaction_daraja_success(checkout_request_id, receipt_no or 'N/A')
                
                plan = database.get_plan_by_id(tx['plan_id'])
                if plan:
                    # Generate MikroTik username
                    mt_user = tx['mac_address']
                    
                    router_id = tx.get('router_id')
                    try:
                        if router_id: router_id = int(router_id)
                    except ValueError:
                        router_id = None
                        
                    database.create_pending_session(
                        tx['id'], tx['mac_address'], tx['ip_address'],
                        plan['name'], plan['duration_minutes'],
                        mt_user, router_id=router_id,
                        download_speed_kbps=plan.get('download_speed_kbps', 1024),
                        upload_speed_kbps=plan.get('upload_speed_kbps', 512)
                    )
                    
                    reseller_id = tx.get('reseller_id')
                    if reseller_id:
                        try:
                            reseller_id = int(reseller_id)
                            reseller = database.get_reseller_by_id(reseller_id)
                            if reseller:
                                revenue = tx['amount_kes']
                                database.add_reseller_balance(reseller_id, revenue)
                                logger.info("Revenue of %s KES added to reseller %s balance", _sanitize_log(revenue), _sanitize_log(reseller['name']))
                        except Exception as e:
                            logger.error(f"Error processing reseller revenue: {e}")
            else:
                logger.warning("Daraja payment failed for transaction %s: %s", _sanitize_log(tx['id']), _sanitize_log(result_desc))
                database.update_transaction_daraja_failed(checkout_request_id)
                
            return jsonify({'ResultCode': 0, 'ResultDesc': 'Accepted'}), 200
        
        logger.warning("Daraja callback received for unknown checkout_request_id: %s", _sanitize_log(checkout_request_id))
        return jsonify({'ResultCode': 0, 'ResultDesc': 'Accepted'}), 200
        
    except Exception as e:
        logger.error(f"Daraja callback processing exception: {e}")
        return jsonify({'ResultCode': 1, 'ResultDesc': str(e)}), 500

@app.route('/pay/daraja/c2b/validation', methods=['POST'])
def pay_daraja_c2b_validation():
    """Safaricom Daraja C2B Validation Endpoint.
    Safaricom calls this URL to validate direct Paybill / Till payments before accepting them.
    """
    try:
        data = request.get_json(force=True, silent=True) or {}
        logger.info("Daraja C2B Validation payload received (keys: %s)", _sanitize_log(list(data.keys())))
        return jsonify({
            "ResultCode": 0,
            "ResultDesc": "Accepted"
        }), 200
    except Exception as e:
        logger.error(f"Daraja C2B Validation error: {e}")
        return jsonify({
            "ResultCode": 0,
            "ResultDesc": "Accepted"
        }), 200

@app.route('/pay/daraja/c2b/confirmation', methods=['POST'])
def pay_daraja_c2b_confirmation():
    """Safaricom Daraja C2B Confirmation Endpoint.
    Safaricom calls this URL after a direct Paybill / Till payment is completed.
    Payload contains: TransID, TransAmount, BusinessShortCode, BillRefNumber, MSISDN, etc.
    """
    try:
        data = request.get_json(force=True, silent=True) or {}
        logger.info("Daraja C2B Confirmation payload received (keys: %s)", _sanitize_log(list(data.keys())))
        
        trans_id = data.get('TransID')
        amount = data.get('TransAmount')
        phone = data.get('MSISDN')
        bill_ref = data.get('BillRefNumber', '').strip()
        
        logger.info("C2B payment received: TransID=%s, Amount=%s, Phone=%s, Ref=%s",
                    _sanitize_log(trans_id), _sanitize_log(amount),
                    _sanitize_log(phone), _sanitize_log(bill_ref))
        
        return jsonify({
            "ResultCode": 0,
            "ResultDesc": "Accepted"
        }), 200
    except Exception as e:
        logger.error(f"Daraja C2B Confirmation error: {e}")
        return jsonify({
            "ResultCode": 0,
            "ResultDesc": "Accepted"
        }), 200

@app.route('/pay/finoq/initiate', methods=['POST'])
def pay_finoq_initiate():
    is_json = request.is_json
    payload = request.get_json(silent=True) or {} if is_json else {}

    plan_id = payload.get('plan_id') if is_json else request.form.get('plan_id')
    phone = (payload.get('phone') if is_json else request.form.get('phone', '')) or ''
    phone = str(phone).strip()

    req_mac = payload.get('mac') if is_json else request.form.get('mac')
    if req_mac and _valid_mac(req_mac):
        mac = req_mac
    else:
        mac = session.get('mac', '00:00:00:00:00:00')

    ip = (payload.get('ip') if is_json else request.form.get('ip')) or session.get('ip', '0.0.0.0')

    plan = database.get_plan_by_id(plan_id)
    if not plan:
        if is_json:
            return jsonify({'status': 'error', 'message': 'Invalid plan selected'}), 400
        flash("Invalid plan selected")
        return redirect(url_for('portal'))

    if phone.startswith('0'):
        phone_formatted = '+254' + phone[1:]
    elif phone.startswith('+'):
        phone_formatted = phone
    elif phone.startswith('254'):
        phone_formatted = '+' + phone
    else:
        phone_formatted = '+254' + phone

    email = f"{phone_formatted.lstrip('+')}@onspot.com"
    reference = str(uuid.uuid4())

    reseller_id = (payload.get('reseller_id') if is_json else request.form.get('reseller_id')) or session.get('portal_reseller_id')
    router_id = (payload.get('router_id') if is_json else request.form.get('router_id')) or session.get('router_id')

    if reseller_id and not router_id:
        routers = database.get_reseller_routers(reseller_id)
        if routers:
            router_id = routers[0]['id']

    if not database.try_create_transaction(reference, plan['price_kes'], plan_id, phone, email, mac, ip, reseller_id=reseller_id, router_id=router_id):
        if is_json:
            return jsonify({'status': 'error', 'message': 'Payment already in progress. Please wait before retrying.'}), 409
        flash("You already have a payment in progress. Please check your phone and wait a moment before trying again.")
        return redirect(url_for('portal'))

    res = finoq.initiate_stk_push(
        phone=phone,
        amount=plan['price_kes'],
        reference=reference,
        customer_name='Hotspot Customer'
    )

    if res.get('ok'):
        database.update_transaction_finoq_initiated(
            reference,
            finoq_reference=res.get('reference'),
            checkout_request_id=res.get('checkout_request_id')
        )
        session['reference'] = reference
        session['plan_name'] = plan['name']
        session['duration'] = plan['duration_minutes']

        if is_json:
            return jsonify({
                'status': 'queued',
                'reference': reference,
                'finoq_reference': res.get('reference'),
                'checkout_request_id': res.get('checkout_request_id'),
                'message': 'STK push initiated'
            }), 200

        flash("STK push sent to your phone. Please enter your M-Pesa PIN to complete payment.", "info")
        return redirect(url_for('portal'))
    else:
        database.update_transaction_finoq_failed(reference)
        err = res.get('error', 'Payment initiation failed')
        logger.error("FinoQ charge error: %s", _sanitize_log(err))
        if is_json:
            return jsonify({'status': 'error', 'message': err}), 400
        flash("Payment failed. Please check your phone number and try again.")
        return redirect(url_for('portal'))

SMS_TOPUP_PREFIX = 'sms_'

def _handle_sms_topup_callback(reference, is_success, amount_paid, msg):
    if not is_success:
        database.fail_sms_topup(reference)
        logger.info("SMS top-up %s failed: %s", _sanitize_log(reference), _sanitize_log(msg))
        return jsonify({'status': 'ok'}), 200
    credited = database.complete_sms_topup(reference, amount_paid)
    if credited:
        logger.info("SMS top-up %s credited %s units to reseller %s", _sanitize_log(reference), credited['units'], _sanitize_log(credited['reseller_id']))
    else:
        logger.warning("SMS top-up %s not credited (unknown, already paid, or amount mismatch)", _sanitize_log(reference))
    return jsonify({'status': 'ok'}), 200

@app.route('/pay/finoq/callback', methods=['POST'])
def pay_finoq_callback():
    payload_raw = request.get_data()
    sig = request.headers.get('x-signature') or request.headers.get('x-finoq-signature') or request.headers.get('x-payhero-signature')
    if not finoq.callback_authorized(payload_raw, sig, request.args.get('t')):
        logger.warning("FinoQ callback authorization failed")
        return jsonify({'status': 'error', 'message': 'Invalid signature'}), 400

    data = request.get_json(force=True, silent=True) or {}
    logger.info("FinoQ callback payload: %s", _sanitize_log(data))

    ext_ref, finoq_ref, prov_ref, is_success, msg = finoq.extract_callback_data(data)
    amount_paid = finoq.extract_callback_amount(data)

    if ext_ref and str(ext_ref).startswith(SMS_TOPUP_PREFIX):
        return _handle_sms_topup_callback(str(ext_ref), is_success, amount_paid, msg)

    checkout_id = data.get('CheckoutRequestID') or (data.get('response') or {}).get('CheckoutRequestID') or (data.get('data') or {}).get('CheckoutRequestID')

    tx = None
    if ext_ref:
        tx = database.get_transaction_by_reference(ext_ref)
    if not tx and finoq_ref:
        tx = database.get_transaction_by_finoq_reference(finoq_ref)
    if not tx and checkout_id:
        tx = database.get_transaction_by_finoq_reference(checkout_id)
    if not tx and prov_ref:
        tx = database.get_transaction_by_finoq_reference(prov_ref)

    if not tx:
        logger.warning("FinoQ callback for unknown transaction: ext_ref=%s, finoq_ref=%s", _sanitize_log(ext_ref), _sanitize_log(finoq_ref))
        return jsonify({'status': 'ok', 'warning': 'transaction_not_found'}), 200

    ref = tx['paystack_reference']
    if is_success:
        if amount_paid is not None and amount_paid + 0.01 < float(tx['amount_kes']):
            logger.error("FinoQ callback amount %s is below expected %s for transaction %s; session not activated", _sanitize_log(amount_paid), _sanitize_log(tx['amount_kes']), _sanitize_log(tx['id']))
            return jsonify({'status': 'ok', 'warning': 'amount_mismatch'}), 200
        process_successful_payment(ref, mpesa_receipt=prov_ref)
        logger.info("FinoQ payment successful for transaction %s, receipt %s", _sanitize_log(tx['id']), _sanitize_log(prov_ref))
    else:
        database.update_transaction_finoq_failed(ref)
        logger.info("FinoQ payment failed for transaction %s: %s", _sanitize_log(tx['id']), _sanitize_log(msg))

    return jsonify({'status': 'ok'}), 200

@app.route('/pay/finoq/status/<reference>', methods=['GET'])
def pay_finoq_status(reference):
    try:
        safe_ref = _validate_reference(reference)
    except ValueError:
        return jsonify({'status': 'invalid_reference'}), 400

    tx = database.get_transaction_by_reference(safe_ref)
    if not tx:
        tx = database.get_transaction_by_finoq_reference(safe_ref)

    if not tx:
        return jsonify({'status': 'not_found'}), 404

    return jsonify({
        'status': tx['status'],
        'reference': tx['paystack_reference'],
        'amount_kes': tx['amount_kes'],
        'receipt_number': tx.get('mpesa_receipt_number')
    }), 200

def format_mpesa_phone(phone):
    phone = phone.strip()
    if phone.startswith('0'):
        return '+254' + phone[1:]
    if phone.startswith('+'):
        return phone
    if phone.startswith('254'):
        return '+' + phone
    return '+254' + phone

@app.route('/success')
def success():
    plan_name = session.get('plan_name', 'WiFi Plan')
    duration = session.get('duration', '60')
    access_code = None
    sms_option = None
    paid_reference = session.get('paid_reference')
    if paid_reference:
        try:
            info = database.get_paid_access_info(paid_reference)
        except Exception as e:
            logger.error("Access code lookup failed: %s", _sanitize_log(e))
            info = None
        if info and info.get('access_code'):
            access_code = info['access_code']
            if (
                sms.is_configured()
                and info['sms_delivery'] == 'request'
                and info['sms_balance'] >= 1
                and info['sms_count'] < Config.SMS_MAX_PER_TRANSACTION
            ):
                sms_option = {'phone': sms.mask_phone(info['customer_phone'])}
    return render_template('success.html', plan_name=plan_name, duration=duration, access_code=access_code, sms_option=sms_option)

_SEND_CODE_MESSAGES = {
    'disabled': 'Text delivery is not available here. Please save the code shown on this page.',
    'no_credit': 'Text delivery is unavailable right now. Please save the code shown on this page.',
    'limit': 'Your code has already been texted to you.',
    'no_phone': 'We could not read your phone number. Please save the code shown on this page.',
    'not_found': 'We could not find your payment. Please save the code shown on this page.',
}

@app.route('/portal/send-code', methods=['POST'])
def portal_send_code():
    if not _csrf_required():
        return jsonify({'status': 'error', 'message': 'Session expired. Please refresh the page.'}), 400
    reference = session.get('paid_reference')
    if not reference:
        return jsonify({'status': 'error', 'message': _SEND_CODE_MESSAGES['not_found']}), 404
    if _rate_limited(f'send_code_ip:{request.remote_addr or "0.0.0.0"}', max_calls=5, window_secs=600):
        return jsonify({'status': 'error', 'message': 'Too many requests. Please try again later.'}), 429
    if not sms.is_configured():
        return jsonify({'status': 'unavailable', 'message': _SEND_CODE_MESSAGES['disabled']}), 200
    try:
        result = database.queue_access_code_sms(reference)
    except Exception as e:
        logger.error("Queueing access code SMS failed: %s", _sanitize_log(e))
        return jsonify({'status': 'error', 'message': 'Something went wrong. Please save the code shown on this page.'}), 500
    if result == 'queued':
        _kick_sms_worker()
        return jsonify({'status': 'queued', 'message': 'We are texting your code now.'}), 200
    return jsonify({'status': 'unavailable', 'message': _SEND_CODE_MESSAGES.get(result, _SEND_CODE_MESSAGES['disabled'])}), 200

@app.route('/error')
def error():
    return render_template('error.html')

@app.route('/api/payment-status')
def api_payment_status():
    reference = session.get('reference')
    if reference:
        tx = database.get_transaction_by_reference(reference)
        if tx:
            status = tx['status']
            if status == 'failed':
                session.pop('reference', None)
                return jsonify({
                    'status': 'failed',
                    'message': 'Payment was cancelled or your phone could not be reached. Please try again.'
                })
            return jsonify({'status': status})
        session.pop('reference', None)

    return jsonify({'status': 'not_found'})

@app.route('/pay/cancel', methods=['POST'])
def pay_cancel():
    ref = session.pop('reference', None)
    if ref:
        tx = database.get_transaction_by_reference(ref)
        if tx and tx.get('status') == 'pending':
            database.update_transaction_finoq_failed(ref)
    return redirect(url_for('portal'))

# --- MikroTik Polling API ---

@app.route('/api/pending-sessions')
def api_pending():
    poll_key = request.headers.get('X-Poll-Key') or request.args.get('key')
    router = database.get_router_by_poll_key(poll_key)
    
    if not router:
        # Fallback to shared poll key for backward compatibility
        if not _poll_key_matches(poll_key):
            logger.warning('Pending-sessions request rejected: invalid poll key %s', _sanitize_log(poll_key))
            return jsonify({"error": "Forbidden"}), 403
        pending = database.get_pending_sessions()
    else:
        # Check subscription status
        if router.get('subscription_status') == 'suspended':
            logger.warning('Pending-sessions request from SUSPENDED router %s (%s)', _sanitize_log(router['name']), _sanitize_log(router['id']))
            return jsonify([]) # Return nothing for suspended routers

        pending = database.get_pending_sessions_for_router(router['id'])
        logger.info('Pending-sessions request for router %s (%s), pending=%s', _sanitize_log(router['name']), _sanitize_log(router['id']), len(pending))
        
    result = []
    for s in pending:
        result.append({
            "id": s['id'],
            "mac_address": s['mac_address'],
            "ip_address": s['ip_address'],
            "mikrotik_username": s['mikrotik_username'],
            "duration_minutes": s['duration_minutes'],
            "plan_name": s['plan_name'],
            "download_speed_kbps": s.get('download_speed_kbps'),
            "upload_speed_kbps": s.get('upload_speed_kbps')
        })
    # ... rest of the function ...
    # Support a simple line-oriented format for older RouterOS versions
    # If the router requests ?format=lines return plain text lines:
    # id|mac_address|mikrotik_username|duration_minutes|plan_name\n
    if request.args.get('format') == 'lines':
        lines = []
        for s in pending:
            # id|mac_address|mikrotik_username|duration_minutes|plan_name|download_speed_kbps|upload_speed_kbps
            lines.append(f"{s['id']}|{s['mac_address']}|{s['mikrotik_username']}|{s['duration_minutes']}|{s.get('plan_name','')}|{s.get('download_speed_kbps','')}|{s.get('upload_speed_kbps','')}")
        return Response("\n".join(lines) + ("\n" if lines else ""), mimetype='text/plain')

    return jsonify(result)

@app.route('/api/expired-sessions')
def api_expired_sessions():
    poll_key = request.headers.get('X-Poll-Key') or request.args.get('key')
    router = database.get_router_by_poll_key(poll_key)
    if not router:
        return "none", 403
        
    expired = database.get_recently_expired_sessions(router['id'])
    if not expired:
        return "none", 200
        
    if request.args.get('format') == 'lines':
        lines = [s['mac_address'] for s in expired]
        return Response("\n".join(lines) + ("\n" if lines else ""), mimetype='text/plain')
        
    return jsonify(expired)

@app.route('/api/session-updates')
def api_session_updates():
    """Combined pending+expired feed for the router poller, in one request.
    Format:
      P|session_id|mac|username|duration_minutes|plan_name|down_kbps|up_kbps
      E|session_id|mac
    Returns plain text '\n' (a single newline) when there is nothing to do;
    the router checks for this and skips all processing.
    """
    poll_key = request.headers.get('X-Poll-Key') or request.args.get('key')
    router = database.get_router_by_poll_key(poll_key)
    if not router:
        return "none", 403

    if router.get('subscription_status') == 'suspended':
        return "\n", 200

    database.update_router_last_seen(router['id'])
    pending = database.get_pending_sessions_for_router(router['id'])
    expired = database.get_recently_expired_sessions(router['id'])

    lines = []
    for s in pending:
        dk = s.get('download_speed_kbps') or 1024
        uk = s.get('upload_speed_kbps') or 512
        mac_addr = (s.get('mac_address') or '').upper().replace('-', ':')
        lines.append(f"P|{s['id']}|{mac_addr}|{s['mikrotik_username']}|{s['duration_minutes']}|{s.get('plan_name','')}|{dk}|{uk}")
    for s in expired:
        mac_addr = (s.get('mac_address') or '').upper().replace('-', ':')
        lines.append(f"E|{s['id']}|{mac_addr}")

    if not lines:
        return "\n", 200
    return Response("\n".join(lines) + "\n", mimetype='text/plain')

@app.route('/api/next-session')
def api_next_session():
    poll_key = request.headers.get('X-Poll-Key') or request.args.get('key')
    if not poll_key:
        logger.warning('Next-session request rejected: missing poll key')
        return "none", 403
    router = database.get_router_by_poll_key(poll_key)
    if not router:
        logger.warning('Next-session request rejected: invalid poll key %s', _sanitize_log(poll_key))
        return "none", 403
    database.update_router_last_seen(router['id'])
    pending = database.get_pending_sessions_for_router(router['id'])
    if not pending:
        logger.info('Next-session request for router %s (%s): no pending sessions', _sanitize_log(router['name']), _sanitize_log(router['id']))
        return "none", 200
    s = pending[0]
    logger.info('Next-session returning session %s for router %s (%s)', _sanitize_log(s['id']), _sanitize_log(router['name']), _sanitize_log(router['id']))
    return f"{s['id']}|{s['mac_address']}|{s['mikrotik_username']}|{s['duration_minutes']}", 200

@app.route('/api/session-activated', methods=['POST'])
def session_activated():
    poll_key = request.headers.get('X-Poll-Key') or request.args.get('key')
    router = database.get_router_by_poll_key(poll_key)
    if not router:
        if not _poll_key_matches(poll_key):
            logger.warning('Session-activated request rejected: invalid poll key %s', _sanitize_log(poll_key))
            return jsonify({"error": "Forbidden"}), 403
        logger.info("Session activated using shared POLL_SECRET_KEY")
        router_id_for_validation = None
    else:
        logger.info("Session activated for router: %s (ID: %s)", _sanitize_log(router['name']), _sanitize_log(router['id']))
        router_id_for_validation = router['id']

    try:
        data = request.get_json(force=True, silent=True)
        if not data:
            data = json.loads(request.data.decode('utf-8'))

        session_id = data.get('session_id')
        if not session_id:
            logger.warning('Session-activated missing session_id')
            return jsonify({'error': 'missing session_id'}), 400

        ok = database.mark_session_activated(int(session_id), router_id=router_id_for_validation)
        if ok:
            logger.info('Marked session %s activated', _sanitize_log(session_id))
        else:
            logger.warning('Session-activated: session %s not found or not owned by this router', _sanitize_log(session_id))
        return jsonify({'ok': ok})
    except Exception as e:
        logger.error('Session activated error: %s', _sanitize_log(str(e)))
        return jsonify({'error': 'bad request'}), 400

@app.route('/api/session-cleaned', methods=['POST'])
def session_cleaned():
    """Called by the router poller after it has actually removed a MAC's
    hotspot user / ip-binding / queue for an expired session. Without this,
    the same expired session keeps showing up in /api/expired-sessions for
    up to the lookback window, and can end up tearing down a brand-new
    session for the same MAC if the device buys again in that window.
    Accepts optional 'session_id' query param for precise single-session
    confirmation; falls back to MAC-based confirmation for backward compat."""
    poll_key = request.headers.get('X-Poll-Key') or request.args.get('key')
    router = database.get_router_by_poll_key(poll_key)
    if not router:
        if not _poll_key_matches(poll_key):
            logger.warning('Session-cleaned request rejected: invalid poll key %s', _sanitize_log(poll_key))
            return jsonify({"error": "Forbidden"}), 403
        router = None

    mac = request.args.get('mac')
    if not mac:
        logger.warning('Session-cleaned missing mac')
        return jsonify({'error': 'missing mac'}), 400

    router_id = router['id'] if router else None
    database.mark_session_router_cleaned(mac, router_id)
    logger.info('Marked session(s) for %s as router-cleaned', _sanitize_log(mac))
    return jsonify({'ok': True})


@app.route('/api/batch-confirm', methods=['POST'])
def api_batch_confirm():
    """Batch confirmation endpoint — accepts multiple activation IDs and
    expired-session MAC addresses in one HTTPS request. Each item is processed
    independently; one invalid entry does not affect others.

    Request body (JSON):
      {
        "activated": [session_id, ...],       # list of int session IDs
        "cleaned":   [{"mac": "AA:BB:..."}]   # list of {mac} dicts
      }

    Response:
      {
        "activated": {"<id>": true/false, ...},
        "cleaned":   {"<mac>": true/false, ...}
      }
    """
    poll_key = request.headers.get('X-Poll-Key') or request.args.get('key')
    router = database.get_router_by_poll_key(poll_key)
    if not router:
        logger.warning('Batch-confirm request rejected: invalid poll key %s', _sanitize_log(poll_key))
        return jsonify({'error': 'Forbidden'}), 403

    if router.get('subscription_status') == 'suspended':
        return jsonify({'error': 'suspended'}), 403

    try:
        data = request.get_json(force=True, silent=True) or {}
    except Exception:
        return jsonify({'error': 'bad request'}), 400

    router_id = router['id']

    # --- Process activations ---
    raw_activated = data.get('activated', [])
    activation_ids = []
    for raw_id in raw_activated:
        try:
            activation_ids.append(int(raw_id))
        except (TypeError, ValueError):
            pass

    activated_results = database.batch_mark_sessions_activated(activation_ids, router_id)

    # --- Process cleanups ---
    raw_cleaned = data.get('cleaned', [])
    valid_cleaned = []
    for item in raw_cleaned:
        mac = item.get('mac', '') if isinstance(item, dict) else ''
        if _valid_mac(mac):
            valid_cleaned.append({'mac': mac})

    cleaned_results = database.batch_mark_sessions_cleaned(valid_cleaned, router_id)

    logger.info(
        'Batch-confirm router %s: %d activations, %d cleanups',
        _sanitize_log(router_id),
        len(activation_ids),
        len(valid_cleaned)
    )

    return jsonify({
        'activated': {str(k): v for k, v in activated_results.items()},
        'cleaned': cleaned_results
    })

# --- Portal Voucher Redemption ---

def _try_access_code_recovery(code, mac, router_id):
    if not mac or not _valid_mac(mac):
        return False
    try:
        result = database.recover_session_by_access_code(code, mac, session.get('ip'), router_id)
    except database.RecoveryError as e:
        logger.info("Access code recovery rejected: %s", _sanitize_log(str(e)))
        return False
    except Exception as e:
        logger.error("Access code recovery error: %s", _sanitize_log(e))
        return False
    session['plan_name'] = result['plan_name']
    session['duration'] = result['remaining_minutes']
    session['paid_reference'] = result['reference']
    return True

@app.route('/portal/redeem', methods=['POST'])
def portal_redeem():
    """Redeem a voucher code. Rate-limited per IP and MAC.
    Returns generic 'Invalid code' on any failure (wrong code, expired, rate-limited).
    """
    ip = request.remote_addr or '0.0.0.0'
    mac = session.get('mac', request.form.get('mac', '')).strip()
    router_id = session.get('router_id')
    code_raw = request.form.get('code', '').strip().upper()

    # Normalise code: allow entry without hyphen
    if len(code_raw) == 8 and '-' not in code_raw:
        code_raw = code_raw[:4] + '-' + code_raw[4:]

    GENERIC_ERROR = 'Invalid code. Please check and try again.'

    # Rate-limit: max 5 attempts per minute per IP and per MAC
    if _rate_limited(f'redeem_ip:{ip}') or (mac and _rate_limited(f'redeem_mac:{mac}')):
        flash(GENERIC_ERROR)
        return redirect(url_for('portal'))

    if not code_raw:
        flash(GENERIC_ERROR)
        return redirect(url_for('portal'))

    try:
        _rid = int(router_id) if router_id else None
    except (TypeError, ValueError):
        _rid = None

    try:
        plan, reseller_id = database.redeem_voucher(code_raw, mac, _rid)
    except VoucherError as e:
        if str(e) == 'not_found' and _try_access_code_recovery(code_raw, mac, _rid):
            return redirect(url_for('success'))
        flash(GENERIC_ERROR)
        return redirect(url_for('portal'))
    except Exception as e:
        logger.error(f"Voucher redemption unexpected error: {e}")
        flash(GENERIC_ERROR)
        return redirect(url_for('portal'))

    # Grant access via the existing pending-session mechanism
    import time as _time
    mt_user = mac
    try:
        database.create_pending_session(
            transaction_id=None,
            mac=mac,
            ip=session.get('ip', '0.0.0.0'),
            plan_name=plan['name'],
            duration=plan['duration_minutes'],
            download_speed_kbps=plan.get('download_speed_kbps', 1024),
            upload_speed_kbps=plan.get('upload_speed_kbps', 512),
            mikrotik_username=mt_user,
            router_id=_rid
        )
    except Exception as e:
        logger.error(f"Voucher session creation error: {e}")
        flash('Code accepted but session could not be started. Please try again.')
        return redirect(url_for('portal'))

    session['plan_name'] = plan['name']
    session['duration'] = plan['duration_minutes']
    return redirect(url_for('success'))


# --- Reseller Portal ---

# --- Reseller Auth & Dashboard Routes ---

@app.route('/reseller/signup', methods=['GET', 'POST'])
def reseller_signup():
    if 'reseller_id' in session:
        return redirect(url_for('reseller_dashboard'))

    if request.method == 'POST':
        # CSRF protection
        if not _csrf_required():
            flash('Your session expired. Please try again.')
            return render_template('reseller_signup.html'), 400

        # Rate limit: max 5 signup attempts per IP per 10 minutes
        ip_key = f'signup_ip:{request.remote_addr or "0.0.0.0"}'
        phone_key = f'signup_phone:{request.form.get("phone", "").strip()}'
        if _rate_limited(ip_key, max_calls=5, window_secs=600) or _rate_limited(phone_key, max_calls=3, window_secs=600):
            flash('Too many signup attempts. Please wait a few minutes and try again.')
            return render_template('reseller_signup.html'), 429

        name = request.form.get('name', '').strip()
        business_name = request.form.get('business_name', '').strip()
        phone = request.form.get('phone', '').strip()
        tier = request.form.get('tier', 'starter')
        password = request.form.get('password', '')
        confirm_password = request.form.get('confirm_password', '')

        if not name or not business_name or not phone or not password:
            flash('All fields are required.')
            return render_template('reseller_signup.html')

        cleaned_phone = database.clean_reseller_phone(phone)
        # Accept 07XXXXXXXX, 01XXXXXXXX, +2547XXXXXXXX, 2547XXXXXXXX, etc.
        # After normalisation we expect exactly 10 digits starting with 0.
        if not cleaned_phone.isdigit() or len(cleaned_phone) not in [10, 11] or not (cleaned_phone.startswith('07') or cleaned_phone.startswith('01')):
            flash('Invalid phone format. Please use 07XXXXXXXX format.')
            return render_template('reseller_signup.html')

        if len(password) < 8:
            flash('Password must be at least 8 characters long.')
            return render_template('reseller_signup.html')

        if password != confirm_password:
            flash('Passwords do not match.')
            return render_template('reseller_signup.html')

        existing = database.get_reseller_by_phone(cleaned_phone)
        if existing:
            flash('This phone number is already registered.')
            return render_template('reseller_signup.html')

        hashed_password = generate_password_hash(password)
        reseller_id = database.create_reseller_from_signup(name, cleaned_phone, business_name, hashed_password, tier=tier)

        session['reseller_id'] = reseller_id
        session.permanent = True  # keep reseller logged in for 7 days
        return redirect(url_for('reseller_onboarding'))

    return render_template('reseller_signup.html')


@app.route('/reseller/login', methods=['GET', 'POST'])
def reseller_login():
    if 'reseller_id' in session:
        return redirect(url_for('reseller_dashboard'))

    if request.method == 'POST':
        # CSRF protection
        if not _csrf_required():
            flash('Your session expired. Please try again.')
            return render_template('reseller_login.html'), 400

        # Rate limit: max 10 login attempts per IP per 10 minutes
        ip_key = f'login_ip:{request.remote_addr or "0.0.0.0"}'
        if _rate_limited(ip_key, max_calls=10, window_secs=600):
            flash('Too many login attempts. Please wait a few minutes and try again.')
            return render_template('reseller_login.html'), 429

        phone = request.form.get('phone', '').strip()
        password = request.form.get('password', '')

        if not phone or not password:
            flash('Phone and password are required.')
            return render_template('reseller_login.html')

        reseller = database.get_reseller_by_phone(phone)
        if reseller and reseller['password_hash'] and check_password_hash(reseller['password_hash'], password):
            session['reseller_id'] = reseller['id']
            session.permanent = True  # keep reseller logged in for 7 days
            return redirect(url_for('reseller_dashboard'))
        else:
            flash('Invalid phone or password.')
            return render_template('reseller_login.html')

    return render_template('reseller_login.html')


@app.route('/reseller/logout')
def reseller_logout():
    session.pop('reseller_id', None)
    return redirect(url_for('reseller_login'))


@app.route('/reseller/onboarding', methods=['GET', 'POST'])
@reseller_login_required
def reseller_onboarding():
    reseller = database.get_reseller_by_id(session['reseller_id'])
    if not reseller:
        session.pop('reseller_id', None)
        return redirect(url_for('reseller_login'))

    if reseller.get('onboarded'):
        return redirect(url_for('reseller_dashboard'))

    step = request.args.get('step', '1')
    router_info = None

    # --- Resume pending router (abandoned during prior onboarding attempt) ---
    pending_router = database.get_pending_router_for_reseller(reseller['id'])
    if pending_router and step == '1':
        # Only prompt resumption at step 1; if they're at step 2 or later they
        # are explicitly choosing to create a new router.
        session['onboarding_router_id'] = pending_router['id']
        session['onboarding_poll_key'] = pending_router['poll_key']
        session['onboarding_router_name'] = pending_router['name']
        base_url = request.url_root.rstrip('/')
        session['onboarding_setup_command'] = (
            f'/tool fetch url="{base_url}/setup/router-config/{pending_router["poll_key"]}.rsc" '
            f'dst-path=onspot-setup.rsc; :delay 2; /import file-name=onspot-setup.rsc; :delay 1; '
            f'/file remove [find name=onspot-setup.rsc]'
        )
        flash('You have an unfinished router setup. Continue where you left off?')
        return redirect(url_for('reseller_onboarding', step='installation'))

    if request.method == 'POST':
        if not _csrf_required():
            flash('Your session expired. Please try again.')
            return redirect(url_for('reseller_onboarding', step=step)), 400

        # Step 2: Add first router
        if step == '2':
            name = request.form.get('name', '').strip()
            location = request.form.get('location', '').strip()
            if not name or not location:
                flash('Router name and location are required.')
                return redirect(url_for('reseller_onboarding', step='2'))

            # If there's already a pending router (from a previous abandoned attempt),
            # reuse it rather than creating a duplicate record.
            existing = database.get_pending_router_for_reseller(reseller['id'])
            if existing:
                router_id = existing['id']
                poll_key = existing['poll_key']
                conn = database.get_db()
                cursor = conn.cursor()
                cursor.execute('UPDATE routers SET name = %s, location = %s WHERE id = %s',
                               (name, location, router_id))
                conn.commit()
                conn.close()
                flash('Updated your existing router setup. Continue with payment.')
            else:
                poll_key = str(uuid.uuid4())
                router_id = database.create_router(name, location, poll_key)
                conn = database.get_db()
                cursor = conn.cursor()
                cursor.execute('UPDATE routers SET reseller_id = %s, subscription_status = \'pending\' WHERE id = %s',
                               (reseller['id'], router_id))
                conn.commit()
                conn.close()

            base_url = request.url_root.rstrip('/')
            setup_command = (
                f'/tool fetch url="{base_url}/setup/router-config/{poll_key}.rsc" '
                f'dst-path=onspot-setup.rsc; :delay 2; /import file-name=onspot-setup.rsc; :delay 1; '
                f'/file remove [find name=onspot-setup.rsc]'
            )

            session['onboarding_router_id'] = router_id
            session['onboarding_poll_key'] = poll_key
            session['onboarding_router_name'] = name
            session['onboarding_setup_command'] = setup_command

            return redirect(url_for('reseller_onboarding', step='installation'))

        elif step == 'installation':
            install_type = request.form.get('install_type')  # 'self' or 'pro'
            router_id = session.get('onboarding_router_id')
            if not router_id:
                return redirect(url_for('reseller_onboarding', step='2'))

            raw_phone = (request.form.get('mpesa_phone') or reseller.get('phone') or '').strip()
            clean_phone = re.sub(r'[\s\-]+', '', raw_phone)
            if not re.match(r'^(\+?254|0)?[17]\d{8}$', clean_phone):
                flash('Please enter a valid M-Pesa phone number (e.g. 0712345678).')
                return redirect(url_for('reseller_onboarding', step='installation'))

            # First charge: initial subscription (KES 500)
            sub_amount = database.SUBSCRIPTION_FEE_MONTHLY
            sub_reference = f"sub_{router_id}_{int(time.time())}"
            database.create_subscription_payment(router_id, sub_amount, 'subscription', sub_reference)

            # Second charge (optional): installation fee (KES 500) if "done for you"
            inst_reference = None
            if install_type == 'pro':
                inst_amount = database.INSTALLATION_FEE_ONETIME
                inst_reference = f"inst_{router_id}_{int(time.time())}"
                database.create_subscription_payment(router_id, inst_amount, 'installation', inst_reference)

            # Trigger STK Push for the subscription first
            phone_formatted = format_mpesa_phone(clean_phone)
            headers = {'Authorization': f'Bearer {Config.PAYSTACK_SECRET_KEY}'}
            payload = {
                'email': reseller['email'] or f"{reseller['phone']}@onspot.com",
                'amount': sub_amount * 100,
                'reference': sub_reference,
                'mobile_money': {
                    'phone': phone_formatted,
                    'provider': 'mpesa'
                },
                'metadata': {'router_id': router_id, 'payment_type': 'subscription'}
            }

            try:
                resp = requests.post('https://api.paystack.co/charge', json=payload, headers=headers, timeout=30)
                data = resp.json()
                if data.get('status'):
                    session['onboarding_reference'] = sub_reference
                    session['onboarding_inst_reference'] = inst_reference
                    session['onboarding_payment_phone'] = phone_formatted
                    return redirect(url_for('reseller_onboarding', step='payment_wait'))
                else:
                    flash(f"Payment failed: {data.get('message', 'Unknown error')}")
            except Exception as e:
                logger.error(f"Onboarding payment exception: {e}")
                flash("Something went wrong with the payment request.")

            return redirect(url_for('reseller_onboarding', step='installation'))

    if step == '2_command':
        # Guard: ensure router_info is populated (redirect to step 1 if session is stale)
        router_name = session.get('onboarding_router_name')
        setup_cmd = session.get('onboarding_setup_command')
        poll_key = session.get('onboarding_poll_key')
        if not router_name or not setup_cmd:
            flash('Your session expired. Please start again.')
            return redirect(url_for('reseller_onboarding', step='1'))
        base_url = request.url_root.rstrip('/')
        cmd_v6 = (
            f'/tool fetch url="{base_url}/setup/router-config/{poll_key}.rsc" '
            f'dst-path=onspot-setup.rsc; :delay 2; /import file-name=onspot-setup.rsc; :delay 1; '
            f'/file remove [find name=onspot-setup.rsc]'
        ) if poll_key else setup_cmd
        cmd_v7 = (
            f'/tool fetch url="{base_url}/setup/router-config-v7/{poll_key}.rsc" '
            f'dst-path=onspot-setup.rsc; :delay 2; /import file-name=onspot-setup.rsc; :delay 1; '
            f'/file remove [find name=onspot-setup.rsc]'
        ) if poll_key else setup_cmd
        router_info = {
            'name': router_name,
            'setup_command': cmd_v7,
            'setup_command_v6': cmd_v6,
            'setup_command_v7': cmd_v7,
        }

    elif step == 'payment_wait':
        # Check payment status for both subscription and installation references
        sub_ref = session.get('onboarding_reference')
        inst_ref = session.get('onboarding_inst_reference')
        all_paid = True
        if sub_ref:
            pay = database.get_subscription_payment_by_reference(sub_ref)
            if not pay or pay['status'] != 'success':
                all_paid = False
        if inst_ref:
            pay = database.get_subscription_payment_by_reference(inst_ref)
            if not pay or pay['status'] != 'success':
                all_paid = False
        if all_paid and sub_ref:
            return redirect(url_for('reseller_onboarding', step='2_command'))

    elif step == '3':
        try:
            database.update_reseller_payout_details(
                reseller['id'],
                bank_name=reseller.get('settlement_bank'),
                account_name=reseller.get('settlement_account_name'),
                account_number=reseller.get('settlement_account_number')
            )
        except Exception as e:
            logger.error("Failed to save payout details for reseller %s: %s", _sanitize_log(reseller['id']), _sanitize_log(e))
        database.mark_reseller_onboarded(reseller['id'])

    return render_template('reseller_onboarding.html', step=step, reseller=reseller, router_info=router_info)


@app.route('/reseller/dashboard')
@reseller_login_required
def reseller_dashboard():
    reseller = database.get_reseller_by_id(session['reseller_id'])
    if not reseller:
        session.pop('reseller_id', None)
        return redirect(url_for('reseller_login'))
        
    if not reseller.get('onboarded'):
        return redirect(url_for('reseller_onboarding'))
        
    stats = database.get_reseller_stats(reseller['id'])
    transactions = database.get_reseller_transactions(reseller['id'], limit=20)
    
    router_count = database.get_reseller_router_count(reseller['id'])
    
    # Format transactions timestamps
    for tx in transactions:
        created_at = tx.get('created_at')
        if created_at is not None and not isinstance(created_at, str):
            tx['created_at'] = created_at.strftime("%Y-%m-%d %H:%M:%S")
            
    return render_template('reseller_dashboard.html', reseller=reseller, stats=stats, transactions=transactions, router_count=router_count)


@app.route('/reseller/sessions')
@reseller_login_required
def reseller_sessions():
    reseller = database.get_reseller_by_id(session['reseller_id'])
    if not reseller:
        session.pop('reseller_id', None)
        return redirect(url_for('reseller_login'))
    if not reseller.get('onboarded'):
        return redirect(url_for('reseller_onboarding'))

    sessions_list = database.get_reseller_sessions(reseller['id'], limit=50)
    
    # Format timestamps
    for s in sessions_list:
        if s.get('created_at') and not isinstance(s['created_at'], str):
            s['created_at'] = s['created_at'].strftime("%Y-%m-%d %H:%M:%S")
        if s.get('expires_at') and not isinstance(s['expires_at'], str):
            s['expires_at'] = s['expires_at'].strftime("%Y-%m-%d %H:%M:%S")

    return render_template('reseller_sessions.html', reseller=reseller, sessions=sessions_list)


@app.route('/reseller/routers')
@reseller_login_required
def reseller_routers():
    reseller = database.get_reseller_by_id(session['reseller_id'])
    if not reseller:
        session.pop('reseller_id', None)
        return redirect(url_for('reseller_login'))
    if not reseller.get('onboarded'):
        return redirect(url_for('reseller_onboarding'))

    routers = database.get_reseller_routers(reseller['id'])
    can_add_router = database.can_reseller_add_router(reseller['id'])
    router_count = database.get_reseller_router_count(reseller['id'])
    return render_template(
        'reseller_routers.html',
        reseller=reseller,
        routers=routers,
        can_add_router=can_add_router,
        router_count=router_count
    )


@app.route('/reseller/payout-request', methods=['POST'])
@reseller_login_required
def reseller_payout_request():
    amount = request.form.get('amount', '').strip()
    mpesa_number = request.form.get('mpesa_number', '').strip()

    if not amount or not mpesa_number:
        flash('Please enter an amount and M-Pesa number.')
        return redirect(url_for('reseller_dashboard'))

    try:
        amount = int(amount)
    except ValueError:
        flash('Amount must be a whole number.')
        return redirect(url_for('reseller_dashboard'))

    reseller = database.get_reseller_by_id(session['reseller_id'])
    if not reseller:
        session.pop('reseller_id', None)
        return redirect(url_for('reseller_login'))

    if amount < 500:
        flash('Minimum payout request is Ksh 500.')
        return redirect(url_for('reseller_dashboard'))

    if amount > reseller['balance_kes']:
        flash('You cannot request more than your available balance.')
        return redirect(url_for('reseller_dashboard'))

    database.record_reseller_payout(session['reseller_id'], amount=amount, mpesa_number=mpesa_number)
    flash('Payout request submitted successfully. We will process it shortly.')
    return redirect(url_for('reseller_payouts'))


@app.route('/reseller/payouts')
@reseller_login_required
def reseller_payouts():
    reseller = database.get_reseller_by_id(session['reseller_id'])
    if not reseller:
        session.pop('reseller_id', None)
        return redirect(url_for('reseller_login'))
    if not reseller.get('onboarded'):
        return redirect(url_for('reseller_onboarding'))

    payouts = database.get_reseller_payout_requests(reseller['id'])
    for p in payouts:
        if p.get('status') == 'processed':
            p['status_label'] = 'Complete'
            p['status_class'] = 'status-success'
        else:
            p['status_label'] = 'Pending'
            p['status_class'] = 'status-pending'

    return render_template('reseller_payouts.html', reseller=reseller, payouts=payouts)


@app.route('/reseller/packages')
@reseller_login_required
def reseller_packages():
    reseller = database.get_reseller_by_id(session['reseller_id'])
    if not reseller:
        session.pop('reseller_id', None)
        return redirect(url_for('reseller_login'))
    plans = database.get_reseller_plans(reseller['id'])
    return render_template('reseller_packages.html', reseller=reseller, plans=plans)


@app.route('/reseller/portal', methods=['GET', 'POST'])
@reseller_login_required
def reseller_portal_settings():
    reseller = database.get_reseller_by_id(session['reseller_id'])
    if not reseller:
        session.pop('reseller_id', None)
        return redirect(url_for('reseller_login'))

    if request.method == 'POST':
        if not _csrf_required():
            flash('Your session expired. Please try again.')
            return render_template(
                'reseller_portal_settings.html',
                reseller=reseller,
                portal_color=_portal_color_or_default(reseller.get('portal_primary_color'))
            ), 400

        portal_name = request.form.get('portal_name', '').strip()
        portal_welcome = request.form.get('portal_welcome', '').strip()
        portal_color = request.form.get('portal_primary_color', '').strip()
        sms_delivery = request.form.get('sms_delivery', 'page').strip()
        if sms_delivery not in ('page', 'request'):
            flash('Choose a valid access code delivery option.')
            return render_template(
                'reseller_portal_settings.html',
                reseller=reseller,
                portal_color=_portal_color_or_default(reseller.get('portal_primary_color')),
                sms_balance=database.get_sms_wallet_balance(reseller['id'])
            ), 400
        if len(portal_name) > 60 or len(portal_welcome) > 160:
            flash('Portal name must be 60 characters or fewer and welcome text 160 characters or fewer.')
            return render_template(
                'reseller_portal_settings.html',
                reseller=reseller,
                portal_color=_portal_color_or_default(reseller.get('portal_primary_color'))
            ), 400
        if not _HEX_COLOR_RE.fullmatch(portal_color):
            flash('Choose a valid six-digit hex color.')
            return render_template(
                'reseller_portal_settings.html',
                reseller=reseller,
                portal_color=_portal_color_or_default(reseller.get('portal_primary_color'))
            ), 400

        database.update_reseller_portal_settings(
            reseller['id'], portal_name or None, portal_welcome or None, portal_color
        )
        database.update_reseller_sms_delivery(reseller['id'], sms_delivery)
        flash('Portal settings saved.', 'success')
        return redirect(url_for('reseller_portal_settings'))

    return render_template(
        'reseller_portal_settings.html',
        reseller=reseller,
        portal_color=_portal_color_or_default(reseller.get('portal_primary_color')),
        sms_balance=database.get_sms_wallet_balance(reseller['id'])
    )


@app.route('/reseller/sms')
@reseller_login_required
def reseller_sms():
    reseller = database.get_reseller_by_id(session['reseller_id'])
    if not reseller:
        session.pop('reseller_id', None)
        return redirect(url_for('reseller_login'))
    packs = [
        {'amount': amount, 'units': units, 'per_text': amount / units}
        for amount, units in Config.SMS_TOPUP_PACKS
    ]
    return render_template(
        'reseller_sms.html',
        reseller=reseller,
        balance=database.get_sms_wallet_balance(reseller['id']),
        packs=packs,
        ledger=database.get_sms_ledger(reseller['id']),
        topups=database.get_recent_sms_topups(reseller['id']),
        sms_configured=sms.is_configured(),
        max_per_transaction=Config.SMS_MAX_PER_TRANSACTION
    )


@app.route('/reseller/sms/topup', methods=['POST'])
@reseller_login_required
def reseller_sms_topup():
    reseller = database.get_reseller_by_id(session['reseller_id'])
    if not reseller:
        session.pop('reseller_id', None)
        return redirect(url_for('reseller_login'))
    try:
        amount = int(request.form.get('amount', '0'))
    except ValueError:
        amount = 0
    units = dict(Config.SMS_TOPUP_PACKS).get(amount, 0)
    if units < 1:
        flash('Choose a valid top-up pack.')
        return redirect(url_for('reseller_sms'))
    if _rate_limited(f"sms_topup:{reseller['id']}", max_calls=3, window_secs=300):
        flash('Too many top-up attempts. Please wait a few minutes.')
        return redirect(url_for('reseller_sms'))

    reference = f"{SMS_TOPUP_PREFIX}{uuid.uuid4().hex}"
    database.create_sms_topup(reseller['id'], amount, units, reference)
    res = finoq.initiate_stk_push(
        phone=reseller.get('phone'),
        amount=amount,
        reference=reference,
        customer_name=reseller.get('business_name') or reseller.get('name') or 'Reseller'
    )
    if res.get('ok'):
        flash('M-Pesa prompt sent to your phone. Enter your PIN to add the credit.', 'success')
    else:
        database.fail_sms_topup(reference)
        flash(res.get('error') or 'Could not start the payment. Please try again.')
    return redirect(url_for('reseller_sms'))


@app.route('/reseller/sms/topup-status/<reference>')
@reseller_login_required
def reseller_sms_topup_status(reference):
    topup = database.get_sms_topup(reference)
    if not topup or topup['reseller_id'] != session['reseller_id']:
        return jsonify({'status': 'not_found'}), 404
    return jsonify({'status': topup['status']})


def _parse_speed_to_kbps(raw_value):
    value = int(str(raw_value).strip())
    return value if value > 1000 else value * 1024


@app.route('/reseller/packages/new', methods=['POST'])
@reseller_login_required
def reseller_packages_new():
    reseller_id = session['reseller_id']
    name = request.form.get('name', '').strip()
    price_kes = request.form.get('price_kes', '0').strip()
    duration_minutes = request.form.get('duration_minutes', '60').strip()
    download_speed_kbps = request.form.get('download_speed_kbps', '1024').strip()
    upload_speed_kbps = request.form.get('upload_speed_kbps', '512').strip()
    description = request.form.get('description', '').strip()
    if not name:
        flash('Package name is required.')
        return redirect(url_for('reseller_packages'))
    try:
        database.create_plan(
            name=name,
            price_kes=int(price_kes),
            duration_minutes=int(duration_minutes),
            download_speed_kbps=_parse_speed_to_kbps(download_speed_kbps),
            upload_speed_kbps=_parse_speed_to_kbps(upload_speed_kbps),
            description=description or None,
            is_active=True,
            reseller_id=reseller_id
        )
    except ValueError:
        flash('Price, duration, and speeds must be numbers.')
        return redirect(url_for('reseller_packages'))
    flash(f"Package '{name}' created successfully.")
    return redirect(url_for('reseller_packages'))


@app.route('/reseller/packages/<int:plan_id>/edit', methods=['POST'])
@reseller_login_required
def reseller_packages_edit(plan_id):
    reseller_id = session['reseller_id']
    plan = database.get_plan_by_id(plan_id)
    if not plan or plan.get('reseller_id') != reseller_id:
        flash('Package not found or access denied.', 'error')
        return redirect(url_for('reseller_packages'))
    name = request.form.get('name', '').strip()
    price_kes = request.form.get('price_kes', '0').strip()
    duration_minutes = request.form.get('duration_minutes', '60').strip()
    download_speed_kbps = request.form.get('download_speed_kbps', '1024').strip()
    upload_speed_kbps = request.form.get('upload_speed_kbps', '512').strip()
    description = request.form.get('description', '').strip()
    if not name:
        flash('Package name is required.')
        return redirect(url_for('reseller_packages'))
    try:
        database.update_plan(
            plan_id=plan_id,
            name=name,
            price_kes=int(price_kes),
            duration_minutes=int(duration_minutes),
            download_speed_kbps=_parse_speed_to_kbps(download_speed_kbps),
            upload_speed_kbps=_parse_speed_to_kbps(upload_speed_kbps),
            description=description or None,
            is_active=True,
            reseller_id=reseller_id
        )
    except ValueError:
        flash('Price, duration, and speeds must be numbers.')
        return redirect(url_for('reseller_packages'))
    flash(f"Package '{name}' updated successfully.")
    return redirect(url_for('reseller_packages'))


@app.route('/reseller/packages/<int:plan_id>/delete', methods=['POST'])
@reseller_login_required
def reseller_packages_delete(plan_id):
    database.delete_plan(plan_id)
    flash('Package removed successfully.')
    return redirect(url_for('reseller_packages'))


@app.route('/reseller/routers/add', methods=['POST'])
@reseller_login_required
def reseller_routers_add():
    if not database.can_reseller_add_router(session['reseller_id']):
        return jsonify({
            'error': 'You have reached the router limit for your plan. Please upgrade to add more.'
        }), 403
        
    name = request.form.get('name', '').strip()
    location = request.form.get('location', '').strip()
    if not name or not location:
        return jsonify({'error': 'Name and location are required.'}), 400
        
    poll_key = str(uuid.uuid4())
    router_id = database.create_router(name, location, poll_key)
    
    # Link router to reseller
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute('UPDATE routers SET reseller_id = %s WHERE id = %s', (session['reseller_id'], router_id))
    conn.commit()
    conn.close()
    
    base_url = request.url_root.rstrip('/')
    setup_command_v6 = (
        f'/tool fetch url="{base_url}/setup/router-config/{poll_key}.rsc" '
        f'dst-path=onspot-setup.rsc; :delay 2; /import file-name=onspot-setup.rsc; :delay 1; '
        f'/file remove [find name=onspot-setup.rsc]'
    )
    setup_command_v7 = (
        f'/tool fetch url="{base_url}/setup/router-config-v7/{poll_key}.rsc" '
        f'dst-path=onspot-setup.rsc; :delay 2; /import file-name=onspot-setup.rsc; :delay 1; '
        f'/file remove [find name=onspot-setup.rsc]'
    )
    
    return jsonify({
        'id': router_id,
        'name': name,
        'location': location,
        'status': 'offline',
        'poll_key': poll_key,
        'setup_command': setup_command_v7,
        'setup_command_v6': setup_command_v6,
        'setup_command_v7': setup_command_v7
    })


@app.route('/reseller/routers/<int:router_id>/edit', methods=['POST'])
@reseller_login_required
def reseller_routers_edit(router_id):
    name = request.form.get('name', '').strip()
    location = request.form.get('location', '').strip()
    if not name or not location:
        return jsonify({'error': 'Name and location are required.'}), 400
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT id FROM routers WHERE id = %s AND reseller_id = %s AND status IS DISTINCT FROM 'deleted'", (router_id, session['reseller_id']))
    router = cursor.fetchone()
    if not router:
        conn.close()
        return jsonify({'error': 'Router not found or access denied.'}), 404
    cursor.execute('UPDATE routers SET name = %s, location = %s WHERE id = %s', (name, location, router_id))
    conn.commit()
    conn.close()
    return jsonify({'ok': True, 'name': name, 'location': location})


@app.route('/reseller/routers/<int:router_id>/delete', methods=['POST'])
@reseller_login_required
def reseller_routers_delete(router_id):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT id FROM routers WHERE id = %s AND reseller_id = %s AND status IS DISTINCT FROM 'deleted'",
        (router_id, session['reseller_id'])
    )
    router = cursor.fetchone()
    if not router:
        conn.close()
        return jsonify({'error': 'Router not found or access denied.'}), 404
    # Keep the historical row because sessions, transactions, and vouchers may
    # reference it; all active lists and portal lookups exclude deleted routers.
    cursor.execute('UPDATE routers SET status = %s, reseller_id = NULL WHERE id = %s', ('deleted', router_id))
    conn.commit()
    conn.close()
    return jsonify({'ok': True})


@app.route('/reseller/setup-command/<int:router_id>')
@reseller_login_required
def reseller_setup_command(router_id):
    conn = database.get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('SELECT * FROM routers WHERE id = %s AND reseller_id = %s', (router_id, session['reseller_id']))
    router = cursor.fetchone()
    conn.close()
    
    if not router:
        return jsonify({'error': 'Router not found or access denied.'}), 403
        
    poll_key = router['poll_key']
    base_url = request.url_root.rstrip('/')
    setup_command_v6 = (
        f'/tool fetch url="{base_url}/setup/router-config/{poll_key}.rsc" '
        f'dst-path=onspot-setup.rsc; :delay 2; /import file-name=onspot-setup.rsc; :delay 1; '
        f'/file remove [find name=onspot-setup.rsc]'
    )
    setup_command_v7 = (
        f'/tool fetch url="{base_url}/setup/router-config-v7/{poll_key}.rsc" '
        f'dst-path=onspot-setup.rsc; :delay 2; /import file-name=onspot-setup.rsc; :delay 1; '
        f'/file remove [find name=onspot-setup.rsc]'
    )
    return jsonify({
        'setup_command': setup_command_v7,
        'setup_command_v6': setup_command_v6,
        'setup_command_v7': setup_command_v7,
        'poll_key': poll_key
    })


# --- Reseller Vouchers ---

@app.route('/reseller/vouchers')
@reseller_login_required
def reseller_vouchers():
    reseller = database.get_reseller_by_id(session['reseller_id'])
    if not reseller:
        session.pop('reseller_id', None)
        return redirect(url_for('reseller_login'))
    batches = database.get_voucher_batches(reseller['id'])
    quota = database.get_voucher_quota(reseller['id'])
    outstanding = database.count_outstanding_vouchers(reseller['id'])
    plans = database.get_plans_for_reseller(reseller['id'])
    return render_template(
        'reseller_vouchers.html',
        reseller=reseller,
        batches=batches,
        quota=quota,
        outstanding=outstanding,
        plans=plans
    )


@app.route('/reseller/vouchers/generate', methods=['POST'])
@reseller_login_required
def reseller_vouchers_generate():
    reseller_id = session['reseller_id']
    plan_id = request.form.get('plan_id', '').strip()
    quantity_raw = request.form.get('quantity', '1').strip()
    expires_in_days_raw = request.form.get('expires_in_days', '30').strip()
    try:
        plan_id = int(plan_id)
        quantity = int(quantity_raw)
        expires_in_days = int(expires_in_days_raw)
    except ValueError:
        flash('Please enter valid numbers for quantity and expiry.')
        return redirect(url_for('reseller_vouchers'))
    try:
        batch_id = database.create_voucher_batch(reseller_id, plan_id, quantity, expires_in_days)
        flash(f'{quantity} voucher(s) generated successfully. Cost deducted from your balance.')
        return redirect(url_for('reseller_voucher_detail', batch_id=batch_id))
    except VoucherError as e:
        flash(str(e))
        return redirect(url_for('reseller_vouchers'))


@app.route('/reseller/vouchers/<int:batch_id>')
@reseller_login_required
def reseller_voucher_detail(batch_id):
    reseller = database.get_reseller_by_id(session['reseller_id'])
    if not reseller:
        session.pop('reseller_id', None)
        return redirect(url_for('reseller_login'))
    batch, vouchers = database.get_voucher_batch_detail(batch_id, reseller['id'])
    if not batch:
        flash('Batch not found.')
        return redirect(url_for('reseller_vouchers'))
    return render_template('reseller_voucher_detail.html', reseller=reseller, batch=batch, vouchers=vouchers)


@app.route('/reseller/vouchers/<int:voucher_id>/void', methods=['POST'])
@reseller_login_required
def reseller_voucher_void(voucher_id):
    reseller_id = session['reseller_id']
    success = database.void_voucher(voucher_id, reseller_id)
    if success:
        flash('Voucher voided successfully.')
    else:
        flash('Could not void voucher — it may already be redeemed or expired.')
    return redirect(request.referrer or url_for('reseller_vouchers'))


# --- Reseller Trusted Devices ---

@app.route('/reseller/trusted-devices')
@reseller_login_required
def reseller_trusted_devices():
    reseller = database.get_reseller_by_id(session['reseller_id'])
    if not reseller:
        session.pop('reseller_id', None)
        return redirect(url_for('reseller_login'))
    devices = database.get_trusted_devices('reseller', reseller['id'])
    return render_template('reseller_trusted_devices.html', reseller=reseller, devices=devices)


@app.route('/reseller/trusted-devices', methods=['POST'])
@reseller_login_required
def reseller_trusted_devices_add():
    reseller_id = session['reseller_id']
    mac = request.form.get('mac_address', '').strip().upper()
    label = request.form.get('label', '').strip()
    if not _valid_mac(mac):
        flash('Invalid MAC address format. Use XX:XX:XX:XX:XX:XX.')
        return redirect(url_for('reseller_trusted_devices'))
    if not label:
        flash('A label is required.')
        return redirect(url_for('reseller_trusted_devices'))
    try:
        database.add_trusted_device(mac, 'reseller', reseller_id, label, created_by=reseller_id)
        flash(f'Trusted device "{label}" added.')
    except ValueError as e:
        flash(str(e))
    return redirect(url_for('reseller_trusted_devices'))


@app.route('/reseller/trusted-devices/<int:device_id>/delete', methods=['POST'])
@reseller_login_required
def reseller_trusted_devices_delete(device_id):
    reseller_id = session['reseller_id']
    deleted = database.delete_trusted_device(device_id, 'reseller', reseller_id)
    if deleted:
        flash('Trusted device removed.')
    else:
        flash('Device not found or access denied.')
    return redirect(url_for('reseller_trusted_devices'))

# --- Admin ---

@app.route('/admin')
@require_admin_session
def admin():
    stats = database.get_dashboard_stats()
    active = database.get_active_sessions()
    
    # Format created_at for recent transactions if they are datetime objects
    for tx in stats.get('recent_transactions', []):
        created_at = tx.get('created_at')
        if created_at is not None and not isinstance(created_at, str):
            tx['created_at'] = created_at.strftime("%Y-%m-%d %H:%M:%S")

    # Format attempt_at for recent billing attempts
    for ba in stats.get('recent_billing_attempts', []):
        attempt_at = ba.get('attempt_at')
        if attempt_at is not None and not isinstance(attempt_at, str):
            ba['attempt_at'] = attempt_at.strftime("%Y-%m-%d %H:%M:%S")
            
    now = datetime.now()
    active_view = []
    for s in active:
        expires = s.get('expires_at')
        if not expires:
            continue
        if isinstance(expires, str):
            try:
                expires = datetime.strptime(expires, "%Y-%m-%d %H:%M:%S")
            except ValueError:
                pass
        
        if isinstance(expires, datetime):
            expires_naive = expires.replace(tzinfo=None)
            if expires_naive > now:
                remaining = expires_naive - now
                active_view.append({
                    'mac': s.get('mac_address', ''),
                    'plan': s.get('plan_name', 'Default'),
                    'router_name': s.get('router_name') or 'Direct/Default',
                    'router_location': s.get('router_location') or 'HQ',
                    'reseller_name': s.get('reseller_name') or 'Direct',
                    'expires_at': expires_naive.strftime("%Y-%m-%d %H:%M:%S"),
                    'remaining': str(remaining).split('.')[0]
                })
            
    return render_template('admin.html', stats=stats, sessions=active_view)

@app.route('/admin/routers')
@require_admin_session
def admin_routers():
    routers = database.get_all_routers()
    return render_template('admin_routers.html', routers=routers)

@app.route('/api/routers/<int:router_id>/update-poller', methods=['POST'])
@require_admin_session
def trigger_poller_update(router_id):
    # Poller updater has been disabled per admin request.
    return jsonify({'status': 'disabled', 'message': 'Poller updater disabled on server'}), 410


@app.route('/api/routers/<int:router_id>/force-poller-update', methods=['POST'])
@require_admin_session
def force_poller_update(router_id):
    # Poller updater has been disabled per admin request.
    return jsonify({'status': 'disabled', 'message': 'Poller updater disabled on server'}), 410

@app.route('/admin/routers/<int:router_id>/subscription', methods=['POST'])
@require_admin_session
def admin_router_subscription(router_id):
    action = request.form.get('action')
    if action == 'mark_installation_paid':
        database.update_router_subscription_success(router_id, 'installation')
        database.sync_subscription_registry(router_id)
        flash('Installation fee marked as paid.')
    elif action == 'unmark_installation_paid':
        database.unmark_installation_fee(router_id)
        database.sync_subscription_registry(router_id)
        flash('Installation fee unmarked.')
    elif action == 'suspend':
        database.set_router_subscription_status(router_id, 'suspended')
        database.sync_subscription_registry(router_id)
        flash('Router subscription suspended.')
    elif action == 'reactivate':
        database.set_router_subscription_status(router_id, 'active')
        database.sync_subscription_registry(router_id)
        flash('Router subscription reactivated.')
    elif action == 'renew_subscription':
        database.update_router_subscription_success(router_id, 'subscription')
        database.sync_subscription_registry(router_id)
        flash('Subscription renewed for 1 month.')
    elif action == 'retry_charge':
        router = database.get_router_by_id(router_id)
        if router:
            if initiate_subscription_charge(router):
                flash('STK Push for subscription sent to reseller.')
            else:
                flash('Failed to initiate subscription charge.', 'error')
    return redirect(request.referrer or url_for('admin_resellers_subscriptions'))

@app.route('/reseller/routers/<int:router_id>/retry-payment', methods=['POST'])
@reseller_login_required
def reseller_router_retry_payment(router_id):
    router = database.get_router_by_id(router_id)
    if not router or router['reseller_id'] != session['reseller_id']:
        flash('Router not found or access denied.', 'error')
        return redirect(url_for('reseller_routers'))
    
    if initiate_subscription_charge(router):
        flash('STK Push sent to your phone. Please enter your PIN to pay.')
    else:
        flash('Failed to initiate charge. Please contact support.', 'error')
    return redirect(url_for('reseller_routers'))

@app.route('/admin/packages')
@require_admin_session
def admin_packages():
    plans = database.get_all_plans()
    return render_template('admin_packages.html', plans=plans)

@app.route('/admin/packages/new', methods=['POST'])
@require_admin_session
def admin_packages_new():
    name = request.form.get('name', '').strip()
    price_kes = request.form.get('price_kes', '0').strip()
    duration_minutes = request.form.get('duration_minutes', '60').strip()
    download_speed_kbps = request.form.get('download_speed_kbps', '1024').strip()
    upload_speed_kbps = request.form.get('upload_speed_kbps', '512').strip()
    description = request.form.get('description', '').strip()
    if not name:
        flash('Package name is required.', 'error')
        return redirect(url_for('admin_packages'))
    try:
        database.create_plan(
            name=name,
            price_kes=int(price_kes),
            duration_minutes=int(duration_minutes),
            download_speed_kbps=_parse_speed_to_kbps(download_speed_kbps),
            upload_speed_kbps=_parse_speed_to_kbps(upload_speed_kbps),
            description=description or None,
            is_active=True
        )
    except ValueError:
        flash('Price, duration, and speeds must be numbers.', 'error')
        return redirect(url_for('admin_packages'))
    flash(f"Package '{name}' created successfully.", 'success')
    return redirect(url_for('admin_packages'))

@app.route('/admin/packages/<int:plan_id>/edit', methods=['POST'])
@require_admin_session
def admin_packages_edit(plan_id):
    name = request.form.get('name', '').strip()
    price_kes = request.form.get('price_kes', '0').strip()
    duration_minutes = request.form.get('duration_minutes', '60').strip()
    download_speed_kbps = request.form.get('download_speed_kbps', '1024').strip()
    upload_speed_kbps = request.form.get('upload_speed_kbps', '512').strip()
    description = request.form.get('description', '').strip()
    if not name:
        flash('Package name is required.', 'error')
        return redirect(url_for('admin_packages'))
    try:
        database.update_plan(
            plan_id=plan_id,
            name=name,
            price_kes=int(price_kes),
            duration_minutes=int(duration_minutes),
            download_speed_kbps=_parse_speed_to_kbps(download_speed_kbps),
            upload_speed_kbps=_parse_speed_to_kbps(upload_speed_kbps),
            description=description or None,
            is_active=True
        )
    except ValueError:
        flash('Price, duration, and speeds must be numbers.', 'error')
        return redirect(url_for('admin_packages'))
    flash(f"Package '{name}' updated successfully.", 'success')
    return redirect(url_for('admin_packages'))

@app.route('/admin/packages/<int:plan_id>/delete', methods=['POST'])
@require_admin_session
def admin_packages_delete(plan_id):
    database.delete_plan(plan_id)
    flash('Package removed successfully.', 'success')
    return redirect(url_for('admin_packages'))


# --- Admin Trusted Devices ---

@app.route('/admin/trusted-devices')
@require_admin_session
def admin_trusted_devices():
    devices = database.get_trusted_devices('platform_admin')
    return render_template('admin_trusted_devices.html', devices=devices)


@app.route('/admin/trusted-devices', methods=['POST'])
@require_admin_session
def admin_trusted_devices_add():
    mac = request.form.get('mac_address', '').strip().upper()
    label = request.form.get('label', '').strip()
    if not _valid_mac(mac):
        flash('Invalid MAC address format. Use XX:XX:XX:XX:XX:XX.', 'error')
        return redirect(url_for('admin_trusted_devices'))
    if not label:
        flash('A label is required.', 'error')
        return redirect(url_for('admin_trusted_devices'))
    try:
        # created_by = 0 sentinel for platform_admin (no reseller ID)
        database.add_trusted_device(mac, 'platform_admin', None, label, created_by=0)
        flash(f'Trusted device "{label}" added (platform-wide).', 'success')
    except ValueError as e:
        flash(str(e), 'error')
    return redirect(url_for('admin_trusted_devices'))


@app.route('/admin/trusted-devices/<int:device_id>/delete', methods=['POST'])
@require_admin_session
def admin_trusted_devices_delete(device_id):
    deleted = database.delete_trusted_device(device_id, 'platform_admin')
    if deleted:
        flash('Trusted device removed.', 'success')
    else:
        flash('Device not found.', 'error')
    return redirect(url_for('admin_trusted_devices'))

@app.route('/admin/routers/new', methods=['POST'])
@require_admin_session
def admin_routers_new():
    name = request.form.get('name')
    location = request.form.get('location')
    if not name or not location:
        flash("Name and location are required.", 'error')
        return redirect(url_for('admin_routers'))
    poll_key = str(uuid.uuid4())
    database.create_router(name, location, poll_key, site_type='owned')
    flash(f"Router '{name}' added to company fleet successfully.", 'success')
    return redirect(url_for('admin_routers'))

@app.route('/admin/routers/<int:router_id>/delete', methods=['POST'])
@require_admin_session
def admin_routers_delete(router_id):
    database.delete_owned_router(router_id)
    flash('Router removed from company fleet.', 'success')
    return redirect(url_for('admin_routers'))

@app.route('/admin/routers/<int:router_id>')
@require_admin_session
def admin_site_detail(router_id):
    router = database.get_router_by_id(router_id)
    if not router or router.get('status') == 'deleted':
        flash('Site not found or removed.', 'error')
        return redirect(url_for('admin_routers'))
    financials = database.get_site_financials(router_id)
    now_cutoff = datetime.now() - timedelta(minutes=3)
    return render_template('admin_site_detail.html', router=router, financials=financials, now_cutoff=now_cutoff)

@app.route('/admin/routers/<int:router_id>/details')
@require_admin_session
def admin_router_details_json(router_id):
    router = database.get_router_by_id(router_id)
    if not router or router.get('status') == 'deleted':
        return jsonify({'error': 'Site not found or removed.'}), 404
    financials = database.get_site_financials(router_id) or {}
    expenses_list = []
    for e in (financials.get('expenses') or [])[:5]:
        expenses_list.append({
            'id': e.get('id'),
            'title': e.get('title'),
            'category': e.get('category'),
            'amount': float(e.get('amount') or 0),
            'status': e.get('status'),
            'due_date': str(e.get('due_date') or '')
        })
    last_seen = router.get('last_seen')
    last_seen_str = last_seen.strftime('%Y-%m-%d %H:%M') if hasattr(last_seen, 'strftime') else (str(last_seen) if last_seen else 'Never connected')
    return jsonify({
        'router': {
            'id': router['id'],
            'name': router.get('name'),
            'location': router.get('location') or 'Unassigned Site',
            'poll_key': router.get('poll_key'),
            'is_online': bool(router.get('is_online')),
            'last_seen': last_seen_str,
            'site_type': router.get('site_type') or 'owned'
        },
        'financials': {
            'month_revenue': float(financials.get('month_revenue') or 0),
            'month_expenses': float(financials.get('month_expenses') or 0),
            'month_net': float(financials.get('month_net') or 0),
            'total_revenue': float(financials.get('total_revenue') or 0),
            'total_expenses': float(financials.get('total_expenses') or 0),
            'total_net': float(financials.get('total_net') or 0),
            'expenses': expenses_list
        }
    })

@app.route('/admin/expenses')
@require_admin_session
def admin_expenses():
    site_id_raw = request.args.get('site_id')
    site_id = int(site_id_raw) if site_id_raw and site_id_raw.isdigit() else None
    status = request.args.get('status') or 'all'
    category = request.args.get('category') or 'all'

    expenses = database.get_all_expenses(site_id=site_id, status=status, category=category)
    summary = database.get_expenses_summary()
    sites = database.get_all_routers()

    return render_template(
        'admin_expenses.html',
        expenses=expenses,
        summary=summary,
        sites=sites,
        current_site_id=site_id,
        current_status=status,
        current_category=category
    )

@app.route('/admin/expenses/new', methods=['POST'])
@require_admin_session
def admin_expenses_new():
    site_id = request.form.get('site_id')
    category = request.form.get('category')
    amount = request.form.get('amount')
    frequency = request.form.get('frequency', 'one_off')
    due_date = request.form.get('due_date')
    note = request.form.get('note', '').strip()
    status = request.form.get('status', 'pending')

    if not site_id or not category or not amount or not due_date:
        flash('Please fill in all required expense fields.', 'error')
        return redirect(url_for('admin_expenses'))

    try:
        amount_val = float(amount)
        if amount_val <= 0:
            raise ValueError()
    except ValueError:
        flash('Please enter a valid expense amount.', 'error')
        return redirect(url_for('admin_expenses'))

    paid_date = datetime.now().date() if status == 'paid' else None
    database.create_expense(
        site_id=int(site_id),
        category=category,
        amount=amount_val,
        frequency=frequency,
        due_date=due_date,
        note=note,
        status=status,
        paid_date=paid_date
    )
    flash('Expense recorded successfully.', 'success')
    referrer = request.referrer
    if referrer and '/admin/routers/' in referrer:
        return redirect(referrer)
    return redirect(url_for('admin_expenses'))

@app.route('/admin/expenses/<int:expense_id>/pay', methods=['POST'])
@require_admin_session
def admin_expenses_pay(expense_id):
    database.mark_expense_paid(expense_id)
    flash('Expense marked as paid.', 'success')
    return redirect(request.referrer or url_for('admin_expenses'))

@app.route('/admin/expenses/<int:expense_id>/edit', methods=['POST'])
@require_admin_session
def admin_expenses_edit(expense_id):
    category = request.form.get('category')
    amount = request.form.get('amount')
    frequency = request.form.get('frequency', 'one_off')
    due_date = request.form.get('due_date')
    note = request.form.get('note', '').strip()
    status = request.form.get('status')

    try:
        amount_val = float(amount)
    except (TypeError, ValueError):
        flash('Invalid amount.', 'error')
        return redirect(request.referrer or url_for('admin_expenses'))

    paid_date = datetime.now().date() if status == 'paid' else None
    database.update_expense(expense_id, category, amount_val, frequency, due_date, note, status=status, paid_date=paid_date)
    flash('Expense updated successfully.', 'success')
    return redirect(request.referrer or url_for('admin_expenses'))

@app.route('/admin/expenses/<int:expense_id>/delete', methods=['POST'])
@require_admin_session
def admin_expenses_delete(expense_id):
    database.delete_expense(expense_id)
    flash('Expense deleted.', 'success')
    return redirect(request.referrer or url_for('admin_expenses'))

@app.route('/admin/resellers')
@require_admin_session
def admin_resellers():
    resellers = database.get_all_resellers()
    payout_requests = database.get_reseller_payout_requests()
    return render_template(
        'admin_resellers.html',
        resellers=resellers,
        payout_requests=payout_requests,
        active_page='resellers'
    )

@app.route('/admin/resellers/new', methods=['POST'])
@require_admin_session
def admin_resellers_new():
    name = request.form.get('name')
    phone = request.form.get('phone')
    email = request.form.get('email') or f"{phone}@reseller.onspot.com"
    commission = request.form.get('commission_percent', 10)
    bank_name = request.form.get('bank_name', '').strip()
    account_name = request.form.get('account_name', '').strip()
    account_number = request.form.get('account_number', '').strip()
    if not name or not phone:
        flash("Name and phone are required.", 'error')
        return redirect(url_for('admin_resellers'))
    try:
        commission = int(commission)
    except ValueError:
        commission = 10
    reseller_id = database.create_reseller_from_admin(name, phone, email, commission_percent=int(commission))
    database.update_reseller_payout_details(
        reseller_id,
        bank_name=bank_name or None,
        account_name=account_name or None,
        account_number=account_number or None
    )
    flash(f"Reseller '{name}' created successfully.", 'success')
    return redirect(url_for('admin_resellers'))

@app.route('/admin/resellers/payout', methods=['POST'])
@require_admin_session
def admin_resellers_payout():
    reseller_id = request.form.get('reseller_id')
    if not reseller_id:
        flash("Reseller ID is required.", 'error')
        return redirect(url_for('admin_resellers'))
    try:
        reseller_id = int(reseller_id)
        success = database.record_reseller_payout(reseller_id)
        if success:
            flash("Payout request created successfully.", 'success')
        else:
            flash("Payout request failed. Reseller not found or balance is too low.", 'error')
    except Exception as e:
        logger.error(f"Payout exception: {e}")
        flash(f"Payout failed: {e}", 'error')
    return redirect(url_for('admin_resellers'))


@app.route('/admin/resellers/<int:reseller_id>/reset-password', methods=['POST'])
@require_admin_session
def admin_reseller_reset_password(reseller_id):
    new_password = request.form.get('new_password', '')
    confirm_password = request.form.get('confirm_password', '')
    if len(new_password) < 8:
        flash('Password must be at least 8 characters.', 'error')
        return redirect(url_for('admin_resellers'))
    if new_password != confirm_password:
        flash('Passwords do not match.', 'error')
        return redirect(url_for('admin_resellers'))
    reseller = database.get_reseller_by_id(reseller_id)
    if not reseller:
        flash('Reseller not found.', 'error')
        return redirect(url_for('admin_resellers'))
    database.update_reseller_password(reseller_id, generate_password_hash(new_password))
    logger.info('Admin reset password for reseller id=%s (%s)', reseller_id, _sanitize_log(reseller.get('name', '')))
    flash(f"Password for {reseller['name']} has been reset.", 'success')
    return redirect(url_for('admin_resellers'))


@app.route('/admin/payouts/<int:payout_id>/mark-processed', methods=['POST'])
@require_admin_session
def admin_mark_payout_processed(payout_id):
    database.mark_reseller_payout_processed(payout_id)
    flash('Payout marked as processed.', 'success')
    return redirect(request.referrer or url_for('admin_resellers'))


@app.route('/admin/resellers/sms')
@require_admin_session
def admin_resellers_sms():
    overview = database.get_admin_reseller_sms_overview()
    packs = [
        {'amount': amount, 'units': units, 'per_text': amount / units}
        for amount, units in Config.SMS_TOPUP_PACKS
    ]
    return render_template(
        'admin_resellers_sms.html',
        wallets=overview['wallets'],
        topups=overview['topups'],
        outbox=overview['outbox'],
        packs=packs,
        sms_configured=sms.is_configured(),
        active_page='resellers_sms'
    )


@app.route('/admin/resellers/sms/credit', methods=['POST'])
@require_admin_session
def admin_resellers_sms_credit():
    try:
        reseller_id = int(request.form.get('reseller_id', '0'))
        units = int(request.form.get('units', '0'))
        amount_kes = int(request.form.get('amount_kes', '0') or '0')
    except ValueError:
        flash('Invalid reseller, units, or amount.', 'error')
        return redirect(url_for('admin_resellers_sms'))

    if reseller_id <= 0 or units <= 0 or units > 50000:
        flash('Units must be between 1 and 50,000.', 'error')
        return redirect(url_for('admin_resellers_sms'))
    if amount_kes < 0:
        amount_kes = 0

    if database.admin_credit_reseller_sms(reseller_id, units, amount_kes=amount_kes):
        flash(f'Credited {units:,} SMS units to reseller wallet.', 'success')
    else:
        flash('Reseller not found.', 'error')
    return redirect(url_for('admin_resellers_sms'))


@app.route('/admin/resellers/subscriptions')
@require_admin_session
def admin_resellers_subscriptions():
    data = database.get_admin_reseller_subscriptions()
    return render_template(
        'admin_resellers_subscriptions.html',
        subscriptions=data['subscriptions'],
        payments=data['payments'],
        attempts=data['attempts'],
        active_page='resellers_subscriptions'
    )


@app.route('/admin/resellers/routers')
@require_admin_session
def admin_resellers_routers():
    routers = database.get_reseller_routers_admin()
    return render_template(
        'admin_resellers_routers.html',
        routers=routers,
        active_page='resellers_routers'
    )

# --- Setup / Auto-config Routes ---

@app.route('/setup/router-config.rsc')
@app.route('/setup/router-config/<poll_key>.rsc')
@app.route('/setup/router-config-v7.rsc')
@app.route('/setup/router-config-v7/<poll_key>.rsc')
def setup_router_config(poll_key=None):
    if not poll_key:
        poll_key = request.args.get('key', Config.POLL_SECRET_KEY)
    
    is_v7 = request.path.startswith('/setup/router-config-v7') or request.args.get('v') == '7' or request.args.get('version') in ['7', 'v7']

    # Update router status and last_seen
    router = database.get_router_by_poll_key(poll_key)
    if router:
        database.update_router_last_seen(router['id'])
        
    base_url = request.url_root.rstrip('/')
    template_name = 'scripts/router-config-v7.rsc' if is_v7 else 'scripts/router-config.rsc'
    script = render_template(
        template_name,
        base_url=base_url,
        poll_key=poll_key,
    )
    return Response(script, mimetype='text/plain')


@app.route('/setup/poller.rsc')
@app.route('/setup/poller/<poll_key>.rsc')
@app.route('/setup/poller-v7.rsc')
@app.route('/setup/poller-v7/<poll_key>.rsc')
def setup_poller(poll_key=None):
    is_v7 = request.path.startswith('/setup/poller-v7') or request.args.get('v') == '7' or request.args.get('version') in ['7', 'v7']
    base_url = request.url_root.rstrip('/')
    template_name = 'scripts/poller-v7.rsc' if is_v7 else 'scripts/poller.rsc'
    script = render_template(
        template_name,
        base_url=base_url,
        poll_key=poll_key or request.args.get('key', Config.POLL_SECRET_KEY),
    )
    return Response(script, mimetype='text/plain')


@app.route('/setup/poller-updater.rsc')
@app.route('/setup/poller-updater/<poll_key>.rsc')
@app.route('/setup/poller-updater-v7.rsc')
@app.route('/setup/poller-updater-v7/<poll_key>.rsc')
def setup_poller_updater(poll_key=None):
    base_url = request.url_root.rstrip('/')
    script = render_template(
        'scripts/poller-updater-v7.rsc',
        base_url=base_url,
        poll_key=poll_key or request.args.get('key', Config.POLL_SECRET_KEY),
    )
    return Response(script, mimetype='text/plain')


@app.route('/setup/poller-stub.rsc')
@app.route('/setup/poller-stub/<poll_key>.rsc')
def setup_poller_stub(poll_key=None):
    base_url = request.url_root.rstrip('/')
    script = render_template(
        'scripts/poller-stub.rsc',
        base_url=base_url,
        poll_key=poll_key or request.args.get('key', Config.POLL_SECRET_KEY),
    )
    return Response(script, mimetype='text/plain')


@app.route('/setup/update-poller.rsc')
@app.route('/setup/update-poller/<poll_key>.rsc')
def setup_update_poller(poll_key=None):
    # Update-poller endpoint disabled — poller updater removed from server.
    return Response('# Update poller disabled on server\n', mimetype='text/plain', status=410)


@app.route('/setup/rollback-poller.rsc')
@app.route('/setup/rollback-poller/<poll_key>.rsc')
def setup_rollback_poller(poll_key=None):
    # Rollback disabled
    return Response('# Rollback poller disabled on server\n', mimetype='text/plain', status=410)


@app.route('/setup/login.html')
@app.route('/setup/login/<poll_key>.html')
def setup_login_html(poll_key=None):
    base_url = request.url_root.rstrip('/')
    router = database.get_router_by_poll_key(poll_key) if poll_key else None
    router_query = f"&router_id={router['id']}" if router else ""
    html = f'''<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Onspot WiFi</title>
  <link href="https://fonts.googleapis.com/css2?family=Outfit:wght@300;400;600;700&display=swap" rel="stylesheet">
  <style>
    *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      font-family: "Outfit", sans-serif;
      background: #0a1a14;
      color: #fff;
      min-height: 100vh;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      overflow: hidden;
    }}
    .blob {{
      position: absolute;
      filter: blur(80px);
      z-index: -1;
      opacity: 0.6;
    }}
    .blob-1 {{
      top: -10%; left: -10%;
      width: 300px; height: 300px;
      background: #1D9E75;
      animation: drift 15s infinite alternate ease-in-out;
    }}
    .blob-2 {{
      bottom: -10%; right: -10%;
      width: 400px; height: 400px;
      background: #0c4d37;
      animation: drift 20s infinite alternate-reverse ease-in-out;
    }}
    @keyframes drift {{
      0% {{ transform: translate(0, 0) scale(1); }}
      100% {{ transform: translate(50px, 50px) scale(1.1); }}
    }}
    .card {{
      background: rgba(255, 255, 255, 0.03);
      border: 1px solid rgba(255, 255, 255, 0.05);
      border-radius: 24px;
      padding: 3rem 2rem;
      text-align: center;
      backdrop-filter: blur(20px);
      -webkit-backdrop-filter: blur(20px);
      box-shadow: 0 20px 40px rgba(0,0,0,0.4);
      max-width: 90%;
      width: 400px;
      animation: fadeUp 0.8s ease-out;
    }}
    @keyframes fadeUp {{
      from {{ opacity: 0; transform: translateY(20px); }}
      to {{ opacity: 1; transform: translateY(0); }}
    }}
    .logo-ring {{
      width: 80px;
      height: 80px;
      margin: 0 auto 1.5rem;
      border-radius: 50%;
      background: rgba(29, 158, 117, 0.1);
      display: flex;
      align-items: center;
      justify-content: center;
      border: 2px solid rgba(29, 158, 117, 0.3);
      position: relative;
    }}
    .logo-ring::before {{
      content: "";
      position: absolute;
      inset: -6px;
      border-radius: 50%;
      border: 2px dashed rgba(29, 158, 117, 0.4);
      animation: spin 8s linear infinite;
    }}
    @keyframes spin {{ 100% {{ transform: rotate(360deg); }} }}
    .logo-ring svg {{ width: 40px; height: 40px; fill: #1D9E75; }}
    h1 {{
      font-size: 2.5rem;
      font-weight: 700;
      margin-bottom: 0.5rem;
      letter-spacing: -0.5px;
    }}
    h1 span {{ color: #1D9E75; }}
    .tagline {{
      font-size: 1.1rem;
      color: rgba(255,255,255,0.7);
      margin-bottom: 2rem;
      font-weight: 300;
    }}
    .dots {{
      display: flex;
      justify-content: center;
      gap: 8px;
      margin-bottom: 2rem;
    }}
    .dot {{
      width: 10px; height: 10px;
      background: #1D9E75;
      border-radius: 50%;
      animation: bounce 1.4s infinite ease-in-out both;
    }}
    .dot:nth-child(1) {{ animation-delay: -0.32s; }}
    .dot:nth-child(2) {{ animation-delay: -0.16s; }}
    @keyframes bounce {{
      0%, 80%, 100% {{ transform: scale(0); opacity: 0.5; }}
      40% {{ transform: scale(1); opacity: 1; }}
    }}
    .status-text {{
      font-size: 0.9rem;
      font-weight: 600;
      letter-spacing: 2px;
      color: #1D9E75;
      text-transform: uppercase;
    }}
  </style>
</head>
<body>
  <div class="blob blob-1"></div>
  <div class="blob blob-2"></div>
  <div class="card">
    <div class="logo-ring">
      <svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg">
        <path d="M12 2C8.13 2 5 5.13 5 9c0 5.25 7 13 7 13s7-7.75 7-13c0-3.87-3.13-7-7-7zm0 9.5c-1.38 0-2.5-1.12-2.5-2.5S10.62 6.5 12 6.5s2.5 1.12 2.5 2.5S13.38 11.5 12 11.5z"/>
      </svg>
    </div>
    <h1>Onspot <span>WiFi</span></h1>
    <p class="tagline">Fast &amp; affordable internet access</p>
    <div class="dots">
      <div class="dot"></div>
      <div class="dot"></div>
      <div class="dot"></div>
    </div>
    <p class="status-text">CONNECTING YOU NOW&hellip;</p>
  </div>
  <script>
    setTimeout(function () {{
      window.location.href = "{base_url}/portal?ip=$(ip)&mac=$(mac){router_query}";
    }}, 1500);
  </script>
</body>
</html>'''
    return Response(html, mimetype='text/html')


# --- Scheduler Jobs ---
from apscheduler.schedulers.background import BackgroundScheduler
import atexit

def initiate_subscription_charge(router):
    """Initiate a recurring KES 500 subscription charge for a router.
    Prefers a saved Paystack authorization (recurring charge) when available;
    otherwise falls back to a fresh STK Push via Paystack charge.
    Logs every billing attempt to billing_attempts.
    """
    reseller = database.get_reseller_by_id(router['reseller_id'])
    if not reseller:
        return False

    phone = reseller['phone']
    email = reseller['email'] or f"{phone}@reseller.onspot.com"
    amount_kes = router['monthly_fee'] or database.SUBSCRIPTION_FEE_MONTHLY
    reference = f"sub_{router['id']}_{int(time.time())}"
    payment_id = database.create_subscription_payment(router['id'], amount_kes, 'subscription', reference)

    headers = {'Authorization': f'Bearer {Config.PAYSTACK_SECRET_KEY}'}

    # 1) Try recurring charge using a saved authorization code (Paystack Kenya quirk:
    #    subscriptions are unreliable, so we reuse the saved auth for a one-off charge).
    sub = database.get_subscription_by_router_id(router['id'])
    auth_code = (sub or {}).get('paystack_auth_code')
    if auth_code:
        try:
            payload = {
                'email': email,
                'amount': amount_kes * 100,
                'reference': reference,
                'authorization_code': auth_code,
                'metadata': {'router_id': router['id'], 'payment_type': 'subscription', 'recurring': True}
            }
            resp = requests.post('https://api.paystack.co/transaction/charge_authorization', json=payload, headers=headers, timeout=30)
            data = resp.json()
            if data.get('status') and data.get('data', {}).get('status') in ('success', 'pending'):
                database.log_billing_attempt(router['id'], payment_id, 'paystack_subscription', amount_kes, 'pending',
                                             response_code=str(data.get('data', {}).get('status', '')),
                                             response_message=str(data.get('message', '')))
                logger.info("Recurring charge initiated for router %s via saved auth", _sanitize_log(router['id']))
                return True
            logger.warning(f"Recurring charge failed for router {router['id']}: {_sanitize_log(data)}")
            database.log_billing_attempt(router['id'], payment_id, 'paystack_subscription', amount_kes, 'failed',
                                         response_code=str(data.get('data', {}).get('status', '')),
                                         response_message=str(data.get('message', '')))
        except Exception as e:
            logger.error(f"Recurring charge exception for router {router['id']}: {e}")
            database.log_billing_attempt(router['id'], payment_id, 'paystack_subscription', amount_kes, 'failed',
                                         response_message=str(e))

    # 2) Fallback: fresh STK Push via Paystack charge
    phone_formatted = format_mpesa_phone(phone)
    payload = {
        'email': email,
        'amount': amount_kes * 100,
        'reference': reference,
        'mobile_money': {
            'phone': phone_formatted,
            'provider': 'mpesa'
        },
        'metadata': {'router_id': router['id'], 'payment_type': 'subscription'}
    }

    try:
        resp = requests.post('https://api.paystack.co/charge', json=payload, headers=headers, timeout=30)
        data = resp.json()
        ok = data.get('status', False)
        database.log_billing_attempt(router['id'], payment_id, 'paystack_charge', amount_kes,
                                     'pending' if ok else 'failed',
                                     response_code=str(data.get('data', {}).get('status', '')),
                                     response_message=str(data.get('message', '')))
        return ok
    except Exception as e:
        logger.error(f"Failed to initiate subscription charge for router {router['id']}: {e}")
        database.log_billing_attempt(router['id'], payment_id, 'paystack_charge', amount_kes, 'failed',
                                     response_message=str(e))
        return False

def _run_with_advisory_lock(lock_name, fn):
    """Ensure only one worker runs a scheduled job at a time via Postgres advisory lock."""
    conn = None
    acquired = False
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT pg_try_advisory_lock(hashtext(%s)) AS locked", (lock_name,))
        row = cur.fetchone()
        acquired = bool(row['locked']) if isinstance(row, dict) else bool(row[0])
        if not acquired:
            return
        fn()
    except Exception as e:
        logger.error("Scheduler Job Error in %s: %s", lock_name, e)
    finally:
        if conn is not None:
            try:
                if acquired:
                    cur = conn.cursor()
                    cur.execute("SELECT pg_advisory_unlock(hashtext(%s))", (lock_name,))
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass

_SMS_RETRY_DELAYS = (30, 120, 600)

def _kick_sms_worker():
    threading.Thread(target=process_sms_outbox_job, daemon=True).start()

def process_sms_outbox_job():
    _run_with_advisory_lock('scheduler:process_sms_outbox_job', _process_sms_outbox_job_impl)

def _process_sms_outbox_job_impl():
    for _ in range(10):
        batch = database.claim_sms_batch(limit=5)
        if not batch:
            return
        for row in batch:
            result = sms.send_sms(row['phone'], row['message'])
            if result['ok']:
                database.mark_sms_sent(row['id'], result.get('provider_ref', ''))
            elif result['permanent'] or row['attempts'] >= Config.SMS_MAX_ATTEMPTS:
                database.fail_sms(row['id'], result['error'])
                logger.error("SMS %s failed permanently: %s", _sanitize_log(row['id']), _sanitize_log(result['error']))
            else:
                delay = _SMS_RETRY_DELAYS[min(row['attempts'] - 1, len(_SMS_RETRY_DELAYS) - 1)]
                database.schedule_sms_retry(row['id'], result['error'], delay)

def expire_sessions():
    """Mark sessions as expired when their expires_at has passed."""
    _run_with_advisory_lock('scheduler:expire_sessions', _expire_sessions_impl)

def _expire_sessions_impl():
    logger.info("Scheduler Job: Checking for expired sessions...")
    database.expire_old_sessions()

def cleanup_old_records():
    """Delete transactions and sessions older than 30 days."""
    _run_with_advisory_lock('scheduler:cleanup_old_records', _cleanup_old_records_impl)

def _cleanup_old_records_impl():
    logger.info("Scheduler Job: Running old records cleanup...")
    database.cleanup_old_records()

def check_router_status():
    """Set routers to 'offline' if last_seen is older than 3 minutes."""
    _run_with_advisory_lock('scheduler:check_router_status', _check_router_status_impl)

def _check_router_status_impl():
    logger.info("Scheduler Job: Checking router status updates...")
    database.set_inactive_routers_offline()

def expire_vouchers_job():
    """Flip unused-but-expired vouchers to 'expired' status."""
    _run_with_advisory_lock('scheduler:expire_vouchers_job', _expire_vouchers_job_impl)

def _expire_vouchers_job_impl():
    logger.info("Scheduler Job: Expiring old vouchers...")
    database.expire_old_vouchers()

def cleanup_abandoned_pending_routers_job():
    """Delete routers created during onboarding that were never paid for
    (subscription_status='pending') older than 24 hours. Prevents abandoned
    signups from littering the admin dashboard and duplicate router records."""
    _run_with_advisory_lock('scheduler:cleanup_abandoned_pending_routers_job', _cleanup_abandoned_pending_routers_job_impl)

def _cleanup_abandoned_pending_routers_job_impl():
    logger.info("Scheduler Job: Cleaning up abandoned onboarding routers...")
    deleted = database.delete_abandoned_pending_routers(hours=24)
    if deleted:
        logger.info("Deleted %s abandoned pending router(s) (created > 24h ago, never paid).", _sanitize_log(deleted))

def process_subscriptions_job():
    """Job to handle recurring billing and suspension.
    - Attempts a charge for routers whose next_billing_date has passed.
    - After a 3-day grace period, suspends the router (blocks MikroTik polling).
    """
    _run_with_advisory_lock('scheduler:process_subscriptions_job', _process_subscriptions_job_impl)

def _process_subscriptions_job_impl():
    logger.info("Scheduler Job: Processing router subscriptions...")
    due_routers = database.get_routers_due_for_billing()
    now = datetime.now()
    
    for router in due_routers:
        # 1. Check for suspension (3 day grace period)
        if router['next_billing_date'] < now - timedelta(days=3):
            if router['subscription_status'] != 'suspended':
                database.set_router_subscription_status(router['id'], 'suspended')
                database.sync_subscription_registry(router['id'])
                logger.warning(f"Suspended router {router['id']} due to non-payment (Next billing was {router['next_billing_date']})")
            continue
            
        # 2. Attempt charge if not already suspended
        success = initiate_subscription_charge(router)
        if success:
            if router['subscription_status'] == 'active':
                database.set_router_subscription_status(router['id'], 'past_due')
                database.sync_subscription_registry(router['id'])
            logger.info(f"Initiated subscription charge for router {router['id']}")
        else:
            logger.error(f"Failed to trigger STK push for router {router['id']}")

def expire_stale_pending_transactions_job():
    """Safety net for missed charge.failed webhooks -- see database.py for details."""
    _run_with_advisory_lock('scheduler:expire_stale_pending_transactions_job', _expire_stale_pending_transactions_job_impl)

def _expire_stale_pending_transactions_job_impl():
    updated = database.expire_stale_pending_transactions(minutes=10)
    if updated:
        logger.info("Scheduler Job: Marked %s stale pending transaction(s) as failed", updated)

def process_expenses_job():
    _run_with_advisory_lock('scheduler:process_expenses_job', _process_expenses_job_impl)

def _process_expenses_job_impl():
    try:
        overdue, rollover = database.process_expense_cycles()
        if overdue or rollover:
            logger.info("Scheduler Job: %d expenses marked overdue, %d recurring rolled over", overdue, rollover)
    except Exception as e:
        logger.error("Scheduler Job Error in process_expenses_job: %s", e)

scheduler = BackgroundScheduler()
scheduler.add_job(expire_sessions, 'interval', minutes=5)
scheduler.add_job(cleanup_old_records, 'cron', hour=2, minute=0)
scheduler.add_job(check_router_status, 'interval', minutes=2)
scheduler.add_job(expire_vouchers_job, 'interval', minutes=15)
scheduler.add_job(expire_stale_pending_transactions_job, 'interval', minutes=5)
scheduler.add_job(process_subscriptions_job, 'interval', hours=12) # Check twice a day
scheduler.add_job(cleanup_abandoned_pending_routers_job, 'cron', hour=3, minute=0) # Daily at 3am
scheduler.add_job(process_expenses_job, 'cron', hour=0, minute=30) # Daily at 00:30
scheduler.add_job(process_sms_outbox_job, 'interval', seconds=60)

# Safety guard to prevent double startup in debug mode
is_reloader = os.environ.get('WERKZEUG_RUN_MAIN') == 'true'
if not app.debug or is_reloader:
    if not scheduler.running:
        scheduler.start()
        logger.info("APScheduler Background Scheduler started successfully.")
    atexit.register(lambda: scheduler.shutdown())

if __name__ == '__main__':
    if not scheduler.running:
        scheduler.start()
        logger.info("APScheduler Background Scheduler started in main process.")
    debug_mode = os.environ.get('FLASK_DEBUG', '').lower() in ('1', 'true', 'yes', 'on')
    app.run(host='0.0.0.0', port=5000, debug=debug_mode)