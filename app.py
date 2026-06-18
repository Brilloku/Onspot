from database import get_db
# pyrefly: ignore [missing-import]
from flask import Flask, render_template, request, session, redirect, url_for, flash, jsonify, Response
import os
import uuid
import requests
import time
from datetime import datetime
import logging
from functools import wraps
from config import Config
import database
import hmac
import hashlib
import json

app = Flask(__name__)
app.config.from_object(Config)

# Setup logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Initialize DB
with app.app_context():
    database.init_db()

# --- Helpers ---
def require_poll_key(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        key = request.headers.get('X-Poll-Key')
        if not key or key != Config.POLL_SECRET_KEY:
            return jsonify({"error": "Forbidden"}), 403
        return f(*args, **kwargs)
    return decorated_function

def require_admin_auth(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        auth = request.authorization
        if not auth or not (auth.password == Config.ADMIN_PASSWORD):
            return ('Unauthorized', 401, {'WWW-Authenticate': 'Basic realm="Login Required"'})
        return f(*args, **kwargs)
    return decorated_function

# --- Routes ---

@app.route('/')
def portal():
    ip = request.args.get('ip')
    mac = request.args.get('mac')
    ref = request.args.get('ref')
    router_id = request.args.get('router_id') or request.args.get('router')
    
    if ip: session['ip'] = ip
    if mac: session['mac'] = mac
    
    if ref:
        reseller = database.get_reseller_by_code(ref)
        if reseller:
            session['reseller_id'] = reseller['id']
            
    if router_id:
        session['router_id'] = router_id
        
    plans = database.get_all_plans()
    return render_template('portal.html', plans=plans)

@app.route('/pay/initiate', methods=['POST'])
def pay_initiate():
    plan_id = request.form.get('plan_id')
    phone = request.form.get('phone', '').strip()
    
    ip = session.get('ip', '0.0.0.0')
    mac = session.get('mac', '00:00:00:00:00:00')
    
    plan = database.get_plan_by_id(plan_id)
    if not plan:
        flash("Invalid plan selected")
        return redirect(url_for('portal'))
    
    # Format phone for Paystack — must be 07XXXXXXXX or 254XXXXXXXXX
    if phone.startswith('0'):
        phone_formatted = '254' + phone[1:]
    elif phone.startswith('+'):
        phone_formatted = phone[1:]
    else:
        phone_formatted = phone
    
    email = f"{phone_formatted}@onspot.local"
    reference = str(uuid.uuid4())
    amount_kobo = plan['price_kes'] * 100
    
    database.create_transaction(
        reference, plan['price_kes'], plan_id,
        phone, email, mac, ip
    )
    
    headers = {'Authorization': f'Bearer {Config.PAYSTACK_SECRET_KEY}'}
    payload = {
        'email': email,
        'amount': amount_kobo,
        'reference': reference,
        'mobile_money': {
            'phone': phone_formatted,
            'provider': 'mpesa'
        },
        'metadata': {
            'plan_id': plan_id,
            'mac': mac,
            'ip': ip,
            'phone': phone
        }
    }
    
    try:
        resp = requests.post(
            'https://api.paystack.co/charge',
            json=payload,
            headers=headers,
            timeout=30
        )
        data = resp.json()
        
        if data.get('status') and data['data'].get('status') in ['send_otp', 'pending', 'success']:
            session['reference'] = reference
            session['plan_name'] = plan['name']
            session['duration'] = plan['duration_minutes']
            return redirect(url_for('pay_pending'))
        else:
            logger.error(f"Charge error: {data}")
            flash("Payment failed. Please check your phone number and try again.")
    except Exception as e:
        logger.error(f"Charge exception: {e}")
        flash("Something went wrong. Please try again.")
    
    return redirect(url_for('portal'))

def process_successful_payment(reference):
    tx = database.get_transaction_by_reference(reference)
    if tx and tx['status'] != 'success':
        logger.info(f"Processing successful payment for: {reference}")
        database.update_transaction_status(reference, 'success')
        plan = database.get_plan_by_id(tx['plan_id'])
        
        # Generate MikroTik username
        clean_mac = tx['mac_address'].replace(':', '').replace('-', '')
        timestamp = int(time.time())
        mt_user = f"os_{clean_mac}_{timestamp}"
        
        # Determine router_id
        router_id = tx.get('router_id')
        try:
            if router_id: router_id = int(router_id)
        except ValueError:
            router_id = None
            
        database.create_pending_session(tx['id'], tx['mac_address'], tx['ip_address'], plan['name'], plan['duration_minutes'], mt_user, router_id=router_id)
        
        # Reseller commission processing
        reseller_id = tx.get('reseller_id')
        if reseller_id:
            try:
                reseller_id = int(reseller_id)
                reseller = database.get_reseller_by_id(reseller_id)
                if reseller:
                    commission = int(tx['amount_kes'] * reseller['commission_percent'] / 100)
                    database.add_reseller_balance(reseller_id, commission)
                    logger.info(f"Awarded commission of {commission} KES to reseller {reseller['name']} (ID: {reseller['id']})")
            except Exception as e:
                logger.error(f"Error processing reseller commission: {e}")
                
        return plan
    return None

@app.route('/pay/callback')
def pay_callback():
    reference = request.args.get('reference')
    if not reference: return redirect(url_for('error'))
    
    headers = {'Authorization': f'Bearer {Config.PAYSTACK_SECRET_KEY}'}
    try:
        resp = requests.get(f'https://api.paystack.co/transaction/verify/{reference}', headers=headers)
        data = resp.json()
        
        if data.get('status') and data.get('data', {}).get('status') == 'success':
            plan = process_successful_payment(reference)
            if not plan: # Already processed by webhook?
                tx = database.get_transaction_by_reference(reference)
                plan = database.get_plan_by_id(tx['plan_id'])
                
            session['plan_name'] = plan['name']
            session['duration'] = plan['duration_minutes']
            return redirect(url_for('success'))
        else:
            database.update_transaction_status(reference, 'failed')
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
    if event_data.get('event') == 'charge.success':
        reference = event_data.get('data', {}).get('reference')
        process_successful_payment(reference)
            
    return 'OK', 200

@app.route('/success')
def success():
    plan_name = session.get('plan_name', 'WiFi Plan')
    duration = session.get('duration', '60')
    return render_template('success.html', plan_name=plan_name, duration=duration)

@app.route('/error')
def error():
    return render_template('error.html')

# --- MikroTik Polling API ---

@app.route('/api/pending-sessions')
def api_pending():
    poll_key = request.headers.get('X-Poll-Key')
    router = database.get_router_by_poll_key(poll_key)
    if not router:
        # Fallback to shared poll key for backward compatibility
        if not poll_key or poll_key != Config.POLL_SECRET_KEY:
            return jsonify({"error": "Forbidden"}), 403
        pending = database.get_pending_sessions()
    else:
        pending = database.get_pending_sessions_for_router(router['id'])
        
    result = []
    for s in pending:
        result.append({
            "id": s['id'],
            "mac_address": s['mac_address'],
            "ip_address": s['ip_address'],
            "mikrotik_username": s['mikrotik_username'],
            "duration_minutes": s['duration_minutes'],
            "plan_name": s['plan_name']
        })
    return jsonify(result)

@app.route('/api/next-session')
def api_next_session():
    poll_key = request.headers.get('X-Poll-Key')
    router = database.get_router_by_poll_key(poll_key)
    if not router:
        # Fallback to shared poll key for backward compatibility
        if not poll_key or poll_key != Config.POLL_SECRET_KEY:
            return "none", 403
        pending = database.get_pending_sessions()
    else:
        pending = database.get_pending_sessions_for_router(router['id'])
        
    if not pending:
        return "none", 200
    s = pending[0]
    # Return pipe-delimited: id|mac|username|duration
    return f"{s['id']}|{s['mac_address']}|{s['mikrotik_username']}|{s['duration_minutes']}", 200

@app.route('/api/session-activated', methods=['POST'])
def session_activated():
    poll_key = request.headers.get('X-Poll-Key')
    router = database.get_router_by_poll_key(poll_key)
    if not router:
        # Fallback to shared poll key for backward compatibility
        if not poll_key or poll_key != Config.POLL_SECRET_KEY:
            return jsonify({"error": "Forbidden"}), 403
        logger.info("Session activated using shared POLL_SECRET_KEY")
    else:
        logger.info(f"Session activated for router: {router['name']} (ID: {router['id']})")
        
    try:
        data = request.get_json(force=True, silent=True)
        if not data:
            data = json.loads(request.data.decode('utf-8'))
        
        session_id = data.get('session_id')
        if not session_id:
            return jsonify({'error': 'missing session_id'}), 400
        
        database.mark_session_activated(int(session_id))
        return jsonify({'ok': True})
    except Exception as e:
        logger.error(f"Session activated error: {e}")
        return jsonify({'error': str(e)}), 400

# --- Reseller Portal ---

@app.route('/reseller/<code>')
def reseller_portal(code):
    reseller = database.get_reseller_by_code(code)
    if not reseller:
        return render_template('error.html')
        
    stats = database.get_reseller_stats(reseller['id'])
    reseller_stats = {
        'name': reseller['name'],
        'commission_percent': reseller['commission_percent'],
        'balance': reseller['balance_kes'],
        'sales_count': stats['sales_count'],
        'total_commission_earned': stats['total_commission_earned'],
        'referral_code': reseller['referral_code'],
        'referral_link': f"{request.url_root.rstrip('/')}/?ref={reseller['referral_code']}"
    }
    
    return render_template('reseller_portal.html', reseller=reseller_stats)

# --- Admin ---

@app.route('/admin')
@require_admin_auth
def admin():
    stats = database.get_dashboard_stats()
    active = database.get_active_sessions()
    
    # Format created_at for recent transactions if they are datetime objects
    for tx in stats.get('recent_transactions', []):
        created_at = tx.get('created_at')
        if created_at is not None and not isinstance(created_at, str):
            tx['created_at'] = created_at.strftime("%Y-%m-%d %H:%M:%S")
            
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
                    'mac': s['mac_address'],
                    'plan': s['plan_name'],
                    'expires_at': expires_naive.strftime("%Y-%m-%d %H:%M:%S"),
                    'remaining': str(remaining).split('.')[0]
                })
            
    return render_template('admin.html', stats=stats, sessions=active_view)

