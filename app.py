from database import get_db
# pyrefly: ignore [missing-import]
from flask import Flask, render_template, request, session, redirect, url_for, flash, jsonify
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
    
    if ip: session['ip'] = ip
    if mac: session['mac'] = mac
        
    plans = database.get_all_plans()
    return render_template('portal.html', plans=plans)

@app.route('/pay/initiate', methods=['POST'])
def pay_initiate():
    plan_id = request.form.get('plan_id')
    phone = request.form.get('phone', '')
    email = f"{phone}@onspot.com" if phone else "guest@onspot.com"
    
    ip = session.get('ip', '0.0.0.0')
    mac = session.get('mac', '00:00:00:00:00:00')
    
    plan = database.get_plan_by_id(plan_id)
    if not plan:
        flash("Invalid plan")
        return redirect(url_for('portal'))
        
    amount_kobo = plan['price_kes'] * 100
    reference = str(uuid.uuid4())
    
    database.create_transaction(reference, plan['price_kes'], plan_id, phone, email, mac, ip)
    
    headers = {'Authorization': f'Bearer {Config.PAYSTACK_SECRET_KEY}'}
    payload = {
        'email': email,
        'amount': amount_kobo,
        'reference': reference,
        'callback_url': request.url_root.rstrip('/') + url_for('pay_callback'),
        'metadata': {'plan_id': plan_id, 'mac': mac, 'ip': ip, 'phone': phone}
    }
    
    try:
        resp = requests.post('https://api.paystack.co/transaction/initialize', json=payload, headers=headers)
        data = resp.json()
        if data.get('status'):
            return redirect(data['data']['authorization_url'])
        logger.error(f"Paystack Init Error: {data}")
    except Exception as e:
        logger.error(f"Paystack Exception: {e}")
        
    flash("Payment initiation failed.")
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
        
        database.create_pending_session(tx['id'], tx['mac_address'], tx['ip_address'], plan['name'], plan['duration_minutes'], mt_user)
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
@require_poll_key
def api_pending():
    pending = database.get_pending_sessions()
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
@require_poll_key
def api_next_session():
    pending = database.get_pending_sessions()
    if not pending:
        return "none", 200
    s = pending[0]
    # Return pipe-delimited: id|mac|username|duration
    return f"{s['id']}|{s['mac_address']}|{s['mikrotik_username']}|{s['duration_minutes']}", 200

@app.route('/api/session-activated', methods=['POST'])
@require_poll_key
def session_activated():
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

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True)
