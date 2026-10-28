# Onspot Auto-Setup Script (RouterOS v7)
:put "Starting Onspot setup (v7)..."

# --- Cleanup stale artifacts first -----------------------------------------
# A router may have been previously set up with the v6-era pattern (a
# standalone poller.rsc FILE fetched+imported every cycle) or an earlier
# v7 run that only partially completed. Either can leave a scheduler
# running that competes with this setup script for CPU on low-end
# hardware, causing the console to hang mid-script. Disable/remove
# anything that could be running in the background before doing anything
# else.
:put "Cleaning up any previous Onspot artifacts..."
:do { /system scheduler disable [find name~"onspot"] } on-error={}
:do { /system scheduler remove [find name~"onspot"] } on-error={}
:do { /file remove [find name="poller.rsc"] } on-error={}
:do { /file remove [find name~"onspot"] } on-error={}
:delay 1
:put "Cleanup done"

/ip dns set servers=8.8.8.8,1.1.1.1 allow-remote-requests=yes

:local wirelessInterfaces [/interface wireless find]
:if ([:len $wirelessInterfaces] > 0) do={
    :do {
        /interface wireless set $wirelessInterfaces ssid="Onspot Wifi" disabled=no
        :put "WiFi name set to: Onspot Wifi"
    } on-error={
        :put "ERROR: Failed to set SSID on wireless interface(s) -- check /interface wireless print manually"
        :error "ssid-set-failed"
    }
} else={
    :put "No wireless interfaces found, skipping SSID set"
}

:local lanInterface "bridge"

:do { /ip dhcp-server network set [find] dns-server=192.168.88.1 } on-error={}

:do { /ip hotspot print count-only } on-error={
    :put "ERROR: /ip hotspot is not available on this router. Install or enable the RouterOS hotspot package, then rerun setup."
    :error "Missing /ip hotspot"
}

/ip hotspot remove [find]

# Ensure the 'default' hotspot profile exists and is configured correctly.
# On freshly-flashed routers the profile may be missing, which causes
# /ip hotspot add ... profile=default to fail silently and leaves the
# router with no hotspot server -- users then never get internet access.
# The built-in 'default' profile cannot be removed, so we update it if it
# exists, or create a custom 'onspot' profile as a fallback.
/ip hotspot profile set default dns-name="hotspot.onspot" login-by=mac,cookie,http-chap,http-pap mac-auth-mode=mac-as-username mac-auth-password="" hotspot-address=192.168.88.1
:local profileName "default"
:if ([:len [/ip hotspot profile find name="default"]] = 0) do={
    /ip hotspot profile add name=onspot dns-name="hotspot.onspot" login-by=mac,cookie,http-chap,http-pap mac-auth-mode=mac-as-username mac-auth-password="" hotspot-address=192.168.88.1
    :set profileName "onspot"
    :put "Created custom 'onspot' hotspot profile (default was missing)"
}

:local dhcpPool ""
:do { :set dhcpPool [/ip dhcp-server get [find interface=$lanInterface] address-pool] } on-error={}

:if ($dhcpPool != "") do={
    /ip hotspot add name=onspot-hotspot interface=$lanInterface profile=$profileName address-pool=$dhcpPool disabled=no
} else={
    /ip hotspot add name=onspot-hotspot interface=$lanInterface profile=$profileName disabled=no
}
:put "Hotspot server created"

/ip hotspot walled-garden ip remove [find]
/ip hotspot walled-garden ip add protocol=udp dst-port=53 action=accept comment="DNS UDP"
/ip hotspot walled-garden ip add protocol=tcp dst-port=53 action=accept comment="DNS TCP"
/ip hotspot walled-garden ip add dst-address=216.24.57.0/24 action=accept comment="Render origin"
/ip hotspot walled-garden ip add dst-address=104.18.0.0/16 action=accept comment="Cloudflare - Render and Paystack"
:put "Walled garden configured"

:put "Clearing any previous Onspot files from router storage..."
:do { /file remove [find type="file"] } on-error={ :put "No previous files found, skipping cleanup" }
:do { /file remove [find name="hotspot/login.html"] } on-error={}
:do { /file remove [find name="onspot-setup.rsc"] } on-error={}

