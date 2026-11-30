"""Gather: sources -> stored observations, fail-soft, no mail state changes. All I/O is faked."""
from datetime import datetime, timedelta, timezone

import pytest

from butler.duet import config as C, obs as O
from butler.duet.budget import Budget
from butler.duet.gather import gather
from butler.duet.store import DuetStore
from butler.settings import defaults
from tests.duet_helpers import FakeHimalaya, FakeHttp, envelope, http_error

NOW = datetime(2026, 11, 30, 13, 0, tzinfo=timezone.utc)  # 07:00 America/Chicago
TZ = 'America/Chicago'


class World:
    def __init__(self, tmp_path, **settings):
        (tmp_path / 'ha.env').write_text('HASS_URL=http://ha.local:8123\nHASS_TOKEN=tok\n')
        (tmp_path / 'kb.token').write_text('kbtok')
        self.cfg = C.parse({'duet': {
            'mail': {'himalaya_bin': '/opt/himalaya', 'page_size': 30, 'accounts': [
                {'name': 'one', 'label': 'Lenley', 'address': 'contact@example.com'},
                {'name': 'two', 'label': 'Cloud', 'address': 'cloud@example.org'}]},
            'calendar': {'env_file': str(tmp_path / 'ha.env'), 'labels': {'calendar.family': 'Family'}},
            'kanboard': {'url': 'http://kb.example/jsonrpc.php', 'token_file': str(tmp_path / 'kb.token'),
                         'read_project_ids': [34], 'owner_user_id': 1},
            'news': {'feeds': ['https://news.example/rss'], 'max': 2},
        }})
        self.settings = dict(defaults(), timezone=TZ, calendars=['calendar.family', 'calendar.lenley'],
                             weatherEntity='weather.home', **settings)
        self.store = DuetStore(tmp_path / 'duet.sqlite3')
        self.mail = FakeHimalaya()
        self.http = FakeHttp()
        self.tmp = tmp_path
        self.logs = []
        self.calendar()  # quiet defaults: empty calendars and an empty Kanboard
        self.http.on('jsonrpc.php', {'result': []})

    def run(self, mode='sweep', now=NOW, **kw):
        return gather(self.cfg, self.settings, mode=mode, now=now, tz=TZ, store=self.store, runner=self.mail,
                      opener=self.http, log=self.logs.append, data_dir=self.tmp, **kw)

    def calendar(self, family=(), lenley=()):
        self.http.on('/api/calendars/calendar.family', list(family)).on('/api/calendars/calendar.lenley', list(lenley))


def event(summary, start, end, uid=None, all_day=False):
    if all_day:
        return {'summary': summary, 'start': {'date': start}, 'end': {'date': end}, 'uid': uid or summary}
    return {'summary': summary, 'start': {'dateTime': start}, 'end': {'dateTime': end}, 'uid': uid or summary}


@pytest.fixture
def w(tmp_path):
    world = World(tmp_path)
    yield world
    world.store.close()


# ---- mail -----------------------------------------------------------------------------------

def test_unread_mail_becomes_new_observations_with_previews(w):
    w.mail.add('one', 'INBOX', envelope(1, subject='Invoice', flags=['Seen']), envelope(2, subject='Lunch?'))
    w.mail.previews[('one', 'INBOX', '2')] = 'Can you do lunch?'
    res = w.run()
    (obs,) = res.observations
    assert obs.source == 'mail' and obs.meta['subject'] == 'Lunch?' and obs.meta['label'] == 'Lenley'
    assert obs.key == O.key_mail('one', 'INBOX', '2', '2026-11-30 05:00+00:00')
    assert res.excerpts[obs.key] == 'Can you do lunch?' and res.counts['previews'] == 1
    assert all('--preview' in c for c in w.mail.read_calls()) and len(w.mail.read_calls()) == 1


def test_ignored_and_automated_senders_are_stored_ignored_not_returned(w):
    w.settings['ignoreSenders'] = ['spam.io']
    w.mail.add('one', 'INBOX', envelope(1, sender='x@spam.io'), envelope(2, sender='noreply@shop.com'),
               envelope(3, sender='jane@example.com'))
    res = w.run()
    assert [o.meta['uid'] for o in res.observations] == ['3']
    assert res.counts['mail_prefiltered'] == 2
    assert {o.meta['uid']: (o.status, o.decision) for o in w.store.list_observations(source='mail')} == {
        '1': ('ignored', 'prefilter'), '2': ('ignored', 'prefilter'), '3': ('new', '')}
    assert [c for c in w.mail.read_calls() if c[-1] != '3'] == []