@app.route('/admin/routers')
@require_admin_auth
def admin_routers():
    routers = database.get_all_routers()
    return render_template('admin_routers.html', routers=routers)

@app.route('/admin/routers/new', methods=['POST'])
@require_admin_auth
def admin_routers_new():
    name = request.form.get('name')
    location = request.form.get('location')
    if not name or not location:
        flash("Name and location are required.")
        return redirect(url_for('admin_routers'))
    poll_key = str(uuid.uuid4())
    database.create_router(name, location, poll_key)
    flash(f"Router '{name}' created successfully.")
    return redirect(url_for('admin_routers'))

@app.route('/admin/resellers')
@require_admin_auth
def admin_resellers():
    resellers = database.get_all_resellers()
    return render_template('admin_resellers.html', resellers=resellers)

@app.route('/admin/resellers/new', methods=['POST'])
@require_admin_auth
def admin_resellers_new():
    name = request.form.get('name')
    phone = request.form.get('phone')
    email = request.form.get('email') or f"{phone}@reseller.onspot.com"
    commission = request.form.get('commission_percent', 10)
    if not name or not phone:
        flash("Name and phone are required.")
        return redirect(url_for('admin_resellers'))
    try:
        commission = int(commission)
    except ValueError:
        commission = 10
    database.create_reseller(name, phone, email, commission)
    flash(f"Reseller '{name}' created successfully.")
    return redirect(url_for('admin_resellers'))

