import routeros_api
import socket
from config import Config
from ftplib import FTP
import io

def get_local_ip():
    # Attempt to get the local IP address of this machine (the Flask server)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # Doesn't have to be reachable, just helps to route
        s.connect((Config.MIKROTIK_HOST, 80))
        ip = s.getsockname()[0]
    except Exception:
        ip = '127.0.0.1'
    finally:
        s.close()
    return ip

def configure_router():
    print(f"[*] Connecting to MikroTik router at {Config.MIKROTIK_HOST} via API...")
    try:
        connection = routeros_api.RouterOsApiPool(
            Config.MIKROTIK_HOST,
            username=Config.MIKROTIK_USER,
            password=Config.MIKROTIK_PASSWORD,
            port=8728,
            plaintext_login=True
        )
        api = connection.get_api()
    except Exception as e:
        print(f"[!] FAILED to connect to router API: {e}")
        print("Please make sure your router is online, IP/password is correct in config.py, and IP > Services > API is enabled.")
        return

    # 1. Update Hotspot Profiles for MAC Auth
    print("[*] Configuring MAC Authentication on Hotspot profiles...")
    try:
        profiles = api.get_resource('/ip/hotspot/profile')
        for profile in profiles.get():
            # Apply to all profiles except the default unassigned one if possible
            if profile.get('name') != 'default':
                profiles.set(
                    id=profile['id'],
                    **{'login-by': 'mac,http-chap,http-pap',
                       'mac-auth-password': '',
                       'mac-auth-mode': 'mac-as-username'}
                )
        print("  -> MAC Authentication enabled successfully.")
    except Exception as e:
        print(f"  -> Error setting MAC Auth: {e}")

    # 2. Add Walled Garden for Paystack
    print("[*] Configuring Walled Garden for Paystack...")
    try:
        wg = api.get_resource('/ip/hotspot/walled-garden')
        
        # Add *.paystack.co and *.paystack.com
        wg.add(**{'dst-host': '*.paystack.co', 'action': 'allow', 'comment': 'Onspot Paystack'})
        wg.add(**{'dst-host': '*.paystack.com', 'action': 'allow', 'comment': 'Onspot Paystack'})
        print("  -> Walled Garden configured for Paystack.")
    except Exception as e:
        # It might error if it already exists exactly, which is fine to ignore
        pass

    # 3. Add Walled Garden IP for Flask App
    flask_ip = get_local_ip()
    print(f"[*] Configuring Walled Garden IP for Flask App ({flask_ip})...")
    try:
        wg_ip = api.get_resource('/ip/hotspot/walled-garden/ip')
        # Try to clean up older entries we made
        for item in wg_ip.get():
            if 'Onspot Flask App' in item.get('comment', ''):
                wg_ip.remove(id=item['id'])
                
        wg_ip.add(**{'dst-address': flask_ip, 'action': 'accept', 'comment': 'Onspot Flask App'})
        print(f"  -> Walled Garden IP configured for {flask_ip}.")
    except Exception as e:
        print(f"  -> Error setting Walled Garden IP: {e}")
        
    connection.disconnect()
    
    # 4. Use FTP to upload login.html redirect
    print("[*] Configuring login.html redirect via FTP...")
    try:
        ftp = FTP(Config.MIKROTIK_HOST)
        ftp.login(user=Config.MIKROTIK_USER, passwd=Config.MIKROTIK_PASSWORD)
        
        # Try to find the hotspot directory
        files = ftp.nlst()
        target_dir = None
        if 'hotspot' in files:
            target_dir = 'hotspot'
        elif 'flash' in files:
            ftp.cwd('flash')
            sub_files = ftp.nlst()
            if 'hotspot' in sub_files:
                target_dir = 'flash/hotspot'
                
        if target_dir:
            html_content = f"""<html>
<head>
  <meta http-equiv="refresh" content="0; url=http://{flask_ip}:5000/portal?ip=$(ip)&mac=$(mac)&router=$(identity)">
  <title>Redirecting...</title>
</head>
<body>
  <p>Redirecting to Onspot WiFi Portal...</p>
</body>
</html>"""
            
            # Go back to root and then to target dir
            ftp.cwd('/')
            ftp.cwd(target_dir)
            bio = io.BytesIO(html_content.encode('utf-8'))
            ftp.storbinary('STOR login.html', bio)
            print("  -> login.html successfully overwritten with the redirect!")
        else:
            print("  -> Could not locate 'hotspot' directory on the router via FTP. You may need to edit login.html manually.")
        ftp.quit()
    except Exception as e:
        print(f"  -> FTP upload failed: {e}. (This is common if FTP is disabled in IP > Services). You may need to edit login.html manually via WinBox.")

    print("\n[SUCCESS] Router configuration script finished! If there were no red errors, you are ready to test.")

if __name__ == "__main__":
    configure_router()
