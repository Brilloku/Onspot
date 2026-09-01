# Onspot Poller v1.0.0 (RouterOS v7)
:local appUrl "{{ base_url }}"
:local pollKey "{{ poll_key }}"
:do {
    /tool fetch url=($appUrl . "/api/session-updates?key=" . $pollKey) mode=https dst-path=onspot-u.txt
    :local raw [/file get onspot-u.txt contents]
    :file remove onspot-u.txt
    :if ([:len $raw] = 0) do={ :log info "Onspot:noop" }
    :local r $raw
    :while ([:len $r] > 0) do={
        :local np [:find $r "\n"]
        :if ([:typeof $np] = "nil") do={ :set np [:len $r] }
        :local ln [:pick $r 0 $np]
        :set r [:pick $r ($np + 1) [:len $r]]
        :if ([:len $ln] = 0) do={ :continue }
        :local rt [:pick $ln 0 1]
        :local b [:pick $ln 2 [:len $ln]]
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
                } on-error={}
                :if ($ok and [:len $dk] > 0 and [:len $uk] > 0) do={
                    :local lip ""
                    :do {
                        :local ls [/ip dhcp-server lease find mac-address=$mac]
                        :if ([:len $ls] > 0) do={ :set lip [/ip dhcp-server lease get $ls address] }
                    } on-error={}
                    :if ([:len $lip] > 0) do={
                        :do { /queue simple remove [find target=($lip."/32")] } on-error={}
                        :do { /queue simple add name=("onspot-".$mac) target=($lip."/32") max-limit=($uk."k/".$dk."k") comment="onspot-session" } on-error={}
                    }
                }
                :if ($ok) do={
                    :do { /tool fetch url=($appUrl."/api/session-activated?key=".$pollKey) mode=https http-method=post http-data=("{\"session_id\": ".$sid."}") keep-result=no } on-error={ :log error ("Onspot:activated ".$mac) }
                }
            }
        }
        :if ($rt = "E") do={
            :if ([:len $b] > 0) do={
                :do { /ip hotspot user remove [find name=$b] } on-error={}
                :do { /ip hotspot ip-binding remove [find mac-address=$b] } on-error={}
                :do { /ip hotspot active remove [find mac-address=$b] } on-error={}
                :do { /ip hotspot host remove [find mac-address=$b] } on-error={}
                :do { /queue simple remove [find name=("onspot-".$b)] } on-error={}
                :do { /tool fetch url=($appUrl."/api/session-cleaned?key=".$pollKey."&mac=".$b) mode=https http-method=post keep-result=no } on-error={ :log error ("Onspot:cleaned ".$b) }
            }
        }
    }
} on-error={
    :log error "Onspot:poll-failed"
}
