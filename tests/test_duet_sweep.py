"""Check-in sweep: slots, waits, triage and calibration, daily limit, fail-soft, dry run, preview, locks."""
import hashlib
import os
import subprocess
import sys
from datetime import timedelta

import pytest

from butler import sweep as sweep_module
from butler.duet import composer as K, obs as O
from butler.duet.sandbox import acquire_lock
from butler.store import ResponsibilityStore
from tests.duet_helpers import DuetEnv, envelope, http_error, utc

S0700 = utc(13, 0)     # 07:00 America/Chicago on 2026-11-30 (CST)
S0900 = utc(15, 0)


@pytest.fixture
def env(tmp_path):
    e = DuetEnv(tmp_path, briefEnabled=False)
    e.mail.add('one', 'INBOX', envelope(1, subject='Lunch plans', name='Jane Doe'))
    return e


def rows(env):
    store = env.store()
    try:
        return store.db.execute('SELECT slot, outcome, messages FROM job_runs WHERE job=? ORDER BY slot', ('sweep',)).fetchall()
    finally:
        store.close()


def statuses(env):
    store = env.store()
    try:
        return {o.meta['uid']: o.status for o in store.list_observations(source='mail')}
    finally:
        store.close()


# ---- acceptance 2: nothing new ---------------------------------------------------------------------

def test_nothing_new_makes_zero_composer_calls_and_prints_nothing(tmp_path):
    e = DuetEnv(tmp_path, briefEnabled=False)
    assert e.sweep(S0700) == ''
    assert e.composer.calls == []
    assert [tuple(r) for r in rows(e)] == [('2026-11-30T07:00', 'silent', 0)]
    assert e.sweep(S0700 + timedelta(minutes=30)) == '' and e.composer.calls == []  # same slot: already ran


def test_only_already_handled_observations_also_stay_silent(env):
    assert env.sweep(S0700) != ''
    env.composer.calls.clear()
    assert env.sweep(S0900) == '' and env.composer.calls == []
    assert [r['outcome'] for r in rows(env)] == ['delivered', 'silent']


# ---- acceptance 3: slots -----------------------------------------------------------------------------

def test_each_slot_runs_once_and_not_outside_slots(env):
    assert env.sweep(utc(12, 59)) == '' and rows(env) == []        # 06:59, before the first slot
    assert 'item m1' in env.sweep(S0700)
    env.mail.add('one', 'INBOX', envelope(2, subject='Second'))
    assert env.sweep(utc(13, 30)) == '' and len(rows(env)) == 1    # same slot, already ran
    assert env.sweep(utc(14, 0)) == ''                              # 08:00 is not a slot
    assert 'item m1' in env.sweep(S0900)
    assert [r['slot'] for r in rows(env)] == ['2026-11-30T07:00', '2026-11-30T09:00']


@pytest.mark.parametrize('day, month, year, hour_utc', [(1, 11, 2026, 13), (14, 3, 2027, 12)])
def test_slots_on_dst_days_end_to_end(tmp_path, day, month, year, hour_utc):
    e = DuetEnv(tmp_path, briefEnabled=False)
    date = f'{year}-{month:02d}-{day:02d} 05:00+00:00'
    e.mail.add('one', 'INBOX', envelope(1, date=date))
    assert e.sweep(utc(hour_utc - 1, 59, day, month, year)) == ''      # 06:59 local
    assert e.sweep(utc(hour_utc, 0, day, month, year)) != ''           # 07:00 local
    slots = [r['slot'] for r in rows(e)]
    assert slots == [f'{year}-{month:02d}-{day:02d}T07:00']


