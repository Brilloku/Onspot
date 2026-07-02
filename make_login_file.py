import os
import socket

# Automatically detect your computer's IP address on the router's network
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
try:
    s.connect(('192.168.88.1', 80))
    ip = s.getsockname()[0]
except Exception:
    ip = '192.168.88.254'
finally:
    s.close()

# Create the folder and the file
os.makedirs('hotspot', exist_ok=True)
file_path = os.path.join('hotspot', 'login.html')

html_content = f"""<html>
<head>
  <meta http-equiv="refresh" content="0; url=http://{ip}:5000/portal?ip=$(ip)&mac=$(mac)">
</head>
<body>
  <p>Redirecting to Onspot WiFi Portal...</p>
</body>
</html>"""

with open(file_path, 'w', encoding='utf-8') as f:
    f.write(html_content)

print("========================================")
print(f"SUCCESS! Created folder 'hotspot'")
print(f"and generated 'login.html' with your IP: {ip}")
print("========================================")
print("Now, just drag the entire 'hotspot' folder (or just the login.html file)")
print("from your project folder into the WinBox Files window!")
