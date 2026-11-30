"""Admin CLI happy paths and validation. Host config is stubbed; nothing touches the real Hermes home."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from butler import admin, inbox, owner
from butler.phone import PhoneStore
from butler.settings import load
from butler.store import ResponsibilityStore

PHONE = '+14155550123'


@pytest.fixture(autouse=True)
def _no_host_config(monkeypatch):
    monkeypatch.setattr(owner, 'load_host_config', lambda *a, **k: {})


def run(tmp_path, *argv):
    return admin.main(['--data-dir', str(tmp_path), *argv])


def test_paths(tmp_path, capsys):
    assert run(tmp_path, 'paths') == 0
    out = json.loads(capsys.readouterr().out)
    assert out['data_dir'] == str(tmp_path) and out['inbox'].endswith('inbox.jsonl') and out['tick_log'].endswith('tick.log')


def test_settings_set_get_validates_and_masks_phone(tmp_path, capsys):
    assert run(tmp_path, 'settings-set', 'timezone', '"America/Chicago"') == 0
    assert run(tmp_path, 'settings-set', 'dailyLimit', '3') == 0
    assert run(tmp_path, 'settings-set', 'callKinds', '["commitment"]') == 0
    assert run(tmp_path, 'settings-set', 'ownerPhone', '"(415) 555-0123"') == 0
    saved = load(tmp_path)
    assert saved['timezone'] == 'America/Chicago' and saved['dailyLimit'] == 3
    assert saved['callKinds'] == ['commitment'] and saved['ownerPhone'] == PHONE
    capsys.readouterr()
    assert run(tmp_path, 'settings-get', 'ownerPhone') == 0
    shown = capsys.readouterr().out
    assert PHONE not in shown and shown.strip().endswith('0123"')
    assert run(tmp_path, 'settings-get') == 0
    everything = capsys.readouterr().out
    assert PHONE not in everything and '"dailyLimit": 3' in everything


@pytest.mark.parametrize('key, value', [
    ('dailyLimit', '5000'), ('wakeDelivery', '"smoke-signal"'), ('smsAfterMinutes', '1'), ('nope', '1'),
    ('tone', 'not-json'), ('ownerPhone', '"911"'), ('ownerPhone', '"abc"'), ('callKinds', '"commitment"'),
])
def test_settings_set_rejects_invalid_values(tmp_path, capsys, key, value):
    before = load(tmp_path)
    assert run(tmp_path, 'settings-set', key, value) == 2
    assert load(tmp_path) == before
    assert capsys.readouterr().err


def test_settings_get_unknown_key(tmp_path, capsys):
    assert run(tmp_path, 'settings-get', 'nope') == 2


def test_add_daily_list_done_snooze_delete(tmp_path, capsys):
    run(tmp_path, 'settings-set', 'timezone', '"America/Chicago"')
    assert run(tmp_path, 'add-daily', '--title', 'Take meds', '--time', '09:30', '--grace', '15') == 0
    store = ResponsibilityStore(tmp_path / 'responsibilities.sqlite3')
    (item,) = store.list()
    store.close()
    assert item['kind'] == 'non_negotiable' and item['metadata'] == {'daily_time': '09:30', 'grace_minutes': 15}
    assert item['timezone'] == 'America/Chicago' and item['status'] == 'active'
    from datetime import datetime, timezone
    assert item['due_at'] > datetime.now(timezone.utc)
    capsys.readouterr()
    assert run(tmp_path, 'list') == 0
    listing = capsys.readouterr().out
    assert 'Take meds' in listing and 'daily 09:30+15m' in listing
    assert run(tmp_path, 'snooze', item['id'], '--minutes', '30') == 0
    store = ResponsibilityStore(tmp_path / 'responsibilities.sqlite3')
    assert store.get(item['id'])['status'] == 'active'
    store.close()
    assert run(tmp_path, 'done', item['id']) == 0
    store = ResponsibilityStore(tmp_path / 'responsibilities.sqlite3')
    done = store.get(item['id'])
    store.close()
    assert done['status'] == 'completed' and done['completed_day']
    assert run(tmp_path, 'delete', item['id']) == 0
    assert run(tmp_path, 'delete', item['id']) == 1
    assert run(tmp_path, 'done', 'missing') == 1


def test_add_daily_validates_time_and_grace(tmp_path, capsys):
    assert run(tmp_path, 'add-daily', '--title', 'x', '--time', '25:00') == 2
    assert run(tmp_path, 'add-daily', '--title', 'x', '--time', '9:30') == 2
    assert run(tmp_path, 'add-daily', '--title', 'x', '--time', '09:30', '--grace', '-1') == 2
    assert run(tmp_path, 'snooze', 'id', '--minutes', '0') == 2


def test_add_daily_other_kind_and_done_for_plain_item(tmp_path):
    assert run(tmp_path, 'add-daily', '--title', 'Water plants', '--time', '07:00', '--kind', 'commitment') == 0
    store = ResponsibilityStore(tmp_path / 'responsibilities.sqlite3')
    (item,) = store.list()
    store.close()
    assert item['kind'] == 'commitment'
    assert run(tmp_path, 'done', item['id']) == 0


def test_stop_and_resume_calls(tmp_path, capsys):
    assert run(tmp_path, 'stop-calls') == 0
    assert PhoneStore(tmp_path).is_phone_stopped()
    assert run(tmp_path, 'resume-calls') == 0
    assert not PhoneStore(tmp_path).is_phone_stopped()


def test_inbox_append_writes_a_valid_line(tmp_path, capsys):
    assert run(tmp_path, 'inbox-append', '--type', 'sms_reply', '--from', PHONE, '--text', 'done', '--message-id', 'm9') == 0
    events, offset = inbox.read_new(tmp_path)
    assert len(events) == 1 and events[0]['text'] == 'done' and events[0]['message_id'] == 'm9' and events[0]['from'] == PHONE
    assert run(tmp_path, 'inbox-append', '--type', 'call_outcome', '--from', 'x', '--text', 'y') == 2


def test_status_shows_masked_phone_items_episodes_and_counters(tmp_path, capsys):
    run(tmp_path, 'settings-set', 'ownerPhone', f'"{PHONE}"')
    run(tmp_path, 'settings-set', 'timezone', '"UTC"')
    run(tmp_path, 'add-daily', '--title', 'Take meds', '--time', '09:30')
    capsys.readouterr()
    assert run(tmp_path, 'status') == 0
    out = capsys.readouterr().out
    assert PHONE not in out and '+1******0123' in out
    assert 'Take meds' in out and 'sms today: 0/4' in out and 'calls today: 0/3' in out and 'episodes today' in out
    assert 'phone_stopped: False' in out


def test_tick_dry_run_via_admin_makes_no_changes(tmp_path, capsys):
    assert run(tmp_path, 'tick', '--dry-run') == 0
    assert 'PLAN: nothing to do' in capsys.readouterr().out
    assert not (tmp_path / 'tick.log').exists()


def test_cron_wrapper_template_runs_tick_main(tmp_path):
    """The wrapper inserts the plugin dir on sys.path and calls butler.tick.main (nothing due: silent, exit 0)."""
    root = Path(__file__).resolve().parents[1]
    env = {k: v for k, v in os.environ.items() if k not in ('PYTHONPATH',)}
    env.update(BUTLER_PLUGIN_DIR=str(root), BUTLER_DATA_DIR=str(tmp_path / 'data'), HERMES_HOME=str(tmp_path / 'home'))
    proc = subprocess.run([sys.executable, str(root / 'scripts' / 'butler_tick_cron.py')], env=env,
                          capture_output=True, text=True, timeout=60, cwd=str(tmp_path))
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == ''


def test_paths_lists_duet_files(tmp_path, capsys):
    assert run(tmp_path, 'paths') == 0
    out = json.loads(capsys.readouterr().out)
    for key, name in (('duet_db', 'duet.sqlite3'), ('brief_lock', 'brief.lock'), ('sweep_lock', 'sweep.lock'),
                      ('brief_log', 'brief.log'), ('sweep_log', 'sweep.log')):
        assert out[key] == str(tmp_path / name)


@pytest.mark.parametrize('command', ['brief', 'sweep'])
def test_duet_dry_run_via_admin_makes_no_changes(tmp_path, capsys, command):
    assert run(tmp_path, command, '--dry-run') == 0
    out = capsys.readouterr().out
    assert out.startswith('PLAN:')
    assert not (tmp_path / 'duet.sqlite3').exists() and not (tmp_path / f'{command}.log').exists()


@pytest.mark.parametrize('command', ['brief', 'sweep'])
def test_duet_preview_and_dry_run_are_exclusive(tmp_path, command):
    with pytest.raises(SystemExit) as exc:
        run(tmp_path, command, '--dry-run', '--preview')
    assert exc.value.code == 2


@pytest.mark.parametrize('command', ['brief', 'sweep'])
def test_duet_busy_lock_reports_and_exits_zero(tmp_path, capsys, monkeypatch, command):
    monkeypatch.setattr(getattr(admin, f'{command}_module'), 'run_once', lambda *a, **k: None)
    assert run(tmp_path, command) == 0
    assert 'another' in capsys.readouterr().err


def test_duet_output_is_printed(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(admin.sweep_module, 'run_once', lambda *a, **k: 'Hello from sweep')
    assert run(tmp_path, 'sweep', '--preview') == 0
    assert capsys.readouterr().out == 'Hello from sweep\n'
