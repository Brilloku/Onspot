import psycopg2
import psycopg2.extras
from psycopg2 import pool
from config import Config
from datetime import datetime, timedelta
import secrets
import string

# --- Pricing & Subscription Settings ---
# Starter Plan: KES 500 per router per month
SUBSCRIPTION_FEE_MONTHLY = 500
INSTALLATION_FEE_ONETIME = 500

# --- Connection Pooling ---
_db_pool = None

def init_pool():
    # Keep init_pool for backward compatibility, but don't eagerly create
    # pooled connections at import time. Using persistent pooled SSL
    # connections across process/worker boundaries can cause TLS errors
    # ("decryption failed or bad record mac") when the server or network
    # closes or re-negotiates sessions. We prefer to open short-lived
    # connections for each operation which avoids reusing a stale SSL
    # session.
    return

def get_db():
    """Return a fresh DB connection. Use a short-lived SSL connection to
    avoid stale/duplicated TLS state which can surface as "bad record
    mac" errors when connections are reused across threads/processes.
    """
    # psycopg2 accepts a DSN string; pass sslmode='require' to ensure TLS
    # when the server supports it. If the environment-provided URL already
    # includes sslmode, psycopg2 will respect that.
    try:
        # Connect with a small timeout to avoid blocking long-running jobs.
        return psycopg2.connect(dsn=Config.DATABASE_URL, connect_timeout=10, sslmode='require')
    except Exception:
        # On failure, re-raise so callers can handle/log operational errors.
        raise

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
            balance_kes NUMERIC(10, 2) DEFAULT 0.00,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    cursor.execute('ALTER TABLE resellers DROP COLUMN IF EXISTS referral_code')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS reseller_payouts (
            id SERIAL PRIMARY KEY,
            reseller_id INTEGER REFERENCES resellers(id) ON DELETE CASCADE,
            amount NUMERIC(10, 2) NOT NULL,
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
            router_cleanup_confirmed_at TIMESTAMP,
            FOREIGN KEY (transaction_id) REFERENCES transactions (id)
        )
    ''')

    cursor.execute('ALTER TABLE sessions ADD COLUMN IF NOT EXISTS router_id INTEGER REFERENCES routers(id)')
    cursor.execute('ALTER TABLE sessions ADD COLUMN IF NOT EXISTS router_cleanup_confirmed_at TIMESTAMP')
    cursor.execute('ALTER TABLE transactions ADD COLUMN IF NOT EXISTS reseller_id INTEGER REFERENCES resellers(id)')
    cursor.execute('ALTER TABLE transactions ADD COLUMN IF NOT EXISTS router_id INTEGER REFERENCES routers(id)')

    # Daraja M-Pesa additions
    cursor.execute('ALTER TABLE transactions ADD COLUMN IF NOT EXISTS checkout_request_id TEXT')
    cursor.execute('ALTER TABLE transactions ADD COLUMN IF NOT EXISTS merchant_request_id TEXT')
    cursor.execute('ALTER TABLE transactions ADD COLUMN IF NOT EXISTS mpesa_receipt_number TEXT')

    # Reseller custom additions
    cursor.execute('ALTER TABLE resellers ADD COLUMN IF NOT EXISTS password_hash TEXT')
    cursor.execute('ALTER TABLE resellers ADD COLUMN IF NOT EXISTS business_name TEXT')
    cursor.execute('ALTER TABLE resellers ADD COLUMN IF NOT EXISTS status TEXT DEFAULT \'active\'')
    cursor.execute('ALTER TABLE resellers ADD COLUMN IF NOT EXISTS tier TEXT DEFAULT \'starter\'')
    cursor.execute('ALTER TABLE resellers ADD COLUMN IF NOT EXISTS onboarded BOOLEAN DEFAULT FALSE')
    cursor.execute('ALTER TABLE resellers ADD COLUMN IF NOT EXISTS subaccount_code TEXT')
    cursor.execute('ALTER TABLE resellers ADD COLUMN IF NOT EXISTS payout_method TEXT DEFAULT \'mpesa\'')
    cursor.execute('ALTER TABLE resellers ADD COLUMN IF NOT EXISTS mpesa_number TEXT')
    cursor.execute('ALTER TABLE resellers ADD COLUMN IF NOT EXISTS portal_name TEXT')
    cursor.execute('ALTER TABLE resellers ADD COLUMN IF NOT EXISTS portal_welcome TEXT')
    cursor.execute("ALTER TABLE resellers ADD COLUMN IF NOT EXISTS portal_primary_color TEXT DEFAULT '#1D9E75'")

    # Router custom additions
    cursor.execute('ALTER TABLE routers ADD COLUMN IF NOT EXISTS reseller_id INTEGER REFERENCES resellers(id)')
    cursor.execute('ALTER TABLE routers ADD COLUMN IF NOT EXISTS status TEXT DEFAULT \'offline\'')
    cursor.execute('ALTER TABLE routers ADD COLUMN IF NOT EXISTS last_seen TIMESTAMP')
    
    # Subscription-based additions
    cursor.execute('ALTER TABLE routers ADD COLUMN IF NOT EXISTS plan_type TEXT DEFAULT \'starter\'')
    cursor.execute('ALTER TABLE routers ADD COLUMN IF NOT EXISTS monthly_fee INTEGER DEFAULT 500')
    cursor.execute('ALTER TABLE routers ADD COLUMN IF NOT EXISTS billing_cycle_start TIMESTAMP')
    cursor.execute('ALTER TABLE routers ADD COLUMN IF NOT EXISTS next_billing_date TIMESTAMP')
    cursor.execute('ALTER TABLE routers ADD COLUMN IF NOT EXISTS subscription_status TEXT DEFAULT \'active\'')
    cursor.execute('ALTER TABLE routers ADD COLUMN IF NOT EXISTS installation_fee_paid BOOLEAN DEFAULT FALSE')
    cursor.execute("ALTER TABLE routers ADD COLUMN IF NOT EXISTS site_type TEXT DEFAULT 'owned'")

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS subscription_payments (
            id SERIAL PRIMARY KEY,
            router_id INTEGER REFERENCES routers(id) ON DELETE CASCADE,
            amount INTEGER NOT NULL,
            payment_type TEXT NOT NULL, -- 'subscription' or 'installation'
            status TEXT DEFAULT 'pending',
            paystack_reference TEXT UNIQUE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            paid_at TIMESTAMP
        )
    ''')

    # --- Recurring Subscription Registry (flat KES 500/router/month) ---
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS subscriptions (
            id SERIAL PRIMARY KEY,
            router_id INTEGER UNIQUE REFERENCES routers(id) ON DELETE CASCADE,
            plan_type TEXT DEFAULT 'starter',
            monthly_fee INTEGER DEFAULT 500,
            billing_cycle_start TIMESTAMP,
            next_billing_date TIMESTAMP,
            status TEXT DEFAULT 'active',
            installation_fee_paid BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            paystack_auth_code TEXT,
            paystack_customer_code TEXT,
            paystack_subscription_code TEXT,
            grace_period_days INTEGER DEFAULT 3
        )
    ''')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_subscriptions_next_billing ON subscriptions(next_billing_date)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_subscriptions_status ON subscriptions(status)')

    # --- Billing Attempt Log (audit trail of each charge attempt) ---
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS billing_attempts (
            id SERIAL PRIMARY KEY,
            router_id INTEGER REFERENCES routers(id) ON DELETE CASCADE,
            payment_id INTEGER REFERENCES subscription_payments(id) ON DELETE SET NULL,
            attempt_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            method TEXT NOT NULL, -- 'paystack_charge' or 'paystack_subscription'
            amount INTEGER NOT NULL,
            status TEXT NOT NULL, -- 'pending', 'success', 'failed'
            response_code TEXT,
            response_message TEXT
        )
    ''')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_billing_attempts_router ON billing_attempts(router_id)')

    # Session custom additions
    cursor.execute('ALTER TABLE sessions ADD COLUMN IF NOT EXISTS reseller_id INTEGER REFERENCES resellers(id)')
    cursor.execute('ALTER TABLE sessions ADD COLUMN IF NOT EXISTS download_speed_kbps INTEGER DEFAULT 1024')
    cursor.execute('ALTER TABLE sessions ADD COLUMN IF NOT EXISTS upload_speed_kbps INTEGER DEFAULT 512')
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

    cursor.execute('ALTER TABLE reseller_upgrades ADD COLUMN IF NOT EXISTS checkout_request_id TEXT')
    cursor.execute('ALTER TABLE reseller_upgrades ADD COLUMN IF NOT EXISTS merchant_request_id TEXT')
    cursor.execute('ALTER TABLE reseller_upgrades ADD COLUMN IF NOT EXISTS mpesa_receipt_number TEXT')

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

    # --- Voucher quota on resellers ---
    cursor.execute('ALTER TABLE resellers ADD COLUMN IF NOT EXISTS voucher_quota INT DEFAULT 50')

    # --- Voucher Batches ---
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS voucher_batches (
            id SERIAL PRIMARY KEY,
            reseller_id INTEGER NOT NULL REFERENCES resellers(id),
            quantity INT NOT NULL,
            plan_id INTEGER NOT NULL REFERENCES plans(id),
            unit_cost NUMERIC(10,2) NOT NULL,
            total_cost NUMERIC(10,2) NOT NULL,
            expires_in_days INT NOT NULL DEFAULT 30,
            created_at TIMESTAMPTZ DEFAULT now(),
            CONSTRAINT expires_range CHECK (expires_in_days BETWEEN 7 AND 180)
        )
    ''')

    # --- Vouchers ---
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS vouchers (
            id SERIAL PRIMARY KEY,
            batch_id INTEGER NOT NULL REFERENCES voucher_batches(id),
            code VARCHAR(9) UNIQUE NOT NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'unused',
            expires_at TIMESTAMPTZ NOT NULL,
            redeemed_at TIMESTAMPTZ,
            redeemed_mac VARCHAR(17),
            router_id INTEGER REFERENCES routers(id),
            CONSTRAINT valid_status CHECK (status IN ('unused', 'redeemed', 'expired', 'voided'))
        )
    ''')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_vouchers_batch_status ON vouchers(batch_id, status)')

    # --- Trusted Devices ---
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS trusted_devices (
            id SERIAL PRIMARY KEY,
            mac_address VARCHAR(17) NOT NULL,
            owner_type VARCHAR(20) NOT NULL,
            owner_id INTEGER REFERENCES resellers(id),
            label VARCHAR(100) NOT NULL,
            created_at TIMESTAMPTZ DEFAULT now(),
            created_by INTEGER NOT NULL,
            CONSTRAINT valid_owner_type CHECK (owner_type IN ('platform_admin', 'reseller'))
        )
    ''')
    cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_trusted_devices_scope\n        ON trusted_devices (mac_address, owner_type, COALESCE(owner_id, 0))\n    ')

    cursor.execute('ALTER TABLE resellers ALTER COLUMN balance_kes TYPE NUMERIC(10, 2)')
    cursor.execute('ALTER TABLE reseller_payouts ALTER COLUMN amount TYPE NUMERIC(10, 2)')
    cursor.execute('ALTER TABLE reseller_payouts ADD COLUMN IF NOT EXISTS mpesa_number TEXT')
    cursor.execute("ALTER TABLE reseller_payouts ADD COLUMN IF NOT EXISTS status TEXT DEFAULT 'pending'")
    cursor.execute("ALTER TABLE reseller_payouts ADD COLUMN IF NOT EXISTS requested_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP")
    cursor.execute("ALTER TABLE reseller_payouts ADD COLUMN IF NOT EXISTS processed_at TIMESTAMP")
    cursor.execute("ALTER TABLE reseller_payouts ADD COLUMN IF NOT EXISTS reference TEXT")

    # --- Expenses ---
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS expenses (
            id SERIAL PRIMARY KEY,
            site_id INTEGER NOT NULL REFERENCES routers(id) ON DELETE CASCADE,
            category TEXT NOT NULL,
            amount NUMERIC(10, 2) NOT NULL,
            frequency TEXT DEFAULT 'one_off',
            due_date DATE NOT NULL,
            paid_date DATE,
            status TEXT DEFAULT 'pending',
            note TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_expenses_site_id ON expenses(site_id)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_expenses_status ON expenses(status)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_expenses_category ON expenses(category)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_expenses_due_date ON expenses(due_date)')

    cursor.execute('CREATE INDEX IF NOT EXISTS idx_sessions_pending_router ON sessions(router_id, status) WHERE status = \'pending\'')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_sessions_expired_cleanup ON sessions(router_id, status, expires_at, router_cleanup_confirmed_at) WHERE status = \'expired\'')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_sessions_active_expiry ON sessions(expires_at, status) WHERE status = \'active\'')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_sessions_mac_status ON sessions(mac_address, status)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_routers_poll_key ON routers(poll_key) WHERE status IS DISTINCT FROM \'deleted\'')

    cursor.execute('ALTER TABLE transactions ADD COLUMN IF NOT EXISTS access_code TEXT')
    cursor.execute('ALTER TABLE transactions ADD COLUMN IF NOT EXISTS provider_fee_kes NUMERIC(10, 2)')
    cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_transactions_access_code ON transactions(access_code) WHERE access_code IS NOT NULL')
    cursor.execute("ALTER TABLE resellers ADD COLUMN IF NOT EXISTS sms_delivery TEXT DEFAULT 'page'")

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS sms_wallets (
            reseller_id INTEGER PRIMARY KEY REFERENCES resellers(id) ON DELETE CASCADE,
            balance_units INTEGER NOT NULL DEFAULT 0 CHECK (balance_units >= 0),
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS sms_topups (
            id SERIAL PRIMARY KEY,
            reseller_id INTEGER NOT NULL REFERENCES resellers(id) ON DELETE CASCADE,
            reference TEXT UNIQUE NOT NULL,
            amount_kes INTEGER NOT NULL,
            units INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            paid_at TIMESTAMP
        )
    ''')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS sms_ledger (
            id SERIAL PRIMARY KEY,
            reseller_id INTEGER NOT NULL REFERENCES resellers(id) ON DELETE CASCADE,
            delta INTEGER NOT NULL,
            reason TEXT NOT NULL,
            ref TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (reason, ref)
        )
    ''')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS sms_outbox (
            id SERIAL PRIMARY KEY,
            reseller_id INTEGER NOT NULL REFERENCES resellers(id) ON DELETE CASCADE,
            transaction_id INTEGER REFERENCES transactions(id) ON DELETE SET NULL,
            phone TEXT NOT NULL,
            message TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt_at TIMESTAMP NOT NULL DEFAULT NOW(),
            locked_at TIMESTAMP,
            last_error TEXT,
            provider_ref TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            sent_at TIMESTAMP
        )
    ''')
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_sms_outbox_due ON sms_outbox(next_attempt_at) WHERE status IN ('pending', 'sending')")
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_sms_outbox_tx ON sms_outbox(transaction_id)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_sms_ledger_reseller ON sms_ledger(reseller_id, id DESC)')

    conn.commit()
    conn.close()

    migrate_to_subscriptions()
    migrate_site_types()