def test_pause_and_quiet_hours_block_slot_then_retry_inside_grace(tmp_path):
    paused = DuetEnv(tmp_path / 'p', briefEnabled=False, paused=True)
    paused.mail.add('one', 'INBOX', envelope(1))
    assert paused.sweep(S0700) == '' and rows(paused) == [] and paused.composer.calls == []
    quiet = DuetEnv(tmp_path / 'q', briefEnabled=False, quietEnabled=True, quietStart='06:00', quietEnd='07:30')
    quiet.mail.add('one', 'INBOX', envelope(1))
    assert quiet.sweep(S0700) == '' and rows(quiet) == [] and quiet.mail.calls == []
    assert 'item m1' in quiet.sweep(utc(13, 31))   # quiet ended, still inside the slot's 60 minute grace
    off = DuetEnv(tmp_path / 'n', briefEnabled=False, notificationsEnabled=False)
    assert off.sweep(S0700) == '' and off.mail.calls == []
    disabled = DuetEnv(tmp_path / 'd', sweepEnabled=False, briefEnabled=False)
    assert disabled.sweep(S0700) == '' and disabled.mail.calls == []


def test_custom_interval_and_window(tmp_path):
    e = DuetEnv(tmp_path, briefEnabled=False, sweepIntervalMinutes=180, sweepWindowStart='08:00', sweepWindowEnd='20:00')
    e.mail.add('one', 'INBOX', envelope(1))
    assert e.sweep(S0900) == '' and rows(e) == []              # 09:00 is not a slot with 180 minutes from 08:00
    assert e.sweep(utc(14, 5)) != ''                            # 08:05
    assert [r['slot'] for r in rows(e)] == ['2026-11-30T08:00']


# ---- acceptance 12: brief pending ----------------------------------------------------------------------

def test_sweep_waits_while_brief_pending_in_catchup_window(tmp_path):
    e = DuetEnv(tmp_path)  # brief enabled, 06:30 to 11:00
    e.mail.add('one', 'INBOX', envelope(1))
    assert e.sweep(S0700) == '' and rows(e) == [] and e.composer.calls == [] and e.mail.calls == []
    assert e.brief(utc(13, 5)) != ''
    e.mail.add('one', 'INBOX', envelope(2, subject='After the brief'))
    assert 'item m' in e.sweep(utc(13, 10))
    assert [r['slot'] for r in rows(e)] == ['2026-11-30T07:00']


def test_sweep_resumes_after_catchup_window_even_if_brief_never_delivered(tmp_path):
    e = DuetEnv(tmp_path)
    e.mail.add('one', 'INBOX', envelope(1))
    assert e.sweep(utc(17, 0)) != ''   # 11:00 local, a slot, brief window closed


# ---- other waits ----------------------------------------------------------------------------------------

def test_tick_checkin_in_last_ten_minutes_defers_within_the_slot(env):
    store = ResponsibilityStore(env.dir / 'responsibilities.sqlite3')
    store.record_escalation_event(None, 'discord', S0700 - timedelta(minutes=5), ok=True)
    store.close()
    assert env.sweep(S0700) == '' and rows(env) == [] and env.composer.calls == []
    assert env.sweep(S0700 + timedelta(minutes=6)) != ''


def test_offline_defers_without_state(env):
    env.online = False
    assert env.sweep(S0700) == '' and rows(env) == [] and env.composer.calls == [] and env.mail.calls == []
    env.online = True
    assert env.sweep(S0700 + timedelta(minutes=30)) != ''


def test_daily_limit_waits_without_any_model_call(tmp_path):
    e = DuetEnv(tmp_path, briefEnabled=False, sweepDailyLimit=1)
    e.mail.add('one', 'INBOX', envelope(1))
    assert e.sweep(S0700) != ''
    e.mail.add('one', 'INBOX', envelope(2, subject='Later'))
    e.composer.calls.clear()
    e.mail.calls.clear()
    assert e.sweep(S0900) == '' and e.composer.calls == [] and e.mail.calls == []
    assert [r['slot'] for r in rows(e)] == ['2026-11-30T07:00']
    assert e.sweep(utc(13, 0, day=1, month=12)) != ''   # a new local day


def test_daily_limit_zero_never_sends(tmp_path):
    e = DuetEnv(tmp_path, briefEnabled=False, sweepDailyLimit=0)
    e.mail.add('one', 'INBOX', envelope(1))
    assert e.sweep(S0700) == '' and e.composer.calls == []


