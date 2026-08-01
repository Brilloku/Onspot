POLLER_VERSION = 'disabled'


def build_update_poller_script(poller_url: str, poller_name: str = 'poller', backup_name: str = 'poller-backup') -> str:
    """Return a no-op script indicating the poller updater is disabled on the server."""
    return ':log warning "Poller updater disabled by server configuration"\n'


def build_rollback_poller_script(poller_name: str = 'poller', backup_name: str = 'poller-backup') -> str:
    """Return a no-op rollback script."""
    return ':log warning "Poller rollback disabled by server configuration"\n'