def migrate_to_subscriptions():
    """Migrate existing routers to the new subscription model.
    Sets next_billing_date based on signup date so nobody is double-charged
    mid-cycle. Existing routers are treated as active with installation paid
    (legacy onboarding already bundled setup), then mirrored into the
    `subscriptions` registry table.
    """
    conn = get_db()
    cursor = conn.cursor()
    # Set default values for routers missing subscription data
    # Use signup date (created_at) to determine next_billing_date to avoid double-charging
    cursor.execute('''
        UPDATE routers 
        SET plan_type = 'starter',
            monthly_fee = 500,
            subscription_status = 'active',
            installation_fee_paid = TRUE,
            billing_cycle_start = created_at,
            next_billing_date = created_at + (
                INTERVAL '1 month' * (
                    EXTRACT(year FROM age(NOW(), created_at)) * 12 +
                    EXTRACT(month FROM age(NOW(), created_at)) +
                    CASE WHEN EXTRACT(day FROM NOW()) >= EXTRACT(day FROM created_at) THEN 1 ELSE 0 END
                )
            )
        WHERE next_billing_date IS NULL
          AND status IS DISTINCT FROM 'deleted'
          AND subscription_status IS DISTINCT FROM 'pending'
    ''')

    # Sync the subscriptions registry table from the routers columns.
    cursor.execute('''
        INSERT INTO subscriptions (router_id, plan_type, monthly_fee, billing_cycle_start, next_billing_date, status, installation_fee_paid)
        SELECT id, plan_type, monthly_fee, billing_cycle_start, next_billing_date, subscription_status, installation_fee_paid
        FROM routers
        WHERE status IS DISTINCT FROM 'deleted'
          AND subscription_status IS DISTINCT FROM 'pending'
        ON CONFLICT (router_id) DO NOTHING
    ''')

    # Keep registry in sync if router columns were updated by older code.
    cursor.execute('''
        UPDATE subscriptions s
        SET plan_type = COALESCE(r.plan_type, s.plan_type),
            monthly_fee = COALESCE(r.monthly_fee, s.monthly_fee),
            billing_cycle_start = COALESCE(r.billing_cycle_start, s.billing_cycle_start),
            next_billing_date = COALESCE(r.next_billing_date, s.next_billing_date),
            status = COALESCE(r.subscription_status, s.status),
            installation_fee_paid = COALESCE(r.installation_fee_paid, s.installation_fee_paid)
        FROM routers r
        WHERE s.router_id = r.id
    ''')

    conn.commit()
    conn.close()

def migrate_site_types():
    """Backfill site_type on routers: all rows default to 'owned';
    any router belonging to a reseller matching Rodgers Maina / Police Canteen
    is set to 'legacy_licensed'. Safe to re-run — idempotent.
    """
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE routers SET site_type = 'owned' WHERE site_type IS NULL")
    cursor.execute("""
        UPDATE routers
        SET site_type = 'legacy_licensed'
        WHERE reseller_id IN (
            SELECT id FROM resellers
            WHERE LOWER(name) LIKE '%rodgers%'
               OR LOWER(business_name) LIKE '%police%'
               OR LOWER(business_name) LIKE '%canteen%'
        )
    """)
    conn.commit()
    conn.close()

def get_legacy_licensee_info():
    """Return billing status for the one legacy-licensed reseller (Police Canteen).
    Returns None if no legacy_licensed router exists.
    """
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute("""
        SELECT
            r.id,
            r.name as router_name,
            r.location,
            r.subscription_status,
            r.next_billing_date,
            res.name as reseller_name,
            res.business_name,
            (
                SELECT MAX(sp.paid_at)
                FROM subscription_payments sp
                WHERE sp.router_id = r.id AND sp.status = 'success'
            ) as last_paid_at
        FROM routers r
        JOIN resellers res ON r.reseller_id = res.id
        WHERE r.site_type = 'legacy_licensed'
          AND r.status IS DISTINCT FROM 'deleted'
        LIMIT 1
    """)
    row = cursor.fetchone()
    conn.close()
    return row

# --- Expense & Site Cost Functions ---

def get_all_expenses(site_id=None, status=None, category=None):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    query = """
        SELECT
            e.*,
            r.name as site_name,
            r.location as site_location
        FROM expenses e
        JOIN routers r ON e.site_id = r.id
        WHERE COALESCE(r.site_type, 'owned') = 'owned'
          AND r.status IS DISTINCT FROM 'deleted'
    """
    params = []
    if site_id:
        query += " AND e.site_id = %s"
        params.append(site_id)
    if status and status != 'all':
        query += " AND e.status = %s"
        params.append(status)
    if category and category != 'all':
        query += " AND e.category = %s"
        params.append(category)
    query += " ORDER BY e.due_date DESC, e.id DESC"
    cursor.execute(query, tuple(params))
    rows = cursor.fetchall()
    conn.close()
    return rows

def get_expense_by_id(expense_id):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute("""
        SELECT e.*, r.name as site_name, r.location as site_location
        FROM expenses e
        JOIN routers r ON e.site_id = r.id
        WHERE e.id = %s
    """, (expense_id,))
    row = cursor.fetchone()
    conn.close()
    return row

def create_expense(site_id, category, amount, frequency, due_date, note='', status='pending', paid_date=None):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO expenses (site_id, category, amount, frequency, due_date, paid_date, status, note)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id
    """, (site_id, category, amount, frequency, due_date, paid_date, status, note))
    expense_id = cursor.fetchone()[0]
    conn.commit()
    conn.close()
    return expense_id

def update_expense(expense_id, category, amount, frequency, due_date, note, status=None, paid_date=None):
    conn = get_db()
    cursor = conn.cursor()
    if status and paid_date is not None:
        cursor.execute("""
            UPDATE expenses
            SET category = %s, amount = %s, frequency = %s, due_date = %s, note = %s, status = %s, paid_date = %s
            WHERE id = %s
        """, (category, amount, frequency, due_date, note, status, paid_date, expense_id))
    elif status:
        cursor.execute("""
            UPDATE expenses
            SET category = %s, amount = %s, frequency = %s, due_date = %s, note = %s, status = %s
            WHERE id = %s
        """, (category, amount, frequency, due_date, note, status, expense_id))
    else:
        cursor.execute("""
            UPDATE expenses
            SET category = %s, amount = %s, frequency = %s, due_date = %s, note = %s
            WHERE id = %s
        """, (category, amount, frequency, due_date, note, expense_id))
    conn.commit()
    conn.close()

def mark_expense_paid(expense_id):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        UPDATE expenses
        SET status = 'paid', paid_date = CURRENT_DATE
        WHERE id = %s
    """, (expense_id,))
    conn.commit()
    conn.close()

def delete_expense(expense_id):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM expenses WHERE id = %s", (expense_id,))
    conn.commit()
    conn.close()

def get_pending_lease_payments():
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute("""
        SELECT
            COALESCE(SUM(e.amount), 0) as total_amount,
            COUNT(e.id) as count
        FROM expenses e
        JOIN routers r ON e.site_id = r.id
        WHERE e.category = 'lease'
          AND e.status IN ('pending', 'overdue')
          AND COALESCE(r.site_type, 'owned') = 'owned'
          AND r.status IS DISTINCT FROM 'deleted'
    """)
    res = cursor.fetchone() or {'total_amount': 0, 'count': 0}
    conn.close()
    return float(res['total_amount']), int(res['count'])

def get_site_financials(site_id):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

    # 1. This Month Revenue
    cursor.execute("""
        SELECT COALESCE(SUM(amount_kes), 0) as month_revenue
        FROM transactions
        WHERE router_id = %s
          AND status = 'success'
          AND created_at >= DATE_TRUNC('month', CURRENT_DATE)
    """, (site_id,))
    month_rev_row = cursor.fetchone()
    month_revenue = float(month_rev_row['month_revenue']) if month_rev_row else 0.0

    # 2. Total Lifetime Revenue
    cursor.execute("""
        SELECT COALESCE(SUM(amount_kes), 0) as total_revenue
        FROM transactions
        WHERE router_id = %s
          AND status = 'success'
    """, (site_id,))
    tot_rev_row = cursor.fetchone()
    total_revenue = float(tot_rev_row['total_revenue']) if tot_rev_row else 0.0

    # 3. This Month Expenses
    cursor.execute("""
        SELECT COALESCE(SUM(amount), 0) as month_expenses
        FROM expenses
        WHERE site_id = %s
          AND (
              frequency = 'recurring_monthly'
              OR (due_date >= DATE_TRUNC('month', CURRENT_DATE) AND due_date < DATE_TRUNC('month', CURRENT_DATE) + INTERVAL '1 month')
          )
    """, (site_id,))
    month_exp_row = cursor.fetchone()
    month_expenses = float(month_exp_row['month_expenses']) if month_exp_row else 0.0

    # 4. Total Lifetime Expenses
    cursor.execute("""
        SELECT COALESCE(SUM(amount), 0) as total_expenses
        FROM expenses
        WHERE site_id = %s
    """, (site_id,))
    tot_exp_row = cursor.fetchone()
    total_expenses = float(tot_exp_row['total_expenses']) if tot_exp_row else 0.0

    # 5. Site Expenses list
    cursor.execute("""
        SELECT * FROM expenses
        WHERE site_id = %s
        ORDER BY due_date DESC, id DESC
    """, (site_id,))
    site_expenses = cursor.fetchall()

    conn.close()

    return {
        'month_revenue': month_revenue,
        'month_expenses': month_expenses,
        'month_net': month_revenue - month_expenses,
        'total_revenue': total_revenue,
        'total_expenses': total_expenses,
        'total_net': total_revenue - total_expenses,
        'expenses': site_expenses
    }

def get_expenses_summary():
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute("""
        SELECT
            COALESCE(SUM(CASE WHEN e.frequency = 'recurring_monthly' OR (e.due_date >= DATE_TRUNC('month', CURRENT_DATE) AND e.due_date < DATE_TRUNC('month', CURRENT_DATE) + INTERVAL '1 month') THEN e.amount ELSE 0 END), 0) as month_total,
            COALESCE(SUM(CASE WHEN e.status = 'paid' AND (e.paid_date >= DATE_TRUNC('month', CURRENT_DATE) OR (e.due_date >= DATE_TRUNC('month', CURRENT_DATE) AND e.due_date < DATE_TRUNC('month', CURRENT_DATE) + INTERVAL '1 month')) THEN e.amount ELSE 0 END), 0) as month_paid,
            COALESCE(SUM(CASE WHEN e.status = 'pending' THEN e.amount ELSE 0 END), 0) as total_pending,
            COALESCE(SUM(CASE WHEN e.status = 'overdue' THEN e.amount ELSE 0 END), 0) as total_overdue,
            COUNT(CASE WHEN e.status = 'pending' THEN 1 END) as pending_count,
            COUNT(CASE WHEN e.status = 'overdue' THEN 1 END) as overdue_count
        FROM expenses e
        JOIN routers r ON e.site_id = r.id
        WHERE COALESCE(r.site_type, 'owned') = 'owned'
          AND r.status IS DISTINCT FROM 'deleted'
    """)
    row = cursor.fetchone()
    conn.close()
    return row or {
        'month_total': 0, 'month_paid': 0, 'total_pending': 0,
        'total_overdue': 0, 'pending_count': 0, 'overdue_count': 0
    }

