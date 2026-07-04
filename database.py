import psycopg2
import psycopg2.extras
import requests
from config import Config
from datetime import datetime, timedelta

# Tier-based commission rates — percentage Onspot keeps from each transaction
COMMISSION_RATES = {
    'starter': 0.15,   # Onspot keeps 15%
    'growth': 0.08,    # Onspot keeps 8%
    'pro': 0.04        # Onspot keeps 4%
}

TIER_LIMITS = {
    'starter': 1,
    'growth': 5,
    'pro': 1000
}

TIER_UPGRADE_PRICES = {
    'growth': 500,
    'pro': 1500
}

TIER_COMMISSION_PERCENT = {
    'starter': 85,
    'growth': 92,
    'pro': 96
}

TIER_ORDER = ['starter', 'growth', 'pro']

def get_db():
    conn = psycopg2.connect(Config.DATABASE_URL)
    return conn

def init_db():
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS plans (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            price_kes INTEGER NOT NULL,
            duration_minutes INTEGER NOT NULL,
            download_speed_kbps INTEGER DEFAULT 1024,
            upload_speed_kbps INTEGER DEFAULT 512,
            description TEXT,
            is_active BOOLEAN DEFAULT TRUE
        )
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS routers (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            location TEXT,
            poll_key TEXT UNIQUE NOT NULL,
            status TEXT DEFAULT 'active',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS resellers (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            phone TEXT,
            email TEXT,
            commission_percent INTEGER DEFAULT 10,
            balance_kes INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    cursor.execute('ALTER TABLE resellers DROP COLUMN IF EXISTS referral_code')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS reseller_payouts (
            id SERIAL PRIMARY KEY,
            reseller_id INTEGER REFERENCES resellers(id) ON DELETE CASCADE,
            amount INTEGER NOT NULL,
            mpesa_number TEXT NOT NULL,
            status TEXT DEFAULT 'pending',
            requested_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            processed_at TIMESTAMP,
            reference TEXT
        )
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS transactions (
            id SERIAL PRIMARY KEY,
            paystack_reference TEXT UNIQUE,
            amount_kes INTEGER NOT NULL,
            plan_id INTEGER,
            customer_phone TEXT,
            customer_email TEXT,
            mac_address TEXT,
            ip_address TEXT,
            status TEXT DEFAULT 'pending',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (plan_id) REFERENCES plans (id)
        )
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS sessions (
            id SERIAL PRIMARY KEY,
            transaction_id INTEGER,
            mac_address TEXT,
            ip_address TEXT,
            plan_name TEXT,
            duration_minutes INTEGER,
            status TEXT DEFAULT 'pending',
            mikrotik_username TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            activated_at TIMESTAMP,
            expires_at TIMESTAMP,
            FOREIGN KEY (transaction_id) REFERENCES transactions (id)
        )
    ''')

    # Add columns if they do not exist
    cursor.execute('ALTER TABLE sessions ADD COLUMN IF NOT EXISTS router_id INTEGER REFERENCES routers(id)')
    cursor.execute('ALTER TABLE transactions ADD COLUMN IF NOT EXISTS reseller_id INTEGER REFERENCES resellers(id)')
    cursor.execute('ALTER TABLE transactions ADD COLUMN IF NOT EXISTS router_id INTEGER REFERENCES routers(id)')

    # Reseller custom additions
    cursor.execute('ALTER TABLE resellers ADD COLUMN IF NOT EXISTS password_hash TEXT')
    cursor.execute('ALTER TABLE resellers ADD COLUMN IF NOT EXISTS business_name TEXT')
    cursor.execute('ALTER TABLE resellers ADD COLUMN IF NOT EXISTS status TEXT DEFAULT \'active\'')
    cursor.execute('ALTER TABLE resellers ADD COLUMN IF NOT EXISTS tier TEXT DEFAULT \'starter\'')
    cursor.execute('ALTER TABLE resellers ADD COLUMN IF NOT EXISTS onboarded BOOLEAN DEFAULT FALSE')
    cursor.execute('ALTER TABLE resellers ADD COLUMN IF NOT EXISTS subaccount_code TEXT')
    cursor.execute('ALTER TABLE resellers ADD COLUMN IF NOT EXISTS payout_method TEXT DEFAULT \'mpesa\'')
    cursor.execute('ALTER TABLE resellers ADD COLUMN IF NOT EXISTS mpesa_number TEXT')

    # Router custom additions
    cursor.execute('ALTER TABLE routers ADD COLUMN IF NOT EXISTS reseller_id INTEGER REFERENCES resellers(id)')
    cursor.execute('ALTER TABLE routers ADD COLUMN IF NOT EXISTS status TEXT DEFAULT \'offline\'')
    cursor.execute('ALTER TABLE routers ADD COLUMN IF NOT EXISTS last_seen TIMESTAMP')

    # Session custom additions
    cursor.execute('ALTER TABLE sessions ADD COLUMN IF NOT EXISTS reseller_id INTEGER REFERENCES resellers(id)')
    cursor.execute('ALTER TABLE plans ADD COLUMN IF NOT EXISTS download_speed_kbps INTEGER DEFAULT 1024')
    cursor.execute('ALTER TABLE plans ADD COLUMN IF NOT EXISTS upload_speed_kbps INTEGER DEFAULT 512')
    cursor.execute('ALTER TABLE plans ADD COLUMN IF NOT EXISTS description TEXT')
    cursor.execute('ALTER TABLE plans ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT TRUE')
    cursor.execute('ALTER TABLE plans ADD COLUMN IF NOT EXISTS reseller_id INTEGER REFERENCES resellers(id)')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS reseller_upgrades (
            id SERIAL PRIMARY KEY,
            reseller_id INTEGER REFERENCES resellers(id) ON DELETE CASCADE,
            target_tier TEXT NOT NULL,
            amount_kes INTEGER NOT NULL,
            paystack_reference TEXT UNIQUE NOT NULL,
            status TEXT DEFAULT 'pending',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    cursor.execute('SELECT COUNT(*) FROM plans')
    if cursor.fetchone()[0] == 0:
        plans = [
            ('1 Hour', 10, 60, 1024, 512, 'Fast browsing for short visits', True),
            ('Full Day', 50, 1440, 2048, 1024, 'Reliable all-day browsing', True),
            ('1 Week', 200, 10080, 4096, 2048, 'Great for extended stays', True),
            ('1 Month', 500, 43200, 8192, 4096, 'High-speed unlimited browsing', True)
        ]
        cursor.executemany(
            'INSERT INTO plans (name, price_kes, duration_minutes, download_speed_kbps, upload_speed_kbps, description, is_active) VALUES (%s, %s, %s, %s, %s, %s, %s)',
            plans
        )

    conn.commit()
    conn.close()

def get_all_plans():
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('SELECT * FROM plans WHERE is_active IS NOT FALSE ORDER BY price_kes ASC')
    plans = cursor.fetchall()
    conn.close()
    return plans


def get_default_plans():
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('SELECT * FROM plans WHERE is_active IS NOT FALSE AND reseller_id IS NULL ORDER BY price_kes ASC')
    plans = cursor.fetchall()
    conn.close()
    return plans


def get_reseller_plans(reseller_id):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('SELECT * FROM plans WHERE is_active IS NOT FALSE AND reseller_id = %s ORDER BY price_kes ASC', (reseller_id,))
    plans = cursor.fetchall()
    conn.close()
    return plans


def get_plans_for_reseller(reseller_id=None):
    if reseller_id:
        reseller_plans = get_reseller_plans(reseller_id)
        if reseller_plans:
            return reseller_plans
    return get_default_plans()

def get_plan_by_id(plan_id):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('SELECT * FROM plans WHERE id = %s', (plan_id,))
    plan = cursor.fetchone()
    conn.close()
    return plan


def create_plan(name, price_kes, duration_minutes, download_speed_kbps=1024, upload_speed_kbps=512, description=None, is_active=True, reseller_id=None):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO plans (name, price_kes, duration_minutes, download_speed_kbps, upload_speed_kbps, description, is_active, reseller_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id
    ''', (name, price_kes, duration_minutes, download_speed_kbps, upload_speed_kbps, description, is_active, reseller_id))
    plan_id = cursor.fetchone()[0]
    conn.commit()
    conn.close()
    return plan_id


def update_plan(plan_id, name, price_kes, duration_minutes, download_speed_kbps=1024, upload_speed_kbps=512, description=None, is_active=True, reseller_id=None):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        UPDATE plans
        SET name = %s,
            price_kes = %s,
            duration_minutes = %s,
            download_speed_kbps = %s,
            upload_speed_kbps = %s,
            description = %s,
            is_active = %s,
            reseller_id = %s
        WHERE id = %s
    ''', (name, price_kes, duration_minutes, download_speed_kbps, upload_speed_kbps, description, is_active, reseller_id, plan_id))
    conn.commit()
    conn.close()


def delete_plan(plan_id):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('UPDATE plans SET is_active = FALSE WHERE id = %s', (plan_id,))
    conn.commit()
    conn.close()

def create_transaction(reference, amount_kes, plan_id, phone, email, mac, ip, reseller_id=None, router_id=None):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO transactions 
        (paystack_reference, amount_kes, plan_id, customer_phone, customer_email, mac_address, ip_address, reseller_id, router_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
    ''', (reference, amount_kes, plan_id, phone, email, mac, ip, reseller_id, router_id))
    conn.commit()
    conn.close()