def test_vip_mail_is_a_now_rule_and_survives_automated_filter(w):
    w.settings['vipSenders'] = ['bank.com']
    w.mail.add('one', 'INBOX', envelope(1, sender='noreply@bank.com', subject='Alert'),
               envelope(2, sender='jane@example.com'))
    res = w.run()
    assert [o.meta['uid'] for o in res.observations] == ['1', '2']  # VIP first
    assert res.rules == {res.observations[0].key: 'now'}


def test_stale_mail_is_marked_ignored_once(w):
    w.mail.add('one', 'INBOX', envelope(1, date='2026-11-26 05:00+00:00'), envelope(2))
    res = w.run()
    assert [o.meta['uid'] for o in res.observations] == ['2'] and res.counts['mail_stale'] == 1
    assert w.store.list_observations(status='ignored')[0].decision == 'stale'


def test_mail_read_in_the_meantime_is_resolved(w):
    w.mail.add('one', 'INBOX', envelope(1), envelope(2))
    assert len(w.run().observations) == 2
    w.mail.envelopes[('one', 'INBOX')][0]['flags'] = ['Seen']
    res = w.run()
    assert [o.meta['uid'] for o in res.observations] == ['2']
    assert [o.decision for o in w.store.list_observations(status='resolved')] == ['seen']


def test_reported_mail_is_not_returned_again(w):
    w.mail.add('one', 'INBOX', envelope(1))
    key = w.run().observations[0].key
    w.store.set_status([key], 'reported', NOW, local_day='2026-11-30')
    assert w.run().observations == []


def test_one_account_failing_does_not_stop_the_others_and_is_reported_once(w):
    w.mail.envelopes[('one', 'INBOX')] = FileNotFoundError('x')
    w.mail.add('two', 'INBOX', envelope(5, subject='From cloud'))
    res = w.run()
    assert res.unreachable == ['Lenley'] and [o.meta['label'] for o in res.observations] == ['Cloud']
    assert any('Lenley' in line and 'missing_binary' in line for line in w.logs)
    assert all('contact@example.com' not in line and 'jane@example.com' not in line for line in w.logs)


@pytest.mark.parametrize('mode, previews', [('sweep', 10), ('brief', 15)])
def test_candidate_cap_and_preview_limits(w, mode, previews):
    w.mail.add('one', 'INBOX', *[envelope(i, date=f'2026-11-30 04:{i:02d}+00:00') for i in range(1, 31)])
    for i in range(1, 31):
        w.mail.previews[('one', 'INBOX', str(i))] = f'body {i}'
    res = w.run(mode=mode)
    assert len(res.observations) == 25 and res.counts['mail_deferred'] == 5
    assert len(w.mail.read_calls()) == previews and res.counts['previews'] == previews


def test_dry_run_reads_no_previews(w):
    w.mail.add('one', 'INBOX', envelope(1), envelope(2))
    res = w.run(read_previews=False)
    assert w.mail.read_calls() == [] and res.counts['previews_planned'] == 2 and res.excerpts == {}


def test_failed_preview_is_counted_not_fatal(w):
    w.mail.add('one', 'INBOX', envelope(1))
    w.mail.previews[('one', 'INBOX', '1')] = FileNotFoundError('x')
    res = w.run()
    assert len(res.observations) == 1 and res.counts['preview_failures'] == 1 and res.excerpts == {}


def test_spent_budget_skips_every_external_call(w):
    t = [0.0]
    budget = Budget(10, clock=lambda: t[0])
    t[0] = 9
    w.mail.add('one', 'INBOX', envelope(1))
    res = w.run(budget=budget)
    assert w.mail.calls == [] and w.http.requests == [] and res.counts['skipped_budget'] >= 1


