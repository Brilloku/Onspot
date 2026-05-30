import os

class Config:
    DATABASE_URL = os.getenv('DATABASE_URL', '/tmp/onspot.db')
    PAYSTACK_SECRET_KEY = os.environ.get('PAYSTACK_SECRET_KEY')
    if not PAYSTACK_SECRET_KEY:
        # In production, this should raise an error. In dev, we can use a placeholder
        # raise ValueError("PAYSTACK_SECRET_KEY is missing from environment variables")
        PAYSTACK_SECRET_KEY = 'sk_test_placeholder'

    ADMIN_PASSWORD = os.environ.get('ADMIN_PASSWORD', 'admin123')
    SECRET_KEY = os.environ.get('SECRET_KEY', 'dev-secret')
    POLL_SECRET_KEY = os.environ.get('POLL_SECRET_KEY', 'poll-secret')
    
    # Render provides DATABASE_URL, but for SQLite on a disk we want a specific path
    DATABASE_URL = os.environ.get('DATABASE_URL', '/data/onspot.db' if os.environ.get('RENDER') else 'onspot.db')

    # MikroTik Settings (Used by setup/upload scripts)
    MIKROTIK_HOST = os.environ.get('MIKROTIK_HOST', '192.168.88.1')
    MIKROTIK_USER = os.environ.get('MIKROTIK_USER', 'admin')
    MIKROTIK_PASSWORD = os.environ.get('MIKROTIK_PASSWORD', 'content0')
