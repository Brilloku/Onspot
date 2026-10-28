# Onspot Poller v3.0.0 (RouterOS v7)
:local appUrl "{{ base_url }}"
:local pollKey "{{ poll_key }}"
:local lockFile "onspot-lock.txt"
:local updFile "onspot-u.txt"

# Overlap guard — skip this run if a previous poll is still in progress.
:if ([:len [/file find name=$lockFile]] > 0) do={
    :log warning "Onspot:poll-skipped (already running)"
    :error "overlap"
}
/file add name=$lockFile contents="1"

:do {
    /tool fetch url=($appUrl . "/api/session-updates?key=" . $pollKey) mode=https dst-path=$updFile timeout=8
    :local raw ""
    :do { :set raw [/file get $updFile contents] } on-error={}
    :do { /file remove $updFile } on-error={}

    # Only process updates if response contains data (more than empty or single newline).
    :if ([:len $raw] > 1) do={
        :local actJson ""
        :local clrJson ""
        :local r $raw
        :while ([:len $r] > 0) do={
            :local np [:find $r "\n"]
            :if ([:typeof $np] = "nil") do={ :set np [:len $r] }
            :local ln [:pick $r 0 $np]
            :set r [:pick $r ($np + 1) [:len $r]]
            :if ([:len $ln] > 0) do={
                :local rt [:pick $ln 0 1]
                :local b [:pick $ln 2 [:len $ln]]

                # --- Activate pending session ---
                :if ($rt = "P") do={
                    :local sid ""; :local mac ""; :local usr ""; :local dur ""; :local dk ""; :local uk ""
                    :local fi 0; :local t $b
                    :while ([:len $t] > 0) do={
                        :local pp [:find $t "|"]
                        :local fv
                        :if ([:typeof $pp] = "nil") do={ :set fv $t; :set t "" } else={ :set fv [:pick $t 0 $pp]; :set t [:pick $t ($pp+1) [:len $t]] }
                        :if ($fi = 0) do={ :set sid $fv }
                        :if ($fi = 1) do={ :set mac $fv }
                        :if ($fi = 2) do={ :set usr $fv }
                        :if ($fi = 3) do={ :set dur $fv }
                        :if ($fi = 5) do={ :set dk $fv }
                        :if ($fi = 6) do={ :set uk $fv }
                        :set fi ($fi + 1)
                    }
                    :if ([:len $sid] > 0 and [:len $mac] > 0 and [:len $usr] > 0 and [:len $dur] > 0) do={
                        :local ok false
                        :do { /ip hotspot user remove [find name=$usr] } on-error={}
                        :do { /ip hotspot user add name=$usr mac-address=$mac limit-uptime=($dur."m") comment="onspot-session" } on-error={}
                        :do { /ip hotspot ip-binding remove [find mac-address=$mac] } on-error={}
                        :do {
                            /ip hotspot ip-binding add mac-address=$mac type=bypassed comment="onspot-session"
                            :set ok true
                            :do { /ip hotspot host remove [find mac-address=$mac] } on-error={}
                            :do { /ip hotspot active remove [find mac-address=$mac] } on-error={}
                        } on-error={ :log error ("Onspot:bind-fail " . $mac) }
                        :if ($ok and [:len $dk] > 0 and [:len $uk] > 0) do={
                            :local lip ""
                            :do {
                                :local ls [/ip dhcp-server lease find mac-address=$mac]
                                :if ([:len $ls] > 0) do={ :set lip [/ip dhcp-server lease get $ls address] }
                            } on-error={}
                            :if ([:len $lip] > 0) do={
                                :do { /queue simple remove [find target=($lip."/32")] } on-error={}
                                :do { /queue simple add name=("onspot-".$mac) target=($lip."/32") max-limit=($uk."k/".$dk."k") comment="onspot-session" } on-error={ :log warning ("Onspot:queue-fail " . $mac) }
                            }
                        }
                        :if ($ok) do={
                            :if ([:len $actJson] > 0) do={ :set actJson ($actJson . ",") }
                            :set actJson ($actJson . $sid)
                        } else={
                            :log error ("Onspot:act-fail " . $mac)
                        }
                    }
                }

                # --- Expire session ---
                # E|session_id|mac  (session_id allows precise cleanup confirmation; fallback to legacy E|mac)
                :if ($rt = "E") do={
                    :local eid ""; :local emac ""
                    :local ep [:find $b "|"]
                    :if ([:typeof $ep] = "nil") do={
                        :set emac $b
                    } else={
                        :set eid [:pick $b 0 $ep]
                        :set emac [:pick $b ($ep+1) [:len $b]]
                    }
                    :if ([:len $emac] > 0) do={
                        :do { /ip hotspot user remove [find name=$emac] } on-error={}
                        :do { /ip hotspot ip-binding remove [find mac-address=$emac] } on-error={}
                        :do { /ip hotspot active remove [find mac-address=$emac] } on-error={}
                        :do { /ip hotspot host remove [find mac-address=$emac] } on-error={}
                        :do { /queue simple remove [find name=("onspot-".$emac)] } on-error={}
                        :if ([:len $clrJson] > 0) do={ :set clrJson ($clrJson . ",") }
                        :set clrJson ($clrJson . "{\"mac\":\"" . $emac . "\"}")
                    }
                }
            }
        }

        # --- Batch confirmation — one HTTPS round-trip for all activations + cleanups ---
        :if ([:len $actJson] > 0 or [:len $clrJson] > 0) do={
            :local bdy ("{\"activated\":[" . $actJson . "],\"cleaned\":[" . $clrJson . "]}")
            :do {
                /tool fetch url=($appUrl . "/api/batch-confirm?key=" . $pollKey) mode=https http-method=post http-data=$bdy keep-result=no timeout=8
            } on-error={ :log error "Onspot:batch-confirm-fail" }
        }
    }
} on-error={
    :do { /file remove $updFile } on-error={}
    :log error "Onspot:poll-failed"
}

:do { /file remove $lockFile } on-error={}