def update_transaction_status(reference, status):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        'UPDATE transactions SET status = %s WHERE paystack_reference = %s',
        (status, reference)
    )
    conn.commit()
    conn.close()

def get_transaction_by_reference(reference):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('SELECT * FROM transactions WHERE paystack_reference = %s', (reference,))
    tx = cursor.fetchone()
    conn.close()
    return tx

def create_pending_session(transaction_id, mac, ip, plan_name, duration, mikrotik_username, router_id=None):
    conn = get_db()
    cursor = conn.cursor()
    
    # Fetch reseller_id from transaction
    cursor.execute('SELECT reseller_id FROM transactions WHERE id = %s', (transaction_id,))
    row = cursor.fetchone()
    reseller_id = row[0] if row else None
    
    cursor.execute('''
        INSERT INTO sessions 
        (transaction_id, mac_address, ip_address, plan_name, duration_minutes, mikrotik_username, status, router_id, reseller_id)
        VALUES (%s, %s, %s, %s, %s, %s, 'pending', %s, %s)
    ''', (transaction_id, mac, ip, plan_name, duration, mikrotik_username, router_id, reseller_id))
    conn.commit()
    conn.close()

def get_pending_sessions():
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute("SELECT * FROM sessions WHERE status = 'pending'")
    sessions = cursor.fetchall()
    conn.close()
    return sessions

