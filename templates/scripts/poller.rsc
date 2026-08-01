# Onspot Poller Script (raw)
# This file is the poller script body. The router installer imports it
# and converts it into a system script.

:local appUrl "{{ base_url }}"
:local pollKey "{{ poll_key }}"

:do {
    # Fetch pending sessions to a temp file (dst-path is more reliable than as-value on v6)
    :local fetchUrl ($appUrl . "/api/pending-sessions?format=lines&key=" . $pollKey)
    :log info ("Onspot: Fetching pending sessions from " . $fetchUrl)
    :do {
        /tool fetch url=$fetchUrl dst-path=onspot-pending.txt
    } on-error={
        :log error "Onspot: fetch pending-sessions failed (network or server unreachable)"
        :error "fetch-failed"
    }

    # Read the file contents
    :local raw [/file get onspot-pending.txt contents]
    :file remove onspot-pending.txt

    :if ([:len $raw] = 0) do={
        :log info "Onspot: No pending sessions"
        :return
    }

    :local rest $raw
    :while ([:len $rest] > 0) do={
        :local npos [:find $rest "\n"]
        :if ($npos = -1) do={ :set npos [:len $rest] }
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
        :log info ("Onspot: Activating user " . $user . " for " . $mac)
        :do {
            /ip hotspot user remove [find name=$user]
        } on-error={}
        :do {
            /ip hotspot user add name=$user mac-address=$mac limit-uptime=($dur . "m") comment="onspot-session"
            :set activated true
            :do { /ip hotspot host remove [find mac-address=$mac] } on-error={}
            :do { /ip hotspot active remove [find mac-address=$mac] } on-error={}
        } on-error={
            :log error ("Onspot: Failed to add hotspot user for " . $mac)
        }

        :if ($activated) do={
            :local postData ("{\"session_id\": " . $sid . "}")
            /tool fetch url=($appUrl . "/api/session-activated?key=" . $pollKey) http-method=post http-header-field="Content-Type: application/json" http-data=$postData keep-result=no
        } else={
            :log error ("Onspot: Skipping session activation for " . $mac . " because hotspot user creation failed")
        }
    }
} on-error={
    :log error "Onspot: Polling failed or no sessions found"
}