def process_expense_cycles():
    """Daily/periodic scheduler maintenance for expenses:
    1. Flips any pending expense with due_date < CURRENT_DATE to 'overdue'.
    2. For recurring_monthly expenses that were paid whose next due_date has arrived,
       advances due_date by 1 month, resets status to 'pending', and clears paid_date.
    """
    conn = get_db()
    cursor = conn.cursor()
    # Mark overdue
    cursor.execute("""
        UPDATE expenses
        SET status = 'overdue'
        WHERE status = 'pending'
          AND due_date < CURRENT_DATE
    """)
    overdue_count = cursor.rowcount

    # Rollover recurring monthly expenses that were paid
    cursor.execute("""
        UPDATE expenses
        SET due_date = due_date + INTERVAL '1 month',
            status = 'pending',
            paid_date = NULL
        WHERE frequency = 'recurring_monthly'
          AND status = 'paid'
          AND due_date <= CURRENT_DATE
    """)
    rollover_count = cursor.rowcount

    conn.commit()
    conn.close()
    return overdue_count, rollover_count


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
    # Use a sentinel so admin edits don't wipe out the reseller_id assignment.
    # When reseller_id is None we preserve the existing value; when it's a real
    # id (including 0 meaning "un-assign") we update it.
    if reseller_id is None:
        cursor.execute('''
            UPDATE plans
            SET name = %s,
                price_kes = %s,
                duration_minutes = %s,
                download_speed_kbps = %s,
                upload_speed_kbps = %s,
                description = %s,
                is_active = %s
            WHERE id = %s
        ''', (name, price_kes, duration_minutes, download_speed_kbps, upload_speed_kbps, description, is_active, plan_id))
    else:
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

def try_create_transaction(reference, amount_kes, plan_id, phone, email, mac, ip, reseller_id=None, router_id=None, minutes=2):
    """Atomic check-and-insert: a rapid burst of duplicate submissions for
    the same mac/phone (double-tap, page refresh, retry) previously could
    all pass pending_transaction_exists() before any of them committed
    their insert, letting multiple real charges fire concurrently -- which
    Safaricom then rejects as "Duplicated MSISDN...existing USSD Session".
    A Postgres advisory lock serializes requests for the same mac/phone so
    only the first one actually proceeds; the rest see the just-committed
    pending row and are correctly blocked. Returns True if the transaction
    was created, False if a recent pending one already exists."""
    conn = get_db()
    cursor = conn.cursor()
    lock_key = mac or phone or ''
    cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (lock_key,))

    cutoff = datetime.utcnow() - timedelta(minutes=minutes)
    cursor.execute(
        "SELECT 1 FROM transactions WHERE status = 'pending' AND (mac_address = %s OR customer_phone = %s) AND created_at > %s LIMIT 1",
        (mac, phone, cutoff)
    )
    if cursor.fetchone():
        conn.close()
        return False

    cursor.execute('''
        INSERT INTO transactions 
        (paystack_reference, amount_kes, plan_id, customer_phone, customer_email, mac_address, ip_address, reseller_id, router_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
    ''', (reference, amount_kes, plan_id, phone, email, mac, ip, reseller_id, router_id))
    conn.commit()
    conn.close()
    return True

def update_transaction_status(reference, status):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        'UPDATE transactions SET status = %s WHERE paystack_reference = %s',
        (status, reference)
    )
    conn.commit()
    conn.close()

def expire_stale_pending_transactions(minutes=10):
    """Safety net alongside the charge.failed webhook handler: if a webhook
    is ever missed (network blip, server asleep on a free-tier host, etc.)
    this catches transactions stuck at 'pending' well past any realistic
    STK/USSD timeout and marks them failed so they don't sit forever."""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        UPDATE transactions SET status = 'failed'
        WHERE status = 'pending'
        AND created_at < NOW() - %s * INTERVAL '1 minute'
    ''', (minutes,))
    updated = cursor.rowcount
    conn.commit()
    conn.close()
    return updated

def get_transaction_by_reference(reference):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('SELECT * FROM transactions WHERE paystack_reference = %s', (reference,))
    tx = cursor.fetchone()
    conn.close()
    return tx

def create_daraja_transaction(reference, checkout_request_id, merchant_request_id, amount_kes, plan_id, phone, email, mac, ip, reseller_id=None, router_id=None):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO transactions 
        (paystack_reference, checkout_request_id, merchant_request_id, amount_kes, plan_id, customer_phone, customer_email, mac_address, ip_address, reseller_id, router_id, status)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending')
    ''', (reference, checkout_request_id, merchant_request_id, amount_kes, plan_id, phone, email, mac, ip, reseller_id, router_id))
    conn.commit()
    conn.close()

def get_transaction_by_checkout_id(checkout_request_id):
    if not checkout_request_id:
        return None
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('SELECT * FROM transactions WHERE checkout_request_id = %s', (checkout_request_id,))
    tx = cursor.fetchone()
    conn.close()
    return tx

def update_transaction_daraja_success(checkout_request_id, mpesa_receipt_number):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE transactions SET status = 'success', mpesa_receipt_number = %s WHERE checkout_request_id = %s",
        (mpesa_receipt_number, checkout_request_id)
    )
    conn.commit()
    conn.close()

def update_transaction_daraja_failed(checkout_request_id):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE transactions SET status = 'failed' WHERE checkout_request_id = %s",
        (checkout_request_id,)
    )
    conn.commit()
    conn.close()

def update_transaction_finoq_initiated(reference, finoq_reference=None, checkout_request_id=None):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        UPDATE transactions
        SET checkout_request_id = COALESCE(%s, checkout_request_id),
            merchant_request_id = COALESCE(%s, merchant_request_id)
        WHERE paystack_reference = %s
    ''', (checkout_request_id or finoq_reference, finoq_reference, reference))
    conn.commit()
    conn.close()

def update_transaction_finoq_success(reference, mpesa_receipt_number=None):
    conn = get_db()
    cursor = conn.cursor()
    if mpesa_receipt_number:
        cursor.execute(
            "UPDATE transactions SET status = 'success', mpesa_receipt_number = %s WHERE paystack_reference = %s",
            (mpesa_receipt_number, reference)
        )
    else:
        cursor.execute(
            "UPDATE transactions SET status = 'success' WHERE paystack_reference = %s",
            (reference,)
        )
    conn.commit()
    conn.close()

def update_transaction_finoq_failed(reference):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE transactions SET status = 'failed' WHERE paystack_reference = %s AND status = 'pending'",
        (reference,)
    )
    conn.commit()
    conn.close()

def get_transaction_by_finoq_reference(finoq_reference):
    if not finoq_reference:
        return None
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('''
        SELECT * FROM transactions
        WHERE paystack_reference = %s
           OR checkout_request_id = %s
           OR merchant_request_id = %s
        LIMIT 1
    ''', (finoq_reference, finoq_reference, finoq_reference))
    tx = cursor.fetchone()
    conn.close()
    return tx

def create_pending_session(transaction_id, mac, ip, plan_name, duration, mikrotik_username, router_id=None, reseller_id=None, download_speed_kbps=1024, upload_speed_kbps=512):
    conn = get_db()
    cursor = conn.cursor()

    if mac:
        mac = str(mac).strip().upper().replace('-', ':')
    if not download_speed_kbps:
        download_speed_kbps = 1024
    if not upload_speed_kbps:
        upload_speed_kbps = 512

    # Fetch reseller_id from transaction only when we have a real transaction_id
    if transaction_id is not None and reseller_id is None:
        cursor.execute('SELECT reseller_id FROM transactions WHERE id = %s', (transaction_id,))
        row = cursor.fetchone()
        reseller_id = row[0] if row else None

    cursor.execute('''
        INSERT INTO sessions
        (transaction_id, mac_address, ip_address, plan_name, duration_minutes, mikrotik_username, status, router_id, reseller_id, download_speed_kbps, upload_speed_kbps)
        VALUES (%s, %s, %s, %s, %s, %s, 'pending', %s, %s, %s, %s)
    ''', (transaction_id, mac, ip, plan_name, duration, mikrotik_username, router_id, reseller_id, download_speed_kbps, upload_speed_kbps))
    conn.commit()
    conn.close()

def get_pending_sessions():
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute("SELECT * FROM sessions WHERE status = 'pending'")
    sessions = cursor.fetchall()
    conn.close()
    return sessions


def get_pending_session_by_mac(mac, router_id=None):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    if router_id:
        cursor.execute("SELECT * FROM sessions WHERE status = 'pending' AND mac_address = %s AND router_id = %s", (mac, router_id))
    else:
        cursor.execute("SELECT * FROM sessions WHERE status = 'pending' AND mac_address = %s", (mac,))
    row = cursor.fetchone()
    conn.close()
    return row


def get_existing_session_for_mac(mac, router_id=None):
    """Return a pending or active session for the given MAC and optional router."""
    if not mac:
        return None
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    if router_id:
        cursor.execute("""
            SELECT * FROM sessions
            WHERE mac_address = %s
              AND (
                  status = 'pending'
                  OR (status = 'active' AND expires_at > NOW())
              )
              AND (router_id = %s OR router_id IS NULL)
            ORDER BY created_at DESC
            LIMIT 1
        """, (mac, router_id))
    else:
        cursor.execute("""
            SELECT * FROM sessions
            WHERE mac_address = %s
              AND (
                  status = 'pending'
                  OR (status = 'active' AND expires_at > NOW())
              )
            ORDER BY created_at DESC
            LIMIT 1
        """, (mac,))
    row = cursor.fetchone()
    conn.close()
    return row


def get_active_session_by_mac(mac, router_id=None):
    """Return an active session for the given MAC (and optional router).
    Active means status='active' and expires_at > NOW().
    """
    if not mac:
        return None
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    if router_id:
        cursor.execute("SELECT * FROM sessions WHERE mac_address = %s AND status = 'active' AND expires_at > NOW() AND (router_id = %s OR router_id IS NULL) LIMIT 1", (mac, router_id))
    else:
        cursor.execute("SELECT * FROM sessions WHERE mac_address = %s AND status = 'active' AND expires_at > NOW() LIMIT 1", (mac,))
    row = cursor.fetchone()
    conn.close()
    return row


def pending_transaction_exists(mac, phone, minutes=2):
    """Return True if a still-pending payment transaction for this MAC or
    phone number was created within the last `minutes` minutes -- used to
    block a second STK push from firing while an earlier one for the same
    customer is still awaiting a PIN entry / timeout on their phone."""
    cutoff = datetime.utcnow() - timedelta(minutes=minutes)
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT 1 FROM transactions WHERE status = 'pending' AND (mac_address = %s OR customer_phone = %s) AND created_at > %s LIMIT 1",
        (mac, phone, cutoff)
    )
    exists = cursor.fetchone() is not None
    conn.close()
    return exists

def pending_recent_exists(mac, router_id=None, minutes=2):
    """Return True if a pending session for `mac` (and optional router)
    was created within the last `minutes` minutes. This prevents creating
    many duplicate pending re-provision requests on flapping connections.
    """
    if not mac:
        return False
    cutoff = datetime.utcnow() - timedelta(minutes=minutes)
    conn = get_db()
    cursor = conn.cursor()
    if router_id:
        cursor.execute(
            "SELECT 1 FROM sessions WHERE status = 'pending' AND mac_address = %s AND router_id = %s AND created_at > %s LIMIT 1",
            (mac, router_id, cutoff)
        )
    else:
        cursor.execute(
            "SELECT 1 FROM sessions WHERE status = 'pending' AND mac_address = %s AND created_at > %s LIMIT 1",
            (mac, cutoff)
        )
    exists = cursor.fetchone() is not None
    conn.close()
    return exists

def mark_session_activated(session_id, router_id=None):
    """Mark a pending session as active. If router_id is provided, validate
    that the session belongs to that router before updating (prevents one
    router from acknowledging another router's session). Idempotent: calling
    again on an already-active session is a no-op and returns False.
    Returns True if the session was transitioned, False otherwise."""
    conn = get_db()
    cursor = conn.cursor()
    if router_id is not None:
        cursor.execute(
            "SELECT status, duration_minutes FROM sessions WHERE id = %s AND router_id = %s",
            (session_id, router_id)
        )
    else:
        cursor.execute("SELECT status, duration_minutes FROM sessions WHERE id = %s", (session_id,))
    row = cursor.fetchone()
    if row and row[0] == 'pending':
        duration = row[1]
        now = datetime.utcnow()
        expires = now + timedelta(minutes=duration)
        cursor.execute('''
            UPDATE sessions
            SET status = 'active', activated_at = %s, expires_at = %s
            WHERE id = %s AND status = 'pending'
        ''', (now, expires, session_id))
        conn.commit()
        conn.close()
        return cursor.rowcount > 0
    conn.close()
    return False


def batch_mark_sessions_activated(session_ids, router_id):
    """Activate multiple sessions in one DB round-trip. Each session must
    belong to router_id and be in 'pending' status. Returns a dict mapping
    session_id -> bool indicating whether that session was activated."""
    if not session_ids:
        return {}
    conn = get_db()
    cursor = conn.cursor()
    results = {}
    now = datetime.utcnow()
    for sid in session_ids:
        cursor.execute(
            "SELECT status, duration_minutes FROM sessions WHERE id = %s AND router_id = %s",
            (sid, router_id)
        )
        row = cursor.fetchone()
        if row and row[0] == 'pending':
            expires = now + timedelta(minutes=row[1])
            cursor.execute(
                "UPDATE sessions SET status = 'active', activated_at = %s, expires_at = %s WHERE id = %s AND status = 'pending'",
                (now, expires, sid)
            )
            results[sid] = cursor.rowcount > 0
        else:
            results[sid] = False
    conn.commit()
    conn.close()
    return results

def get_active_sessions():
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute("""
        SELECT
            s.*,
            r.name as router_name,
            r.location as router_location,
            res.name as reseller_name
        FROM sessions s
        LEFT JOIN routers r ON s.router_id = r.id
        LEFT JOIN resellers res ON r.reseller_id = res.id
        WHERE s.status = 'active' AND s.expires_at > NOW()
          AND COALESCE(r.site_type, 'owned') = 'owned'
        ORDER BY s.activated_at DESC NULLS LAST
    """)
    sessions = cursor.fetchall()
    conn.close()
    return sessions

# --- Multiple Router Functions ---

def get_router_by_poll_key(poll_key):
    if not poll_key:
        return None
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute("SELECT * FROM routers WHERE poll_key = %s AND status IS DISTINCT FROM 'deleted'", (poll_key,))
    router = cursor.fetchone()
    conn.close()
    return router

def get_router_by_id(router_id):
    if not router_id:
        return None
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute("""
        SELECT *,
               CASE WHEN last_seen >= NOW() - INTERVAL '3 minutes' THEN true ELSE false END as is_online
        FROM routers
        WHERE id = %s AND status IS DISTINCT FROM 'deleted'
    """, (router_id,))
    router = cursor.fetchone()
    conn.close()
    return router

def get_pending_sessions_for_router(router_id):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute(
        "SELECT id, mac_address, mikrotik_username, duration_minutes, plan_name, download_speed_kbps, upload_speed_kbps FROM sessions WHERE status = 'pending' AND router_id = %s ORDER BY created_at ASC",
        (router_id,)
    )
    sessions = cursor.fetchall()
    conn.close()
    return sessions


def get_reactivatable_sessions_for_router(router_id):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute("""
        SELECT * FROM sessions
        WHERE (
            status = 'pending'
            OR (status = 'active' AND expires_at > NOW())
        )
        AND (router_id = %s OR router_id IS NULL)
        ORDER BY created_at ASC
    """, (router_id,))
    sessions = cursor.fetchall()
    conn.close()
    return sessions


def create_router(name, location, poll_key, site_type='owned'):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO routers (name, location, poll_key, site_type)
        VALUES (%s, %s, %s, %s)
        RETURNING id
    ''', (name, location, poll_key, site_type))
    router_id = cursor.fetchone()[0]
    conn.commit()
    conn.close()
    return router_id

