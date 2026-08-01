# Onspot WiFi Polling Script
# Run this every 10 seconds to activate paid sessions

:local appUrl "https://onspot-3hq4.onrender.com"
:local pollKey "poll-secret"

:do {
    # 1. Fetch pending sessions
    :local response [/tool fetch url=($appUrl . "/api/pending-sessions") http-header-field="X-Poll-Key: $pollKey" as-value output=user]
    
    :if ($response->"status" = "finished") do={
        :local jsonData ($response->"data")
        
        # Note: MikroTik's native JSON parsing is available in v7.1+
        # If using v6, you would need a manual parser. Assuming v7.1+ for simplicity.
        :local sessions [:deserialize $jsonData]
        
        :foreach s in=$sessions do={
            :local sid ($s->"id")
            :local mac ($s->"mac_address")
            :local user ($s->"mikrotik_username")
            :local dur ($s->"duration_minutes")
            :local down ($s->"download_speed_kbps")
            :local up ($s->"upload_speed_kbps")
            :local rateLimit ($down . "k/" . $up . "k")
            :local activated false

            :log info ("Onspot: Activating user $user for $mac with rate-limit $rateLimit")

            # 2. Add or update hotspot user by MAC address, using the session's assigned username.
            :do {
                :local existingUsers [/ip hotspot user find where mac-address=$mac]
                :if ([:len $existingUsers] = 0) do={
                    /ip hotspot user add name=$user mac-address=$mac limit-uptime=($dur . "m") rate-limit=$rateLimit comment="onspot-session"
                } else={
                    /ip hotspot user set $existingUsers name=$user mac-address=$mac limit-uptime=($dur . "m") rate-limit=$rateLimit comment="onspot-session"
                }
                :set activated true
            } on-error={
                :log error ("Onspot: Failed to ensure hotspot user for " . $mac)
            }
            
            # 3. Acknowledge activation to Render only on success
            :if ($activated) do={
                :local postData ("{\"session_id\": " . $sid . "}")
                /tool fetch url=($appUrl . "/api/session-activated") http-method=post http-header-field="X-Poll-Key: $pollKey,Content-Type: application/json" http-data=$postData keep-result=no
            } else={
                :log error ("Onspot: Skipping session activation for " . $mac . " because hotspot user creation failed")
            }
        }
    }
} on-error={
    :log error "Onspot: Polling failed or no sessions found"
}

# --- SETUP INSTRUCTIONS ---
# 1. Copy this script to /system script
# 2. Add scheduler:
# /system scheduler add name="onspot-poller" interval=10s on-event="poll-onspot"
