import routeros_api
import os
import logging
from config import Config

logger = logging.getLogger(__name__)

def get_connection():
    return routeros_api.RouterOsApiPool(
        Config.MIKROTIK_HOST,
        username=Config.MIKROTIK_USER,
        password=Config.MIKROTIK_PASSWORD,
        port=8728,
        plaintext_login=True
    ).get_api()

def activate_user(ip, mac, username, duration_minutes, download_speed_kbps=1024, upload_speed_kbps=512):
    try:
        api = get_connection()
        hotspot = api.get_resource('/ip/hotspot/user')
        # MikroTik rate-limit format: "rx/tx" in kbps (e.g. "1024k/512k")
        rate_limit = f"{int(download_speed_kbps)}k/{int(upload_speed_kbps)}k"
        hotspot.add(
            name=username,
            password='',
            mac_address=mac,
            limit_uptime=f'{duration_minutes}m',
            rate_limit=rate_limit,
            comment=f'Onspot session - expires in {duration_minutes}min'
        )
        logger.info(f"Successfully activated user {username} on MikroTik with rate-limit {rate_limit}")
    except Exception as e:
        logger.error(f"Failed to activate user on MikroTik: {e}")

def remove_user(username):
    try:
        api = get_connection()
        hotspot = api.get_resource('/ip/hotspot/user')
        users = hotspot.get(name=username)
        if users:
            hotspot.remove(id=users[0]['id'])
            logger.info(f"Successfully removed user {username} from MikroTik")
    except Exception as e:
        logger.error(f"Failed to remove user from MikroTik: {e}")

def get_active_users():
    try:
        api = get_connection()
        active = api.get_resource('/ip/hotspot/active')
        return active.get()
    except Exception as e:
        logger.error(f"Failed to get active users from MikroTik: {e}")
        return []
