import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from routeros_scripts import build_rollback_poller_script, build_update_poller_script


def test_poller_template_installs_auto_updater_scheduler():
    with open(os.path.join(os.path.dirname(__file__), '..', 'templates', 'scripts', 'poller.rsc'), 'r', encoding='utf-8') as handle:
        template_contents = handle.read()

    assert 'onspot-poller-updater' in template_contents
    assert 'update-poller' in template_contents
    assert 'setup/update-poller.rsc' in template_contents


def test_update_poller_script_contains_version_check_and_backup_logic():
    script = build_update_poller_script('https://example.com/poller.rsc')

    assert 'Poller up to date' in script
    assert 'Poller updated to' in script
    assert 'poller-backup' in script
    assert 'tool fetch' in script
    assert 'currentSource' in script


def test_rollback_poller_script_restores_backup():
    script = build_rollback_poller_script()

    assert 'poller-backup' in script
    assert 'Poller rolled back from backup' in script
    assert 'system script run' in script


def test_poller_template_uses_dst_path_and_timeout():
    with open(os.path.join(os.path.dirname(__file__), '..', 'templates', 'scripts', 'poller.rsc'), 'r', encoding='utf-8') as handle:
        template_contents = handle.read()

    assert 'dst-path=onspot-pending.txt' in template_contents
    assert 'timeout=10' in template_contents
    assert 'as-value output=user' not in template_contents
