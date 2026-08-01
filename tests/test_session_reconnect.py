import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

os.environ['DATABASE_URL'] = 'postgresql://dummy'

import database

database.init_db = lambda: None

import app as app_module


def test_portal_redirects_to_success_for_existing_active_session(monkeypatch):
    monkeypatch.setattr(
        app_module.database,
        'get_existing_session_for_mac',
        lambda mac, router_id=None: {
            'id': 42,
            'mac_address': mac,
            'router_id': router_id,
            'plan_name': 'Test Plan',
            'duration_minutes': 60,
            'ip_address': '10.0.0.5',
        },
    )
    monkeypatch.setattr(app_module.database, 'get_router_by_id', lambda router_id: {'id': router_id, 'reseller_id': None})
    monkeypatch.setattr(app_module.database, 'is_trusted_device', lambda *args, **kwargs: False)
    monkeypatch.setattr(app_module.database, 'get_plans_for_reseller', lambda reseller_id: [])

    with app_module.app.test_request_context('/portal?mac=AA:BB:CC:DD:EE:FF&router_id=7') as ctx:
        response = app_module.portal()
        assert response.status_code == 302
        assert response.headers['Location'].endswith('/success')
        assert app_module.session['plan_name'] == 'Test Plan'
        assert app_module.session['duration'] == 60
