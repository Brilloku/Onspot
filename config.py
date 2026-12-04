import os

_env_file = os.path.join(os.path.dirname(__file__), '.env')
if os.path.exists(_env_file):
    try:
        with open(_env_file, 'r', encoding='utf-8') as _f:
            for _line in _f:
                _line = _line.strip()
                if not _line or _line.startswith('#') or '=' not in _line:
                    continue
                _k, _v = _line.split('=', 1)
                _k = _k.strip()
                _v = _v.strip()
                if (_v.startswith('"') and _v.endswith('"')) or (_v.startswith("'") and _v.endswith("'")):
                    _v = _v[1:-1]
                elif ' #' in _v or '\t#' in _v:
                    import re
                    _v = re.split(r'\s+#', _v, maxsplit=1)[0].strip()
                os.environ.setdefault(_k, _v)
    except Exception:
        pass

class Config:
    # Database URL can be provided via SUPABASE_DB_URL (preferred for live)
    # or DATABASE_URL (fallback). Must be a PostgreSQL DSN.
    DATABASE_URL = os.getenv('SUPABASE_DB_URL') or os.getenv('DATABASE_URL')
    if not DATABASE_URL:
        raise RuntimeError('DATABASE_URL environment variable must be set (via SUPABASE_DB_URL or DATABASE_URL)')

    PAYSTACK_SECRET_KEY = os.getenv('PAYSTACK_SECRET_KEY')
    if not PAYSTACK_SECRET_KEY:
        # In production, this should raise an error. In dev, we can use a placeholder
        PAYSTACK_SECRET_KEY = 'sk_test_placeholder'

    # Safaricom Daraja M-Pesa Settings
    DARAJA_ENV = os.getenv('DARAJA_ENV', 'sandbox')  # 'sandbox' or 'production'
    DARAJA_CONSUMER_KEY = os.getenv('DARAJA_CONSUMER_KEY', '')
    DARAJA_CONSUMER_SECRET = os.getenv('DARAJA_CONSUMER_SECRET', '')
    DARAJA_BUSINESS_SHORTCODE = os.getenv('DARAJA_BUSINESS_SHORTCODE', '174379')
    DARAJA_PASSKEY = os.getenv(
        'DARAJA_PASSKEY',
        'bfb279f9aa9bdbcf158e97dd71a467cd2e0c893059b10f78e6b72ada1ed2c919'
    )
    DARAJA_CALLBACK_URL = os.getenv(
        'DARAJA_CALLBACK_URL',
        'https://onspot-3hq4.onrender.com/pay/daraja/callback'
    )

    ADMIN_PASSWORD = os.getenv('ADMIN_PASSWORD', 'admin123')
    SECRET_KEY = os.getenv('SECRET_KEY', 'dev-secret')
    POLL_SECRET_KEY = os.getenv('POLL_SECRET_KEY', 'poll-secret')

    # MikroTik Settings (Used by setup/upload scripts)
    MIKROTIK_HOST = os.getenv('MIKROTIK_HOST', '192.168.88.1')
    MIKROTIK_USER = os.getenv('MIKROTIK_USER', 'admin')
    MIKROTIK_PASSWORD = os.getenv('MIKROTIK_PASSWORD', 'content0')

    FINOQ_BASE_URL = os.getenv('FINOQ_BASE_URL', 'https://api.finoq.africa').rstrip('/')
    FINOQ_API_USERNAME = os.getenv('FINOQ_API_USERNAME', '')
    FINOQ_API_PASSWORD = os.getenv('FINOQ_API_PASSWORD', '')
    FINOQ_API_KEY = os.getenv('FINOQ_API_KEY', '')
    FINOQ_API_SECRET = os.getenv('FINOQ_API_SECRET', '')
    FINOQ_CHANNEL_ID = os.getenv('FINOQ_CHANNEL_ID', '')
    FINOQ_CALLBACK_URL = os.getenv(
        'FINOQ_CALLBACK_URL',
        'https://onspot-3hq4.onrender.com/pay/finoq/callback'
    )
    FINOQ_WEBHOOK_SECRET = os.getenv('FINOQ_WEBHOOK_SECRET', '')
    PAYMENT_GATEWAY = os.getenv(
        'PAYMENT_GATEWAY',
        'finoq' if (os.getenv('FINOQ_CHANNEL_ID') or os.getenv('FINOQ_API_KEY') or os.getenv('FINOQ_API_USERNAME')) else 'paystack'
    ).lower()

    FINOQ_CALLBACK_TOKEN = os.getenv('FINOQ_CALLBACK_TOKEN', '')

    MOBILESASA_API_URL = os.getenv('MOBILESASA_API_URL', 'https://api.mobilesasa.com/v1/send/message')
    MOBILESASA_API_TOKEN = os.getenv('MOBILESASA_API_TOKEN', '')
    MOBILESASA_SENDER_ID = os.getenv('MOBILESASA_SENDER_ID', 'MOBILESASA')
    SMS_BRAND = os.getenv('SMS_BRAND', 'Onspot')
    SMS_UNIT_PRICE_KES = float(os.getenv('SMS_UNIT_PRICE_KES', '1.0'))
    SMS_TOPUP_PACKS_KES = [50, 100, 200, 500]
    SMS_MAX_PER_TRANSACTION = 2
    SMS_MAX_ATTEMPTS = 4
    FINOQ_COLLECTION_FEE_PCT = float(os.getenv('FINOQ_COLLECTION_FEE_PCT', '0.008'))
