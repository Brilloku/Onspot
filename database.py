import sqlite3
from datetime import datetime, timedelta
import os
from config import Config

def get_db():
    conn = sqlite3.connect(Config.DATABASE_URL)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db()
    cursor = conn.cursor()
    
    # Plans Table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS plans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            price_kes INTEGER NOT NULL,
            duration_minutes INTEGER NOT NULL
        )
    ''')

    # Transactions Table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            paystack_reference TEXT UNIQUE,
            amount_kes INTEGER NOT NULL,
            plan_id INTEGER,
            customer_phone TEXT,
            customer_email TEXT,
            mac_address TEXT,
            ip_address TEXT,
            status TEXT DEFAULT 'pending', -- pending, success, failed
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (plan_id) REFERENCES plans (id)
        )
    ''')

    # Sessions Table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            transaction_id INTEGER,
            mac_address TEXT,
            ip_address TEXT,
            plan_name TEXT,
            duration_minutes INTEGER,
            status TEXT DEFAULT 'pending', -- pending, active, expired
            mikrotik_username TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            activated_at TIMESTAMP,
            expires_at TIMESTAMP,
            FOREIGN KEY (transaction_id) REFERENCES transactions (id)
        )
    ''')
    
    # Seed plans if empty
    cursor.execute('SELECT COUNT(*) FROM plans')
    if cursor.fetchone()[0] == 0:
        plans = [
            ('1 Hour', 10, 60),
            ('Full Day', 50, 1440),
            ('1 Week', 200, 10080),
            ('1 Month', 500, 43200)
        ]
        cursor.executemany('INSERT INTO plans (name, price_kes, duration_minutes) VALUES (?, ?, ?)', plans)
    
    conn.commit()
    conn.close()

# Data access functions
def get_all_plans():
    conn = get_db()
    plans = conn.execute('SELECT * FROM plans').fetchall()
    conn.close()
    return plans

def get_plan_by_id(plan_id):
    conn = get_db()
    plan = conn.execute('SELECT * FROM plans WHERE id = ?', (plan_id,)).fetchone()
    conn.close()
    return plan

def create_transaction(reference, amount_kes, plan_id, phone, email, mac, ip):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO transactions (paystack_reference, amount_kes, plan_id, customer_phone, customer_email, mac_address, ip_address)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    ''', (reference, amount_kes, plan_id, phone, email, mac, ip))
    conn.commit()
    tx_id = cursor.lastrowid
    conn.close()
    return tx_id

def update_transaction_status(reference, status):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('UPDATE transactions SET status = ? WHERE paystack_reference = ?', (status, reference))
    conn.commit()
    conn.close()

def get_transaction_by_reference(reference):
    conn = get_db()
    tx = conn.execute('SELECT * FROM transactions WHERE paystack_reference = ?', (reference,)).fetchone()
    conn.close()
    return tx

def create_pending_session(transaction_id, mac, ip, plan_name, duration, mikrotik_username):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO sessions (transaction_id, mac_address, ip_address, plan_name, duration_minutes, mikrotik_username, status)
        VALUES (?, ?, ?, ?, ?, ?, 'pending')
    ''', (transaction_id, mac, ip, plan_name, duration, mikrotik_username))
    conn.commit()
    conn.close()

def get_pending_sessions():
    conn = get_db()
    sessions = conn.execute("SELECT * FROM sessions WHERE status = 'pending'").fetchall()
    conn.close()
    return sessions

def mark_session_activated(session_id):
    conn = get_db()
    cursor = conn.cursor()
    # First get duration
    row = conn.execute("SELECT duration_minutes FROM sessions WHERE id = ?", (session_id,)).fetchone()
    if row:
        duration = row['duration_minutes']
        now = datetime.now()
        expires = now + timedelta(minutes=duration)
        cursor.execute('''
            UPDATE sessions 
            SET status = 'active', 
                activated_at = ?, 
                expires_at = ? 
            WHERE id = ?
        ''', (now.strftime('%Y-%m-%d %H:%M:%S'), expires.strftime('%Y-%m-%d %H:%M:%S'), session_id))
        conn.commit()
    conn.close()

def get_active_sessions():
    conn = get_db()
    sessions = conn.execute("SELECT * FROM sessions WHERE status = 'active' AND expires_at > datetime('now', 'localtime')").fetchall()
    conn.close()
    return sessions

def get_dashboard_stats():
    conn = get_db()
    today_revenue = conn.execute("SELECT SUM(amount_kes) FROM transactions WHERE status='success' AND DATE(created_at) = DATE('now')").fetchone()[0] or 0
    week_revenue = conn.execute("SELECT SUM(amount_kes) FROM transactions WHERE status='success' AND created_at >= date('now', '-7 days')").fetchone()[0] or 0
    total_revenue = conn.execute("SELECT SUM(amount_kes) FROM transactions WHERE status='success'").fetchone()[0] or 0
    recent_transactions = conn.execute("SELECT t.*, p.name as plan_name FROM transactions t LEFT JOIN plans p ON t.plan_id = p.id ORDER BY created_at DESC LIMIT 20").fetchall()
    conn.close()
    return {
        'today_revenue': today_revenue,
        'week_revenue': week_revenue,
        'total_revenue': total_revenue,
        'recent_transactions': recent_transactions
    }
