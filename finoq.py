import base64
import hashlib
import hmac
import logging
import requests
from urllib.parse import urlencode, urlsplit, urlunsplit, parse_qsl
from config import Config

logger = logging.getLogger(__name__)

def format_finoq_phone(phone):
    if not phone:
        return ''
    cleaned = ''.join(c for c in str(phone).strip() if c.isdigit())
    if cleaned.startswith('254') and len(cleaned) == 12:
        return '0' + cleaned[3:]
    if len(cleaned) == 9 and (cleaned.startswith('7') or cleaned.startswith('1')):
        return '0' + cleaned
    return cleaned

def get_finoq_auth_header():
    username = (Config.FINOQ_API_USERNAME or Config.FINOQ_API_KEY or '').strip()
    password = (Config.FINOQ_API_PASSWORD or Config.FINOQ_API_SECRET or '').strip()
    if not username or not password:
        return None
    raw = f"{username}:{password}"
    encoded = base64.b64encode(raw.encode('utf-8')).decode('utf-8')
    return f"Basic {encoded}"

def initiate_stk_push(phone, amount, reference, channel_id=None, customer_name=None, callback_url=None):
    phone_formatted = format_finoq_phone(phone)
    if not phone_formatted or len(phone_formatted) != 10:
        return {
            'ok': False,
            'error': 'Invalid phone number. Please enter a valid 10-digit Safaricom/Airtel number (e.g. 0712345678).'
        }

    auth_header = get_finoq_auth_header()
    target_channel = channel_id or Config.FINOQ_CHANNEL_ID
    cb_url = with_callback_token(callback_url or Config.FINOQ_CALLBACK_URL)
    base_url = (Config.FINOQ_BASE_URL or 'https://backend.payhero.co.ke').rstrip('/')
    url = f"{base_url}/api/v2/payments"

    headers = {
        'Content-Type': 'application/json',
        'Accept': 'application/json',
        'Accept-Encoding': 'identity'
    }
    if auth_header:
        headers['Authorization'] = auth_header

    payload = {
        'amount': float(amount),
        'phone_number': phone_formatted,
        'channel_id': int(target_channel) if str(target_channel).isdigit() else target_channel,
        'provider': 'm-pesa',
        'external_reference': str(reference),
        'customer_name': customer_name or 'Hotspot Customer',
        'callback_url': cb_url
    }

    try:
        resp = requests.post(url, json=payload, headers=headers, timeout=30)
        data = resp.json() if resp.content else {}

        if resp.status_code in (200, 201) and (data.get('success') or str(data.get('status', '')).upper() in ['QUEUED', 'SUCCESS', 'PENDING'] or str(data.get('ResponseCode', '')) == '0'):
            return {
                'ok': True,
                'reference': data.get('reference') or data.get('TransactionReference'),
                'checkout_request_id': data.get('CheckoutRequestID'),
                'status': data.get('status') or data.get('ResponseDescription'),
                'raw': data
            }

        err_msg = data.get('error_message') or data.get('message') or data.get('error') or f"HTTP {resp.status_code}"
        logger.error(f"FinoQ payment initiation rejected: {err_msg}")
        return {'ok': False, 'error': str(err_msg), 'raw': data}
    except Exception as e:
        logger.error(f"FinoQ initiate exception: {e}")
        return {'ok': False, 'error': str(e)}

def get_service_wallet_balance():
    auth_header = get_finoq_auth_header()
    if not auth_header:
        return None
    base_url = (Config.FINOQ_BASE_URL or 'https://backend.payhero.co.ke').rstrip('/')
    url = f"{base_url}/api/v2/wallets"
    headers = {
        'Accept': 'application/json',
        'Accept-Encoding': 'identity',
        'Authorization': auth_header
    }
    try:
        resp = requests.get(url, headers=headers, timeout=15)
        if resp.status_code == 200:
            return resp.json()
    except Exception as e:
        logger.error(f"Failed to check FinoQ wallet balance: {e}")
    return None