def test_gmail_unread_becomes_observation_with_snippet(w):
    import json
    import subprocess
    w.cfg = C.parse({'duet': {'gmail': {'command': ['/opt/gmail']}}})
    rows = {'ok': True, 'messages': [{'id': 'g1', 'from_name': 'Ann', 'from_addr': 'ann@x.com', 'subject': 'Hi',
                                      'date': '2026-11-30T05:00:00+00:00', 'snippet': 'snippet text', 'unread': True}]}
    res = w.run(gmail_runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, json.dumps(rows).encode(), b''))
    (obs,) = res.observations
    assert obs.meta['account'] == 'gmail' and res.excerpts[obs.key] == 'snippet text'


# ---- quiet threads ----------------------------------------------------------------------------

def sent(uid, to, days_ago, subject='Question', name='Bob'):
    when = (NOW - timedelta(days=days_ago)).strftime('%Y-%m-%d %H:%M+00:00')
    return {'id': str(uid), 'flags': ['Seen'], 'subject': subject, 'from': {'name': 'Me', 'addr': 'contact@example.com'},
            'to': {'name': name, 'addr': to}, 'date': when}


def test_quiet_threads(w):
    w.mail.add('one', 'Sent',
               sent(1, 'bob@x.com', 4), sent(2, 'new@x.com', 1), sent(3, 'old@x.com', 30), sent(4, 'replied@x.com', 5),
               sent(5, 'noreply@x.com', 4), sent(6, 'cloud@example.org', 4), sent(7, 'ign@spam.io', 4))
    w.mail.add('one', 'INBOX', envelope(90, sender='replied@x.com', date=(NOW - timedelta(days=2)).strftime('%Y-%m-%d %H:%M+00:00'),
                                        flags=['Seen']))
    w.settings['ignoreSenders'] = ['spam.io']
    res = w.run()
    follow = [o for o in res.observations if o.source == 'followup']
    assert [o.meta['to_addr'] for o in follow] == ['bob@x.com']
    assert follow[0].key == O.key_followup('one', '1') and follow[0].meta['to_name'] == 'Bob'
    w.store.set_status([follow[0].key], 'reported', NOW, local_day='2026-11-30')
    assert [o for o in w.run().observations if o.source == 'followup'] == []  # suggested at most once


def test_followups_capped_at_five_per_run(w):
    w.mail.add('one', 'Sent', *[sent(i, f'p{i}@x.com', 4 + i % 3) for i in range(1, 9)])
    assert len([o for o in w.run().observations if o.source == 'followup']) == 5
    assert len([o for o in w.run().observations if o.source == 'followup']) == 8


def test_later_reply_resolves_an_open_suggestion(w):
    w.mail.add('one', 'Sent', sent(1, 'bob@x.com', 4))
    assert len(w.run().observations) == 1
    w.mail.add('one', 'INBOX', envelope(9, sender='bob@x.com', date=(NOW - timedelta(hours=1)).strftime('%Y-%m-%d %H:%M+00:00'), flags=['Seen']))
    assert w.run().observations == []
    assert w.store.list_observations(status='resolved')[0].decision == 'replied'


# ---- calendar ---------------------------------------------------------------------------------

def test_brief_calendar_includes_todays_events_and_all_day_but_not_tomorrow(w):
    w.calendar(family=[
        event('Dentist', '2026-11-30T15:00:00-06:00', '2026-11-30T16:00:00-06:00'),
        event('Tomorrow thing', '2026-12-01T10:00:00-06:00', '2026-12-01T11:00:00-06:00'),
        event('Ann birthday', '2026-11-30', '2026-12-01', all_day=True)])
    res = w.run(mode='brief')
    cal = {o.meta['summary']: o for o in res.observations if o.source == 'calendar'}
    assert set(cal) == {'Dentist', 'Ann birthday'}
    assert cal['Ann birthday'].meta['all_day'] is True and cal['Ann birthday'].meta['label'] == 'Family'
    assert cal['Dentist'].meta['label'] == 'Family' and cal['Dentist'].meta['start'].startswith('2026-11-30T15:00')
    assert res.rules == {}


def test_all_day_events_are_excluded_from_conflicts_and_sweep_rule(w):
    w.calendar(family=[event('Ann birthday', '2026-11-30', '2026-12-01', all_day=True),
                       event('Meeting', '2026-11-30T09:00:00-06:00', '2026-11-30T10:00:00-06:00')])
    brief = w.run(mode='brief')
    assert [o.meta['kind'] for o in brief.observations if o.source == 'calendar'] == ['event', 'event']
    assert brief.counts['conflicts'] == 0
    sweep = w.run(mode='sweep')
    assert all(o.meta['summary'] != 'Ann birthday' for o in sweep.observations)


