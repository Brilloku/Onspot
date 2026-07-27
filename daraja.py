import base64
from datetime import datetime
import logging
import requests
from config import Config

logger = logging.getLogger(__name__)

def get_daraja_base_url():
    if getattr(Config, 'DARAJA_ENV', 'sandbox').lower() == 'production':
        return 'https://api.safaricom.co.ke'
    return 'https://sandbox.safaricom.co.ke'

def format_daraja_phone(phone):
    """Format phone number to Safaricom Daraja 12-digit format (254XXXXXXXXX)."""
    if not phone:
        return ''
    cleaned = ''.join(c for c in str(phone).strip() if c.isdigit())
    if cleaned.startswith('0'):
        return '254' + cleaned[1:]
    if cleaned.startswith('254') and len(cleaned) == 12:
        return cleaned
    if len(cleaned) == 9:
        return '254' + cleaned
    return cleaned

def get_daraja_access_token():
    """Fetch OAuth access token from Safaricom Daraja API."""
    base_url = get_daraja_base_url()
    url = f"{base_url}/oauth/v1/generate?grant_type=client_credentials"
    consumer_key = Config.DARAJA_CONSUMER_KEY
    consumer_secret = Config.DARAJA_CONSUMER_SECRET

    if not consumer_key or not consumer_secret:
        logger.error("Daraja consumer key or consumer secret is missing in configuration.")
        raise ValueError("Daraja credentials missing. Please configure DARAJA_CONSUMER_KEY and DARAJA_CONSUMER_SECRET.")

    try:
        resp = requests.get(url, auth=(consumer_key, consumer_secret), timeout=20)
        resp.raise_for_status()
        data = resp.json()
        token = data.get('access_token')
        if not token:
            raise ValueError(f"Daraja OAuth response missing access_token: {data}")
        return token
    except Exception as e:
        logger.error(f"Failed to fetch Daraja access token: {e}")
        raise RuntimeError(f"Could not authenticate with Daraja API: {e}") from e

def generate_stk_password(shortcode, passkey, timestamp):
    """Generate Base64 encoded password for Lipa Na M-Pesa STK push."""
    data_to_encode = f"{shortcode}{passkey}{timestamp}"
    encoded = base64.b64encode(data_to_encode.encode('utf-8')).decode('utf-8')
    return encoded

def initiate_stk_push(phone, amount, account_reference, transaction_desc='WiFi Payment', callback_url=None):
    """Initiate M-Pesa STK Push via Safaricom Daraja API.
    Returns dict: {'ok': True, 'checkout_request_id': ..., 'merchant_request_id': ..., 'response_code': ...}
    or {'ok': False, 'error': ...}
    """
    phone_formatted = format_daraja_phone(phone)
    if not phone_formatted or len(phone_formatted) != 12:
        return {
            'ok': False,
            'error': 'Invalid phone number. Please enter a valid Safaricom phone number (e.g. 0712345678).'
        }

    timestamp = datetime.now().strftime('%Y%m%d%H%M%S')
    shortcode = str(Config.DARAJA_BUSINESS_SHORTCODE).strip()
    passkey = Config.DARAJA_PASSKEY.strip()

    password = generate_stk_password(shortcode, passkey, timestamp)

    try:
        access_token = get_daraja_access_token()
    except Exception as e:
        return {'ok': False, 'error': str(e)}

    base_url = get_daraja_base_url()
    stk_url = f"{base_url}/mpesa/stkpush/v1/processrequest"

    headers = {
        'Authorization': f'Bearer {access_token}',
        'Content-Type': 'application/json'
    }

    cb_url = callback_url or Config.DARAJA_CALLBACK_URL

    payload = {
        "BusinessShortCode": shortcode,
        "Password": password,
        "Timestamp": timestamp,
        "TransactionType": "CustomerPayBillOnline",
        "Amount": int(amount),
        "PartyA": phone_formatted,
        "PartyB": shortcode,
        "PhoneNumber": phone_formatted,
        "CallBackURL": cb_url,
        "AccountReference": str(account_reference)[:12],
        "TransactionDesc": str(transaction_desc)[:12]
    }

    logger.info(f"Sending Daraja STK Push to {phone_formatted} for amount {amount} KES")

    try:
        resp = requests.post(stk_url, json=payload, headers=headers, timeout=30)
        data = resp.json()
        logger.info(f"Daraja STK Push response: {data}")

        response_code = str(data.get('ResponseCode', ''))
        if response_code == '0':
            return {
                'ok': True,
                'checkout_request_id': data.get('CheckoutRequestID'),
                'merchant_request_id': data.get('MerchantRequestID'),
                'response_code': response_code,
                'customer_message': data.get('CustomerMessage', 'Please enter your M-Pesa PIN on your phone.')
            }
        else:
            err_msg = data.get('ResponseDescription') or data.get('errorMessage') or 'STK Push initiation failed.'
            logger.error(f"Daraja STK Push error response: {data}")
            return {'ok': False, 'error': err_msg, 'raw': data}

    except Exception as e:
        logger.error(f"Daraja STK Push exception: {e}")
        return {'ok': False, 'error': f"Payment connection error: {e}"}
