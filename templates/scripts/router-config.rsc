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

/tool fetch url="{{ base_url }}/setup/login/{{ poll_key }}.html" dst-path=hotspot/login.html
:delay 1
:put "Login page installed"

/tool fetch url="{{ base_url }}/setup/poller/{{ poll_key }}.rsc" dst-path=onspot-poller.rsc
:delay 1
/system script add name="onspot-poller-installer" source=[/file get onspot-poller.rsc contents]
/system script run onspot-poller-installer
/system script remove onspot-poller-installer

:put "Onspot setup complete! Connect a device to test."
