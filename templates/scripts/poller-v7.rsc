# Onspot Poller v1.0.0 (RouterOS v7)
# This script is stored directly as a /system script source on the router
# (v7 has no ~4KB limit like v6, so no fetch-and-import-every-cycle needed).
# It runs on a 10s scheduler and is only replaced when onspot-poller-updater
# detects a version change (see poller-updater-v7.rsc).

:local appUrl "{{ base_url }}"
:local pollKey "{{ poll_key }}"

:do {
    # Single combined fetch covering both pending (P|) and expired (E|)
    # rows, instead of two separate HTTPS round-trips -- each fetch is a
    # fresh TLS handshake, which is expensive on router-class CPUs, so
    # cutting this to one request per cycle meaningfully reduces load.
    :local fetchUrl ($appUrl . "/api/session-updates?key=" . $pollKey)
    /tool fetch url=$fetchUrl mode=https dst-path=onspot-updates.txt

    :local raw [/file get onspot-updates.txt contents]
    :file remove onspot-updates.txt

    :if ([:len $raw] = 0) do={
        :log info "Onspot: No updates"
    } else={
        :local rest $raw
        :while ([:len $rest] > 0) do={
            :local npos [:find $rest "\n"]
            :if ([:typeof $npos] = "nil") do={ :set npos [:len $rest] }
            :local line [:pick $rest 0 $npos]
            :set rest [:pick $rest ($npos + 1) [:len $rest]]
            :if ([:len $line] = 0) do={ :continue }

            :local rowType [:pick $line 0 1]
            :local body [:pick $line 2 [:len $line]]

            :if ($rowType = "P") do={
                # id|mac|user|duration|plan|download_kbps|upload_kbps
                :local p1 [:find $body "|"]
                :if ([:typeof $p1] != "nil") do={
                    :local sid [:pick $body 0 $p1]
                    :local tail [:pick $body ($p1 + 1) [:len $body]]
                    :local p2 [:find $tail "|"]
                    :if ([:typeof $p2] != "nil") do={
                        :local mac [:pick $tail 0 $p2]
                        :set tail [:pick $tail ($p2 + 1) [:len $tail]]
                        :local p3 [:find $tail "|"]
                        :if ([:typeof $p3] != "nil") do={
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

                            :do { /ip hotspot user remove [find name=$user] } on-error={}
                            :do {
                                /ip hotspot user add name=$user mac-address=$mac limit-uptime=($dur . "m") comment="onspot-session"
                            } on-error={
                                :log error ("Onspot: Failed to add hotspot user record for " . $mac)
                            }

                            :do { /ip hotspot ip-binding remove [find mac-address=$mac] } on-error={}
                            :do {
                                /ip hotspot ip-binding add mac-address=$mac type=bypassed comment="onspot-session"
                                :set activated true
                                :do { /ip hotspot host remove [find mac-address=$mac] } on-error={}
                                :do { /ip hotspot active remove [find mac-address=$mac] } on-error={}
                            } on-error={
                                :log error ("Onspot: Failed to add ip-binding for " . $mac)
                            }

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
                                :do {
                                    # NOTE (v7 fix): manual http-header-field for Content-Type removed.
                                    # RouterOS /tool fetch auto-sets Content-Type when http-data is
                                    # present; specifying it manually caused a duplicate/malformed
                                    # header, which the server rejected with:
                                    #   "Invalid HTTP Header: 'CONTENT-TYPE'"
                                    # so session-activated calls were silently failing every cycle.
                                    /tool fetch url=($appUrl . "/api/session-activated?key=" . $pollKey) mode=https http-method=post http-data=$postData keep-result=no
                                } on-error={
                                    :log error ("Onspot: Failed to confirm activation for " . $mac)
                                }
                            } else={
                                :log error ("Onspot: Skipping session activation for " . $mac . " because ip-binding creation failed")
                            }
                        }
                    }
                }
            }

            :if ($rowType = "E") do={
                :local expMac $body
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
    }
} on-error={
    :log error "Onspot: Session-updates poll failed (network, server, or certificate error)"
}