@app.route('/admin/resellers/payout', methods=['POST'])
@require_admin_auth
def admin_resellers_payout():
    reseller_id = request.form.get('reseller_id')
    if not reseller_id:
        flash("Reseller ID is required.")
        return redirect(url_for('admin_resellers'))
    try:
        reseller_id = int(reseller_id)
        success = database.record_reseller_payout(reseller_id)
        if success:
            flash("Payout processed successfully. Balance reset to 0.")
        else:
            flash("Payout failed. Reseller not found or balance is already 0.")
    except Exception as e:
        logger.error(f"Payout exception: {e}")
        flash(f"Payout failed: {e}")
    return redirect(url_for('admin_resellers'))

# --- Setup / Auto-config Routes ---

@app.route('/setup/router-config.rsc')
def setup_router_config():
    script = '''# Onspot Auto-Setup Script
:put "Starting Onspot setup..."

/ip dns set servers=8.8.8.8,1.1.1.1 allow-remote-requests=yes

:local lanInterface "bridge"

:do {
    /ip dhcp-server network set [find] dns-server=192.168.88.1
} on-error={}

/ip hotspot remove [find]
/ip hotspot profile set default dns-name="hotspot.onspot" login-by=mac,cookie,http-chap,http-pap mac-auth-mode=mac-as-username mac-auth-password=""

:local dhcpPool ""
:do {
    :set dhcpPool [/ip dhcp-server get [find interface=$lanInterface] address-pool]
} on-error={}

:if ($dhcpPool != "") do={
    /ip hotspot add name=onspot-hotspot interface=$lanInterface profile=default address-pool=$dhcpPool disabled=no
} else={
    /ip hotspot add name=onspot-hotspot interface=$lanInterface profile=default disabled=no
}
:put "Hotspot server created"

/ip hotspot walled-garden ip remove [find]
/ip hotspot walled-garden ip add protocol=udp dst-port=53 action=accept comment="DNS UDP"
/ip hotspot walled-garden ip add protocol=tcp dst-port=53 action=accept comment="DNS TCP"
/ip hotspot walled-garden ip add dst-address=216.24.57.0/24 action=accept comment="Render origin"
/ip hotspot walled-garden ip add dst-address=104.18.0.0/16 action=accept comment="Cloudflare - Render and Paystack"
:put "Walled garden configured"

/tool fetch url="https://onspot-3hq4.onrender.com/setup/login.html" dst-path=hotspot/login.html
:delay 1
:put "Login page installed"

/tool fetch url="https://onspot-3hq4.onrender.com/setup/poller.rsc" dst-path=onspot-poller.rsc
:delay 1
/import file-name=onspot-poller.rsc
:delay 1
/file remove [find name=onspot-poller.rsc]

:put "Onspot setup complete! Connect a device to test."
'''
    return Response(script, mimetype='text/plain')


