# Onspot Auto-Setup Script (RouterOS v7)
:put "Starting Onspot setup (v7)..."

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

/tool fetch url="{{ base_url }}/setup/login/{{ poll_key }}.html" mode=https dst-path=hotspot/login.html
:delay 1
:put "Login page installed"

# --- v7 poller install ---------------------------------------------------
# Unlike v6 (~4KB script-source limit, which forced a tiny stub that
# fetch+imports the full ~8KB poller EVERY scheduled run), v7 has no such
# limit. So here we fetch the full poller ONCE during setup and store it
# directly as a /system script. The 10s scheduler then just RUNS the
# already-stored script -- no network fetch on the fast path at all.
:put "Installing Onspot poller (stored directly, v7)..."

/tool fetch url="{{ base_url }}/setup/poller-v7/{{ poll_key }}.rsc" mode=https dst-path=onspot-poller-initial.rsc
:delay 1
:local pollerSource [/file get onspot-poller-initial.rsc contents]
:do { /file remove onspot-poller-initial.rsc } on-error={}

:if ([:len $pollerSource] = 0) do={
    :put "ERROR: Failed to fetch initial poller script content"
    :error "poller-fetch-failed"
}

:do { /system script remove [find name="onspot-poller"] } on-error={}
:do {
    /system script add name=onspot-poller source=$pollerSource policy=read,write,test,ftp,reboot,policy,password,sensitive,api
} on-error={ :put "ERROR: Failed to store onspot-poller script"; :error "poller-store-failed" }

:put "Onspot poller stored"

# --- v7 updater install ---------------------------------------------------
# Small standalone script, safe to store directly regardless of RouterOS
# version. Checks the server for a newer poller version on a slow interval
# and only overwrites the stored onspot-poller script if the version
# comment actually changed (see poller-updater-v7.rsc for full logic).
:put "Installing Onspot poller updater..."

:local updaterStub (
    ":local appUrl \"{{ base_url }}\"\n" \
    . ":local pollKey \"{{ poll_key }}\"\n" \
    . ":do {\n" \
    . "    /tool fetch url=(\$appUrl . \"/setup/poller-v7/\" . \$pollKey . \".rsc\") mode=https dst-path=onspot-poller-check.rsc\n" \
    . "    :local newSource [/file get onspot-poller-check.rsc contents]\n" \
    . "    :do { /file remove onspot-poller-check.rsc } on-error={}\n" \
    . "    :if ([:len \$newSource] = 0) do={\n" \
    . "        :log warning \"Onspot: Poller update check returned empty response, skipping\"\n" \
    . "    } else={\n" \
    . "        :local existing [/system script find name=\"onspot-poller\"]\n" \
    . "        :if ([:len \$existing] = 0) do={\n" \
    . "            :log error \"Onspot: onspot-poller script not found on router, cannot compare version\"\n" \
    . "        } else={\n" \
    . "            :local currentSource [/system script get \$existing source]\n" \
    . "            :local newNl [:find \$newSource \"\\n\"]\n" \
    . "            :local curNl [:find \$currentSource \"\\n\"]\n" \
    . "            :local newVersion \$newSource\n" \
    . "            :if ([:typeof \$newNl] != \"nil\") do={ :set newVersion [:pick \$newSource 0 \$newNl] }\n" \
    . "            :local curVersion \$currentSource\n" \
    . "            :if ([:typeof \$curNl] != \"nil\") do={ :set curVersion [:pick \$currentSource 0 \$curNl] }\n" \
    . "            :if (\$newVersion != \$curVersion) do={\n" \
    . "                /system script set \$existing source=\$newSource\n" \
    . "                :log info (\"Onspot: Poller updated -> \" . \$newVersion)\n" \
    . "            } else={\n" \
    . "                :log info \"Onspot: Poller up to date, no changes\"\n" \
    . "            }\n" \
    . "        }\n" \
    . "    }\n" \
    . "} on-error={\n" \
    . "    :log error \"Onspot: Poller update check failed (network, server, or certificate error)\"\n" \
    . "}\n"
)

:do { /system script remove [find name="onspot-poller-updater"] } on-error={}
:do {
    /system script add name=onspot-poller-updater source=$updaterStub
} on-error={ :put "ERROR: Failed to store onspot-poller-updater script"; :error "updater-store-failed" }

:put "Onspot poller updater stored"

# --- Schedulers ------------------------------------------------------------
# Fast path: run the already-stored poller every 10s. No network fetch here
# beyond what the poller itself does (session-updates / session-activated),
# which was already lightweight.
:do { /system scheduler remove [find name="onspot-poller"] } on-error={}
/system scheduler add name=onspot-poller interval=10s on-event="/system script run onspot-poller"

# Slow path: check for a poller version update every 5 minutes. Adjust the
# interval up (e.g. 10m) if you want even less background traffic.
:do { /system scheduler remove [find name="onspot-poller-updater"] } on-error={}
/system scheduler add name=onspot-poller-updater interval=5m on-event="/system script run onspot-poller-updater"

:put "Onspot setup complete (v7)! Connect a device to test."