def mark_session_activated(session_id):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT duration_minutes FROM sessions WHERE id = %s", (session_id,))
    row = cursor.fetchone()
    if row:
        duration = row[0]
        now = datetime.now()
        expires = now + timedelta(minutes=duration)
        cursor.execute('''
            UPDATE sessions 
            SET status = 'active', activated_at = %s, expires_at = %s
            WHERE id = %s
        ''', (now, expires, session_id))
        conn.commit()
    conn.close()

def get_active_sessions():
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute("SELECT * FROM sessions WHERE status = 'active' AND expires_at > NOW()")
    sessions = cursor.fetchall()
    conn.close()
    return sessions

# --- Multiple Router Functions ---

def get_router_by_poll_key(poll_key):
    if not poll_key:
        return None
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('SELECT * FROM routers WHERE poll_key = %s', (poll_key,))
    router = cursor.fetchone()
    conn.close()
    return router

def get_pending_sessions_for_router(router_id):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute("SELECT * FROM sessions WHERE status = 'pending' AND router_id = %s", (router_id,))
    sessions = cursor.fetchall()
    conn.close()
    return sessions

def create_router(name, location, poll_key):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO routers (name, location, poll_key)
        VALUES (%s, %s, %s)
        RETURNING id
    ''', (name, location, poll_key))
    router_id = cursor.fetchone()[0]
    conn.commit()
    conn.close()
    return router_id

def get_all_routers():
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('''
        SELECT 
            r.*,
            (SELECT COUNT(*) FROM sessions s WHERE s.router_id = r.id AND s.status = 'active' AND s.expires_at > NOW()) as active_sessions_count,
            (SELECT COALESCE(SUM(t.amount_kes), 0) FROM transactions t WHERE t.router_id = r.id AND t.status = 'success') as revenue
        FROM routers r
        ORDER BY r.created_at DESC
    ''')
    routers = cursor.fetchall()
    conn.close()
    return routers

# --- Reseller Functions ---

def get_reseller_by_id(reseller_id):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('SELECT * FROM resellers WHERE id = %s', (reseller_id,))
    reseller = cursor.fetchone()
    conn.close()
    return reseller

def clean_reseller_phone(phone):
    if not phone:
        return ""
    # Strip spaces and non-digits (except perhaps +)
    phone = "".join(c for c in phone if c.isdigit() or c == '+')
    if phone.startswith('+254'):
        phone = '0' + phone[4:]
    elif phone.startswith('254'):
        phone = '0' + phone[3:]
    elif phone.startswith('7') and len(phone) == 9:
        phone = '0' + phone
    return phone

def create_reseller(name, phone, arg3=None, arg4=None, tier='starter'):
    cleaned_phone = clean_reseller_phone(phone)
    
    # Distinguish call signatures:
    # 1. create_reseller(name, phone, email, commission_percent) -> from admin
    # 2. create_reseller(name, phone, business_name, password_hash) -> from signup
    
    email = None
    # commission_percent mapping based on tier
    tier_commissions = {
        'starter': 85,
        'growth': 92,
        'pro': 96
    }
    
    commission_percent = tier_commissions.get(tier, 85)
    business_name = None
    password_hash = None
    onboarded = False
    
    is_admin_call = False
    if arg4 is not None:
        try:
            if isinstance(arg4, int):
                is_admin_call = True
            elif isinstance(arg4, str) and not arg4.startswith('scrypt:') and not arg4.startswith('pbkdf2:'):
                if arg4.isdigit():
                    is_admin_call = True
        except ValueError:
            pass

    if is_admin_call or (arg4 is None and isinstance(arg3, str) and '@' in arg3):
        # Admin call
        email = arg3
        commission_percent = int(arg4) if arg4 is not None else 85
        onboarded = True  # Admin created resellers are considered onboarded or bypass wizard
    else:
        # Signup call
        business_name = arg3
        password_hash = arg4
        email = f"{cleaned_phone}@reseller.onspot.com"
        # commission_percent already set from tier
        onboarded = False

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO resellers (name, phone, email, commission_percent, balance_kes, business_name, password_hash, tier, onboarded)
        VALUES (%s, %s, %s, %s, 0, %s, %s, %s, %s)
        RETURNING id
    ''', (name, cleaned_phone, email, commission_percent, business_name, password_hash, tier, onboarded))
    reseller_id = cursor.fetchone()[0]
    conn.commit()
    conn.close()
    return reseller_id