# ---- triage and calibration ------------------------------------------------------------------------------

def test_triage_decisions_set_statuses_and_only_now_items_are_written(tmp_path):
    e = DuetEnv(tmp_path, briefEnabled=False)
    e.mail.add('one', 'INBOX', envelope(1, subject='A'), envelope(2, subject='B'), envelope(3, subject='C'))
    e.composer.decisions = {'m1': {'decision': 'now', 'needs_reply': True}, 'm2': {'decision': 'brief'},
                            'm3': {'decision': 'ignore'}}
    # the fake triage answers `now` for everything except the overrides above
    out = e.sweep(S0700)
    assert e.composer.calls == ['sweep_triage', 'sweep_write']
    assert list(e.composer.last_refs) == ['m1']
    got = statuses(e)
    assert sorted(got.values()) == ['ignored', 'queued_for_brief', 'reported']
    store = e.store()
    by = {o.meta['subject']: o for o in store.list_observations(source='mail')}
    store.close()
    assert by['A'].status == 'reported' and by['A'].needs_reply and by['A'].decision == 'now'
    assert (by['B'].status, by['B'].decision) == ('queued_for_brief', 'brief')
    assert (by['C'].status, by['C'].decision) == ('ignored', 'ignore')
    assert '- item m1 (Lenley inbox, Jane Doe, Nov 29)' in out


def test_vip_mail_is_always_now_without_triage(tmp_path):
    e = DuetEnv(tmp_path, briefEnabled=False, vipSenders=['boss.com'])
    e.mail.add('one', 'INBOX', envelope(1, sender='noreply@boss.com', subject='Contract'))
    e.composer.decisions = {'m1': {'decision': 'ignore'}}
    out = e.sweep(S0700)
    assert e.composer.calls == ['sweep_write'] and 'item m1' in out   # deterministic: triage is never asked


def test_vip_and_topic_boosts_are_visible_to_triage_rows():
    from datetime import datetime, timezone
    ob = O.Observation('k', 'mail', {'account': 'one', 'label': 'L', 'folder': 'INBOX', 'uid': '1', 'sender_name': 'J',
                                     'sender_addr': 'j@boss.com', 'subject': 'Invoice due', 'date': '2026-11-30T05:00:00+00:00'})
    row = K.row_for('m1', ob, tz='UTC', now=datetime(2026, 11, 30, 13, tzinfo=timezone.utc), vip=['boss.com'], topics=['invoice'])
    assert 'vip=yes' in row and 'topic_hits=invoice' in row


def test_after_21_prefers_brief_unless_urgent_or_vip(tmp_path):
    late = utc(3, 0, day=1, month=12)   # 21:00 local on 2026-11-30
    e = DuetEnv(tmp_path, briefEnabled=False, vipSenders=['boss.com'])
    e.mail.add('one', 'INBOX',
               envelope(1, subject='Casual', date='2026-11-30 20:00+00:00'),
               envelope(2, subject='Urgent', date='2026-11-30 19:00+00:00'),
               envelope(3, sender='x@boss.com', subject='From boss', date='2026-11-30 18:00+00:00'))
    e.composer.decisions = {'m2': {'urgent': False}, 'm3': {'urgent': True}}  # refs: boss m1 (VIP first), Casual m2, Urgent m3
    out = e.sweep(late)
    assert e.composer.calls == ['sweep_triage', 'sweep_write'] and out
    store = e.store()
    by = {o.meta['subject']: o.status for o in store.list_observations(source='mail')}
    store.close()
    assert by == {'From boss': 'reported', 'Casual': 'queued_for_brief', 'Urgent': 'reported'}


def test_triage_failure_with_nothing_deterministic_retries_in_the_same_slot(env):
    env.composer.fail.add('sweep_triage')
    assert env.sweep(S0700) == '' and rows(env) == [] and statuses(env) == {'1': 'new'}
    env.composer.fail.clear()
    assert 'item m1' in env.sweep(S0700 + timedelta(minutes=30))
    assert [r['outcome'] for r in rows(env)] == ['delivered']


