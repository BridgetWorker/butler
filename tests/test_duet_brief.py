"""Morning brief entry point: schedule, catch-up, template fallback, state, dry run, preview, locks, exit codes."""
import hashlib
import os
import subprocess
import sys

import pytest

from butler import brief as brief_module
from butler.duet import composer as K
from butler.duet.sandbox import acquire_lock
from tests.duet_helpers import DuetEnv, envelope, http_error, utc

T0630 = utc(12, 30)   # 06:30 America/Chicago (CST, UTC-6)
T0645 = utc(12, 45)
T0715 = utc(13, 15)


@pytest.fixture
def env(tmp_path):
    e = DuetEnv(tmp_path)
    e.mail.add('one', 'INBOX', envelope(1, subject='Lunch plans', name='Jane Doe'), envelope(2, subject='Invoice', name='Bob'))
    return e


def delivered(env):
    store = env.store()
    try:
        return store.run_delivered('brief', '2026-11-30')
    finally:
        store.close()


def test_once_per_day(env):
    out = env.brief(T0630)
    assert out.startswith('Good morning.') or out.startswith('Good morning')
    assert delivered(env) and env.composer.calls == ['brief']
    assert env.brief(utc(13, 0)) == ''
    assert env.composer.calls == ['brief']  # no second compose


def test_next_day_delivers_again(env):
    env.brief(T0630)
    out = env.brief(utc(12, 30, day=1, month=12))
    assert out.startswith('Good morning') and 'Tue, Dec 1' in out


def test_offline_at_0630_delivers_at_0715(env):
    env.online = False
    assert env.brief(T0630) == '' and env.composer.calls == []
    store = env.store()
    assert not store.run_exists('brief', '2026-11-30') and store.list_observations() == []
    store.close()
    assert env.brief(utc(12, 45)) == ''  # still offline
    env.online = True
    out = env.brief(T0715)
    assert out and delivered(env)
    assert 'deferred: offline' in env.log('brief')


def test_nothing_before_brief_time(env):
    assert env.brief(utc(12, 29)) == '' and env.composer.calls == [] and not delivered(env)  # 06:29 local


def test_delivers_until_catchup_then_stays_silent(tmp_path):
    inside = DuetEnv(tmp_path / 'inside')
    assert inside.brief(utc(16, 59)) != ''  # 10:59 local, still inside the catch-up window
    after = DuetEnv(tmp_path / 'after')
    assert after.brief(utc(17, 0)) == '' and after.composer.calls == [] and after.mail.calls == []  # 11:00 local


@pytest.mark.parametrize('changes', [{'briefEnabled': False}, {'paused': True}, {'notificationsEnabled': False},
                                     {'quietEnabled': True, 'quietStart': '06:00', 'quietEnd': '08:00'}])
def test_gates_keep_the_brief_silent(tmp_path, changes):
    e = DuetEnv(tmp_path, **changes)
    assert e.brief(T0645) == '' and e.composer.calls == [] and e.mail.calls == []


def test_claude_failure_delivers_template_brief(env):
    env.composer.fail.add('brief')
    out = env.brief(T0645)
    assert 'Jane Doe: Lunch plans' in out and 'Bob: Invoice' in out and '**Also**' in out
    assert delivered(env) and 'using template' in env.log('brief')


def test_model_that_returns_nothing_falls_back_to_template(env):
    env.composer.brief_result = K.ParsedBrief()
    out = env.brief(T0645)
    assert 'Jane Doe: Lunch plans' in out


def test_included_observations_are_marked_reported_and_not_repeated(env):
    out = env.brief(T0645)
    assert 'item m1' in out and 'item m2' in out and '(Lenley inbox, Jane Doe,' in out
    store = env.store()
    assert {o.status for o in store.list_observations()} == {'reported'}
    store.close()
    env.composer.calls.clear()
    tomorrow = env.brief(utc(12, 45, day=1, month=12))
    assert env.composer.calls == [] and 'item m' not in tomorrow  # nothing new: no model call


def test_observations_not_included_stay_available(env):
    parsed = K.ParsedBrief()
    parsed.sections['also'] = [K.Line('m1', 'Only Jane')]
    env.composer.brief_result = parsed
    env.brief(T0645)
    store = env.store()
    status = {o.meta['uid']: o.status for o in store.list_observations()}
    store.close()
    assert status == {'1': 'reported', '2': 'new'}


