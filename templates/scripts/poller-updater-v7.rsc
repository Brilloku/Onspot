# Onspot Poller Updater (RouterOS v7)
# Runs on a slow scheduler (every 5 min, NOT every 10s). Fetches the
# current poller.rsc from the server, compares its first line (version
# comment) against the currently-stored onspot-poller script, and only
# overwrites + logs if the version actually changed.

:local appUrl "{{ base_url }}"
:local pollKey "{{ poll_key }}"

:local newSource ""

# Try in-memory fetch first (RouterOS v7.4+), fall back to file-based fetch
:do {
    :local res [/tool fetch url=($appUrl . "/setup/poller-v7/" . $pollKey . ".rsc") mode=https as-value output=user]
    :set newSource ($res->"data")
} on-error={
    :do {
        /tool fetch url=($appUrl . "/setup/poller-v7/" . $pollKey . ".rsc") mode=https dst-path=onspot-poller-check.rsc
        :delay 1
        :local chk [/file find name="onspot-poller-check.rsc"]
        :if ([:len $chk] > 0) do={ :set newSource [/file get $chk contents] }
        :do { /file remove [find name="onspot-poller-check.rsc"] } on-error={}
    } on-error={}
}

:if ([:len $newSource] = 0) do={
    :log warning "Onspot: Poller update check returned empty response, skipping"
} else={
    :local existing [/system script find name="onspot-poller"]
    :if ([:len $existing] = 0) do={
        :log error "Onspot: onspot-poller script not found on router, cannot compare version"
    } else={
        :local currentSource [/system script get $existing source]

        :local newNl [:find $newSource "\n"]
        :local curNl [:find $currentSource "\n"]

        :local newVersion $newSource
        :if ([:typeof $newNl] != "nil") do={ :set newVersion [:pick $newSource 0 $newNl] }

        :local curVersion $currentSource
        :if ([:typeof $curNl] != "nil") do={ :set curVersion [:pick $currentSource 0 $curNl] }

        :if ($newVersion != $curVersion) do={
            /system script set $existing source=$newSource
            :log info ("Onspot: Poller updated -> " . $newVersion)
        } else={
            :log info "Onspot: Poller up to date, no changes"
        }
    }
}
