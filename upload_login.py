# pyrefly: ignore [missing-import]
import routeros_api
import socket
from config import Config
from ftplib import FTP
import io
import time

def get_local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(('192.168.88.1', 80))
        ip = s.getsockname()[0]
    except Exception:
        ip = '192.168.88.253'
    finally:
        s.close()
    return ip

def upload_via_ftp():
    print(f"[*] Connecting to MikroTik API at {Config.MIKROTIK_HOST}...")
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
        print(f"[!] API Connection failed: {e}")
        return

    print("[*] Temporarily enabling FTP on the router...")
    try:
        services = api.get_resource('/ip/service')
        ftp_service = services.get(name='ftp')[0]
        was_disabled = ftp_service.get('disabled') == 'true'
        
        if was_disabled:
            services.set(id=ftp_service['id'], disabled='false')
            time.sleep(1) # Give it a second to start
            print("  -> FTP enabled.")
        else:
            print("  -> FTP was already enabled.")
    except Exception as e:
        print(f"[!] Failed to check/enable FTP via API: {e}")
        return

    flask_ip = get_local_ip()
    print(f"[*] Uploading login.html via FTP (pointing to {flask_ip})...")
    
    try:
        ftp = FTP(Config.MIKROTIK_HOST)
        ftp.login(user=Config.MIKROTIK_USER, passwd=Config.MIKROTIK_PASSWORD)
        
        # Try to make hotspot directory if it doesn't exist
        try:
            ftp.mkd('hotspot')
            print("  -> Created 'hotspot' directory.")
        except Exception:
            pass # Directory might already exist
            
        ftp.cwd('hotspot')
        
        html_content = f"""<html>
<head>
  <meta http-equiv="refresh" content="0; url=http://{flask_ip}:5000/portal?ip=$(ip)&mac=$(mac)&router=$(identity)">
</head>
<body>
  <p>Redirecting to Onspot WiFi Portal...</p>
</body>
</html>"""
        
        bio = io.BytesIO(html_content.encode('utf-8'))
        ftp.storbinary('STOR login.html', bio)
        print("  -> login.html successfully uploaded into the 'hotspot' folder!")
        ftp.quit()
        
    except Exception as e:
        print(f"[!] FTP upload failed: {e}")
        
    # Clean up and disable FTP if we were the ones who enabled it
    if was_disabled:
        print("[*] Disabling FTP to restore security...")
        services.set(id=ftp_service['id'], disabled='true')
        print("  -> FTP disabled.")

    connection.disconnect()
    print("\n[SUCCESS] Everything is complete! Connect your phone and test!")

if __name__ == "__main__":
    upload_via_ftp()