def test_queued_for_brief_items_are_included(tmp_path):
    from butler.duet import obs as O
    e = DuetEnv(tmp_path)
    queued = O.Observation(O.key_mail('one', 'INBOX', '9', 'd'), 'mail', {
        'account': 'one', 'label': 'Lenley', 'folder': 'INBOX', 'uid': '9', 'sender_name': 'Sam',
        'sender_addr': 'sam@x.com', 'subject': 'Queued by a sweep', 'date': '2026-11-29T05:00:00+00:00'})
    store = e.store()
    store.upsert_observations([queued], utc(3, day=29))
    store.set_status([queued.key], 'queued_for_brief', utc(3, day=29), decision='brief')
    store.close()
    out = e.brief(T0645)
    assert [o.meta['uid'] for o in e.composer.last_refs.values()] == ['9'] and 'item m1' in out
    store = e.store()
    assert store.get(queued.key).status == 'reported'
    store.close()


def test_no_observations_means_greeting_and_no_model_call(tmp_path):
    e = DuetEnv(tmp_path)
    out = e.brief(T0645)
    assert out == 'Good morning. Mon, Nov 30.\n\nNothing needs you today.'
    assert e.composer.calls == []


def test_weather_headlines_and_unreachable_note(tmp_path):
    e = DuetEnv(tmp_path, calendar=True, kanboard=True, news=True, weatherEntity='weather.home', addressAs='Scarlett')
    e.http.on('/api/states/weather.home', {'state': 'cloudy', 'attributes': {'temperature': 18, 'temperature_unit': '°C'}})
    e.http.on('get_forecasts', {'service_response': {'weather.home': {'forecast': [{'temperature': 22, 'templow': 11, 'precipitation_probability': 30}]}}})
    e.http.on('news.example', b'<rss><channel><item><title>Local team wins</title><pubDate>Mon, 30 Nov 2026 11:00:00 +0000</pubDate></item></channel></rss>')
    e.http.on('jsonrpc.php', http_error(522))
    e.mail.add('one', 'INBOX', envelope(1))
    e.http.on('/api/calendars/calendar.family', [
        {'summary': 'Ann birthday', 'start': {'date': '2026-11-30'}, 'end': {'date': '2026-12-01'}}])
    e.settings(calendars=['calendar.family'])
    out = e.brief(T0645)
    lines = out.splitlines()
    assert lines[0] == 'Good morning, Scarlett. Mon, Nov 30.'
    assert lines[1] == 'Weather: 18°C, cloudy. High 22, low 11, 30% rain.'
    assert '**Headlines**\n- Local team wins' in out
    assert out.rstrip().endswith("(couldn't reach Kanboard)") and out.count("couldn't reach") == 1
    assert any(o.meta.get('all_day') for o in e.composer.last_refs.values() if o.source == 'calendar')


def test_output_style_rules(env):
    env.composer.brief_result = None
    env.mail.envelopes[('one', 'INBOX')][0]['from']['name'] = '@everyone -- — Jane'
    out = env.brief(T0645)
    assert '@everyone' not in out and '--' not in out and '—' not in out and '–' not in out
    assert '|' not in out and len(out) <= 1900


def test_logs_contain_counts_not_content(tmp_path):
    e = DuetEnv(tmp_path)
    e.mail.add('one', 'INBOX', envelope(1, subject='ZZSUBJECTSENTINEL', sender='zzaddr@sentinel.example', name='ZZNAMESENTINEL'))
    e.mail.previews[('one', 'INBOX', '1')] = 'ZZBODYSENTINEL'
    e.brief(T0645)
    log = e.log('brief')
    assert 'brief delivered' in log and 'mail_new=1' in log
    for sentinel in ('ZZSUBJECTSENTINEL', 'zzaddr', 'ZZNAMESENTINEL', 'ZZBODYSENTINEL', 'sentinel.example'):
        assert sentinel not in log


def test_commit_happens_before_the_text_is_returned(env, monkeypatch):
    from butler.duet.store import DuetStore
    seen = {}
    real = DuetStore.commit_run

    def spy(self, *a, **kw):
        real(self, *a, **kw)
        seen['committed'] = True

    monkeypatch.setattr(DuetStore, 'commit_run', spy)
    out = env.brief(T0645)
    assert seen['committed'] and out
    # a crash in the delivery layer after the commit never produces a second brief
    assert env.brief(T0645) == ''


def test_budget_spent_uses_template_without_claude(tmp_path):
    from butler.duet import obs as O
    e = DuetEnv(tmp_path)
    seeded = O.Observation(O.key_mail('one', 'INBOX', '9', 'd'), 'mail', {
        'account': 'one', 'label': 'Lenley', 'folder': 'INBOX', 'uid': '9', 'sender_name': 'Sam',
        'sender_addr': 'sam@x.com', 'subject': 'Seeded', 'date': '2026-11-30T05:00:00+00:00'})
    store = e.store()
    store.upsert_observations([seeded], utc(3))
    store.close()
    out = e.brief(T0645, budget_seconds=0)  # no source call and no Claude call may start, the brief still goes out
    assert e.composer.calls == [] and e.mail.calls == [] and 'Sam: Seeded' in out and delivered(e)