def delete_owned_router(router_id):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE routers SET status = 'deleted' WHERE id = %s AND COALESCE(site_type, 'owned') = 'owned'", (router_id,))
    conn.commit()
    conn.close()

def get_pending_router_for_reseller(reseller_id):
    """Return the most recent router for a reseller stuck in
    subscription_status='pending' (created during onboarding but never paid).
    Used to resume an incomplete onboarding flow instead of duplicating records."""
    if not reseller_id:
        return None
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute("""
        SELECT * FROM routers
        WHERE reseller_id = %s
          AND subscription_status = 'pending'
          AND status IS DISTINCT FROM 'deleted'
        ORDER BY created_at DESC
        LIMIT 1
    """, (reseller_id,))
    router = cursor.fetchone()
    conn.close()
    return router

def delete_abandoned_pending_routers(hours=24):
    """Delete routers created during onboarding that were never paid for
    (subscription_status='pending') older than `hours` hours. This prevents
    abandoned signups from littering the admin dashboard and prevents
    duplicate router records when a reseller returns to finish onboarding."""
    conn = get_db()
    cursor = conn.cursor()
    # Remove any sessions that reference abandoned routers so the router row
    # can be deleted (sessions.router_id has no ON DELETE CASCADE).
    cursor.execute("""
        DELETE FROM sessions
        WHERE router_id IN (
            SELECT id FROM routers
            WHERE subscription_status = 'pending'
              AND status IS DISTINCT FROM 'deleted'
              AND created_at < NOW() - (%s::text || ' hours')::interval
        )
    """, (hours,))
    cursor.execute("""
        DELETE FROM routers
        WHERE subscription_status = 'pending'
          AND status IS DISTINCT FROM 'deleted'
          AND created_at < NOW() - (%s::text || ' hours')::interval
    """, (hours,))
    deleted = cursor.rowcount
    conn.commit()
    conn.close()
    return deleted

def get_all_routers():
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('''
        SELECT
            r.*,
            CASE WHEN r.last_seen >= NOW() - INTERVAL '3 minutes' THEN true ELSE false END as is_online,
            (SELECT COUNT(*) FROM sessions s WHERE s.router_id = r.id AND s.status = 'active' AND s.expires_at > NOW()) as active_sessions_count,
            (SELECT COALESCE(SUM(t.amount_kes), 0) FROM transactions t WHERE t.router_id = r.id AND t.status = 'success' AND t.created_at >= CURRENT_DATE) as today_revenue,
            (SELECT COALESCE(SUM(t.amount_kes), 0) FROM transactions t WHERE t.router_id = r.id AND t.status = 'success' AND t.created_at >= DATE_TRUNC('month', CURRENT_DATE)) as month_revenue,
            (SELECT COALESCE(SUM(e.amount), 0) FROM expenses e WHERE e.site_id = r.id AND (e.frequency = 'recurring_monthly' OR (e.due_date >= DATE_TRUNC('month', CURRENT_DATE) AND e.due_date < DATE_TRUNC('month', CURRENT_DATE) + INTERVAL '1 month'))) as month_expenses,
            (SELECT COALESCE(SUM(t.amount_kes), 0) FROM transactions t WHERE t.router_id = r.id AND t.status = 'success') as revenue
        FROM routers r
        WHERE r.status IS DISTINCT FROM 'deleted'
          AND COALESCE(r.subscription_status, '') != 'pending'
          AND COALESCE(r.site_type, 'owned') = 'owned'
        ORDER BY r.created_at DESC
    ''')
    routers = cursor.fetchall()
    conn.close()
    for row in routers:
        m_rev = float(row.get('month_revenue') or 0)
        m_exp = float(row.get('month_expenses') or 0)
        row['month_net'] = m_rev - m_exp
    return routers

# --- Reseller Functions ---

def get_reseller_by_id(reseller_id):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('SELECT * FROM resellers WHERE id = %s', (reseller_id,))
    reseller = cursor.fetchone()
    conn.close()
    return reseller

def update_reseller_portal_settings(reseller_id, portal_name, portal_welcome, portal_primary_color):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        '''UPDATE resellers
           SET portal_name = %s, portal_welcome = %s, portal_primary_color = %s
           WHERE id = %s''',
        (portal_name, portal_welcome, portal_primary_color, reseller_id)
    )
    conn.commit()
    conn.close()

def update_reseller_password(reseller_id, password_hash):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        'UPDATE resellers SET password_hash = %s WHERE id = %s',
        (password_hash, reseller_id)
    )
    conn.commit()
    conn.close()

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
    elif phone.startswith('1') and len(phone) == 9:
        phone = '0' + phone
    return phone

def create_reseller_from_signup(name, phone, business_name, password_hash, tier='starter'):
    """Create a reseller from the public signup flow. Resellers keep 100% of revenue."""
    cleaned_phone = clean_reseller_phone(phone)
    email = f"{cleaned_phone}@reseller.onspot.com"
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO resellers (name, phone, email, commission_percent, balance_kes, business_name, password_hash, tier, onboarded)
        VALUES (%s, %s, %s, 100, 0, %s, %s, %s, FALSE)
        RETURNING id
    ''', (name, cleaned_phone, email, business_name, password_hash, tier))
    reseller_id = cursor.fetchone()[0]
    conn.commit()
    conn.close()
    return reseller_id


def create_reseller_from_admin(name, phone, email=None, commission_percent=100):
    """Create a reseller from the admin panel. Admin-created resellers skip the onboarding wizard."""
    cleaned_phone = clean_reseller_phone(phone)
    email = email or f"{cleaned_phone}@reseller.onspot.com"
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO resellers (name, phone, email, commission_percent, balance_kes, onboarded)
        VALUES (%s, %s, %s, %s, 0, TRUE)
        RETURNING id
    ''', (name, cleaned_phone, email, commission_percent))
    reseller_id = cursor.fetchone()[0]
    conn.commit()
    conn.close()
    return reseller_id


def create_reseller(name, phone, arg3=None, arg4=None, tier='starter'):
    """Backward-compatible wrapper that detects the call signature.
    Admin: create_reseller(name, phone, email, commission_percent)
    Signup: create_reseller(name, phone, business_name, password_hash)
    """
    # Admin call with commission: create_reseller(name, phone, email, commission)
    if arg4 is not None and (isinstance(arg4, int) or (isinstance(arg4, str) and arg4.isdigit())):
        return create_reseller_from_admin(name, phone, arg3, int(arg4) if arg4 else 100)
    # Signup call: create_reseller(name, phone, business_name, password_hash)
    if arg4 is not None and isinstance(arg4, str) and (arg4.startswith('scrypt:') or arg4.startswith('pbkdf2:')):
        return create_reseller_from_signup(name, phone, arg3, arg4, tier=tier)
    # Admin call without commission: create_reseller(name, phone, email)
    if arg3 and isinstance(arg3, str) and '@' in arg3:
        return create_reseller_from_admin(name, phone, arg3)
    # Fallback: treat as signup
    return create_reseller_from_signup(name, phone, arg3, arg4, tier=tier)

def get_reseller_tier_limit(tier):
    # Old tier limits are gone; routers are limited by subscription
    return 1000

def get_next_tier(tier):
    # No more reseller tiers for scaling
    return None

def can_reseller_add_router(reseller_id):
    # All resellers can add routers, limited by their ability to pay the subscription
    return True

def get_reseller_router_count(reseller_id):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('SELECT COUNT(*) FROM routers WHERE reseller_id = %s', (reseller_id,))
    count = cursor.fetchone()[0]
    conn.close()
    return count

def create_reseller_upgrade(reseller_id, target_tier, amount_kes, reference):
    # DEPRECATED: Resellers no longer upgrade tiers
    return None

def get_reseller_upgrade_by_reference(reference):
    return None

def mark_reseller_upgrade_status(reference, status):
    pass

def create_daraja_reseller_upgrade(reseller_id, target_tier, amount_kes, reference, checkout_request_id, merchant_request_id):
    return None

def get_reseller_upgrade_by_checkout_id(checkout_request_id):
    return None

def update_reseller_upgrade_daraja_success(checkout_request_id, mpesa_receipt_number):
    pass

def update_reseller_upgrade_daraja_failed(checkout_request_id):
    pass

def upgrade_reseller_tier(reseller_id, tier):
    # DEPRECATED: Resellers no longer upgrade tiers
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        'UPDATE resellers SET tier = %s, commission_percent = 100 WHERE id = %s',
        (tier, reseller_id)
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
            (SELECT COALESCE(SUM(
                CASE 
                    WHEN (t.checkout_request_id IS NULL OR t.checkout_request_id = '') THEN (t.amount_kes * r.commission_percent / 100) * 0.985
                    ELSE (t.amount_kes * r.commission_percent / 100)
                END
            ), 0) FROM transactions t WHERE t.reseller_id = r.id AND t.status = 'success') as total_commission_earned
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
        cursor.execute('''
            SELECT rp.*, r.name as reseller_name, r.phone as reseller_phone, r.email as reseller_email
            FROM reseller_payouts rp
            LEFT JOIN resellers r ON rp.reseller_id = r.id
            ORDER BY rp.requested_at DESC
        ''')
    else:
        cursor.execute('''
            SELECT rp.*, r.name as reseller_name, r.phone as reseller_phone, r.email as reseller_email
            FROM reseller_payouts rp
            LEFT JOIN resellers r ON rp.reseller_id = r.id
            WHERE rp.reseller_id = %s
            ORDER BY rp.requested_at DESC
        ''', (reseller_id,))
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

def get_recently_expired_sessions(router_id, hours=2):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('''
        SELECT id, mac_address FROM sessions
        WHERE status IN ('active', 'expired')
        AND expires_at < NOW()
        AND router_id = %s
        AND router_cleanup_confirmed_at IS NULL
        AND expires_at > NOW() - %s * INTERVAL '1 hour'
        ORDER BY expires_at ASC
    ''', (router_id, hours))
    sessions = cursor.fetchall()
    conn.close()
    return sessions

def mark_session_router_cleaned(mac_address, router_id=None):
    """Confirm the router has actually removed the hotspot user/ip-binding/
    queue for this MAC's expired session(s), so it stops being returned by
    get_recently_expired_sessions. Matches on mac_address (+ router_id when
    known) rather than a single session_id, since /api/expired-sessions
    only ever returns bare MAC addresses to the router."""
    conn = get_db()
    cursor = conn.cursor()
    if router_id is not None:
        cursor.execute('''
            UPDATE sessions SET router_cleanup_confirmed_at = NOW()
            WHERE mac_address = %s
            AND status = 'expired'
            AND router_id = %s
            AND router_cleanup_confirmed_at IS NULL
        ''', (mac_address, router_id))
    else:
        cursor.execute('''
            UPDATE sessions SET router_cleanup_confirmed_at = NOW()
            WHERE mac_address = %s
            AND status = 'expired'
            AND router_cleanup_confirmed_at IS NULL
        ''', (mac_address,))
    conn.commit()
    conn.close()


def batch_mark_sessions_cleaned(items, router_id):
    """Confirm cleanup for multiple expired sessions in one DB round-trip.
    items is a list of dicts with 'mac' keys. Each MAC is validated against
    the given router_id. Returns a dict mapping mac -> bool."""
    if not items:
        return {}
    conn = get_db()
    cursor = conn.cursor()
    results = {}
    for item in items:
        mac = item.get('mac', '')
        if not mac:
            continue
        cursor.execute('''
            UPDATE sessions SET router_cleanup_confirmed_at = NOW()
            WHERE mac_address = %s
            AND status = 'expired'
            AND router_id = %s
            AND router_cleanup_confirmed_at IS NULL
        ''', (mac, router_id))
        results[mac] = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return results

# --- Admin Dashboard Stats ---

