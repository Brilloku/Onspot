# Onspot Poller Installer
# This script creates the onspot-poller system script and scheduler on the router.

/system script remove [find name="onspot-poller"] on-error={}
/system scheduler remove [find name="onspot-poller"] on-error={}

:local source "
:local appUrl \"{{ base_url }}\"
:local pollKey \"{{ poll_key }}\"

:do {
    # Fetch a simple line-oriented payload (one session per line) for RouterOS v6 compatibility
    :local response [/tool fetch url=($appUrl . \"/api/pending-sessions?format=lines\") http-header-field=\"X-Poll-Key: $pollKey\" as-value output=user]
    :if ($response->\"status\" = \"finished\") do={
        :local raw ($response->\"data\")
        :if ([:len $raw] = 0) do={
            :error "no-data"
        }
        :local rest $raw
        :while ([:len $rest] > 0) do={
            :local npos [:find $rest "\n"]
            :if ($npos = -1) do={ :set $npos [:len $rest] }
            :local line [:pick $rest 0 $npos]
            :set rest [:pick $rest ($npos + 1) [:len $rest]]
            :if ([:len $line] = 0) do={ :continue }

            # parse id|mac|user|duration|plan
            :local p1 [:find $line "|"]
            :if ($p1 = -1) do={ :continue }
            :local sid [:pick $line 0 $p1]
            :local tail [:pick $line ($p1 + 1) [:len $line]]
            :local p2 [:find $tail "|"]
            :if ($p2 = -1) do={ :continue }
            :local mac [:pick $tail 0 $p2]
            :set tail [:pick $tail ($p2 + 1) [:len $tail]]
            :local p3 [:find $tail "|"]
            :if ($p3 = -1) do={ :continue }
            :local user [:pick $tail 0 $p3]
            :set tail [:pick $tail ($p3 + 1) [:len $tail]]
            :local p4 [:find $tail "|"]
            :local dur
            :if ($p4 = -1) do={
                :set dur $tail
                :set tail ""
            } else={
                :set dur [:pick $tail 0 $p4]
                :set tail [:pick $tail ($p4 + 1) [:len $tail]]
            }

            :local activated false
            :log info (\"Onspot: Activating user \" . $user . \" for \" . $mac)
            :do {
                /ip hotspot user add name=$user mac-address=$mac limit-uptime=($dur . \"m\") comment=\"onspot-session\"
                :set activated true
            } on-error={
                :log error (\"Onspot: Failed to add hotspot user for \" . $mac)
            }

            :if ($activated) do={
                :local postData (\"{\\\"session_id\\\": \" . $sid . \"}\")
                /tool fetch url=($appUrl . \"/api/session-activated\") http-method=post http-header-field=("X-Poll-Key: " . $pollKey) http-header-field=\"Content-Type: application/json\" http-data=$postData keep-result=no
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
