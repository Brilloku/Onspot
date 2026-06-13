import os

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

    ADMIN_PASSWORD = os.getenv('ADMIN_PASSWORD', 'admin123')
    SECRET_KEY = os.getenv('SECRET_KEY', 'dev-secret')
    POLL_SECRET_KEY = os.getenv('POLL_SECRET_KEY', 'poll-secret')

    # MikroTik Settings (Used by setup/upload scripts)
    MIKROTIK_HOST = os.getenv('MIKROTIK_HOST', '192.168.88.1')
    MIKROTIK_USER = os.getenv('MIKROTIK_USER', 'admin')
    MIKROTIK_PASSWORD = os.getenv('MIKROTIK_PASSWORD', 'content0')