def test_unreadable_settings_skip_the_brief(tmp_path):
    (tmp_path / 'settings.json').write_text('{not json')
    from tests.duet_helpers import FakeDuetComposer, FakeHimalaya, FakeHttp
    from butler.brief import Brief
    out = Brief(tmp_path, host={}, now=T0645, composer=FakeDuetComposer(), runner=FakeHimalaya(), opener=FakeHttp(),
                probe=lambda: True).run()
    assert out == ''
    assert 'settings unreadable' in (tmp_path / 'brief.log').read_text()


# ---- dry run and preview ---------------------------------------------------------------------------

def run_opts(env, now):
    return {k: v for k, v in env.options(now).items() if k != 'config_timezone'}


def snapshot(directory):
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(directory.iterdir()) if p.is_file()}


def test_dry_run_prints_plan_lines_makes_no_calls_and_leaves_the_data_dir_untouched(env):
    env.brief(T0630)  # create real state first
    before = snapshot(env.dir)
    env.composer.calls.clear()
    env.mail.calls.clear()
    out = brief_module.run_once(env.dir, dry_run=True, **run_opts(env, utc(13, 30)))
    assert out and all(line.startswith('PLAN: ') for line in out.splitlines())
    assert 'already delivered' in out
    assert env.composer.calls == [] and env.mail.read_calls() == []
    after = snapshot(env.dir)
    after.pop('brief.lock', None)
    before.pop('brief.lock', None)
    assert after == before


def test_dry_run_on_a_fresh_dir_creates_no_duet_database(env):
    out = brief_module.run_once(env.dir, dry_run=True, **run_opts(env, T0645))
    assert 'would compose the brief with Claude' in out and 'would read 2 mail preview(s)' in out
    assert not (env.dir / 'duet.sqlite3').exists() and not (env.dir / 'brief.log').exists()
    assert env.composer.calls == [] and env.mail.read_calls() == []


def test_preview_composes_and_prints_but_records_nothing(env):
    out = brief_module.run_once(env.dir, preview=True, **run_opts(env, T0645))
    assert out.startswith('Good morning') and 'item m1' in out and env.composer.calls == ['brief']
    assert not (env.dir / 'duet.sqlite3').exists() and not (env.dir / 'brief.log').exists()
    assert env.brief(T0645).startswith('Good morning')  # the real brief is still undelivered


def test_preview_ignores_disabled_and_time_window(tmp_path):
    e = DuetEnv(tmp_path, briefEnabled=False)
    e.mail.add('one', 'INBOX', envelope(1))
    out = brief_module.run_once(tmp_path, preview=True, **run_opts(e, utc(3)))
    assert out.startswith('Good morning')


# ---- lock, main, script -----------------------------------------------------------------------------

def test_lock_busy_exits_silently(env):
    handle = acquire_lock(env.dir, 'brief.lock')
    try:
        assert brief_module.run_once(env.dir, **run_opts(env, T0645)) is None
        assert env.composer.calls == []
    finally:
        handle.close()


def test_main_exit_codes(env, monkeypatch, capsys):
    monkeypatch.setattr(brief_module.entry, 'run_once', lambda *a, **k: 'hello brief')
    assert brief_module.main(['--data-dir', str(env.dir)]) == 0
    assert capsys.readouterr().out == 'hello brief\n'
    monkeypatch.setattr(brief_module.entry, 'run_once', lambda *a, **k: None)
    assert brief_module.main(['--data-dir', str(env.dir)]) == 0 and capsys.readouterr().out == ''

    def boom(*a, **k):
        raise RuntimeError('secret detail ZZSECRET')

    monkeypatch.setattr(brief_module.entry, 'run_once', boom)
    assert brief_module.main(['--data-dir', str(env.dir)]) == 1
    err = capsys.readouterr().err
    assert 'crashed' in err
    assert 'RuntimeError' in env.log('brief') and 'ZZSECRET' not in env.log('brief')
    with pytest.raises(SystemExit) as exc:
        brief_module.main(['--dry-run', '--preview'])
    assert exc.value.code == 2


def test_cron_script_wires_butler_brief_main():
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    proc = subprocess.run([sys.executable, os.path.join(repo, 'scripts', 'butler_brief_cron.py'), '--help'],
                          env={**os.environ, 'BUTLER_PLUGIN_DIR': repo}, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0 and 'butler.brief' in proc.stdout
