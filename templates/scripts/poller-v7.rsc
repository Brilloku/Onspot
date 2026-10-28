# Onspot Poller v3.1.0 (RouterOS v7)
:local appUrl "{{ base_url }}"
:local pollKey "{{ poll_key }}"
:local updFile "onspot-u.txt"

:local raw ""
:do {
    :local res [/tool fetch url=($appUrl . "/api/session-updates?key=" . $pollKey) mode=https as-value output=user]
    :set raw ($res->"data")
} on-error={
    :do {
        /tool fetch url=($appUrl . "/api/session-updates?key=" . $pollKey) mode=https dst-path=$updFile
        :delay 1
        :local uf [/file find name=$updFile]
        :if ([:len $uf] > 0) do={ :set raw [/file get $uf contents] }
        :do { /file remove $uf } on-error={}
    } on-error={}
}

# Only process updates if response contains data (more than empty or single newline).
:if ([:len $raw] > 1) do={
    :local toActivate ""
    :local toClear ""
    :local rest $raw
    :while ([:len $rest] > 0) do={
        :local npos [:find $rest "\n"]
        :if ([:typeof $npos] = "nil") do={ :set npos [:len $rest] }
        :local line [:pick $rest 0 $npos]
        :set rest [:pick $rest ($npos + 1) [:len $rest]]
        :if ([:len $line] = 0) do={ :continue }

        :local rowType [:pick $line 0 1]
        :local body [:pick $line 2 [:len $line]]

        # --- Activate pending session ---
        :if ($rowType = "P") do={
            # P|sid|mac|user|duration|plan|download_kbps|upload_kbps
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
                            :set dur $tail; :set tail ""
                        } else={
                            :set dur [:pick $tail 0 $p4]; :set tail [:pick $tail ($p4 + 1) [:len $tail]]
                        }
                        :local p5 [:find $tail "|"]
                        :local planName
                        :if ([:typeof $p5] = "nil") do={
                            :set planName $tail; :set tail ""
                        } else={
                            :set planName [:pick $tail 0 $p5]; :set tail [:pick $tail ($p5 + 1) [:len $tail]]
                        }
                        :local p6 [:find $tail "|"]
                        :local downKbps; :local upKbps
                        :if ([:typeof $p6] = "nil") do={
                            :set downKbps $tail; :set upKbps ""
                        } else={
                            :set downKbps [:pick $tail 0 $p6]; :set upKbps [:pick $tail ($p6 + 1) [:len $tail]]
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

                        :if ($activated and [:len $downKbps] > 0 and [:len $upKbps] > 0 and $downKbps != "None" and $upKbps != "None") do={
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
                            :if ([:len $toActivate] > 0) do={ :set toActivate ($toActivate . ",") }
                            :set toActivate ($toActivate . $sid)
                        } else={
                            :log error ("Onspot: Skipping session activation for " . $mac . " because ip-binding creation failed")
                        }
                    }
                }
            }
        }

        # --- Expire session ---
        :if ($rowType = "E") do={
            # E|session_id|mac
            :local ep [:find $body "|"]
            :local expMac
            :if ([:typeof $ep] = "nil") do={
                :set expMac $body
            } else={
                :set expMac [:pick $body ($ep+1) [:len $body]]
            }
            :if ([:len $expMac] > 0) do={
                :do { /ip hotspot user remove [find name=$expMac] } on-error={}
                :do { /ip hotspot ip-binding remove [find mac-address=$expMac] } on-error={}
                :do { /ip hotspot active remove [find mac-address=$expMac] } on-error={}
                :do { /ip hotspot host remove [find mac-address=$expMac] } on-error={}
                :do { /queue simple remove [find name=("onspot-" . $expMac)] } on-error={}
                :if ([:len $toClear] > 0) do={ :set toClear ($toClear . ",") }
                :set toClear ($toClear . $expMac)
            }
        }
    }

    # Batch confirmation — one HTTPS round-trip for all activations + cleanups
    :if ([:len $toActivate] > 0 or [:len $toClear] > 0) do={
        :local actJson "[]"
        :if ([:len $toActivate] > 0) do={
            :set actJson "["
            :local ids $toActivate; :local first true
            :while ([:len $ids] > 0) do={
                :local cp [:find $ids ","]
                :local id
                :if ([:typeof $cp] = "nil") do={ :set id $ids; :set ids "" } else={ :set id [:pick $ids 0 $cp]; :set ids [:pick $ids ($cp+1) [:len $ids]] }
                :if ($first) do={ :set first false } else={ :set actJson ($actJson . ",") }
                :set actJson ($actJson . $id)
            }
            :set actJson ($actJson . "]")
        }
        :local clrJson "[]"
        :if ([:len $toClear] > 0) do={
            :set clrJson "["
            :local macs $toClear; :local first true
            :while ([:len $macs] > 0) do={
                :local cp [:find $macs ","]
                :local mac
                :if ([:typeof $cp] = "nil") do={ :set mac $macs; :set macs "" } else={ :set mac [:pick $macs 0 $cp]; :set macs [:pick $macs ($cp+1) [:len $macs]] }
                :if ($first) do={ :set first false } else={ :set clrJson ($clrJson . ",") }
                :set clrJson ($clrJson . "{\"mac\":\"" . $mac . "\"}")
            }
            :set clrJson ($clrJson . "]")
        }
        :local batchBody ("{\"activated\":" . $actJson . ",\"cleaned\":" . $clrJson . "}")
        :do {
            /tool fetch url=($appUrl . "/api/batch-confirm?key=" . $pollKey) mode=https http-method=post http-data=$batchBody keep-result=no
        } on-error={ :log error "Onspot: Batch confirmation failed" }
    }
}