def test_sweep_events_starting_within_three_hours_are_now(w):
    w.calendar(family=[
        event('Soon', '2026-11-30T09:00:00-06:00', '2026-11-30T10:00:00-06:00'),       # in 2 h
        event('Later', '2026-11-30T11:00:00-06:00', '2026-11-30T12:00:00-06:00'),      # in 4 h
        event('Started', '2026-11-30T06:30:00-06:00', '2026-11-30T08:00:00-06:00')])   # already started
    res = w.run()
    assert [o.meta['summary'] for o in res.observations] == ['Soon']
    assert list(res.rules.values()) == ['now']


def test_conflicts_and_mirrors_and_rules(w):
    w.calendar(
        family=[event('Soccer', '2026-11-30T15:00:00-06:00', '2026-11-30T16:00:00-06:00'),
                event('Far A', '2026-12-01T09:00:00-06:00', '2026-12-01T10:00:00-06:00')],
        lenley=[event('Dentist', '2026-11-30T15:30:00-06:00', '2026-11-30T16:30:00-06:00'),
                event('Soccer', '2026-11-30T15:00:00-06:00', '2026-11-30T16:00:00-06:00', uid='mirror'),
                event('Far B', '2026-12-01T09:30:00-06:00', '2026-12-01T10:30:00-06:00')])
    res = w.run()  # sweep window: now .. now+26h
    conflicts = [o for o in res.observations if o.meta.get('kind') == 'conflict']
    assert {(o.meta['other_summary'], o.meta['summary']) for o in conflicts} == {('Soccer', 'Dentist'), ('Far A', 'Far B')}
    by_pair = {o.meta['summary']: res.rules[o.key] for o in conflicts}
    assert by_pair == {'Dentist': 'now', 'Far B': 'brief'}  # within 12 h versus later
    assert res.counts['conflicts'] == 2
    assert [o.meta['summary'] for o in res.observations if o.meta['kind'] == 'event'] == []  # 8 h out is not "soon"


def test_calendar_failure_is_reported_once_and_other_sources_continue(w):
    w.http.on('/api/calendars/calendar.family', http_error(500)).on('/api/calendars/calendar.lenley', http_error(500))
    w.mail.add('one', 'INBOX', envelope(1))
    res = w.run()
    assert res.unreachable == ['Calendar'] and len(res.observations) == 1


def test_past_events_are_resolved(w):
    w.calendar(family=[event('Soon', '2026-11-30T09:00:00-06:00', '2026-11-30T10:00:00-06:00')])
    assert len(w.run().observations) == 1
    w.http.routes.clear()
    w.calendar()
    later = NOW + timedelta(hours=5)
    assert w.run(now=later).observations == []
    assert w.store.list_observations(status='resolved')[0].decision == 'stale'


# ---- weather, headlines -------------------------------------------------------------------------

RSS = b'<rss><channel><item><title>Big news today</title><pubDate>Mon, 30 Nov 2026 11:00:00 +0000</pubDate></item></channel></rss>'


def test_weather_and_headlines_only_in_brief(w):
    w.calendar()
    w.http.on('/api/states/weather.home', {'state': 'sunny', 'attributes': {'temperature': 20, 'temperature_unit': '°C'}})
    w.http.on('get_forecasts', {'service_response': {'weather.home': {'forecast': [{'temperature': 24, 'templow': 12}]}}})
    w.http.on('news.example', RSS)
    brief = w.run(mode='brief')
    assert brief.weather == 'Weather: 20°C, sunny. High 24, low 12.' and brief.headlines == ['Big news today']
    w.http.requests.clear()
    sweep = w.run(mode='sweep')
    assert sweep.weather == '' and sweep.headlines == []
    assert not any('weather' in r.url or 'news.example' in r.url for r in w.http.requests)


def test_weather_and_news_failures_are_fail_soft(w):
    w.calendar()
    w.http.on('/api/states/', http_error(500)).on('news.example', http_error(503))
    res = w.run(mode='brief')
    assert res.unreachable == ['Weather', 'News'] and res.weather == '' and res.headlines == []


# ---- kanboard ---------------------------------------------------------------------------------

