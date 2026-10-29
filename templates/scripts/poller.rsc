# Onspot Full Poller v3 — slow-path update script (runs every 7 minutes via onspot-updater scheduler)
# Responsibilities: heavy config/logic that does not fit the 4 KB stub, self-update hooks.
# Routine session polling (session-updates, session-activated, session-cleaned) is handled
# entirely by the onspot-poller stub running on the 10-second scheduler.
# Version: 3.0.0

:local appUrl "{{ base_url }}"
:local pollKey "{{ poll_key }}"
:local updFile "onspot-updates.txt"

# Self-heal onspot-poller stub if needed
:do {
    /tool fetch url=($appUrl . "/setup/poller-stub/" . $pollKey . ".rsc") mode=https dst-path=onspot-stub.rsc
    :local newStub [/file get onspot-stub.rsc contents]
    :do { /file remove onspot-stub.rsc } on-error={}
    :if ([:len $newStub] > 0) do={
        /system script set [find name="onspot-poller"] source=$newStub
    }
} on-error={}

# Ensure FastTrack is disabled so Simple Queues are enforced on RouterOS v6
:do {
    :local ft [/ip firewall filter find action=fasttrack-connection disabled=no]
    :if ([:len $ft] > 0) do={
        /ip firewall filter disable $ft
        :log info "Onspot: Disabled FastTrack for simple queue enforcement"
    }
} on-error={}

# Clean up any legacy lock file from older scripts
:do { /file remove "onspot-lock.txt" } on-error={}

:do {
    /tool fetch url=($appUrl . "/api/session-updates?key=" . $pollKey) mode=https dst-path=$updFile
    :local raw ""
    :do { :set raw [/file get $updFile contents] } on-error={}
    :do { /file remove $updFile } on-error={}

    # Only process updates if response contains data (more than empty/single newline)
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
                        :do { /ip hotspot user remove [find name=$user] } on-error={}
                        :do {
                            /ip hotspot user add name=$user mac-address=$mac limit-uptime=($dur . "m") comment="onspot-session"
                        } on-error={
                            :log error ("Onspot: Failed to add hotspot user record for " . $mac)
                        }

                        :local leaseIp ""
                        :do {
                            :local lease [/ip dhcp-server lease find mac-address=$mac]
                            :if ([:len $lease] > 0) do={
                                :set leaseIp [/ip dhcp-server lease get [:pick $lease 0] address]
                            }
                        } on-error={}
                        :if ([:len $leaseIp] = 0) do={
                            :do {
                                :local hh [/ip hotspot host find mac-address=$mac]
                                :if ([:len $hh] > 0) do={
                                    :set leaseIp [/ip hotspot host get [:pick $hh 0] address]
                                }
                            } on-error={}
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
                            :if ([:len $leaseIp] > 0) do={
                                :local target ($leaseIp . "/32")
                                :local maxLimit ($upKbps . "k/" . $downKbps . "k")
                                :do { /queue simple remove [find target=$target] } on-error={}
                                :do { /queue simple remove [find name=("onspot-" . $mac)] } on-error={}
                                :do {
                                    /queue simple add name=("onspot-" . $mac) target=$target max-limit=$maxLimit comment="onspot-session"
                                    :do { /queue simple move [find name=("onspot-" . $mac)] 0 } on-error={}
                                } on-error={
                                    :log error ("Onspot: Failed to add speed queue for " . $mac)
                                }
                            } else={
                                :log warning ("Onspot: No DHCP lease or host IP found for " . $mac . ", speed limit not applied")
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

        :if ($rowType = "E") do={
            # E|session_id|mac  — session_id may be empty for legacy rows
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

    # Batch confirmation — one request for all activations and cleanups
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

} on-error={
    :do { /file remove $updFile } on-error={}
    :log error "Onspot: Session-updates poll failed (network, server, or certificate error)"
}
