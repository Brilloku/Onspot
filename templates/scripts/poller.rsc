/system script remove [find name="poll-onspot"]
/system script add name="poll-onspot" policy=read,write,policy,test,password,sensitive source={
    :local appUrl "{{ base_url }}";
    :local pollKey "{{ poll_key }}";
    :do {
        :local response [/tool fetch url=($appUrl . "/api/next-session") http-method=get http-header-field="X-Poll-Key: $pollKey" output=user as-value];
        :local data ($response->"data");
        :if ($data != "none" && [:len $data] > 3) do={
            :local p1 [:find $data "|"];
            :local sid [:tonum [:pick $data 0 $p1]];
            :local rest1 [:pick $data ($p1 + 1) [:len $data]];
            :local p2 [:find $rest1 "|"];
            :local mac [:pick $rest1 0 $p2];
            :local rest2 [:pick $rest1 ($p2 + 1) [:len $rest1]];
            :local p3 [:find $rest2 "|"];
            :local user [:pick $rest2 0 $p3];
            :local rest3 [:pick $rest2 ($p3 + 1) [:len $rest2]];
            :local p4 [:find $rest3 "|"];
            :local durStr [:pick $rest3 0 $p4];
            :local dur [:tonum $durStr];
            :local rest4 [:pick $rest3 ($p4 + 1) [:len $rest3]];
            :local p5 [:find $rest4 "|"];
            :local downStr [:pick $rest4 0 $p5];
            :local upStr [:pick $rest4 ($p5 + 1) [:len $rest4]];
            :local down [:tonum $downStr];
            :local up [:tonum $upStr];
            :local rateLimit ($downStr . "k/" . $upStr . "k");
            :local limitUptime ($durStr . "m");
            :log info ("Onspot: id=" . $sid . " mac=" . $mac . " dur=" . $durStr . " rate=" . $rateLimit);
            :if ($mac != "" && $dur != 0) do={
                :do { /ip hotspot user remove [find mac-address=$mac] } on-error={}
                :do { /ip hotspot ip-binding remove [find mac-address=$mac] } on-error={}
                :do {
                    # Defensive: ensure a usable hotspot profile exists.
                    # Prefer 'default' (built-in), fall back to 'onspot' (custom),
                    # create one if neither exists. Without this, /ip hotspot user
                    # add would silently fail and users would never get internet.
                    :local profileName ""
                    :if ([:len [/ip hotspot profile find name="default"]] > 0) do={
                        :set profileName "default"
                    } else={
                        :if ([:len [/ip hotspot profile find name="onspot"]] > 0) do={
                            :set profileName "onspot"
                        } else={
                            /ip hotspot profile add name=onspot dns-name="hotspot.onspot" login-by=mac,cookie,http-chap,http-pap mac-auth-mode=mac-as-username mac-auth-password="" hotspot-address=192.168.88.1
                            :set profileName "onspot"
                            :log warning "Onspot: Recreated missing hotspot profile"
                        }
                    }
                    :local addCmd ("/ip hotspot user add name=" . $mac . " mac-address=" . $mac . " limit-uptime=" . $limitUptime . " rate-limit=" . $rateLimit . " profile=" . $profileName . " comment=onspot-session");
                    :execute $addCmd;
                    :local isTd [:find $user "os_td_"];
                    :if ($isTd = 0) do={
                        /ip hotspot ip-binding add mac-address=$mac type=bypassed comment="onspot-trusted";
                        :log info ("Onspot: Trusted device bypassed " . $mac);
                    } else={
                        :log info ("Onspot: User added " . $mac);
                    }
                    /ip hotspot host remove [find mac-address=$mac]
                } on-error={ :log error ("Onspot: Failed to process " . $mac) }
                :local postData ("{\"session_id\":" . $sid . "}");
                /tool fetch url=($appUrl . "/api/session-activated") http-method=post http-header-field="X-Poll-Key: $pollKey" http-data=$postData keep-result=no
            } else={ :log error ("Onspot: Bad data mac=" . $mac . " dur=" . $durStr) }
        }
    } on-error={ :log error "Onspot: Polling error" }
}
/system scheduler remove [find name="onspot-poller"]
/system scheduler add name="onspot-poller" interval=10s on-event="poll-onspot" policy=read,write,policy,test,password,sensitive
:put "Poller installed and scheduled"