def get_reseller_tier_limit(tier):
    return TIER_LIMITS.get(tier or 'starter', 1)

def get_next_tier(tier):
    tier = tier or 'starter'
    if tier not in TIER_ORDER:
        return 'growth'
    idx = TIER_ORDER.index(tier)
    if idx >= len(TIER_ORDER) - 1:
        return None
    return TIER_ORDER[idx + 1]

def can_reseller_add_router(reseller_id):
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute('SELECT tier FROM resellers WHERE id = %s', (reseller_id,))
    reseller = cursor.fetchone()
    if not reseller:
        conn.close()
        return False

    tier = reseller[0] or 'starter'
    limit = get_reseller_tier_limit(tier)

    cursor.execute('SELECT COUNT(*) FROM routers WHERE reseller_id = %s', (reseller_id,))
    count = cursor.fetchone()[0]

    conn.close()
    return count < limit

def get_reseller_router_count(reseller_id):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('SELECT COUNT(*) FROM routers WHERE reseller_id = %s', (reseller_id,))
    count = cursor.fetchone()[0]
    conn.close()
    return count

def create_reseller_upgrade(reseller_id, target_tier, amount_kes, reference):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO reseller_upgrades (reseller_id, target_tier, amount_kes, paystack_reference, status)
        VALUES (%s, %s, %s, %s, 'pending')
        RETURNING id
    ''', (reseller_id, target_tier, amount_kes, reference))
    upgrade_id = cursor.fetchone()[0]
    conn.commit()
    conn.close()
    return upgrade_id

def get_reseller_upgrade_by_reference(reference):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('SELECT * FROM reseller_upgrades WHERE paystack_reference = %s', (reference,))
    upgrade = cursor.fetchone()
    conn.close()
    return upgrade

def mark_reseller_upgrade_status(reference, status):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        'UPDATE reseller_upgrades SET status = %s WHERE paystack_reference = %s',
        (status, reference)
    )
    conn.commit()
    conn.close()

def upgrade_reseller_tier(reseller_id, tier):
    commission_percent = TIER_COMMISSION_PERCENT.get(tier, 85)
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        'UPDATE resellers SET tier = %s, commission_percent = %s WHERE id = %s',
        (tier, commission_percent, reseller_id)
    )
    conn.commit()
    conn.close()

def add_reseller_balance(reseller_id, amount):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        UPDATE resellers 
        SET balance_kes = balance_kes + %s 
        WHERE id = %s
    ''', (amount, reseller_id))
    conn.commit()
    conn.close()