def test_triage_failure_still_sends_deterministic_items(tmp_path):
    e = DuetEnv(tmp_path, briefEnabled=False, vipSenders=['boss.com'])
    e.mail.add('one', 'INBOX', envelope(1, sender='x@boss.com', subject='From boss'), envelope(2, subject='Other'))
    e.composer.fail.add('sweep_triage')
    out = e.sweep(S0700)
    assert 'item m1' in out and 'item m2' not in out
    store = e.store()
    by = {o.meta['subject']: o.status for o in store.list_observations(source='mail')}
    store.close()
    assert by == {'From boss': 'reported', 'Other': 'new'}


def test_writer_failure_sends_template_lines(env):
    env.composer.fail.add('sweep_write')
    out = env.sweep(S0700)
    assert '- Jane Doe: Lunch plans (Lenley inbox, Jane Doe, Nov 29)' in out
    assert rows(env)[0]['outcome'] == 'delivered' and 'using template' in env.log('sweep')


def test_more_than_four_now_items_wait_for_the_next_slot_without_triage(tmp_path):
    e = DuetEnv(tmp_path, briefEnabled=False)
    e.mail.add('one', 'INBOX', *[envelope(i, subject=f'Mail {i}', date=f'2026-11-30 04:{i:02d}+00:00') for i in range(1, 7)])
    out = e.sweep(S0700)
    assert out.count('\n- ') + 1 >= 4 and 'item m5' not in out
    store = e.store()
    waiting = [o for o in store.list_observations(source='mail') if o.status == 'new']
    store.close()
    assert len(waiting) == 2 and all(o.decision == 'now' for o in waiting)
    e.composer.calls.clear()
    out2 = e.sweep(S0900)
    assert e.composer.calls == ['sweep_write'] and out2   # decided earlier: straight to the writer


def test_an_observation_is_never_mentioned_twice(env):
    assert 'item m1' in env.sweep(S0700)
    env.mail.add('one', 'INBOX', envelope(2, subject='Newer'))
    out = env.sweep(S0900)
    store = env.store()
    reported = {o.meta['subject']: o.reported_day for o in store.list_observations(source='mail')}
    store.close()
    assert reported == {'Lunch plans': '2026-11-30', 'Newer': '2026-11-30'}
    assert list(env.composer.last_refs) == ['m1'] and env.composer.last_refs['m1'].meta['subject'] == 'Newer'
    assert out.count('item m') == 1


# ---- calendar, kanboard, unreachable --------------------------------------------------------------------------

def test_event_within_three_hours_is_a_deterministic_now_and_all_day_is_ignored(tmp_path):
    e = DuetEnv(tmp_path, briefEnabled=False, calendar=True, calendars=['calendar.family'])
    e.http.on('/api/calendars/calendar.family', [
        {'summary': 'Dentist', 'start': {'dateTime': '2026-11-30T09:00:00-06:00'}, 'end': {'dateTime': '2026-11-30T10:00:00-06:00'}},
        {'summary': 'Ann birthday', 'start': {'date': '2026-11-30'}, 'end': {'date': '2026-12-01'}}])
    out = e.sweep(S0700)
    assert e.composer.calls == ['sweep_write']          # no triage for deterministic catches
    assert '(Calendar: Family, Mon 09:00)' in out and 'all day' not in out
    only_all_day = DuetEnv(tmp_path / 'b', briefEnabled=False, calendar=True, calendars=['calendar.family'])
    only_all_day.http.on('/api/calendars/calendar.family', [
        {'summary': 'Ann birthday', 'start': {'date': '2026-11-30'}, 'end': {'date': '2026-12-01'}}])
    assert only_all_day.sweep(S0700) == '' and only_all_day.composer.calls == []


