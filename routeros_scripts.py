POLLER_VERSION = '1.0.0'


def build_update_poller_script(poller_url: str, poller_name: str = 'poller', backup_name: str = 'poller-backup') -> str:
    return '''\
:local pollerName "{poller_name}"
:local backupName "{backup_name}"
:local pollerUrl "{poller_url}"
:local fetchedContent ""
:local currentSource ""
:local fetchedVersion ""
:local fetchedLine ""
:local newlinePos 0

:do {{
    :local response [/tool fetch url=$pollerUrl output=user as-value]
    :set fetchedContent ($response->"data")
    :if ([:len $fetchedContent] = 0) do={{ :log warning "Poller update skipped: empty response"; :return }}

    :set newlinePos [:find $fetchedContent "\\n"]
    :if ($newlinePos > 0) do={{
        :set fetchedLine [:pick $fetchedContent 0 $newlinePos]
    }} else={{
        :set fetchedLine $fetchedContent
    }}

    :if ([:len $fetchedLine] > 2 && [:pick $fetchedLine 0 2] = "# ") do={{
        :set fetchedVersion [:pick $fetchedLine 2 [:len $fetchedLine]]
    }}

    :if ([:len [/system script find name=$pollerName]] > 0) do={{
        :set currentSource [/system script get [find name=$pollerName] source]
    }}

    :if ($currentSource != $fetchedContent) do={{
        /system script remove [find name=$backupName]
        /system script add name=$backupName source=$currentSource
        /system script remove [find name=$pollerName]
        /system script add name=$pollerName policy=read,write,policy,test,password,sensitive source=$fetchedContent
        /system script run [find name=$pollerName]
        :if ([:len $fetchedVersion] > 0) do={{
            :log info ("Poller updated to " . $fetchedVersion)
        }} else={{
            :log info "Poller updated"
        }}
    }} else={{
        :log info "Poller up to date"
    }}
}} on-error={{ :log warning "Poller update skipped: fetch failed" }}'''.format(
        poller_name=poller_name,
        backup_name=backup_name,
        poller_url=poller_url,
    )


def build_rollback_poller_script(poller_name: str = 'poller', backup_name: str = 'poller-backup') -> str:
    return '''\
:local pollerName "{poller_name}"
:local backupName "{backup_name}"

:if ([:len [/system script find name=$backupName]] > 0) do={{
    :local backupSource [/system script get [find name=$backupName] source]
    /system script remove [find name=$pollerName]
    /system script add name=$pollerName policy=read,write,policy,test,password,sensitive source=$backupSource
    /system script run [find name=$pollerName]
    :log info "Poller rolled back from backup"
}} else={{
    :log warning "No poller backup found"
}}'''.format(
        poller_name=poller_name,
        backup_name=backup_name,
    )
