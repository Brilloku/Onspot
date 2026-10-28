# Onspot Poller Updater (RouterOS v7)
# Runs on a slow scheduler (every 5-10 min, NOT every 10s). Fetches the
# current poller.rsc from the server, compares its first line (version
# comment, e.g. "# Onspot Poller v1.0.0 (RouterOS v7)") against the
# currently-stored onspot-poller script, and only overwrites + logs if
# the version actually changed. This replaces the v6 pattern of
# fetch+import on every single 10s cycle.

:local appUrl "{{ base_url }}"
:local pollKey "{{ poll_key }}"

:do {
    /tool fetch url=($appUrl . "/setup/poller-v7/" . $pollKey . ".rsc") mode=https dst-path=onspot-poller-check.rsc timeout=15
    :local newSource [/file get onspot-poller-check.rsc contents]
    :do { /file remove onspot-poller-check.rsc } on-error={}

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
} on-error={
    :do { /file remove onspot-poller-check.rsc } on-error={}
    :log error "Onspot: Poller update check failed (network, server, or certificate error)"
}