def get_dashboard_stats():
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

    # 1. Hotspot Sales Metrics — owned sites only
    cursor.execute("""
        SELECT COALESCE(SUM(t.amount_kes),0)
        FROM transactions t
        LEFT JOIN routers r ON t.router_id = r.id
        WHERE t.status='success'
          AND DATE(t.created_at)=CURRENT_DATE
          AND COALESCE(r.site_type, 'owned') = 'owned'
    """)
    today = cursor.fetchone()['coalesce']
    cursor.execute("""
        SELECT COALESCE(SUM(t.amount_kes),0)
        FROM transactions t
        LEFT JOIN routers r ON t.router_id = r.id
        WHERE t.status='success'
          AND t.created_at >= NOW() - INTERVAL '7 days'
          AND COALESCE(r.site_type, 'owned') = 'owned'
    """)
    week = cursor.fetchone()['coalesce']
    cursor.execute("""
        SELECT COALESCE(SUM(t.amount_kes),0)
        FROM transactions t
        LEFT JOIN routers r ON t.router_id = r.id
        WHERE t.status='success'
          AND t.created_at >= DATE_TRUNC('month', CURRENT_DATE)
          AND COALESCE(r.site_type, 'owned') = 'owned'
    """)
    month = cursor.fetchone()['coalesce']
    cursor.execute("""
        SELECT COALESCE(SUM(t.amount_kes),0)
        FROM transactions t
        LEFT JOIN routers r ON t.router_id = r.id
        WHERE t.status='success'
          AND COALESCE(r.site_type, 'owned') = 'owned'
    """)
    total = cursor.fetchone()['coalesce']
    cursor.execute("""
        SELECT t.*, p.name as plan_name, res.name as reseller_name, r.name as router_name
        FROM transactions t
        LEFT JOIN plans p ON t.plan_id = p.id
        LEFT JOIN resellers res ON t.reseller_id = res.id
        LEFT JOIN routers r ON t.router_id = r.id
        WHERE COALESCE(r.site_type, 'owned') = 'owned'
        ORDER BY t.created_at DESC LIMIT 20
    """)
    recent = cursor.fetchall()

    # 2. Platform SaaS Subscription Metrics — owned sites only
    cursor.execute("""
        SELECT
            COUNT(CASE WHEN COALESCE(subscription_status, 'active') = 'active' THEN 1 END) as active_count,
            COUNT(CASE WHEN subscription_status = 'past_due' THEN 1 END) as past_due_count,
            COUNT(CASE WHEN subscription_status = 'suspended' THEN 1 END) as suspended_count
        FROM routers
        WHERE status IS DISTINCT FROM 'deleted'
          AND COALESCE(site_type, 'owned') = 'owned'
    """)
    sub_counts = cursor.fetchone() or {'active_count': 0, 'past_due_count': 0, 'suspended_count': 0}
    active_subs = sub_counts.get('active_count', 0)
    past_due_subs = sub_counts.get('past_due_count', 0)
    suspended_subs = sub_counts.get('suspended_count', 0)
    mrr = active_subs * SUBSCRIPTION_FEE_MONTHLY

    cursor.execute("SELECT COALESCE(SUM(amount), 0) FROM subscription_payments WHERE status = 'success' AND paid_at >= DATE_TRUNC('month', CURRENT_DATE)")
    month_sub_revenue = cursor.fetchone()['coalesce']
    cursor.execute("SELECT COALESCE(SUM(amount), 0) FROM subscription_payments WHERE status = 'success'")
    total_sub_revenue = cursor.fetchone()['coalesce']

    # 3. Real 7-day daily trends — owned sites only
    cursor.execute("""
        SELECT DATE(t.created_at) as day_date, COALESCE(SUM(t.amount_kes), 0) as total
        FROM transactions t
        LEFT JOIN routers r ON t.router_id = r.id
        WHERE t.status = 'success'
          AND t.created_at >= CURRENT_DATE - INTERVAL '6 days'
          AND COALESCE(r.site_type, 'owned') = 'owned'
        GROUP BY DATE(t.created_at)
    """)
    hotspot_daily_map = {row['day_date'].strftime("%Y-%m-%d") if hasattr(row['day_date'], 'strftime') else str(row['day_date']): int(row['total']) for row in cursor.fetchall()}

    cursor.execute("""
        SELECT DATE(paid_at) as day_date, COALESCE(SUM(amount), 0) as total
        FROM subscription_payments
        WHERE status = 'success' AND paid_at >= CURRENT_DATE - INTERVAL '6 days'
        GROUP BY DATE(paid_at)
    """)
    sub_daily_map = {row['day_date'].strftime("%Y-%m-%d") if hasattr(row['day_date'], 'strftime') else str(row['day_date']): int(row['total']) for row in cursor.fetchall()}

    chart_labels = []
    chart_hotspot_data = []
    chart_sub_data = []
    base_date = datetime.now().date()
    for i in range(6, -1, -1):
        d = base_date - timedelta(days=i)
        d_str = d.strftime("%Y-%m-%d")
        chart_labels.append(d.strftime("%b %d"))
        chart_hotspot_data.append(hotspot_daily_map.get(d_str, 0))
        chart_sub_data.append(sub_daily_map.get(d_str, 0))

    # 4. Router dashboard cards — owned sites only
    cursor.execute('''
        SELECT
            r.id,
            r.name,
            r.location,
            r.subscription_status,
            r.last_seen,
            CASE WHEN r.last_seen >= NOW() - INTERVAL '3 minutes' THEN TRUE ELSE FALSE END as is_online,
            res.name as reseller_name,
            (SELECT COUNT(*) FROM sessions s WHERE s.router_id = r.id AND s.status = 'active' AND s.expires_at > NOW()) as active_sessions,
            (SELECT COALESCE(SUM(t.amount_kes), 0) FROM transactions t WHERE t.router_id = r.id AND t.status = 'success' AND DATE(t.created_at) = CURRENT_DATE) as today_revenue
        FROM routers r
        LEFT JOIN resellers res ON r.reseller_id = res.id
        WHERE r.status IS DISTINCT FROM 'deleted'
          AND COALESCE(r.subscription_status, '') != 'pending'
          AND COALESCE(r.site_type, 'owned') = 'owned'
        ORDER BY r.created_at DESC
    ''')
    router_cards = cursor.fetchall()

    # 5. Session health counts — owned sites only
    cursor.execute('''
        SELECT
            COUNT(CASE WHEN s.status = 'pending' THEN 1 END) as pending_count,
            COUNT(CASE WHEN s.status = 'active' AND s.expires_at > NOW() THEN 1 END) as active_count,
            COUNT(CASE WHEN s.status = 'expired' OR (s.status = 'active' AND s.expires_at <= NOW()) THEN 1 END) as expired_count
        FROM sessions s
        LEFT JOIN routers r ON s.router_id = r.id
        WHERE COALESCE(r.site_type, 'owned') = 'owned'
    ''')
    health = cursor.fetchone() or {'pending_count': 0, 'active_count': 0, 'expired_count': 0}

    # 6. Voucher Platform Oversight
    cursor.execute('''
        SELECT
            (SELECT COUNT(*) FROM voucher_batches) as total_batches,
            (SELECT COUNT(*) FROM vouchers) as total_vouchers,
            (SELECT COUNT(*) FROM vouchers WHERE status = 'redeemed') as redeemed_vouchers,
            (SELECT COUNT(*) FROM vouchers WHERE status = 'unused' AND expires_at > NOW()) as active_vouchers
    ''')
    voucher_stats = cursor.fetchone() or {'total_batches': 0, 'total_vouchers': 0, 'redeemed_vouchers': 0, 'active_vouchers': 0}

    # 7. Recent Billing Attempts Audit Log
    cursor.execute('''
        SELECT
            b.id,
            b.router_id,
            b.amount,
            b.method,
            b.status,
            b.response_code,
            b.response_message,
            b.attempt_at,
            r.name as router_name,
            r.location as router_location
        FROM billing_attempts b
        LEFT JOIN routers r ON b.router_id = r.id
        ORDER BY b.attempt_at DESC
        LIMIT 8
    ''')
    recent_billing_attempts = cursor.fetchall()

    # 8. System / Network Overview — owned sites only
    cursor.execute('''
        SELECT
            (SELECT COUNT(*) FROM routers WHERE status IS DISTINCT FROM 'deleted' AND COALESCE(site_type, 'owned') = 'owned') as total_routers,
            (SELECT COUNT(*) FROM routers WHERE status IS DISTINCT FROM 'deleted' AND last_seen >= NOW() - INTERVAL '3 minutes' AND COALESCE(site_type, 'owned') = 'owned') as online_routers,
            (SELECT COUNT(*) FROM resellers) as total_resellers
    ''')
    sys_overview = cursor.fetchone() or {'total_routers': 0, 'online_routers': 0, 'total_resellers': 0}

    # 9. Reseller Payouts Overview
    cursor.execute("SELECT COUNT(*) FROM reseller_payouts WHERE status = 'pending'")
    pending_payouts_res = cursor.fetchone()
    pending_payouts_count = pending_payouts_res['count'] if pending_payouts_res else 0

    conn.close()

    legacy_licensee = get_legacy_licensee_info()
    pending_lease_amount, pending_lease_count = get_pending_lease_payments()

    return {
        'today_revenue': today,
        'week_revenue': week,
        'month_revenue': month,
        'total_revenue': total,
        'platform_mrr': mrr,
        'active_subscriptions': active_subs,
        'past_due_subscriptions': past_due_subs,
        'suspended_subscriptions': suspended_subs,
        'month_platform_revenue': month_sub_revenue,
        'total_platform_revenue': total_sub_revenue,
        'chart_labels': chart_labels,
        'chart_hotspot_data': chart_hotspot_data,
        'chart_subscription_data': chart_sub_data,
        'recent_transactions': recent,
        'router_cards': router_cards,
        'session_health': health,
        'voucher_stats': voucher_stats,
        'recent_billing_attempts': recent_billing_attempts,
        'sys_overview': sys_overview,
        'pending_payouts_count': pending_payouts_count,
        'legacy_licensee': legacy_licensee,
        'pending_lease_amount': pending_lease_amount,
        'pending_lease_count': pending_lease_count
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
            (SELECT COALESCE(SUM(
                CASE 
                    WHEN (t.checkout_request_id IS NULL OR t.checkout_request_id = '') THEN t.amount_kes * 0.985
                    ELSE t.amount_kes
                END
            ), 0) FROM transactions t WHERE t.router_id = r.id AND t.status = 'success') as revenue,
            (SELECT COALESCE(SUM(
                CASE 
                    WHEN (t.checkout_request_id IS NULL OR t.checkout_request_id = '') THEN t.amount_kes * 0.985
                    ELSE t.amount_kes
                END
            ), 0) FROM transactions t WHERE t.router_id = r.id AND t.status = 'success' AND DATE(t.created_at) = CURRENT_DATE) as today_revenue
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
            (SELECT COALESCE(SUM(
                CASE 
                    WHEN (t.checkout_request_id IS NULL OR t.checkout_request_id = '') THEN (t.amount_kes * r.commission_percent / 100) * 0.985
                    ELSE (t.amount_kes * r.commission_percent / 100)
                END
            ), 0) FROM transactions t WHERE t.reseller_id = r.id AND t.status = 'success') as total_commission_earned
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
        SELECT COALESCE(SUM(
            CASE 
                WHEN (t.checkout_request_id IS NULL OR t.checkout_request_id = '') THEN t.amount_kes * 0.985
                ELSE t.amount_kes
            END
        ), 0) as today_revenue
        FROM transactions t
        JOIN routers r ON t.router_id = r.id
        WHERE r.reseller_id = %s AND t.status = 'success' AND DATE(t.created_at) = CURRENT_DATE
    ''', (reseller_id,))
    stats['today_revenue'] = cursor.fetchone()['today_revenue']

    # Week revenue
    cursor.execute('''
        SELECT COALESCE(SUM(
            CASE 
                WHEN (t.checkout_request_id IS NULL OR t.checkout_request_id = '') THEN t.amount_kes * 0.985
                ELSE t.amount_kes
            END
        ), 0) as week_revenue
        FROM transactions t
        JOIN routers r ON t.router_id = r.id
        WHERE r.reseller_id = %s AND t.status = 'success' AND t.created_at >= NOW() - INTERVAL '7 days'
    ''', (reseller_id,))
    stats['week_revenue'] = cursor.fetchone()['week_revenue']

    # Total revenue
    cursor.execute('''
        SELECT COALESCE(SUM(
            CASE 
                WHEN (t.checkout_request_id IS NULL OR t.checkout_request_id = '') THEN t.amount_kes * 0.985
                ELSE t.amount_kes
            END
        ), 0) as total_revenue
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

def get_reseller_sessions(reseller_id, limit=50):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('''
        SELECT s.*, p.name as plan_name, r.name as router_name
        FROM sessions s 
        LEFT JOIN transactions t ON s.transaction_id = t.id
        LEFT JOIN plans p ON t.plan_id = p.id 
        JOIN routers r ON s.router_id = r.id
        WHERE r.reseller_id = %s
        ORDER BY s.created_at DESC 
        LIMIT %s
    ''', (reseller_id, limit))
    sessions = cursor.fetchall()
    conn.close()
    return sessions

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
    """DEPRECATED: Now always returns 0 (Onspot keeps nothing from transactions)."""
    return 0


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

# --- Subscription Helper Functions ---

def create_subscription_payment(router_id, amount, payment_type, reference):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO subscription_payments (router_id, amount, payment_type, paystack_reference, status)
        VALUES (%s, %s, %s, %s, 'pending')
        RETURNING id
    ''', (router_id, amount, payment_type, reference))
    payment_id = cursor.fetchone()[0]
    conn.commit()
    conn.close()
    return payment_id

def get_subscription_payment_by_reference(reference):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('SELECT * FROM subscription_payments WHERE paystack_reference = %s', (reference,))
    payment = cursor.fetchone()
    conn.close()
    return payment

def update_subscription_payment_status(reference, status):
    paid_at = datetime.now() if status == 'success' else None
    conn = get_db()
    cursor = conn.cursor()
    if paid_at:
        cursor.execute(
            'UPDATE subscription_payments SET status = %s, paid_at = %s WHERE paystack_reference = %s',
            (status, paid_at, reference)
        )
    else:
        cursor.execute(
            'UPDATE subscription_payments SET status = %s WHERE paystack_reference = %s',
            (status, reference)
        )
    conn.commit()
    conn.close()

def update_router_subscription_success(router_id, payment_type):
    """Called after a successful payment to update the router's subscription state."""
    conn = get_db()
    cursor = conn.cursor()
    if payment_type == 'installation':
        cursor.execute('UPDATE routers SET installation_fee_paid = TRUE WHERE id = %s', (router_id,))
    elif payment_type == 'subscription':
        # Extend next_billing_date by 1 month. 
        # If currently suspended or past_due, start from today.
        # If currently active, start from the current next_billing_date.
        cursor.execute('''
            UPDATE routers 
            SET subscription_status = 'active',
                billing_cycle_start = COALESCE(
                    CASE 
                        WHEN subscription_status != 'active' OR next_billing_date < NOW() THEN NOW()
                        ELSE billing_cycle_start 
                    END, 
                    NOW()
                ),
                next_billing_date = COALESCE(
                    CASE 
                        WHEN subscription_status != 'active' OR next_billing_date < NOW() THEN NOW() + INTERVAL '1 month'
                        ELSE next_billing_date + INTERVAL '1 month'
                    END,
                    NOW() + INTERVAL '1 month'
                )
            WHERE id = %s
        ''', (router_id,))
    conn.commit()
    conn.close()

def unmark_installation_fee(router_id):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('UPDATE routers SET installation_fee_paid = FALSE WHERE id = %s', (router_id,))
    conn.commit()
    conn.close()

def get_routers_due_for_billing():
    """Find routers whose next_billing_date has passed and are not suspended."""
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('''
        SELECT r.*, res.phone as reseller_phone
        FROM routers r
        JOIN resellers res ON r.reseller_id = res.id
        WHERE r.next_billing_date <= NOW()
          AND r.subscription_status IN ('active', 'past_due')
          AND r.status IS DISTINCT FROM 'deleted'
    ''')
    routers = cursor.fetchall()
    conn.close()
    return routers

def set_router_subscription_status(router_id, status):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('UPDATE routers SET subscription_status = %s WHERE id = %s', (status, router_id))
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

def sync_subscription_registry(router_id):
    """Mirror the router's subscription columns into the `subscriptions` registry."""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO subscriptions (router_id, plan_type, monthly_fee, billing_cycle_start, next_billing_date, status, installation_fee_paid)
        SELECT id, plan_type, monthly_fee, billing_cycle_start, next_billing_date, subscription_status, installation_fee_paid
        FROM routers WHERE id = %s
        ON CONFLICT (router_id) DO UPDATE SET
            plan_type = EXCLUDED.plan_type,
            monthly_fee = EXCLUDED.monthly_fee,
            billing_cycle_start = EXCLUDED.billing_cycle_start,
            next_billing_date = EXCLUDED.next_billing_date,
            status = EXCLUDED.status,
            installation_fee_paid = EXCLUDED.installation_fee_paid
    ''', (router_id,))
    conn.commit()
    conn.close()

