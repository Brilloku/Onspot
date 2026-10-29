# Onspot Auto-Setup Script
:put "Starting Onspot setup..."

/ip dns set servers=8.8.8.8,1.1.1.1 allow-remote-requests=yes

:local wirelessInterfaces [/interface wireless find]
:if ([:len $wirelessInterfaces] > 0) do={
    /interface wireless set $wirelessInterfaces ssid="Onspot Wifi" disabled=no
    :put "WiFi name set to: Onspot Wifi"
} else={
    :put "No wireless interfaces found, skipping SSID set"
}

:local lanInterface ""
:local dhcpPool ""

# Auto-detect LAN interface and DHCP pool from existing DHCP server
:do {
    :local dhcpList [/ip dhcp-server find]
    :if ([:len $dhcpList] > 0) do={
        :local srv [:pick $dhcpList 0]
        :set lanInterface [/ip dhcp-server get $srv interface]
        :set dhcpPool [/ip dhcp-server get $srv address-pool]
    }
} on-error={}

# Fallback 1: existing bridge
:if ([:len $lanInterface] = 0 or [:len [/interface find name=$lanInterface]] = 0) do={
    :do {
        :local brList [/interface bridge find]
        :if ([:len $brList] > 0) do={
            :set lanInterface [/interface bridge get [:pick $brList 0] name]
        }
    } on-error={}
}

# Fallback 2: interface explicitly named "bridge"
:if ([:len $lanInterface] = 0 or [:len [/interface find name=$lanInterface]] = 0) do={
    :if ([:len [/interface find name="bridge"]] > 0) do={
        :set lanInterface "bridge"
    }
}

# Fallback 3: wireless interface
:if ([:len $lanInterface] = 0 or [:len [/interface find name=$lanInterface]] = 0) do={
    :do {
        :local wlList [/interface wireless find]
        :if ([:len $wlList] > 0) do={
            :set lanInterface [/interface wireless get [:pick $wlList 0] name]
        }
    } on-error={}
}

:if ([:len $lanInterface] = 0 or [:len [/interface find name=$lanInterface]] = 0) do={
    :put "ERROR: Could not detect LAN interface for Hotspot. Please configure a bridge interface first."
    :error "no-lan-interface"
}

:put ("Detected LAN interface: " . $lanInterface)

:local lanIp "192.168.88.1"
:do {
    :local addrList [/ip address find interface=$lanInterface]
    :if ([:len $addrList] > 0) do={
        :local rawAddr [/ip address get [:pick $addrList 0] address]
        :local sPos [:find $rawAddr "/"]
        :if ([:typeof $sPos] != "nil") do={
            :set lanIp [:pick $rawAddr 0 $sPos]
        }
    }
} on-error={}

:do { /ip dhcp-server network set [find] dns-server=$lanIp } on-error={}

:do { /ip hotspot print count-only } on-error={
    :put "ERROR: /ip hotspot is not available on this router. Install or enable the RouterOS hotspot package, then rerun setup."
    :error "Missing /ip hotspot"
}

/ip hotspot remove [find]

# Ensure the 'default' hotspot profile exists and is configured correctly.
/ip hotspot profile set default dns-name="hotspot.onspot" login-by=mac,cookie,http-chap,http-pap mac-auth-mode=mac-as-username mac-auth-password="" hotspot-address=$lanIp
:local profileName "default"
:if ([:len [/ip hotspot profile find name="default"]] = 0) do={
    /ip hotspot profile add name=onspot dns-name="hotspot.onspot" login-by=mac,cookie,http-chap,http-pap mac-auth-mode=mac-as-username mac-auth-password="" hotspot-address=$lanIp
    :set profileName "onspot"
    :put "Created custom 'onspot' hotspot profile (default was missing)"
}

:if ([:len $dhcpPool] = 0) do={
    :do { :set dhcpPool [/ip dhcp-server get [find interface=$lanInterface] address-pool] } on-error={}
}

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
/ip hotspot walled-garden ip add dst-host=api.paystack.co action=accept comment="Paystack API"
:put "Walled garden configured"

# Disable FastTrack on forward filter so Simple Queues can shape traffic on RouterOS v6
:do {
    /ip firewall filter disable [find action=fasttrack-connection]
    :put "FastTrack disabled for queue compatibility"
} on-error={}

:put "Clearing any previous Onspot files from router storage..."
:do { /file remove [find name~"onspot"] } on-error={}
:do { /file remove [find name="hotspot/login.html"] } on-error={}

/tool fetch url="{{ base_url }}/setup/login/{{ poll_key }}.html" mode=https dst-path=hotspot/login.html
:delay 1
:put "Login page installed"

# Install the fast poller stub as a /system script.
# The stub is fetched fresh from the server so its full ~4 KB body does not need
# to be embedded (and escaped) inside this setup script.
# The stub contains all routine session-polling logic inline (no re-fetch each run).
:put "Fetching Onspot poller stub..."
/tool fetch url="{{ base_url }}/setup/poller-stub/{{ poll_key }}.rsc" mode=https dst-path=onspot-stub.rsc
:delay 1
:local stubSrc [/file get onspot-stub.rsc contents]
:do { /file remove onspot-stub.rsc } on-error={}

:do { /system script remove [find name="onspot-poller"] } on-error={}
:do {
    /system script add name=onspot-poller source=$stubSrc
} on-error={ :put "ERROR: Failed to create onspot-poller script"; :error "stub-add-failed" }
:put "Onspot poller stub installed"

# Install the slow updater script.
# Fetches the full poller.rsc from the server every 7 minutes and /imports it.
# Used for config/logic updates that are too large to fit in the stub (>4 KB).
:local updaterSrc (":do {\n" \
    . "    /tool fetch url=\"{{ base_url }}/setup/poller/{{ poll_key }}.rsc\" mode=https dst-path=onspot-full.rsc\n" \
    . "    /import file-name=onspot-full.rsc\n" \
    . "    :do { /file remove onspot-full.rsc } on-error={}\n" \
    . "} on-error={\n" \
    . "    :log error \"Onspot: Failed to fetch or import full poller\"\n" \
    . "}\n")

:do { /system script remove [find name="onspot-updater"] } on-error={}
:do {
    /system script add name=onspot-updater source=$updaterSrc
} on-error={ :put "ERROR: Failed to create onspot-updater script"; :error "updater-add-failed" }
:put "Onspot updater script installed"

# Scheduler 1 — fast poller: runs every 10 seconds, executes the inline stub.
:do { /system scheduler remove [find name="onspot-poller"] } on-error={}
/system scheduler add name=onspot-poller interval=10s on-event="/system script run onspot-poller"

# Scheduler 2 — slow updater: runs every 7 minutes, fetches+imports the full poller.rsc.
:do { /system scheduler remove [find name="onspot-updater"] } on-error={}
/system scheduler add name=onspot-updater interval=7m on-event="/system script run onspot-updater"

:put "Onspot setup complete! Connect a device to test."