def test_far_conflict_is_queued_for_the_brief_not_sent(tmp_path):
    e = DuetEnv(tmp_path, briefEnabled=False, calendar=True, calendars=['calendar.family'])
    e.http.on('/api/calendars/calendar.family', [
        {'summary': 'A', 'start': {'dateTime': '2026-12-01T09:00:00-06:00'}, 'end': {'dateTime': '2026-12-01T10:00:00-06:00'}},
        {'summary': 'B', 'start': {'dateTime': '2026-12-01T09:30:00-06:00'}, 'end': {'dateTime': '2026-12-01T10:30:00-06:00'}}])
    assert e.sweep(S0700) == '' and e.composer.calls == []
    store = e.store()
    assert [o.status for o in store.list_observations(source='calendar')] == ['queued_for_brief']
    store.close()


def test_unreachable_source_is_mentioned_once_per_local_day(tmp_path):
    e = DuetEnv(tmp_path, briefEnabled=False, kanboard=True)
    e.http.on('jsonrpc.php', http_error(522))
    e.mail.add('one', 'INBOX', envelope(1))
    first = e.sweep(S0700)
    assert first.endswith("(couldn't reach Kanboard)")
    e.mail.add('one', 'INBOX', envelope(2, subject='Later'))
    second = e.sweep(S0900)
    assert second and "couldn't reach" not in second
    next_day = DuetEnv(tmp_path / 'n', briefEnabled=False, kanboard=True)
    next_day.http.on('jsonrpc.php', http_error(522))
    next_day.mail.add('one', 'INBOX', envelope(1))
    assert "couldn't reach Kanboard" in next_day.sweep(S0700)


def test_a_message_is_never_sent_just_to_report_an_unreachable_source(tmp_path):
    e = DuetEnv(tmp_path, briefEnabled=False, kanboard=True)
    e.http.on('jsonrpc.php', http_error(522))
    assert e.sweep(S0700) == '' and e.composer.calls == []


# ---- output, logs ---------------------------------------------------------------------------------------------

def test_message_cap_and_style(tmp_path):
    e = DuetEnv(tmp_path, briefEnabled=False)
    e.mail.add('one', 'INBOX', *[envelope(i, name='@everyone -- Jane', date=f'2026-11-30 04:{i:02d}+00:00') for i in range(1, 5)])
    e.composer.sweep_result = K.ParsedSweep(opener='Hi', items=[K.Line(f'm{i}', 'x' * 190) for i in range(1, 5)],
                                            offers=[K.Line('m1', 'o' * 100), K.Line('m2', 'o' * 100)])
    out = e.sweep(S0700)
    assert 0 < len(out) <= 900 and '@everyone' not in out and '--' not in out and '—' not in out and '|' not in out


def test_logs_contain_counts_not_content(tmp_path):
    e = DuetEnv(tmp_path, briefEnabled=False)
    e.mail.add('one', 'INBOX', envelope(1, subject='ZZSUBJECTSENTINEL', sender='zzaddr@sentinel.example', name='ZZNAMESENTINEL'))
    e.mail.previews[('one', 'INBOX', '1')] = 'ZZBODYSENTINEL'
    e.sweep(S0700)
    log = e.log('sweep')
    assert 'sweep delivered' in log and 'mail_new=1' in log
    for sentinel in ('ZZSUBJECTSENTINEL', 'zzaddr', 'ZZNAMESENTINEL', 'ZZBODYSENTINEL', 'sentinel.example'):
        assert sentinel not in log


def test_commit_before_print_and_no_duplicate_after_crash(env, monkeypatch):
    from butler.duet.store import DuetStore
    order = []
    real = DuetStore.commit_run

    def spy(self, *a, **kw):
        order.append('commit')
        return real(self, *a, **kw)

    monkeypatch.setattr(DuetStore, 'commit_run', spy)
    assert env.sweep(S0700) and order == ['commit']
    assert env.sweep(S0700 + timedelta(minutes=30)) == ''   # the slot is recorded, so a retry never duplicates


# ---- dry run and preview ---------------------------------------------------------------------------------------

def snapshot(directory):
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(directory.iterdir()) if p.is_file()}