def get_subscription_by_router_id(router_id):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('SELECT * FROM subscriptions WHERE router_id = %s', (router_id,))
    sub = cursor.fetchone()
    conn.close()
    return sub

def update_subscription_paystack_codes(router_id, auth_code=None, customer_code=None, subscription_code=None):
    """Store Paystack recurring-charge tokens on the subscription registry."""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        UPDATE subscriptions
        SET paystack_auth_code = COALESCE(%s, paystack_auth_code),
            paystack_customer_code = COALESCE(%s, paystack_customer_code),
            paystack_subscription_code = COALESCE(%s, paystack_subscription_code)
        WHERE router_id = %s
    ''', (auth_code, customer_code, subscription_code, router_id))
    conn.commit()
    conn.close()

def get_subscription_payments_for_router(router_id, limit=20):
    """Payment history for a router (subscription + installation)."""
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('''
        SELECT * FROM subscription_payments
        WHERE router_id = %s
        ORDER BY created_at DESC
        LIMIT %s
    ''', (router_id, limit))
    payments = cursor.fetchall()
    conn.close()
    return payments

def log_billing_attempt(router_id, payment_id, method, amount, status, response_code=None, response_message=None):
    """Record a billing attempt for audit / admin visibility."""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO billing_attempts (router_id, payment_id, method, amount, status, response_code, response_message)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
    ''', (router_id, payment_id, method, amount, status, response_code, response_message))
    conn.commit()
    conn.close()

def get_billing_attempts_for_router(router_id, limit=20):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('''
        SELECT * FROM billing_attempts
        WHERE router_id = %s
        ORDER BY attempt_at DESC
        LIMIT %s
    ''', (router_id, limit))
    attempts = cursor.fetchall()
    conn.close()
    return attempts


# ============================================================
# VOUCHER SYSTEM
# ============================================================

# Base32-style alphabet: no 0, O, 1, I, L
_VOUCHER_ALPHABET = 'ABCDEFGHJKMNPQRSTUVWXYZ23456789'

class VoucherError(Exception):
    """Raised for business-rule violations during voucher operations."""
    pass


def _generate_voucher_code():
    """Return a unique-looking 8-char code formatted as XXXX-XXXX.
    Uses secrets.choice for cryptographic randomness."""
    part1 = ''.join(secrets.choice(_VOUCHER_ALPHABET) for _ in range(4))
    part2 = ''.join(secrets.choice(_VOUCHER_ALPHABET) for _ in range(4))
    return f"{part1}-{part2}"


def get_voucher_quota(reseller_id):
    """Return the effective voucher quota for a reseller (flat — no tiers)."""
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('SELECT voucher_quota FROM resellers WHERE id = %s', (reseller_id,))
    row = cursor.fetchone()
    conn.close()
    if not row:
        return 0
    return row['voucher_quota'] if row['voucher_quota'] is not None else 50


def count_outstanding_vouchers(reseller_id):
    """Count unused, non-expired vouchers outstanding for a reseller."""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        SELECT COUNT(*)
        FROM vouchers v
        JOIN voucher_batches b ON v.batch_id = b.id
        WHERE b.reseller_id = %s
          AND v.status = 'unused'
          AND v.expires_at > NOW()
    ''', (reseller_id,))
    count = cursor.fetchone()[0]
    conn.close()
    return count


def create_voucher_batch(reseller_id, plan_id, quantity, expires_in_days=30):
    """Generate a batch of vouchers and deduct cost from reseller balance.
    Raises VoucherError on quota/balance violations.
    Returns the new batch_id.
    """
    if quantity < 1 or quantity > 500:
        raise VoucherError('Quantity must be between 1 and 500.')
    if not (7 <= expires_in_days <= 180):
        raise VoucherError('Expiry must be between 7 and 180 days.')

    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        # Lock reseller row to prevent race on balance/quota
        cursor.execute('SELECT id, balance_kes, voucher_quota FROM resellers WHERE id = %s FOR UPDATE', (reseller_id,))
        reseller = cursor.fetchone()
        if not reseller:
            raise VoucherError('Reseller not found.')

        quota = reseller['voucher_quota'] if reseller['voucher_quota'] is not None else 50

        # Count outstanding (within same transaction)
        cursor.execute('''
            SELECT COUNT(*)
            FROM vouchers v
            JOIN voucher_batches b ON v.batch_id = b.id
            WHERE b.reseller_id = %s
              AND v.status = 'unused'
              AND v.expires_at > NOW()
        ''', (reseller_id,))
        outstanding = cursor.fetchone()['count']

        if outstanding + quantity > quota:
            raise VoucherError(
                f'Quota exceeded. You have {outstanding} outstanding vouchers; quota is {quota}. '
                f'Redeem or wait for expiry before generating more.'
            )

        # A reseller may use one of their own plans, or a platform-default plan.
        # Never allow a voucher batch to be charged against another reseller's plan.
        cursor.execute('''
            SELECT price_kes
            FROM plans
            WHERE id = %s
              AND is_active IS NOT FALSE
              AND (reseller_id = %s OR reseller_id IS NULL)
        ''', (plan_id, reseller_id))
        plan_row = cursor.fetchone()
        if not plan_row:
            raise VoucherError('Plan not found or inactive.')

        # Cost = full plan price (reseller keeps 100% of customer revenue under the flat subscription)
        unit_cost = round(plan_row['price_kes'], 2)
        total_cost = round(unit_cost * quantity, 2)
        total_cost_int = int(round(total_cost))

        if reseller['balance_kes'] < total_cost_int:
            raise VoucherError(
                f'Insufficient balance. Generating {quantity} voucher(s) costs Ksh {total_cost_int:,}, '
                f'but your balance is Ksh {reseller["balance_kes"]:,}.'
            )

        # Create batch
        cursor.execute('''
            INSERT INTO voucher_batches (reseller_id, quantity, plan_id, unit_cost, total_cost, expires_in_days)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING id
        ''', (reseller_id, quantity, plan_id, unit_cost, total_cost, expires_in_days))
        batch_id = cursor.fetchone()['id']

        # Bulk-insert vouchers, retrying on code collision
        expires_at = datetime.utcnow() + timedelta(days=expires_in_days)
        inserted = 0
        attempts = 0
        while inserted < quantity and attempts < quantity * 10:
            attempts += 1
            code = _generate_voucher_code()
            cursor.execute('''
                INSERT INTO vouchers (batch_id, code, status, expires_at)
                VALUES (%s, %s, 'unused', %s)
                ON CONFLICT (code) DO NOTHING
            ''', (batch_id, code, expires_at))
            if cursor.rowcount == 1:
                inserted += 1

        if inserted < quantity:
            raise VoucherError('Could not generate enough unique codes. Please try again.')

        # Deduct balance
        cursor.execute('UPDATE resellers SET balance_kes = balance_kes - %s WHERE id = %s', (total_cost_int, reseller_id))

        conn.commit()
        return batch_id
    except VoucherError:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise VoucherError(f'Unexpected error: {e}') from e
    finally:
        conn.close()


def record_transaction_fee(reference, fee):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        'UPDATE transactions SET provider_fee_kes = %s WHERE paystack_reference = %s',
        (fee, reference)
    )
    conn.commit()
    conn.close()


def get_voucher_batches(reseller_id):
    """Return all batches for a reseller with per-status counts."""
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('''
        SELECT
            b.id, b.quantity, b.unit_cost, b.total_cost, b.expires_in_days, b.created_at,
            p.name as plan_name, p.price_kes,
            COUNT(CASE WHEN v.status = 'unused' AND v.expires_at > NOW() THEN 1 END) as unused_count,
            COUNT(CASE WHEN v.status = 'redeemed' THEN 1 END) as redeemed_count,
            COUNT(CASE WHEN v.status = 'expired' OR (v.status = 'unused' AND v.expires_at <= NOW()) THEN 1 END) as expired_count,
            COUNT(CASE WHEN v.status = 'voided' THEN 1 END) as voided_count
        FROM voucher_batches b
        JOIN plans p ON b.plan_id = p.id
        LEFT JOIN vouchers v ON v.batch_id = b.id
        WHERE b.reseller_id = %s
        GROUP BY b.id, p.name, p.price_kes
        ORDER BY b.created_at DESC
    ''', (reseller_id,))
    batches = cursor.fetchall()
    conn.close()
    return batches


def get_voucher_batch_detail(batch_id, reseller_id):
    """Return batch header + all voucher rows. Returns (batch, vouchers) or (None, [])."""
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('''
        SELECT b.*, p.name as plan_name, p.price_kes, p.duration_minutes
        FROM voucher_batches b
        JOIN plans p ON b.plan_id = p.id
        WHERE b.id = %s AND b.reseller_id = %s
    ''', (batch_id, reseller_id))
    batch = cursor.fetchone()
    if not batch:
        conn.close()
        return None, []
    cursor.execute('''
        SELECT id, code, status, expires_at, redeemed_at, redeemed_mac
        FROM vouchers
        WHERE batch_id = %s
        ORDER BY id ASC
    ''', (batch_id,))
    vouchers = cursor.fetchall()
    conn.close()
    return batch, vouchers


def void_voucher(voucher_id, reseller_id):
    """Void an unused voucher that belongs to this reseller. Returns True on success."""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        UPDATE vouchers v
        SET status = 'voided'
        FROM voucher_batches b
        WHERE v.batch_id = b.id
          AND v.id = %s
          AND b.reseller_id = %s
          AND v.status = 'unused'
    ''', (voucher_id, reseller_id))
    updated = cursor.rowcount
    conn.commit()
    conn.close()
    return updated > 0


