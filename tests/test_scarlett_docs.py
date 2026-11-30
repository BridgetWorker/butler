"""Guards that keep the fork's version, manifest and documentation honest."""
import json
import re
from pathlib import Path

from butler.settings import defaults

ROOT = Path(__file__).resolve().parents[1]
DOC = (ROOT / 'docs' / 'scarlett-build.md').read_text()


def test_version_bumped_consistently_and_requires_hermes_unchanged():
    manifest = (ROOT / 'plugin.yaml').read_text()
    assert re.search(r'^version: 0\.6\.0\+scarlett\.1$', manifest, re.M)
    assert "requires_hermes: '>=0.23.1'" in manifest
    assert 'version = "0.6.0+scarlett.1"' in (ROOT / 'pyproject.toml').read_text()
    assert json.loads((ROOT / 'dashboard' / 'manifest.json').read_text())['version'] == '0.6.0+scarlett.1'


def test_docs_cover_every_new_setting_host_key_and_admin_command():
    for key in ('wakeDelivery', 'addressAs', 'smsEnabled', 'smsAfterMinutes', 'maxSmsPerDay', 'callEscalationEnabled',
                'callAfterMinutes', 'callKinds', 'maxCallsPerDay', 'ownerRingEnabled', 'ownerPhone', 'maxRingsPerHour',
                'minRingGapSeconds', 'dailyLimit', 'minWakeGapMinutes', 'maxUnanswered'):
        assert key in defaults() and f'`{key}`' in DOC, key
    for key in ('owner', 'minimal_tools', 'sms_command', 'call_command', 'claude_bin', 'triage_model', 'writer_model', 'workdir'):
        assert key in DOC, key
    for command in ('paths', 'status', 'settings-get', 'settings-set', 'add-daily', 'list', 'done', 'snooze', 'delete',
                    'tick [--dry-run]', 'stop-calls', 'resume-calls', 'inbox-append'):
        assert command in DOC, command
    for contract in ('"message_id"', '"call_id"', 'sms_reply', 'call_outcome', 'inbox.offset', 'butler_owner_dm_only'):
        assert contract in DOC, contract


def test_docs_describe_round_two_rules():
    assert '| `callKinds` | `["non_negotiable"]` |' in DOC
    for phrase in ('100 s monotonic budget', 'At-most-once sends', "It wasn't about a check-in", 'last 10',
                   'Scarlett:', 'BUTLER_DATA_DIR', 'throwaway copy', '1 MiB', 'within 3 hours'):
        assert phrase in DOC, phrase


def test_docs_cover_duet_settings_host_keys_commands_and_cron():
    from butler.settings import DUET_KEYS
    for key in sorted(DUET_KEYS):
        assert key in defaults() and f'`{key}`' in DOC, key
    for phrase in ('list_changes', 'python -m butler.brief', 'python -m butler.sweep', 'butler_brief_cron.py',
                   'butler_sweep_cron.py', '*/15 6-10 * * *', '*/30 * * * *', '--no-wrap-response', 'himalaya_bin',
                   'read_project_ids', 'news:', 'Headlines', 'all-day', 'duet.sqlite3', 'curl/8.5.0', 'DTDs rejected'):
        assert phrase in DOC, phrase


def test_duet_docs_follow_the_dash_rule():
    section = DOC[DOC.index('## 7. Duet'):DOC.index('## 8. Known')]
    assert '—' not in section and '–' not in section
    stripped = '\n'.join(line for line in section.splitlines()
                         if not line.lstrip().startswith(('python -m', 'hermes', '--', '* `--', '|', '`--', '  `--', 'Use `--', 'Layout')))
    assert ' -- ' not in stripped


def test_plugin_manifest_declares_duet_host_config():
    manifest = (ROOT / 'plugin.yaml').read_text()
    assert re.search(r'^  duet:\n    type: dict', manifest, re.M)