def get_all_resellers():
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('''
        SELECT 
            r.*,
            (SELECT COUNT(*) FROM transactions t WHERE t.reseller_id = r.id AND t.status = 'success') as sales_count,
            (SELECT COALESCE(SUM(t.amount_kes * r.commission_percent / 100), 0) FROM transactions t WHERE t.reseller_id = r.id AND t.status = 'success') as total_commission_earned
        FROM resellers r
        ORDER BY r.created_at DESC
    ''')
    resellers = cursor.fetchall()
    conn.close()
    return resellers

def record_reseller_payout(reseller_id, amount=None, mpesa_number=None):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('SELECT balance_kes, mpesa_number FROM resellers WHERE id = %s', (reseller_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        return False
    balance = row[0]
    payout_number = mpesa_number or row[1]
    if not payout_number:
        conn.close()
        return False
    payout_amount = amount if amount is not None else balance
    if payout_amount <= 0 or payout_amount > balance:
        conn.close()
        return False
    cursor.execute('UPDATE resellers SET balance_kes = balance_kes - %s WHERE id = %s', (payout_amount, reseller_id))
    cursor.execute('''
        INSERT INTO reseller_payouts (reseller_id, amount, mpesa_number, status, reference)
        VALUES (%s, %s, %s, 'pending', %s)
    ''', (reseller_id, payout_amount, payout_number, f"payout-{reseller_id}-{datetime.now().timestamp()}"))
    conn.commit()
    conn.close()
    return True


def get_reseller_payout_requests(reseller_id=None):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    if reseller_id is None:
        cursor.execute('SELECT * FROM reseller_payouts ORDER BY requested_at DESC')
    else:
        cursor.execute('SELECT * FROM reseller_payouts WHERE reseller_id = %s ORDER BY requested_at DESC', (reseller_id,))
    payouts = cursor.fetchall()
    conn.close()
    return payouts


def mark_reseller_payout_processed(payout_id):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('UPDATE reseller_payouts SET status = %s, processed_at = %s WHERE id = %s', ('processed', datetime.now(), payout_id))
    conn.commit()
    conn.close()

# --- Automated Session Expiry and Cleanup Functions ---

def expire_old_sessions():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE sessions SET status='expired' WHERE status='active' AND expires_at < NOW()")
    conn.commit()
    conn.close()

def cleanup_old_records():
    conn = get_db()
    cursor = conn.cursor()
    # Delete sessions older than 30 days that are expired or failed
    cursor.execute('''
        DELETE FROM sessions 
        WHERE created_at < NOW() - INTERVAL '30 days' 
        AND status IN ('expired', 'failed')
    ''')
    # Delete transactions older than 30 days that are failed, or no longer associated with active sessions
    cursor.execute('''
        DELETE FROM transactions 
        WHERE created_at < NOW() - INTERVAL '30 days' 
        AND (status IN ('failed', 'expired') OR id NOT IN (SELECT transaction_id FROM sessions WHERE transaction_id IS NOT NULL))
    ''')
    conn.commit()
    conn.close()

def get_expiring_soon_sessions(minutes=10):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('''
        SELECT * FROM sessions 
        WHERE status = 'active' 
        AND expires_at > NOW() 
        AND expires_at <= NOW() + %s * INTERVAL '1 minute'
    ''', (minutes,))
    sessions = cursor.fetchall()
    conn.close()
    return sessions

# --- Admin Dashboard Stats ---

def get_dashboard_stats():
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute("SELECT COALESCE(SUM(amount_kes),0) FROM transactions WHERE status='success' AND DATE(created_at)=CURRENT_DATE")
    today = cursor.fetchone()['coalesce']
    cursor.execute("SELECT COALESCE(SUM(amount_kes),0) FROM transactions WHERE status='success' AND created_at >= NOW() - INTERVAL '7 days'")
    week = cursor.fetchone()['coalesce']
    cursor.execute("SELECT COALESCE(SUM(amount_kes),0) FROM transactions WHERE status='success'")
    total = cursor.fetchone()['coalesce']
    cursor.execute("""
        SELECT t.*, p.name as plan_name FROM transactions t 
        LEFT JOIN plans p ON t.plan_id = p.id 
        ORDER BY t.created_at DESC LIMIT 20
    """)
    recent = cursor.fetchall()

    # 1. Router dashboard cards
    cursor.execute('''
        SELECT 
            r.id,
            r.name,
            r.location,
            (SELECT COUNT(*) FROM sessions s WHERE s.router_id = r.id AND s.status = 'active' AND s.expires_at > NOW()) as active_sessions,
            (SELECT COALESCE(SUM(t.amount_kes), 0) FROM transactions t WHERE t.router_id = r.id AND t.status = 'success' AND DATE(t.created_at) = CURRENT_DATE) as today_revenue
        FROM routers r
        ORDER BY r.created_at DESC
    ''')
    router_cards = cursor.fetchall()

    # 2. Reseller dashboard stats (top 5 by sales count this month)
    cursor.execute('''
        SELECT 
            r.id,
            r.name,
            r.commission_percent,
            r.balance_kes,
            COUNT(t.id) as sales_count,
            COALESCE(SUM(t.amount_kes), 0) as total_sales_amount
        FROM resellers r
        LEFT JOIN transactions t ON t.reseller_id = r.id 
          AND t.status = 'success' 
          AND t.created_at >= DATE_TRUNC('month', CURRENT_DATE)
        GROUP BY r.id
        ORDER BY sales_count DESC, total_sales_amount DESC
        LIMIT 5
    ''')
    top_resellers = cursor.fetchall()

    # 3. Session health counts
    cursor.execute('''
        SELECT 
            COUNT(CASE WHEN status = 'pending' THEN 1 END) as pending_count,
            COUNT(CASE WHEN status = 'active' AND expires_at > NOW() THEN 1 END) as active_count,
            COUNT(CASE WHEN status = 'expired' OR (status = 'active' AND expires_at <= NOW()) THEN 1 END) as expired_count
        FROM sessions
    ''')
    health = cursor.fetchone()

    conn.close()
    return {
        'today_revenue': today,
        'week_revenue': week,
        'total_revenue': total,
        'recent_transactions': recent,
        'router_cards': router_cards,
        'top_resellers': top_resellers,
        'session_health': health
    }

def get_reseller_by_phone(phone):
    if not phone:
        return None
    cleaned_phone = clean_reseller_phone(phone)
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('SELECT * FROM resellers WHERE phone = %s', (cleaned_phone,))
    reseller = cursor.fetchone()
    conn.close()
    return reseller

def get_reseller_routers(reseller_id):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('''
        SELECT 
            r.*,
            (SELECT COUNT(*) FROM sessions s WHERE s.router_id = r.id AND s.status = 'active' AND s.expires_at > NOW()) as active_sessions_count,
            (SELECT COALESCE(SUM(t.amount_kes), 0) FROM transactions t WHERE t.router_id = r.id AND t.status = 'success') as revenue,
            (SELECT COALESCE(SUM(t.amount_kes), 0) FROM transactions t WHERE t.router_id = r.id AND t.status = 'success' AND DATE(t.created_at) = CURRENT_DATE) as today_revenue
        FROM routers r
        WHERE r.reseller_id = %s
        ORDER BY r.created_at DESC
    ''', (reseller_id,))
    routers = cursor.fetchall()
    conn.close()
    return routers

def get_reseller_stats(reseller_id):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    
    # Get basic reseller details + sales count + commission
    cursor.execute('''
        SELECT 
            r.*,
            (SELECT COUNT(*) FROM transactions t WHERE t.reseller_id = r.id AND t.status = 'success') as sales_count,
            (SELECT COALESCE(SUM(t.amount_kes * r.commission_percent / 100), 0) FROM transactions t WHERE t.reseller_id = r.id AND t.status = 'success') as total_commission_earned
        FROM resellers r
        WHERE r.id = %s
    ''', (reseller_id,))
    stats = cursor.fetchone()
    if not stats:
        conn.close()
        return None

    # Get stats filtered to this reseller's routers
    # Today revenue from success transactions on this reseller's routers
    cursor.execute('''
        SELECT COALESCE(SUM(t.amount_kes), 0) as today_revenue
        FROM transactions t
        JOIN routers r ON t.router_id = r.id
        WHERE r.reseller_id = %s AND t.status = 'success' AND DATE(t.created_at) = CURRENT_DATE
    ''', (reseller_id,))
    stats['today_revenue'] = cursor.fetchone()['today_revenue']

    # Week revenue
    cursor.execute('''
        SELECT COALESCE(SUM(t.amount_kes), 0) as week_revenue
        FROM transactions t
        JOIN routers r ON t.router_id = r.id
        WHERE r.reseller_id = %s AND t.status = 'success' AND t.created_at >= NOW() - INTERVAL '7 days'
    ''', (reseller_id,))
    stats['week_revenue'] = cursor.fetchone()['week_revenue']

    # Total revenue
    cursor.execute('''
        SELECT COALESCE(SUM(t.amount_kes), 0) as total_revenue
        FROM transactions t
        JOIN routers r ON t.router_id = r.id
        WHERE r.reseller_id = %s AND t.status = 'success'
    ''', (reseller_id,))
    stats['total_revenue'] = cursor.fetchone()['total_revenue']

    # Active sessions count
    cursor.execute('''
        SELECT COUNT(*) as active_sessions_count
        FROM sessions s
        JOIN routers r ON s.router_id = r.id
        WHERE r.reseller_id = %s AND s.status = 'active' AND s.expires_at > NOW()
    ''', (reseller_id,))
    stats['active_sessions_count'] = cursor.fetchone()['active_sessions_count']

    # Total transactions count
    cursor.execute('''
        SELECT COUNT(*) as total_transactions_count
        FROM transactions t
        JOIN routers r ON t.router_id = r.id
        WHERE r.reseller_id = %s
    ''', (reseller_id,))
    stats['total_transactions_count'] = cursor.fetchone()['total_transactions_count']

    conn.close()
    return stats

def get_reseller_transactions(reseller_id, limit=20):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('''
        SELECT t.*, p.name as plan_name 
        FROM transactions t 
        LEFT JOIN plans p ON t.plan_id = p.id 
        JOIN routers r ON t.router_id = r.id
        WHERE r.reseller_id = %s
        ORDER BY t.created_at DESC 
        LIMIT %s
    ''', (reseller_id, limit))
    transactions = cursor.fetchall()
    conn.close()
    return transactions

def mark_reseller_onboarded(reseller_id):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('UPDATE resellers SET onboarded = TRUE WHERE id = %s', (reseller_id,))
    conn.commit()
    conn.close()

def create_paystack_subaccount(business_name, phone, percentage_charge):
    """Legacy placeholder retained for compatibility; bank payouts do not use mobile-money subaccounts."""
    return None


def update_reseller_subaccount(reseller_id, subaccount_code):
    """Store the Paystack subaccount_code on the reseller record."""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        'UPDATE resellers SET subaccount_code = %s WHERE id = %s',
        (subaccount_code, reseller_id)
    )
    conn.commit()
    conn.close()


def update_reseller_payout_details(reseller_id, bank_name=None, account_name=None, account_number=None):
    """Store bank payout details for reseller settlements."""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        UPDATE resellers
        SET settlement_bank = COALESCE(%s, settlement_bank),
            settlement_account_name = COALESCE(%s, settlement_account_name),
            settlement_account_number = COALESCE(%s, settlement_account_number),
            payout_method = 'bank'
        WHERE id = %s
    ''', (bank_name, account_name, account_number, reseller_id))
    conn.commit()
    conn.close()


def get_commission_for_tier(tier):
    """Return the Onspot-keeps commission rate for a given tier.
    Defaults to starter (15%) if tier is unknown.
    """
    return COMMISSION_RATES.get(tier, 0.15)


def update_router_last_seen(router_id):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        UPDATE routers 
        SET last_seen = NOW(), status = 'online' 
        WHERE id = %s
    ''', (router_id,))
    conn.commit()
    conn.close()

def set_inactive_routers_offline():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        UPDATE routers 
        SET status = 'offline' 
        WHERE last_seen < NOW() - INTERVAL '3 minutes' 
        AND status = 'online'
    ''')
    conn.commit()
    conn.close()