def redeem_voucher(code, mac, router_id):
    """Validate and redeem a voucher code. Returns the associated plan dict on success.
    Raises VoucherError with a reason on any failure (caller should return generic error to user).
    Uses SELECT FOR UPDATE to prevent concurrent double-redemption.
    """
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cursor.execute('''
            SELECT v.id, v.status, v.expires_at, b.plan_id, b.reseller_id
            FROM vouchers v
            JOIN voucher_batches b ON v.batch_id = b.id
            WHERE v.code = %s
            FOR UPDATE
        ''', (code,))
        voucher = cursor.fetchone()

        if not voucher:
            raise VoucherError('not_found')

        if voucher['status'] == 'redeemed':
            raise VoucherError('already_redeemed')

        if voucher['status'] == 'voided':
            raise VoucherError('voided')

        # Check expiry (also flips status)
        expires = voucher['expires_at']
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=datetime.utcnow().astimezone().tzinfo)
        import datetime as _dt
        now_utc = _dt.datetime.now(_dt.timezone.utc)
        if expires < now_utc or voucher['status'] == 'expired':
            cursor.execute("UPDATE vouchers SET status = 'expired' WHERE id = %s", (voucher['id'],))
            conn.commit()
            raise VoucherError('expired')

        # Mark redeemed
        cursor.execute('''
            UPDATE vouchers
            SET status = 'redeemed', redeemed_at = NOW(), redeemed_mac = %s, router_id = %s
            WHERE id = %s
        ''', (mac, router_id, voucher['id']))

        # Fetch plan
        cursor.execute('SELECT * FROM plans WHERE id = %s', (voucher['plan_id'],))
        plan = cursor.fetchone()

        conn.commit()
        return dict(plan), voucher['reseller_id']
    except VoucherError:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise VoucherError(f'db_error: {e}') from e
    finally:
        conn.close()


def record_transaction_fee(reference, fee):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        'UPDATE transactions SET provider_fee_kes = %s WHERE paystack_reference = %s',
        (fee, reference)
    )
    conn.commit()
    conn.close()


