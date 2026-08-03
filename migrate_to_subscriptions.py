"""Migration: Move existing routers/customers from per-transaction fees to flat subscription-per-router.

Run:  python migrate_to_subscriptions.py
Requires DATABASE_URL (or SUPABASE_DB_URL) in the environment.
"""
import sys
import os
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

os.environ.setdefault('DATABASE_URL', 'postgresql://postgres:postgres@localhost:5432/onspot')

import database

def main():
    print("Ensuring schema is up to date (init_db)...")
    database.init_db()
    print("[OK] Schema ready.")

    print("Setting all resellers to 100% commission (flat revenue model)...")
    conn = database.get_db()
    cur = conn.cursor()
    cur.execute("UPDATE resellers SET commission_percent = 100 WHERE commission_percent IS DISTINCT FROM 100")
    conn.commit()

    print("Backfilling subscription registry for all non-deleted routers...")
    database.migrate_to_subscriptions()
    print("[OK] Subscriptions registry backfilled based on router signup (created_at).")

    # Verify no routers are missing a subscription state
    cur.execute("""
        SELECT COUNT(*) FROM routers r
        WHERE r.status IS DISTINCT FROM 'deleted'
          AND NOT EXISTS (SELECT 1 FROM subscriptions s WHERE s.router_id = r.id)
    """)
    missing = cur.fetchone()[0]
    if missing:
        print(f"[WARN] {missing} router(s) still missing a subscription registry row — run init_db/migrate again.")
    else:
        print("[OK] All non-deleted routers have a subscription registry row.")
    conn.close()

    print("Migration complete.")

if __name__ == '__main__':
    main()