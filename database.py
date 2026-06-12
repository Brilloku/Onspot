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

def create_transaction(reference, amount_kes, plan_id, phone, email, mac, ip):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO transactions 
        (paystack_reference, amount_kes, plan_id, customer_phone, customer_email, mac_address, ip_address)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
    ''', (reference, amount_kes, plan_id, phone, email, mac, ip))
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

def create_pending_session(transaction_id, mac, ip, plan_name, duration, mikrotik_username):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO sessions 
        (transaction_id, mac_address, ip_address, plan_name, duration_minutes, mikrotik_username, status)
        VALUES (%s, %s, %s, %s, %s, %s, 'pending')
    ''', (transaction_id, mac, ip, plan_name, duration, mikrotik_username))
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
    conn.close()
    return {
        'today_revenue': today,
        'week_revenue': week,
        'total_revenue': total,
        'recent_transactions': recent
    }
