"""Shared fakes for tick tests: composer, sms/call runners, environment builder. No network, no real claude."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from butler.compose import ComposerError
from butler.settings import defaults, save
from butler.store import ResponsibilityStore
from butler.tick import Tick

NOW = datetime(2026, 11, 11, 18, 0, tzinfo=timezone.utc)  # 12:00 America/Chicago
PHONE = '+14155550123'


class FakeComposer:
    """Stands in for butler.compose.Composer. Records calls; can be told to fail."""

    def __init__(self):
        self.calls = []
        self.fail = set()  # method names that raise ComposerError
        self.triage_result = {'action': 'nudge', 'snooze_minutes': 60, 'reason': 'ok'}
        self.classify_result = []
        self.text = {'discord': 'Hi Scar, did you take your meds? <3', 'sms': 'Mira: meds still open. Reply done or later.'}

    def _maybe_fail(self, name):
        self.calls.append(name)
        if name in self.fail:
            raise ComposerError(f'{name} failed')

    def triage(self, items, **kw):
        self._maybe_fail('triage')
        self.last_triage = (items, kw)
        return dict(self.triage_result)

    def write(self, kind, items, **kw):
        self._maybe_fail(f'write_{kind}')
        return self.text[kind]

    def write_call(self, items, **kw):
        self._maybe_fail('write_call')
        return 'Ask about meds.', 'Hi Scar, it is Mira.'

    def classify(self, source, text, items):
        self._maybe_fail('classify')
        self.last_classify = (source, text, items)
        return list(self.classify_result)


class Runner:
    """Fake subprocess.run for sms/call commands."""

    def __init__(self, stdout=None, returncode=0):
        self.calls = []
        self.stdout = stdout
        self.returncode = returncode

    def __call__(self, argv, input=None, **kwargs):
        self.calls.append(SimpleNamespace(argv=list(argv), input=input.decode('utf-8'), kwargs=kwargs))
        out = self.stdout if self.stdout is not None else json.dumps({'ok': True, 'message_id': 'm1', 'call_id': 'call-1'})
        return SimpleNamespace(returncode=self.returncode, stdout=out.encode('utf-8'), stderr=b'')


class Env:
    def __init__(self, tmp_path, **settings):
        self.dir = tmp_path
        base = dict(defaults(), notificationsEnabled=True, timezone='America/Chicago', ownerPhone=PHONE,
                    ownerRingEnabled=True, phoneEnabled=False, minWakeGapMinutes=0, maxUnanswered=0,
                    dailyLimit=50, persistence='Persistent', maxRingsPerHour=10, minRingGapSeconds=30)
        base.update(settings)
        save(tmp_path, base)
        self.host = {'sms_command': ['/bin/sms-send'], 'call_command': ['/bin/call-go']}
        self.composer = FakeComposer()
        self.sms = Runner()
        self.call = Runner()

    def settings(self, **changes):
        from butler.settings import load
        save(self.dir, dict(load(self.dir), **changes))

    def store(self):
        return ResponsibilityStore(self.dir / 'responsibilities.sqlite3')

    def add(self, title='Take meds', kind='non_negotiable', due=None, **kw):
        store = self.store()
        item = store.create(title, due or NOW - timedelta(hours=1), kind=kind, timezone_name='America/Chicago', **kw)
        store.close()
        return item

    def tick(self, now=NOW, **kw):
        opts = dict(host=self.host, now=now, composer=self.composer, sms_runner=self.sms,
                    call_runner=self.call, config_timezone='')
        opts.update(kw)
        return Tick(self.dir, **opts).run()

    def episodes(self, **kw):
        store = self.store()
        try:
            return store.list_episodes(**kw)
        finally:
            store.close()

    def inbox(self, *records):
        from butler import inbox
        for record in records:
            inbox.append(self.dir, record)

    def log(self):
        path = self.dir / 'tick.log'
        return path.read_text() if path.exists() else ''