def run_opts(env, now):
    return {k: v for k, v in env.options(now).items() if k != 'config_timezone'}


def test_dry_run_prints_plan_lines_and_changes_nothing(env):
    env.sweep(S0700)
    env.mail.add('one', 'INBOX', envelope(2, subject='New one'))
    before = snapshot(env.dir)
    env.composer.calls.clear()
    env.mail.calls.clear()
    out = sweep_module.run_once(env.dir, dry_run=True, **run_opts(env, S0900))
    assert out and all(line.startswith('PLAN: ') for line in out.splitlines())
    assert 'would triage 1 observation' in out and 'slot 2026-11-30T09:00 eligible' in out
    assert env.composer.calls == [] and env.mail.read_calls() == []
    after = snapshot(env.dir)
    for name in ('sweep.lock',):
        before.pop(name, None)
        after.pop(name, None)
    assert after == before


def test_dry_run_with_nothing_new_says_so(tmp_path):
    e = DuetEnv(tmp_path, briefEnabled=False)
    out = sweep_module.run_once(e.dir, dry_run=True, **run_opts(e, S0700))
    assert 'nothing new: no model call, no message' in out and e.composer.calls == []
    assert not (e.dir / 'duet.sqlite3').exists()


def test_preview_composes_without_recording(env):
    out = sweep_module.run_once(env.dir, preview=True, **run_opts(env, S0700))
    assert 'item m1' in out and env.composer.calls == ['sweep_triage', 'sweep_write']
    assert not (env.dir / 'duet.sqlite3').exists()
    assert 'item m1' in env.sweep(S0700)   # the real slot is still open


def test_preview_outside_a_slot_and_with_nothing_to_send(tmp_path):
    e = DuetEnv(tmp_path, briefEnabled=False)
    assert sweep_module.run_once(e.dir, preview=True, **run_opts(e, utc(14, 0))) == 'Nothing to send.'
    e.mail.add('one', 'INBOX', envelope(1))
    assert 'item m1' in sweep_module.run_once(e.dir, preview=True, **run_opts(e, utc(14, 0)))


# ---- locks, main, script ---------------------------------------------------------------------------------------

def test_lock_busy_and_brief_running_exit_silently(env):
    handle = acquire_lock(env.dir, 'sweep.lock')
    try:
        assert sweep_module.run_once(env.dir, **run_opts(env, S0700)) is None
    finally:
        handle.close()
    brief_lock = acquire_lock(env.dir, 'brief.lock')
    try:
        assert sweep_module.run_once(env.dir, **run_opts(env, S0700)) == ''
        assert env.composer.calls == [] and rows(env) == []
    finally:
        brief_lock.close()
    assert 'item m1' in sweep_module.run_once(env.dir, **run_opts(env, S0700))


def test_main_exit_codes(env, monkeypatch, capsys):
    monkeypatch.setattr(sweep_module.entry, 'run_once', lambda *a, **k: 'hello sweep')
    assert sweep_module.main(['--data-dir', str(env.dir)]) == 0 and capsys.readouterr().out == 'hello sweep\n'
    monkeypatch.setattr(sweep_module.entry, 'run_once', lambda *a, **k: None)
    assert sweep_module.main(['--data-dir', str(env.dir)]) == 0 and capsys.readouterr().out == ''

    def boom(*a, **k):
        raise ValueError('secret ZZSECRET')

    monkeypatch.setattr(sweep_module.entry, 'run_once', boom)
    assert sweep_module.main(['--data-dir', str(env.dir)]) == 1
    assert 'crashed' in capsys.readouterr().err
    assert 'ValueError' in env.log('sweep') and 'ZZSECRET' not in env.log('sweep')


def test_cron_script_wires_butler_sweep_main():
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    proc = subprocess.run([sys.executable, os.path.join(repo, 'scripts', 'butler_sweep_cron.py'), '--help'],
                          env={**os.environ, 'BUTLER_PLUGIN_DIR': repo}, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0 and 'butler.sweep' in proc.stdout