def due(days, hour=12):
    day = (NOW + timedelta(days=days)).replace(hour=hour)
    return str(int(day.timestamp()))


def test_kanboard_overdue_today_tomorrow_owned_by_owner(w):
    w.http.on('jsonrpc.php', lambda req: {'result': (
        [{'id': '1', 'title': 'Overdue', 'owner_id': '1', 'date_due': due(-3)},
         {'id': '2', 'title': 'Today', 'owner_id': '1', 'date_due': due(0)},
         {'id': '3', 'title': 'Tomorrow', 'owner_id': '1', 'date_due': due(1)},
         {'id': '4', 'title': 'Next week', 'owner_id': '1', 'date_due': due(7)},
         {'id': '5', 'title': 'Not mine', 'owner_id': '2', 'date_due': due(0)},
         {'id': '6', 'title': 'No date', 'owner_id': '1', 'date_due': '0'}]
        if b'getAllTasks' in req.data else {'name': 'Personal'})})
    res = w.run()
    kb = {o.meta['title']: o for o in res.observations if o.source == 'kanboard'}
    assert set(kb) == {'Overdue', 'Today', 'Tomorrow'} and kb['Today'].meta['project'] == 'Personal'
    assert kb['Overdue'].key == O.key_kanboard('1', due(-3)) and kb['Today'].meta['task_id'] == '2'


def test_522_leaves_run_working_and_reports_unreachable_once(w):
    w.http.on('jsonrpc.php', http_error(522))
    w.mail.add('one', 'INBOX', envelope(1))
    w.cfg = C.parse({'duet': {**{'mail': {'himalaya_bin': '/opt/himalaya', 'accounts': [{'name': 'one', 'label': 'Lenley'}]},
                                 'kanboard': {'url': 'http://kb.example/jsonrpc.php', 'token_file': str(w.tmp / 'kb.token'),
                                              'read_project_ids': [34, 35, 36], 'owner_user_id': 1}}}})
    res = w.run()
    assert res.unreachable == ['Kanboard'] and len(res.observations) == 1
    assert len([r for r in w.http.requests if 'jsonrpc' in r.url]) == 1  # breaker: one request for three projects
    assert [line for line in w.logs if 'Kanboard' in line] == ['source unreachable: Kanboard (http_522)']


def test_kanboard_task_done_elsewhere_is_resolved(w):
    state = {'tasks': [{'id': '1', 'title': 'T', 'owner_id': '1', 'date_due': due(0)}]}
    w.http.on('jsonrpc.php', lambda req: {'result': state['tasks'] if b'getAllTasks' in req.data else {'name': 'P'}})
    assert len(w.run().observations) == 1
    state['tasks'] = []
    assert w.run().observations == []


# ---- butler items -----------------------------------------------------------------------------

def test_butler_items_only_in_brief_and_read_only(w):
    from butler.store import ResponsibilityStore
    rs = ResponsibilityStore(w.tmp / 'responsibilities.sqlite3')
    rs.create('Take meds', NOW + timedelta(hours=2), kind='non_negotiable', timezone_name=TZ)
    rs.create('Next week', NOW + timedelta(days=7), kind='commitment', timezone_name=TZ)
    rs.close()
    w.calendar()
    brief = w.run(mode='brief')
    (item,) = [o for o in brief.observations if o.source == 'butler']
    assert item.meta['title'] == 'Take meds' and item.meta['due_local'] == '09:00'
    assert [o for o in w.run(mode='sweep').observations if o.source == 'butler'] == []


def test_queued_for_brief_included_only_in_brief(w):
    w.mail.add('one', 'INBOX', envelope(1))
    key = w.run().observations[0].key
    w.store.set_status([key], 'queued_for_brief', NOW, decision='brief')
    assert w.run(mode='sweep').observations == []
    assert [o.key for o in w.run(mode='brief').observations] == [key]


def test_missing_sections_gather_nothing(tmp_path):
    store = DuetStore(tmp_path / 'd.sqlite3')
    res = gather(C.parse({}), defaults(), mode='brief', now=NOW, tz=TZ, store=store, data_dir=tmp_path)
    assert res.observations == [] and res.unreachable == [] and res.weather == '' and res.headlines == []
    with pytest.raises(ValueError):
        gather(C.parse({}), defaults(), mode='nope', now=NOW, tz=TZ, store=store)
    store.close()
