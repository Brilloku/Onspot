# Onspot Poller Installer
# This script creates the onspot-poller system script and scheduler on the router.

/system script remove [find name="onspot-poller"] on-error={}
/system scheduler remove [find name="onspot-poller"] on-error={}

:local source "
:local appUrl \"{{ base_url }}\"
:local pollKey \"{{ poll_key }}\"

:do {
    :local response [/tool fetch url=($appUrl . \"/api/pending-sessions\") http-header-field=\"X-Poll-Key: $pollKey\" as-value output=user]
    :if ($response->\"status\" = \"finished\") do={
        :local jsonData ($response->\"data\")
        :local sessions [:deserialize $jsonData]
        :foreach s in=$sessions do={
            :local sid ($s->\"id\")
            :local mac ($s->\"mac_address\")
            :local user ($s->\"mikrotik_username\")
            :local dur ($s->\"duration_minutes\")
            :local activated false
            :log info (\"Onspot: Activating user $user for $mac\")
            :do {
                /ip hotspot user add name=$user mac-address=$mac limit-uptime=($dur . \"m\") comment=\"onspot-session\"
                :set activated true
            } on-error={
                :log error (\"Onspot: Failed to add hotspot user for \" . $mac)
            }
            :if ($activated) do={
                :local postData (\"{\\\"session_id\\\": \" . $sid . \"}\")
                /tool fetch url=($appUrl . \"/api/session-activated\") http-method=post http-header-field=\"X-Poll-Key: $pollKey,Content-Type: application/json\" http-data=$postData keep-result=no
            } else={
                :log error (\"Onspot: Skipping session activation for \" . $mac . \" because hotspot user creation failed\")
            }
        }
    }
} on-error={
    :log error \"Onspot: Polling failed or no sessions found\"
}
"

/system script add name="onspot-poller" source=$source
/system scheduler add name="onspot-poller" interval=10s on-event="/system script run onspot-poller"
:put "Onspot poller script and scheduler installed"
