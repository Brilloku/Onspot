"""Mobile Sasa SMS delivery (https://docs.mobilesasa.com)."""
import logging
import requests
from config import Config

logger = logging.getLogger(__name__)

def is_configured():
    return bool((Config.MOBILESASA_API_TOKEN or '').strip() and (Config.MOBILESASA_SENDER_ID or '').strip())

def normalize_phone(phone):
    if not phone:
        return ''
    digits = ''.join(c for c in str(phone) if c.isdigit())
    if digits.startswith('254') and len(digits) == 12:
        return digits
    if digits.startswith('0') and len(digits) == 10:
        return '254' + digits[1:]
    if len(digits) == 9 and digits[0] in '71':
        return '254' + digits
    return ''

def mask_phone(phone):
    normalized = normalize_phone(phone)
    if not normalized:
        return ''
    return '0' + normalized[3:5] + '\u2022\u2022\u2022\u2022' + normalized[-3:]

def send_sms(phone, message):
    normalized = normalize_phone(phone)
    if not normalized:
        return {'ok': False, 'permanent': True, 'error': 'invalid_phone'}
    if not is_configured():
        return {'ok': False, 'permanent': True, 'error': 'sms_not_configured'}

    headers = {
        'Authorization': f"Bearer {Config.MOBILESASA_API_TOKEN.strip()}",
        'Accept': 'application/json',
        'Content-Type': 'application/json',
    }
    payload = {
        'senderID': Config.MOBILESASA_SENDER_ID.strip(),
        'message': message,
        'phone': normalized,
    }
    try:
        resp = requests.post(Config.MOBILESASA_API_URL, json=payload, headers=headers, timeout=8)
    except requests.RequestException as e:
        logger.error("Mobile Sasa request failed: %s", e)
        return {'ok': False, 'permanent': False, 'error': 'network_error'}

    try:
        data = resp.json() if resp.content else {}
    except ValueError:
        data = {}

    if resp.status_code >= 500 or resp.status_code == 429:
        logger.error("Mobile Sasa temporary error HTTP %s", resp.status_code)
        return {'ok': False, 'permanent': False, 'error': f"http_{resp.status_code}"}

    accepted = resp.status_code in (200, 201) and (
        data.get('status') is True
        or data.get('success') is True
        or str(data.get('responseCode', '')) == '0200'
    )
    if accepted:
        provider_ref = data.get('messageId') or data.get('message_id') or data.get('uuid') or ''
        return {'ok': True, 'permanent': False, 'error': '', 'provider_ref': str(provider_ref)}

    reason = str(data.get('message') or data.get('error') or f"http_{resp.status_code}")[:200]
    logger.error("Mobile Sasa rejected message: %s", reason)
    return {'ok': False, 'permanent': True, 'error': reason}