:do {
    /tool fetch url="{{ base_url }}/setup/login/{{ poll_key }}.html" mode=https dst-path=hotspot/login.html
} on-error={
    :put "ERROR: Login page fetch failed (network, SSL, or server error)"
    :error "login-fetch-failed"
}
:delay 1
:local loginCheck [/file find name="hotspot/login.html"]
:if ([:len $loginCheck] = 0) do={
    :put "ERROR: Login page fetch reported success but file is missing"
    :error "login-file-missing"
}
:local loginSize [/file get $loginCheck size]
:if ($loginSize = 0) do={
    :put "ERROR: Login page file exists but is empty (likely blocked/proxied response)"
    :error "login-file-empty"
}
:put ("Login page installed (" . $loginSize . " bytes)")

# --- v7 poller install ---------------------------------------------------
# Unlike v6 (~4KB script-source limit, which forced a tiny stub that
# fetch+imports the full ~8KB poller EVERY scheduled run), v7 has no such
# limit. So here we fetch the full poller ONCE during setup and store it
# directly as a /system script. The 10s scheduler then just RUNS the
# already-stored script -- no network fetch on the fast path at all.
:put "Installing Onspot poller (stored directly, v7)..."

/tool fetch url="{{ base_url }}/setup/poller-v7/{{ poll_key }}.rsc" mode=https dst-path=onspot-poller-initial.rsc timeout=15
:delay 1
:local pollerSource [/file get onspot-poller-initial.rsc contents]
:do { /file remove onspot-poller-initial.rsc } on-error={}

:if ([:len $pollerSource] = 0) do={
    :put "ERROR: Failed to fetch initial poller script content"
    :error "poller-fetch-failed"
}

:do { /system script remove [find name="onspot-poller"] } on-error={}
:do {
    /system script add name=onspot-poller source=$pollerSource policy=ftp,read,write,test,policy,password,sensitive
} on-error={ :put "ERROR: Failed to store onspot-poller script"; :error "poller-store-failed" }

:put "Onspot poller stored"

# --- v7 updater install ---------------------------------------------------
# Small standalone script, safe to store directly regardless of RouterOS
# version. Checks the server for a newer poller version on a slow interval
# and only overwrites the stored onspot-poller script if the version
# comment actually changed (see poller-updater-v7.rsc for full logic).
:put "Installing Onspot poller updater..."

/tool fetch url="{{ base_url }}/setup/poller-updater-v7/{{ poll_key }}.rsc" mode=https dst-path=onspot-updater-initial.rsc timeout=15
:delay 1
:local updaterSource [/file get onspot-updater-initial.rsc contents]
:do { /file remove onspot-updater-initial.rsc } on-error={}

:if ([:len $updaterSource] = 0) do={
    :put "ERROR: Failed to fetch initial updater script content"
    :error "updater-fetch-failed"
}

:do { /system script remove [find name="onspot-poller-updater"] } on-error={}
:do {
    /system script add name=onspot-poller-updater source=$updaterSource policy=ftp,read,write,test,policy,password,sensitive
} on-error={ :put "ERROR: Failed to store onspot-poller-updater script"; :error "updater-store-failed" }

:put "Onspot poller updater stored"

# --- Schedulers ------------------------------------------------------------
# Fast path: run the already-stored poller on a schedule. No network fetch
# here beyond what the poller itself does (session-updates /
# session-activated), which was already lightweight.
#
# Interval is set based on hardware class -- low-end single-core boards
# (hAP lite / RB750-class, ~32MB RAM) can't keep up with a fetch+parse
# cycle every 10s; the CPU pegs at 100% and the console/other services
# become unresponsive. 10s is fine on dual-core+ hardware (hAP ac2/ac3+).
:local pollInterval "10s"
:local cpuCount [/system resource get cpu-count]
:local totalMem [/system resource get total-memory]
:if ($cpuCount = 1 or $totalMem < 67108864) do={
    :set pollInterval "30s"
    :put "Low-end hardware detected (single-core or <64MB RAM) -- using 30s poll interval instead of 10s"
}

:do { /system scheduler remove [find name="onspot-poller"] } on-error={}
/system scheduler add name=onspot-poller interval=$pollInterval on-event="/system script run onspot-poller"

# Slow path: check for a poller version update every 5 minutes. Adjust the
# interval up (e.g. 10m) if you want even less background traffic.
:do { /system scheduler remove [find name="onspot-poller-updater"] } on-error={}
/system scheduler add name=onspot-poller-updater interval=5m on-event="/system script run onspot-poller-updater"

:put "Onspot setup complete (v7)! Connect a device to test."
