# Onspot Poller Script (raw)
# This file is the poller script body. The router installer imports it
# and converts it into a system script.

:local appUrl "{{ base_url }}"
:local pollKey "{{ poll_key }}"

# --- Phase 1: activate pending (paid) sessions ---
:do {
    # Fetch pending sessions to a temp file (dst-path is more reliable than as-value on v6)
    :local fetchUrl ($appUrl . "/api/pending-sessions?format=lines&key=" . $pollKey)
    :log info ("Onspot: Fetching pending sessions from " . $fetchUrl)
    /tool fetch url=$fetchUrl mode=https dst-path=onspot-pending.txt

    # Read the file contents
    :local raw [/file get onspot-pending.txt contents]
    :file remove onspot-pending.txt

    :if ([:len $raw] = 0) do={
        :log info "Onspot: No pending sessions"
    } else={
    :local rest $raw
    :while ([:len $rest] > 0) do={
        :local npos [:find $rest "\n"]
        :if ([:typeof $npos] = "nil") do={ :set npos [:len $rest] }
        :local line [:pick $rest 0 $npos]
        :set rest [:pick $rest ($npos + 1) [:len $rest]]
        :if ([:len $line] = 0) do={ :continue }

        # parse id|mac|user|duration|plan
        :local p1 [:find $line "|"]
        :if ([:typeof $p1] = "nil") do={ :continue }
        :local sid [:pick $line 0 $p1]
        :local tail [:pick $line ($p1 + 1) [:len $line]]
        :local p2 [:find $tail "|"]
        :if ([:typeof $p2] = "nil") do={ :continue }
        :local mac [:pick $tail 0 $p2]
        :set tail [:pick $tail ($p2 + 1) [:len $tail]]
        :local p3 [:find $tail "|"]
        :if ([:typeof $p3] = "nil") do={ :continue }
        :local user [:pick $tail 0 $p3]
        :set tail [:pick $tail ($p3 + 1) [:len $tail]]
        :local p4 [:find $tail "|"]
        :local dur
        :if ([:typeof $p4] = "nil") do={
            :set dur $tail
            :set tail ""
        } else={
            :set dur [:pick $tail 0 $p4]
            :set tail [:pick $tail ($p4 + 1) [:len $tail]]
        }
        # remaining tail is: plan|download_kbps|upload_kbps
        :local p5 [:find $tail "|"]
        :local planName
        :if ([:typeof $p5] = "nil") do={
            :set planName $tail
            :set tail ""
        } else={
            :set planName [:pick $tail 0 $p5]
            :set tail [:pick $tail ($p5 + 1) [:len $tail]]
        }
        :local p6 [:find $tail "|"]
        :local downKbps
        :local upKbps
        :if ([:typeof $p6] = "nil") do={
            :set downKbps $tail
            :set upKbps ""
        } else={
            :set downKbps [:pick $tail 0 $p6]
            :set upKbps [:pick $tail ($p6 + 1) [:len $tail]]
        }

        :local activated false
        :log info ("Onspot: Activating user " . $user . " for " . $mac)

        # Keep a hotspot-user record for accounting/reporting (with expiry),
        # but this alone does NOT authenticate the device.
        :do { /ip hotspot user remove [find name=$user] } on-error={}
        :do {
            /ip hotspot user add name=$user mac-address=$mac limit-uptime=($dur . "m") comment="onspot-session"
        } on-error={
            :log error ("Onspot: Failed to add hotspot user record for " . $mac)
        }

        # This is what actually grants access: an ip-binding bypass, same
        # mechanism used for trusted devices. Without this the device stays
        # stuck in Hosts even though a matching hotspot user exists.
        :do { /ip hotspot ip-binding remove [find mac-address=$mac] } on-error={}
        :do {
            /ip hotspot ip-binding add mac-address=$mac type=bypassed comment="onspot-session"
            :set activated true
            :do { /ip hotspot host remove [find mac-address=$mac] } on-error={}
            :do { /ip hotspot active remove [find mac-address=$mac] } on-error={}
        } on-error={
            :log error ("Onspot: Failed to add ip-binding for " . $mac)
        }

        # Enforce per-plan speed with a simple queue. This is required because
        # ip-binding type=bypassed skips hotspot's own queueing entirely, so
        # rate-limit set on the hotspot user/profile is never applied.
        :if ($activated and [:len $downKbps] > 0 and [:len $upKbps] > 0) do={
            :local leaseIp ""
            :do {
                :local lease [/ip dhcp-server lease find mac-address=$mac]
                :if ([:len $lease] > 0) do={
                    :set leaseIp [/ip dhcp-server lease get $lease address]
                }
            } on-error={}

            :if ([:len $leaseIp] > 0) do={
                :local target ($leaseIp . "/32")
                # max-limit format is upload/download (client's perspective)
                :local maxLimit ($upKbps . "k/" . $downKbps . "k")
                :do { /queue simple remove [find target=$target] } on-error={}
                :do {
                    /queue simple add name=("onspot-" . $mac) target=$target max-limit=$maxLimit comment="onspot-session"
                } on-error={
                    :log error ("Onspot: Failed to add speed queue for " . $mac)
                }
            } else={
                :log warning ("Onspot: No DHCP lease found for " . $mac . ", speed limit not applied")
            }
        }

        :if ($activated) do={
            :local postData ("{\"session_id\": " . $sid . "}")
            /tool fetch url=($appUrl . "/api/session-activated?key=" . $pollKey) mode=https http-method=post http-header-field="Content-Type: application/json" http-data=$postData keep-result=no
        } else={
            :log error ("Onspot: Skipping session activation for " . $mac . " because ip-binding creation failed")
        }
    }
    }
} on-error={
    :log error "Onspot: Pending-session activation failed (network, server, or certificate error)"
}

# --- Phase 2: remove expired sessions ---
# Runs independently of Phase 1 above -- a failure activating new sessions
# must never prevent already-expired sessions from being cleaned up.
:do {
    :local fetchExpUrl ($appUrl . "/api/expired-sessions?format=lines&key=" . $pollKey)
    /tool fetch url=$fetchExpUrl mode=https dst-path=onspot-expired.txt

    :local rawExp [/file get onspot-expired.txt contents]
    :file remove onspot-expired.txt

    :if ([:len $rawExp] = 0) do={
        :log info "Onspot: No expired sessions"
    } else={
        :local restExp $rawExp
        :while ([:len $restExp] > 0) do={
            :local npos [:find $restExp "\n"]
            :if ([:typeof $npos] = "nil") do={ :set npos [:len $restExp] }
            :local expMac [:pick $restExp 0 $npos]
            :set restExp [:pick $restExp ($npos + 1) [:len $restExp]]
            :if ([:len $expMac] > 0) do={
                :log info ("Onspot: Removing expired session for " . $expMac)
                :do { /ip hotspot user remove [find name=$expMac] } on-error={}
                :do { /ip hotspot ip-binding remove [find mac-address=$expMac] } on-error={}
                :do { /ip hotspot active remove [find mac-address=$expMac] } on-error={}
                :do { /ip hotspot host remove [find mac-address=$expMac] } on-error={}
                :do { /queue simple remove [find name=("onspot-" . $expMac)] } on-error={}
                :do {
                    /tool fetch url=($appUrl . "/api/session-cleaned?key=" . $pollKey . "&mac=" . $expMac) mode=https http-method=post keep-result=no
                } on-error={
                    :log error ("Onspot: Failed to confirm cleanup for " . $expMac)
                }
            }
        }
    }
} on-error={
    :log error "Onspot: Expired-session cleanup failed (network, server, or certificate error)"
}