FEE_TIERS = (
    (10, 0),
    (49, 1),
    (499, 6),
    (999, 10),
    (1499, 15),
    (2499, 20),
    (3499, 25),
    (4999, 30),
    (7499, 40),
    (9999, 45),
    (14999, 50),
    (19999, 55),
    (34999, 80),
    (49999, 105),
    (149999, 130),
    (249999, 160),
)

def collection_fee(amount):
    value = float(amount)
    if Config.FINOQ_FEE_MODE == 'percent':
        return round(value * Config.FINOQ_COLLECTION_FEE_PCT, 2)
    for upper_bound, fee in FEE_TIERS:
        if value <= upper_bound:
            return float(fee)
    return float(FEE_TIERS[-1][1])

def _signature_matches(secret, payload_bytes, signature_header):
    computed = hmac.new(secret.encode('utf-8'), payload_bytes, hashlib.sha256).hexdigest()
    clean_sig = (signature_header or '').strip()
    if clean_sig.startswith('sha256='):
        clean_sig = clean_sig[7:]
    return hmac.compare_digest(computed.lower(), clean_sig.lower())

def verify_webhook_signature(payload_bytes, signature_header):
    secret = (Config.FINOQ_WEBHOOK_SECRET or '').strip()
    if not secret or not signature_header:
        return False
    return _signature_matches(secret, payload_bytes, signature_header)

def callback_authorized(payload_bytes, signature_header, token):
    secret = (Config.FINOQ_WEBHOOK_SECRET or '').strip()
    expected_token = (Config.FINOQ_CALLBACK_TOKEN or '').strip()
    if not secret and not expected_token:
        logger.error("FinoQ callback rejected: set FINOQ_WEBHOOK_SECRET or FINOQ_CALLBACK_TOKEN")
        return False
    if secret and signature_header and _signature_matches(secret, payload_bytes, signature_header):
        return True
    if expected_token and token and hmac.compare_digest(expected_token.encode('utf-8'), str(token).encode('utf-8')):
        return True
    return False

def with_callback_token(url):
    token = (Config.FINOQ_CALLBACK_TOKEN or '').strip()
    if not token or not url:
        return url
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != 't']
    query.append(('t', token))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))

def extract_callback_amount(payload):
    if not isinstance(payload, dict):
        return None
    inner = payload.get('response') or payload.get('data') or payload
    raw = None
    for source in (inner, payload):
        for key in ('Amount', 'amount'):
            if isinstance(source, dict) and source.get(key) is not None:
                raw = source.get(key)
                break
        if raw is not None:
            break
    try:
        return float(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None

def extract_callback_data(payload):
    if not isinstance(payload, dict):
        return None, None, None, False, 'Invalid payload'
    inner = payload.get('response') or payload.get('data') or payload
    ext_ref = inner.get('external_reference') or inner.get('external_ref') or payload.get('external_reference')
    finoq_ref = inner.get('reference') or inner.get('TransactionReference') or payload.get('reference') or payload.get('TransactionReference')
    prov_ref = (
        inner.get('MpesaReceiptNumber')
        or inner.get('provider_reference')
        or inner.get('transaction_id')
        or inner.get('CheckoutRequestID')
        or payload.get('CheckoutRequestID')
    )
    result_code = inner.get('ResultCode') if 'ResultCode' in inner else payload.get('ResultCode')
    result_desc = inner.get('ResultDesc') or payload.get('ResultDesc') or ''
    status_str = str(inner.get('status') or payload.get('status', '')).lower()
    success_val = inner.get('success') if 'success' in inner else payload.get('success')
    if result_code is not None:
        is_success = str(result_code).strip() == '0'
    else:
        is_success = (success_val is True) or (status_str in ['success', 'successful', 'completed'])
    message = inner.get('message') or payload.get('message') or result_desc or ''
    return ext_ref, finoq_ref, prov_ref, is_success, message