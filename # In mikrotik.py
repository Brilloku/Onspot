# In mikrotik.py
def activate_user(ip, mac, username, duration_minutes, session_id):
    try:
        api = get_connection()
        hotspot = api.get_resource('/ip/hotspot/user')
        hotspot.add(
            name=username,
            password='',
            mac_address=mac,
            limit_uptime=f'{duration_minutes}m',
            comment=f'Onspot session - expires in {duration_minutes}min'
        )
        logger.info(f"Successfully activated user {username} on MikroTik")
        
        # Update session status to 'active'
        from database import mark_session_activated
        mark_session_activated(session_id)
    except Exception as e:
        logger.error(f"Failed to activate user on MikroTik: {e}")
        # Optionally, revert the transaction or notify the user