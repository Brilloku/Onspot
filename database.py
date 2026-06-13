import psycopg2
import psycopg2.extras
from config import Config
from datetime import datetime, timedelta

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
            duration_minutes INTEGER NOT NULL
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
            referral_code TEXT UNIQUE NOT NULL,
            commission_percent INTEGER DEFAULT 10,
            balance_kes INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS reseller_payouts (
            id SERIAL PRIMARY KEY,
            reseller_id INTEGER REFERENCES resellers(id) ON DELETE CASCADE,
            amount INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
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

    cursor.execute('SELECT COUNT(*) FROM plans')
    if cursor.fetchone()[0] == 0:
        plans = [
            ('1 Hour', 10, 60),
            ('Full Day', 50, 1440),
            ('1 Week', 200, 10080),
            ('1 Month', 500, 43200)
        ]
        cursor.executemany(
            'INSERT INTO plans (name, price_kes, duration_minutes) VALUES (%s, %s, %s)',
            plans
        )

    conn.commit()
    conn.close()

def get_all_plans():
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('SELECT * FROM plans')
    plans = cursor.fetchall()
    conn.close()
    return plans

def get_plan_by_id(plan_id):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('SELECT * FROM plans WHERE id = %s', (plan_id,))
    plan = cursor.fetchone()
    conn.close()
    return plan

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
    cursor.execute('''
        INSERT INTO sessions 
        (transaction_id, mac_address, ip_address, plan_name, duration_minutes, mikrotik_username, status, router_id)
        VALUES (%s, %s, %s, %s, %s, %s, 'pending', %s)
    ''', (transaction_id, mac, ip, plan_name, duration, mikrotik_username, router_id))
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

def get_reseller_by_code(code):
    if not code:
        return None
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('SELECT * FROM resellers WHERE referral_code = %s', (code,))
    reseller = cursor.fetchone()
    conn.close()
    return reseller

def get_reseller_by_id(reseller_id):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('SELECT * FROM resellers WHERE id = %s', (reseller_id,))
    reseller = cursor.fetchone()
    conn.close()
    return reseller

def create_reseller(name, phone, email, commission_percent):
    import uuid
    referral_code = str(uuid.uuid4())[:8]
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO resellers (name, phone, email, referral_code, commission_percent, balance_kes)
        VALUES (%s, %s, %s, %s, %s, 0)
        RETURNING id
    ''', (name, phone, email, referral_code, commission_percent))
    reseller_id = cursor.fetchone()[0]
    conn.commit()
    conn.close()
    return reseller_id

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

def record_reseller_payout(reseller_id):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('SELECT balance_kes FROM resellers WHERE id = %s', (reseller_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        return False
    balance = row[0]
    cursor.execute('UPDATE resellers SET balance_kes = 0 WHERE id = %s', (reseller_id,))
    cursor.execute('''
        INSERT INTO reseller_payouts (reseller_id, amount)
        VALUES (%s, %s)
    ''', (reseller_id, balance))
    conn.commit()
    conn.close()
    return True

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
            r.referral_code,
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

def get_reseller_stats(reseller_id):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('''
        SELECT 
            r.*,
            (SELECT COUNT(*) FROM transactions t WHERE t.reseller_id = r.id AND t.status = 'success') as sales_count,
            (SELECT COALESCE(SUM(t.amount_kes * r.commission_percent / 100), 0) FROM transactions t WHERE t.reseller_id = r.id AND t.status = 'success') as total_commission_earned
        FROM resellers r
        WHERE r.id = %s
    ''', (reseller_id,))
    stats = cursor.fetchone()
    conn.close()
    return stats
