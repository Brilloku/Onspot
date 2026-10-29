:local appUrl "{{ base_url }}"
:local pollKey "{{ poll_key }}"
:local updFile "onspot-u.txt"
:do { /ip firewall filter disable [find action=fasttrack-connection] } on-error={}
:do {
/tool fetch url=($appUrl . "/api/session-updates?key=" . $pollKey) mode=https dst-path=$updFile
:local raw ""
:do { :set raw [/file get $updFile contents] } on-error={}
:do { /file remove $updFile } on-error={}
:if ([:len $raw] > 1) do={
:local aj ""
:local cj ""
:local r $raw
:while ([:len $r] > 0) do={
:local np [:find $r "\n"]
:if ([:typeof $np] = "nil") do={ :set np [:len $r] }
:local ln [:pick $r 0 $np]
:set r [:pick $r ($np + 1) [:len $r]]
:if ([:len $ln] > 0) do={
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
:local lip ""
:do {
:local ls [/ip dhcp-server lease find mac-address=$mac]
:if ([:len $ls] > 0) do={ :set lip [/ip dhcp-server lease get [:pick $ls 0] address] }
} on-error={}
:if ([:len $lip] = 0) do={
:do {
:local hs [/ip hotspot host find mac-address=$mac]
:if ([:len $hs] > 0) do={ :set lip [/ip hotspot host get [:pick $hs 0] address] }
} on-error={}
}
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
:if ([:len $lip] > 0) do={
:do { /queue simple remove [find target=($lip."/32")] } on-error={}
:do { /queue simple remove [find name=("onspot-".$mac)] } on-error={}
:do {
/queue simple add name=("onspot-".$mac) target=($lip."/32") max-limit=($uk."k/".$dk."k") comment="onspot-session"
:do { /queue simple move [find name=("onspot-".$mac)] 0 } on-error={}
} on-error={ :log warning ("Onspot:queue-fail " . $mac) }
}
}
:if ($ok) do={
:if ([:len $aj] > 0) do={ :set aj ($aj . ",") }
:set aj ($aj . $sid)
} else={
:log error ("Onspot:act-fail " . $mac)
}
}
}
:if ($rt = "E") do={
:local eid ""; :local emac ""
:local ep [:find $b "|"]
:if ([:typeof $ep] = "nil") do={ :set emac $b } else={
:set eid [:pick $b 0 $ep]
:set emac [:pick $b ($ep+1) [:len $b]]
}
:if ([:len $emac] > 0) do={
:do { /ip hotspot user remove [find name=$emac] } on-error={}
:do { /ip hotspot ip-binding remove [find mac-address=$emac] } on-error={}
:do { /ip hotspot active remove [find mac-address=$emac] } on-error={}
:do { /ip hotspot host remove [find mac-address=$emac] } on-error={}
:do { /queue simple remove [find name=("onspot-".$emac)] } on-error={}
:if ([:len $cj] > 0) do={ :set cj ($cj . ",") }
:set cj ($cj . "{\"mac\":\"" . $emac . "\"}")
}
}
}
}
:if ([:len $aj] > 0 or [:len $cj] > 0) do={
:local bdy ("{\"activated\":[" . $aj . "],\"cleaned\":[" . $cj . "]}")
:do {
/tool fetch url=($appUrl . "/api/batch-confirm?key=" . $pollKey) mode=https http-method=post http-data=$bdy keep-result=no
} on-error={ :log error "Onspot:batch-confirm-fail" }
}
}
} on-error={
:do { /file remove $updFile } on-error={}
:log error "Onspot:poll-failed"
}