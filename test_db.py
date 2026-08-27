import sys
import os
sys.path.append(r'c:\Users\Home\Documents\Onspot')
os.environ.setdefault('DATABASE_URL', 'postgresql://postgres:postgres@localhost:5432/onspot')

try:
    import database
    from config import Config
    print("DATABASE_URL:", Config.DATABASE_URL)
    print("Initializing DB...")
    database.init_db()
    print("[SUCCESS] DB Initialized successfully!")
    
    # 1. Test Router creation
    import uuid
    router_name = f"Test Router {uuid.uuid4().hex[:6]}"
    poll_key = str(uuid.uuid4())
    print(f"Creating router '{router_name}'...")
    rid = database.create_router(router_name, "Nairobi HQ", poll_key)
    print(f"[SUCCESS] Router created with ID: {rid}")
    
    # Check lookup by poll key
    router = database.get_router_by_poll_key(poll_key)
    assert router is not None, "Router lookup by poll key failed"
    assert router['id'] == rid
    print("[SUCCESS] Router lookup verified.")
    
    # 2. Test Reseller creation
    reseller_name = f"Test Reseller {uuid.uuid4().hex[:6]}"
    print(f"Creating reseller '{reseller_name}'...")
    # Use the explicit admin-creation helper (the legacy create_reseller wrapper
    # is still supported but the explicit functions are clearer and type-safe).
    res_id = database.create_reseller_from_admin(reseller_name, "0700000000", email="test@reseller.com", commission_percent=15)
    print(f"[SUCCESS] Reseller created with ID: {res_id}")
    
    reseller = database.get_reseller_by_id(res_id)
    assert reseller is not None, "Reseller lookup by id failed"
    database.update_reseller_payout_details(res_id, bank_name='KCB', account_name='Test Reseller', account_number='1234567890')
    reseller_with_bank = database.get_reseller_by_id(res_id)
    assert reseller_with_bank['settlement_bank'] == 'KCB', "Bank payout details were not stored"
    assert reseller_with_bank['settlement_account_number'] == '1234567890', "Bank account number was not stored"
    print("[SUCCESS] Reseller lookup verified.")
    
    # 3. Test Transaction creation & commission processing
    tx_ref = str(uuid.uuid4())
    print(f"Creating transaction with ref {tx_ref} (reseller: {res_id}, router: {rid})...")
    # Def: create_transaction(reference, amount_kes, plan_id, phone, email, mac, ip, reseller_id=None, router_id=None)
    # Let's get plan_id
    plans = database.get_all_plans()
    plan_id = plans[0]['id'] if plans else 1
    
    database.create_transaction(
        reference=tx_ref,
        amount_kes=100,
        plan_id=plan_id,
        phone="0711223344",
        email="test@onspot.com",
        mac="aa:bb:cc:dd:ee:ff",
        ip="192.168.1.100",
        reseller_id=res_id,
        router_id=rid
    )
    
    tx = database.get_transaction_by_reference(tx_ref)
    assert tx is not None
    assert tx['reseller_id'] == res_id
    assert tx['router_id'] == rid
    print("[SUCCESS] Transaction created and verified.")
    
    # Test commission payout addition
    # Def: add_reseller_balance(reseller_id, amount)
    print("Simulating payment success processing...")
    # Simulate process_successful_payment logic
    # In process_successful_payment:
    database.update_transaction_status(tx_ref, 'success')
    tx = database.get_transaction_by_reference(tx_ref)
    assert tx['status'] == 'success'
    
    # Award commission
    commission = int(tx['amount_kes'] * reseller['commission_percent'] / 100)
    print(f"Commission amount to award: {commission} KES")
    database.add_reseller_balance(res_id, commission)
    
    reseller_updated = database.get_reseller_by_id(res_id)
    print(f"Updated balance: {reseller_updated['balance_kes']} KES")
    # Cast to Decimal for comparison since database.py column is now NUMERIC
    import decimal
    assert reseller_updated['balance_kes'] == decimal.Decimal(str(commission)), f"Expected {commission}, got {reseller_updated['balance_kes']}"
    print("[SUCCESS] Reseller balance updated successfully!")

    # Test Paystack 1.5% fee deduction via process_successful_payment
    print("Testing Paystack 1.5% transaction fee deduction...")
    import app
    tx_ref_paystack = str(uuid.uuid4())
    database.create_transaction(
        reference=tx_ref_paystack,
        amount_kes=100,
        plan_id=plan_id,
        phone="0711223344",
        email="test@onspot.com",
        mac="aa:bb:cc:dd:ee:ff",
        ip="192.168.1.100",
        reseller_id=res_id,
        router_id=rid
    )
    # Payout to clear balance first
    database.record_reseller_payout(res_id)
    
    # Run the success payment processing which deducts the 1.5% fee
    app.process_successful_payment(tx_ref_paystack)
    
    reseller_after_paystack = database.get_reseller_by_id(res_id)
    expected_net = decimal.Decimal('98.50')
    print(f"Reseller balance after Paystack success: {reseller_after_paystack['balance_kes']} KES")
    assert reseller_after_paystack['balance_kes'] == expected_net, f"Expected {expected_net}, got {reseller_after_paystack['balance_kes']}"
    print("[SUCCESS] Paystack transaction fee deduction verified!")
    
    # 4. Test Reseller payout recording
    print("Testing reseller payout...")
    success = database.record_reseller_payout(res_id)
    assert success is True
    reseller_payouted = database.get_reseller_by_id(res_id)
    assert reseller_payouted['balance_kes'] == 0, "Payout did not zero balance"
    print("[SUCCESS] Payout reset reseller balance to 0 and logged payout record.")
    
    # 5. Test scheduler tasks
    print("Testing scheduler functions...")
    database.expire_old_sessions()
    database.cleanup_old_records()
    print("[SUCCESS] Scheduler functions executed without exceptions.")
    
    # 6. Test Dashboard stats
    print("Testing dashboard stats query...")
    stats = database.get_dashboard_stats()
    print("Dashboard keys:", stats.keys())
    assert 'router_cards' in stats
    assert 'top_resellers' in stats
    assert 'session_health' in stats
    print("[SUCCESS] Dashboard stats updated and retrieved successfully.")
    
except Exception as e:
    print("[ERROR] Integration tests failed:")
    import traceback
    traceback.print_exc()
    sys.exit(1)