def expire_old_vouchers():
    """Flip status of unused-but-expired vouchers to 'expired'. Called by scheduler."""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        UPDATE vouchers
        SET status = 'expired'
        WHERE status = 'unused' AND expires_at < NOW()
    """)
    conn.commit()
    conn.close()


# ============================================================
# TRUSTED DEVICE WHITELIST
# ============================================================

def is_trusted_device(mac, router_id=None):
    """Return True if mac should bypass payment on this router.
    Checks platform_admin entries (any router) and reseller entries
    (only if the router belongs to that reseller).
    """
    if not mac:
        return False
    conn = get_db()
    cursor = conn.cursor()
    reseller_id_of_router = None
    if router_id:
        cursor.execute('SELECT reseller_id FROM routers WHERE id = %s', (router_id,))
        row = cursor.fetchone()
        if row:
            reseller_id_of_router = row[0]
    cursor.execute('''
        SELECT 1 FROM trusted_devices
        WHERE REPLACE(REPLACE(LOWER(mac_address), ':', ''), '-', '') =
              REPLACE(REPLACE(LOWER(%s), ':', ''), '-', '')
          AND (
              owner_type = 'platform_admin'
              OR (%s::integer IS NOT NULL AND owner_type = 'reseller' AND owner_id = %s)
          )
        LIMIT 1
    ''', (mac, reseller_id_of_router, reseller_id_of_router))
    found = cursor.fetchone() is not None
    conn.close()
    return found


def get_trusted_devices(owner_type, owner_id=None):
    """List trusted devices. owner_type='platform_admin' ignores owner_id."""
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    if owner_type == 'platform_admin':
        cursor.execute("""
            SELECT td.*, r.name as creator_name
            FROM trusted_devices td
            LEFT JOIN resellers r ON td.created_by = r.id
            WHERE td.owner_type = 'platform_admin'
            ORDER BY td.created_at DESC
        """)
    else:
        cursor.execute("""
            SELECT td.*
            FROM trusted_devices td
            WHERE td.owner_type = 'reseller' AND td.owner_id = %s
            ORDER BY td.created_at DESC
        """, (owner_id,))
    devices = cursor.fetchall()
    conn.close()
    return devices


def add_trusted_device(mac, owner_type, owner_id, label, created_by):
    """Add a trusted device. Raises ValueError if MAC already exists in scope."""
    if not mac or not label:
        raise ValueError('MAC address and label are required.')
    mac = mac.strip().replace('-', ':').upper()
    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute('''
            INSERT INTO trusted_devices (mac_address, owner_type, owner_id, label, created_by)
            VALUES (%s, %s, %s, %s, %s)
            RETURNING id
        ''', (mac.upper(), owner_type, owner_id, label, created_by))
        new_id = cursor.fetchone()[0]
        conn.commit()
        return new_id
    except psycopg2.errors.UniqueViolation:
        conn.rollback()
        raise ValueError('This MAC address is already in your trusted device list.')
    except Exception as e:
        conn.rollback()
        raise ValueError(f'Could not add device: {e}') from e
    finally:
        conn.close()


def record_transaction_fee(reference, fee):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        'UPDATE transactions SET provider_fee_kes = %s WHERE paystack_reference = %s',
        (fee, reference)
    )
    conn.commit()
    conn.close()


def delete_trusted_device(device_id, owner_type, owner_id=None):
    """Delete a trusted device, enforcing ownership. Returns True if deleted."""
    conn = get_db()
    cursor = conn.cursor()
    if owner_type == 'platform_admin':
        cursor.execute(
            "DELETE FROM trusted_devices WHERE id = %s AND owner_type = 'platform_admin'",
            (device_id,)
        )
    else:
        cursor.execute(
            "DELETE FROM trusted_devices WHERE id = %s AND owner_type = 'reseller' AND owner_id = %s",
            (device_id, owner_id)
        )
    deleted = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return deleted


def create_trusted_bypass_session(mac, router_id=None, plan_name='Trusted Device', duration_minutes=1440):
    """Create a pending session for a trusted device bypass (no transaction_id, no revenue tracking)."""
    import time as _time
    clean_mac = mac.replace(':', '').replace('-', '')
    timestamp = int(_time.time())
    mt_user = f"os_td_{clean_mac}_{timestamp}"
    conn = get_db()
    cursor = conn.cursor()
    
    # Delete any existing pending sessions for this MAC address to prevent queue buildup
    cursor.execute("DELETE FROM sessions WHERE status = 'pending' AND REPLACE(REPLACE(LOWER(mac_address), ':', ''), '-', '') = %s", (clean_mac.lower(),))
    
    reseller_id = None
    if router_id:
        cursor.execute('SELECT reseller_id FROM routers WHERE id = %s', (router_id,))
        row = cursor.fetchone()
        reseller_id = row[0] if row else None
        
    cursor.execute('''
        INSERT INTO sessions
        (transaction_id, mac_address, ip_address, plan_name, duration_minutes,
         mikrotik_username, status, router_id, reseller_id)
        VALUES (NULL, %s, '0.0.0.0', %s, %s, %s, 'pending', %s, %s)
        RETURNING id
    ''', (mac, plan_name, duration_minutes, mt_user, router_id, reseller_id))
    session_id = cursor.fetchone()[0]
    conn.commit()
    conn.close()
    return session_id


# ============================================================
# ACCESS CODES, RECOVERY AND SMS CREDIT
# ============================================================

class RecoveryError(Exception):
    pass


def claim_transaction_success(reference, receipt=None):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        UPDATE transactions
        SET status = 'success',
            mpesa_receipt_number = COALESCE(%s, mpesa_receipt_number)
        WHERE paystack_reference = %s AND status IS DISTINCT FROM 'success'
    ''', (receipt, reference))
    claimed = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return claimed


def ensure_transaction_access_code(transaction_id):
    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute('SELECT access_code FROM transactions WHERE id = %s', (transaction_id,))
        row = cursor.fetchone()
        if not row:
            return None
        if row[0]:
            return row[0]
        for _ in range(8):
            code = _generate_voucher_code()
            cursor.execute('SAVEPOINT code_try')
            try:
                cursor.execute(
                    'UPDATE transactions SET access_code = %s WHERE id = %s AND access_code IS NULL',
                    (code, transaction_id)
                )
                updated = cursor.rowcount
            except psycopg2.errors.UniqueViolation:
                cursor.execute('ROLLBACK TO SAVEPOINT code_try')
                continue
            cursor.execute('RELEASE SAVEPOINT code_try')
            if updated:
                conn.commit()
                return code
            cursor.execute('SELECT access_code FROM transactions WHERE id = %s', (transaction_id,))
            existing = cursor.fetchone()
            conn.commit()
            return existing[0] if existing else None
        conn.rollback()
        return None
    finally:
        conn.close()


def record_transaction_fee(reference, fee):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        'UPDATE transactions SET provider_fee_kes = %s WHERE paystack_reference = %s',
        (fee, reference)
    )
    conn.commit()
    conn.close()


def get_paid_access_info(reference):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('''
        SELECT t.id, t.access_code, t.customer_phone, t.reseller_id,
               COALESCE(r.sms_delivery, 'page') AS sms_delivery,
               COALESCE(w.balance_units, 0) AS sms_balance,
               (SELECT COUNT(*) FROM sms_outbox o
                 WHERE o.transaction_id = t.id AND o.status <> 'skipped') AS sms_count
        FROM transactions t
        LEFT JOIN resellers r ON r.id = t.reseller_id
        LEFT JOIN sms_wallets w ON w.reseller_id = t.reseller_id
        WHERE t.paystack_reference = %s AND t.status = 'success'
    ''', (reference,))
    row = cursor.fetchone()
    conn.close()
    return row


def recover_session_by_access_code(code, new_mac, new_ip=None, router_id=None):
    new_mac = str(new_mac or '').strip().upper().replace('-', ':')
    if not new_mac:
        raise RecoveryError('no_mac')
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cursor.execute(
            "SELECT id, paystack_reference FROM transactions WHERE access_code = %s AND status = 'success' FOR UPDATE",
            (code,)
        )
        tx = cursor.fetchone()
        if not tx:
            raise RecoveryError('not_found')

        cursor.execute('''
            SELECT *,
                   CASE WHEN status = 'pending' THEN duration_minutes
                        ELSE GREATEST(1, CEIL(EXTRACT(EPOCH FROM (expires_at - NOW())) / 60))::int
                   END AS remaining_minutes
            FROM sessions
            WHERE transaction_id = %s
              AND (status = 'pending' OR (status = 'active' AND expires_at > NOW()))
            ORDER BY id DESC
            LIMIT 1
            FOR UPDATE
        ''', (tx['id'],))
        old = cursor.fetchone()
        if not old:
            raise RecoveryError('expired')

        if router_id is not None and old['router_id'] is not None and old['router_id'] != router_id:
            raise RecoveryError('wrong_site')

        result = {
            'reference': tx['paystack_reference'],
            'plan_name': old['plan_name'],
            'remaining_minutes': old['remaining_minutes'],
        }

        if (old['mac_address'] or '').upper() == new_mac:
            conn.rollback()
            result['status'] = 'same_device'
            return result

        cursor.execute('''
            SELECT 1 FROM sessions
            WHERE mac_address = %s
              AND router_id IS NOT DISTINCT FROM %s
              AND (status = 'pending' OR (status = 'active' AND expires_at > NOW()))
            LIMIT 1
        ''', (new_mac, old['router_id']))
        if cursor.fetchone():
            raise RecoveryError('device_active')

        cursor.execute('''
            UPDATE sessions
            SET status = 'expired',
                expires_at = NOW() - INTERVAL '1 second',
                router_cleanup_confirmed_at = NULL
            WHERE id = %s
        ''', (old['id'],))
        cursor.execute('''
            INSERT INTO sessions
            (transaction_id, mac_address, ip_address, plan_name, duration_minutes, mikrotik_username,
             status, router_id, reseller_id, download_speed_kbps, upload_speed_kbps)
            VALUES (%s, %s, %s, %s, %s, %s, 'pending', %s, %s, %s, %s)
        ''', (
            tx['id'], new_mac, new_ip or old['ip_address'], old['plan_name'], old['remaining_minutes'], new_mac,
            old['router_id'], old['reseller_id'], old['download_speed_kbps'], old['upload_speed_kbps']
        ))
        conn.commit()
        result['status'] = 'moved'
        return result
    except RecoveryError:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def record_transaction_fee(reference, fee):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        'UPDATE transactions SET provider_fee_kes = %s WHERE paystack_reference = %s',
        (fee, reference)
    )
    conn.commit()
    conn.close()


def update_reseller_sms_delivery(reseller_id, mode):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('UPDATE resellers SET sms_delivery = %s WHERE id = %s', (mode, reseller_id))
    conn.commit()
    conn.close()


def get_sms_wallet_balance(reseller_id):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('SELECT balance_units FROM sms_wallets WHERE reseller_id = %s', (reseller_id,))
    row = cursor.fetchone()
    conn.close()
    return row[0] if row else 0


def get_sms_ledger(reseller_id, limit=15):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute(
        'SELECT delta, reason, ref, created_at FROM sms_ledger WHERE reseller_id = %s ORDER BY id DESC LIMIT %s',
        (reseller_id, limit)
    )
    rows = cursor.fetchall()
    conn.close()
    return rows


def get_recent_sms_topups(reseller_id, limit=5):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute(
        'SELECT reference, amount_kes, units, status, created_at FROM sms_topups WHERE reseller_id = %s ORDER BY id DESC LIMIT %s',
        (reseller_id, limit)
    )
    rows = cursor.fetchall()
    conn.close()
    return rows


def create_sms_topup(reseller_id, amount_kes, units, reference):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        'INSERT INTO sms_topups (reseller_id, reference, amount_kes, units) VALUES (%s, %s, %s, %s)',
        (reseller_id, reference, amount_kes, units)
    )
    conn.commit()
    conn.close()


def get_sms_topup(reference):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('SELECT * FROM sms_topups WHERE reference = %s', (reference,))
    row = cursor.fetchone()
    conn.close()
    return row


def fail_sms_topup(reference):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE sms_topups SET status = 'failed' WHERE reference = %s AND status = 'pending'", (reference,))
    conn.commit()
    conn.close()


def _credit_sms_wallet(cursor, reseller_id, units, reason, ref):
    cursor.execute('''
        INSERT INTO sms_ledger (reseller_id, delta, reason, ref)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (reason, ref) DO NOTHING
        RETURNING id
    ''', (reseller_id, units, reason, str(ref)))
    if cursor.fetchone() is None:
        return False
    cursor.execute('''
        INSERT INTO sms_wallets (reseller_id, balance_units)
        VALUES (%s, %s)
        ON CONFLICT (reseller_id) DO UPDATE
        SET balance_units = sms_wallets.balance_units + EXCLUDED.balance_units,
            updated_at = NOW()
    ''', (reseller_id, units))
    return True


def _debit_sms_wallet(cursor, reseller_id, outbox_id):
    cursor.execute('''
        INSERT INTO sms_ledger (reseller_id, delta, reason, ref)
        VALUES (%s, -1, 'send', %s)
        ON CONFLICT (reason, ref) DO NOTHING
        RETURNING id
    ''', (reseller_id, str(outbox_id)))
    if cursor.fetchone() is None:
        return True
    cursor.execute('''
        UPDATE sms_wallets
        SET balance_units = balance_units - 1, updated_at = NOW()
        WHERE reseller_id = %s AND balance_units >= 1
        RETURNING balance_units
    ''', (reseller_id,))
    return cursor.fetchone() is not None


def complete_sms_topup(reference, amount_paid=None):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cursor.execute('''
            UPDATE sms_topups
            SET status = 'paid', paid_at = NOW()
            WHERE reference = %s
              AND status IS DISTINCT FROM 'paid'
              AND (%s IS NULL OR amount_kes <= %s)
            RETURNING id, reseller_id, units
        ''', (reference, amount_paid, amount_paid))
        row = cursor.fetchone()
        if not row:
            conn.rollback()
            return None
        _credit_sms_wallet(cursor, row['reseller_id'], row['units'], 'topup', row['id'])
        conn.commit()
        return {'reseller_id': row['reseller_id'], 'units': row['units']}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def record_transaction_fee(reference, fee):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        'UPDATE transactions SET provider_fee_kes = %s WHERE paystack_reference = %s',
        (fee, reference)
    )
    conn.commit()
    conn.close()


def queue_access_code_sms(reference):
    import sms as _sms
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cursor.execute('''
            SELECT t.id, t.access_code, t.customer_phone, t.reseller_id,
                   r.portal_name
            FROM transactions
            LEFT JOIN resellers r ON r.id = transactions.reseller_id
            WHERE transactions.paystack_reference = %s AND transactions.status = 'success'
            FOR UPDATE
        ''', (reference,))
        tx = cursor.fetchone()
        if not tx or not tx['access_code']:
            conn.rollback()
            return 'not_found'
        if not tx['reseller_id']:
            conn.rollback()
            return 'disabled'

        cursor.execute('SELECT sms_delivery FROM resellers WHERE id = %s', (tx['reseller_id'],))
        reseller = cursor.fetchone()
        if not reseller or reseller['sms_delivery'] != 'request':
            conn.rollback()
            return 'disabled'

        phone = _sms.normalize_phone(tx['customer_phone'])
        if not phone:
            conn.rollback()
            return 'no_phone'

        cursor.execute(
            "SELECT COUNT(*) AS n FROM sms_outbox WHERE transaction_id = %s AND status <> 'skipped'",
            (tx['id'],)
        )
        if cursor.fetchone()['n'] >= Config.SMS_MAX_PER_TRANSACTION:
            conn.rollback()
            return 'limit'

        brand = (tx.get('portal_name') or '').strip() or Config.SMS_BRAND
        message = (
            f"{brand}: your WiFi access code is {tx['access_code']}. "
            "Use it on the login page to reconnect on another device while your plan lasts."
        )
        cursor.execute('''
            INSERT INTO sms_outbox (reseller_id, transaction_id, phone, message)
            VALUES (%s, %s, %s, %s)
            RETURNING id
        ''', (tx['reseller_id'], tx['id'], phone, message))
        outbox_id = cursor.fetchone()['id']

        if not _debit_sms_wallet(cursor, tx['reseller_id'], outbox_id):
            conn.rollback()
            return 'no_credit'

        conn.commit()
        return 'queued'
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def record_transaction_fee(reference, fee):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        'UPDATE transactions SET provider_fee_kes = %s WHERE paystack_reference = %s',
        (fee, reference)
    )
    conn.commit()
    conn.close()


def claim_sms_batch(limit=5):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cursor.execute('''
            SELECT id FROM sms_outbox
            WHERE (status = 'pending' AND next_attempt_at <= NOW())
               OR (status = 'sending' AND locked_at < NOW() - INTERVAL '2 minutes')
            ORDER BY id
            LIMIT %s
            FOR UPDATE SKIP LOCKED
        ''', (limit,))
        ids = [r['id'] for r in cursor.fetchall()]
        if not ids:
            conn.commit()
            return []
        cursor.execute('''
            UPDATE sms_outbox
            SET status = 'sending', locked_at = NOW(), attempts = attempts + 1
            WHERE id = ANY(%s)
            RETURNING id, reseller_id, transaction_id, phone, message, attempts
        ''', (ids,))
        rows = cursor.fetchall()
        conn.commit()
        return rows
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def record_transaction_fee(reference, fee):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        'UPDATE transactions SET provider_fee_kes = %s WHERE paystack_reference = %s',
        (fee, reference)
    )
    conn.commit()
    conn.close()


def mark_sms_sent(outbox_id, provider_ref=''):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE sms_outbox SET status = 'sent', sent_at = NOW(), provider_ref = %s, last_error = NULL WHERE id = %s",
        (provider_ref or None, outbox_id)
    )
    conn.commit()
    conn.close()


def schedule_sms_retry(outbox_id, error, delay_seconds):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        UPDATE sms_outbox
        SET status = 'pending', last_error = %s, locked_at = NULL,
            next_attempt_at = NOW() + %s * INTERVAL '1 second'
        WHERE id = %s
    ''', (str(error)[:200], delay_seconds, outbox_id))
    conn.commit()
    conn.close()


def fail_sms(outbox_id, error):
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cursor.execute('SELECT reseller_id FROM sms_outbox WHERE id = %s FOR UPDATE', (outbox_id,))
        row = cursor.fetchone()
        if not row:
            conn.rollback()
            return
        cursor.execute(
            "UPDATE sms_outbox SET status = 'failed', last_error = %s, locked_at = NULL WHERE id = %s AND status <> 'sent'",
            (str(error)[:200], outbox_id)
        )
        if cursor.rowcount:
            _credit_sms_wallet(cursor, row['reseller_id'], 1, 'refund', outbox_id)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def record_transaction_fee(reference, fee):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        'UPDATE transactions SET provider_fee_kes = %s WHERE paystack_reference = %s',
        (fee, reference)
    )
    conn.commit()
    conn.close()



def get_admin_reseller_sms_overview():
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('''
        SELECT
            r.id,
            r.name,
            r.business_name,
            r.phone,
            COALESCE(r.sms_delivery, 'page') AS sms_delivery,
            COALESCE(w.balance_units, 0) AS balance_units,
            w.updated_at AS wallet_updated_at,
            COALESCE((SELECT COUNT(*) FROM sms_outbox o WHERE o.reseller_id = r.id AND o.status = 'sent'), 0) AS sent_count,
            COALESCE((SELECT COUNT(*) FROM sms_outbox o WHERE o.reseller_id = r.id AND o.status = 'failed'), 0) AS failed_count,
            COALESCE((SELECT COUNT(*) FROM sms_outbox o WHERE o.reseller_id = r.id AND o.status IN ('pending', 'sending')), 0) AS pending_count,
            COALESCE((SELECT SUM(t.amount_kes) FROM sms_topups t WHERE t.reseller_id = r.id AND t.status = 'paid'), 0) AS total_topup_kes,
            COALESCE((SELECT SUM(t.units) FROM sms_topups t WHERE t.reseller_id = r.id AND t.status = 'paid'), 0) AS total_topup_units
        FROM resellers r
        LEFT JOIN sms_wallets w ON w.reseller_id = r.id
        ORDER BY COALESCE(w.balance_units, 0) DESC, r.name ASC
    ''')
    wallets = cursor.fetchall()

    cursor.execute('''
        SELECT t.*, r.name AS reseller_name, r.phone AS reseller_phone
        FROM sms_topups t
        LEFT JOIN resellers r ON r.id = t.reseller_id
        ORDER BY t.id DESC
        LIMIT 30
    ''')
    topups = cursor.fetchall()

    cursor.execute('''
        SELECT o.*, r.name AS reseller_name
        FROM sms_outbox o
        LEFT JOIN resellers r ON r.id = o.reseller_id
        ORDER BY o.id DESC
        LIMIT 25
    ''')
    outbox = cursor.fetchall()
    conn.close()
    return {'wallets': wallets, 'topups': topups, 'outbox': outbox}


def admin_credit_reseller_sms(reseller_id, units, amount_kes=0, reference=None):
    import uuid
    if units <= 0:
        raise ValueError('Units must be positive')
    ref = reference or f"adm_sms_{uuid.uuid4().hex[:16]}"
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cursor.execute('SELECT id FROM resellers WHERE id = %s', (reseller_id,))
        if not cursor.fetchone():
            conn.rollback()
            return False
        cursor.execute('''
            INSERT INTO sms_topups (reseller_id, reference, amount_kes, units, status, paid_at)
            VALUES (%s, %s, %s, %s, 'paid', NOW())
            RETURNING id
        ''', (reseller_id, ref, int(amount_kes), int(units)))
        topup_row = cursor.fetchone()
        _credit_sms_wallet(cursor, reseller_id, int(units), 'admin_topup', topup_row['id'])
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_admin_reseller_subscriptions():
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('''
        SELECT
            r.id AS router_id,
            r.name AS router_name,
            r.location,
            r.status AS router_status,
            r.last_seen,
            r.site_type,
            r.reseller_id,
            res.name AS reseller_name,
            res.business_name,
            res.phone AS reseller_phone,
            COALESCE(s.plan_type, r.plan_type, 'starter') AS plan_type,
            COALESCE(s.monthly_fee, r.monthly_fee, 500) AS monthly_fee,
            COALESCE(s.billing_cycle_start, r.billing_cycle_start) AS billing_cycle_start,
            COALESCE(s.next_billing_date, r.next_billing_date) AS next_billing_date,
            COALESCE(s.status, r.subscription_status, 'active') AS subscription_status,
            COALESCE(s.installation_fee_paid, r.installation_fee_paid, FALSE) AS installation_fee_paid,
            COALESCE(s.grace_period_days, 3) AS grace_period_days
        FROM routers r
        LEFT JOIN resellers res ON res.id = r.reseller_id
        LEFT JOIN subscriptions s ON s.router_id = r.id
        WHERE r.reseller_id IS NOT NULL OR COALESCE(r.site_type, 'owned') <> 'owned'
        ORDER BY COALESCE(s.next_billing_date, r.next_billing_date) ASC NULLS LAST, r.id DESC
    ''')
    subscriptions = cursor.fetchall()

    cursor.execute('''
        SELECT sp.*, r.name AS router_name, res.name AS reseller_name
        FROM subscription_payments sp
        LEFT JOIN routers r ON r.id = sp.router_id
        LEFT JOIN resellers res ON res.id = r.reseller_id
        ORDER BY sp.id DESC
        LIMIT 30
    ''')
    payments = cursor.fetchall()

    cursor.execute('''
        SELECT ba.*, r.name AS router_name, res.name AS reseller_name
        FROM billing_attempts ba
        LEFT JOIN routers r ON r.id = ba.router_id
        LEFT JOIN resellers res ON res.id = r.reseller_id
        ORDER BY ba.id DESC
        LIMIT 20
    ''')
    attempts = cursor.fetchall()
    conn.close()
    return {'subscriptions': subscriptions, 'payments': payments, 'attempts': attempts}


def get_reseller_routers_admin():
    conn = get_db()
    cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cursor.execute('''
        SELECT
            r.*,
            res.name AS reseller_name,
            res.business_name AS reseller_business_name,
            res.phone AS reseller_phone,
            (r.last_seen IS NOT NULL AND r.last_seen > NOW() - INTERVAL '3 minutes') AS is_online,
            COALESCE((SELECT COUNT(*) FROM sessions s WHERE s.router_id = r.id AND s.status = 'active'), 0) AS active_sessions_count,
            COALESCE((SELECT SUM(t.amount_kes) FROM transactions t WHERE t.router_id = r.id AND t.status = 'success' AND t.created_at >= CURRENT_DATE), 0) AS today_revenue,
            COALESCE((SELECT SUM(t.amount_kes) FROM transactions t WHERE t.router_id = r.id AND t.status = 'success'), 0) AS total_revenue
        FROM routers r
        LEFT JOIN resellers res ON res.id = r.reseller_id
        WHERE r.reseller_id IS NOT NULL OR COALESCE(r.site_type, 'owned') <> 'owned'
        ORDER BY is_online DESC, r.last_seen DESC NULLS LAST, r.id DESC
    ''')
    routers = cursor.fetchall()
    conn.close()
    return routers