@app.route('/setup/poller.rsc')
def setup_poller():
    script = '''/system script remove [find name="poll-onspot"]
/system script add name="poll-onspot" source={
    :local appUrl "https://onspot-3hq4.onrender.com";
    :local pollKey "poll-secret";
    :do {
        :local response [/tool fetch url=($appUrl . "/api/next-session") http-method=get http-header-field="X-Poll-Key: $pollKey" output=user as-value];
        :local data ($response->"data");
        :if ($data != "none" && [:len $data] > 3) do={
            :local p1 [:find $data "|"];
            :local sid [:tonum [:pick $data 0 $p1]];
            :local rest1 [:pick $data ($p1 + 1) [:len $data]];
            :local p2 [:find $rest1 "|"];
            :local mac [:pick $rest1 0 $p2];
            :local rest2 [:pick $rest1 ($p2 + 1) [:len $rest1]];
            :local p3 [:find $rest2 "|"];
            :local user [:pick $rest2 0 $p3];
            :local durStr [:pick $rest2 ($p3 + 1) [:len $rest2]];
            :local dur [:tonum $durStr];
            :log info ("Onspot: id=" . $sid . " mac=" . $mac . " dur=" . $durStr);
            :if ($mac != "" && $dur != 0) do={
                :do { /ip hotspot user remove [find mac-address=$mac] } on-error={}
                :do {
                    /ip hotspot user add name=$mac mac-address=$mac limit-uptime=($durStr . "m") profile=default comment="onspot-session";
                    :log info ("Onspot: User added " . $mac);
                    /ip hotspot host remove [find mac-address=$mac]
                } on-error={ :log error ("Onspot: Failed to add " . $mac) }
                :local postData ("{\\"session_id\\":" . $sid . "}");
                /tool fetch url=($appUrl . "/api/session-activated") http-method=post http-header-field="X-Poll-Key: $pollKey" http-data=$postData keep-result=no
            } else={ :log error ("Onspot: Bad data mac=" . $mac . " dur=" . $durStr) }
        }
    } on-error={ :log error "Onspot: Polling error" }
}
/system scheduler remove [find name="onspot-poller"]
/system scheduler add name="onspot-poller" interval=10s on-event="poll-onspot" policy=read,write,policy,test
:put "Poller installed and scheduled"
'''
    return Response(script, mimetype='text/plain')


@app.route('/setup/login.html')
def setup_login_html():
    html = '''<html>
<head>
  <meta http-equiv="refresh" content="0; url=https://onspot-3hq4.onrender.com/?ip=$(ip)&mac=$(mac)">
</head>
<body>
  <p>Redirecting...</p>
</body>
</html>'''
    return Response(html, mimetype='text/html')


# --- Scheduler ---
from apscheduler.schedulers.background import BackgroundScheduler
import atexit

def expire_sessions():
    """Mark sessions as expired when their expires_at has passed."""
    logger.info("Scheduler Job: Checking for expired sessions...")
    database.expire_old_sessions()

def cleanup_old_records():
    """Delete transactions and sessions older than 30 days."""
    logger.info("Scheduler Job: Running old records cleanup...")
    database.cleanup_old_records()

scheduler = BackgroundScheduler()
scheduler.add_job(expire_sessions, 'interval', minutes=5)
scheduler.add_job(cleanup_old_records, 'cron', hour=2, minute=0)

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
    app.run(host='0.0.0.0', port=5000, debug=True)
