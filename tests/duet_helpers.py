"""Fakes for Duet tests: himalaya runner, HTTP opener (Home Assistant, Kanboard, feeds). No network, no real binaries."""
import io
import json
import subprocess
import urllib.error
from types import SimpleNamespace


class FakeHimalaya:
    """Stands in for subprocess.run as called by HimalayaClient. Records every argv."""

    def __init__(self):
        self.calls = []
        self.envelopes = {}   # (account, folder) -> list of envelope dicts, or an Exception to raise
        self.previews = {}    # (account, folder, uid) -> text

    def add(self, account, folder, *rows):
        self.envelopes.setdefault((account, folder), []).extend(rows)

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        args = list(argv)
        account = args[args.index('--account') + 1]
        folder = args[args.index('--folder') + 1]
        if 'envelope' in args:
            rows = self.envelopes.get((account, folder), [])
            if isinstance(rows, Exception):
                raise rows
            return SimpleNamespace(returncode=0, stdout=json.dumps(rows).encode(), stderr=b'')
        uid = args[-1]
        text = self.previews.get((account, folder, uid), '')
        if isinstance(text, Exception):
            raise text
        return SimpleNamespace(returncode=0, stdout=text.encode(), stderr=b'')

    def read_calls(self):
        return [c for c in self.calls if 'read' in c]


def envelope(uid, sender='jane@example.com', name='Jane Doe', subject='Hello', date='2026-11-30 05:00+00:00',
             flags=(), to='contact@example.com'):
    return {'id': str(uid), 'flags': list(flags), 'subject': subject, 'from': {'name': name, 'addr': sender},
            'to': {'name': '', 'addr': to}, 'date': date, 'has_attachment': False}


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeHttp:
    """Stands in for urllib.request.urlopen. `routes` maps a URL substring to bytes, str, dict/list (JSON), an
    Exception to raise, or a callable(request) returning one of those."""

    def __init__(self):
        self.routes = []
        self.requests = []

    def on(self, fragment, response):
        self.routes.insert(0, (fragment, response))  # the latest registration wins
        return self

    def __call__(self, req, timeout=None):
        url = req.full_url
        self.requests.append(SimpleNamespace(
            url=url, method=req.get_method(), headers={k.lower(): v for k, v in req.header_items()},
            body=req.data, timeout=timeout))
        for fragment, response in self.routes:
            if fragment in url:
                if callable(response):
                    response = response(req)
                if isinstance(response, Exception):
                    raise response
                if isinstance(response, (dict, list)):
                    response = json.dumps(response)
                if isinstance(response, str):
                    response = response.encode()
                return _Resp(response)
        raise urllib.error.URLError('no route')


def http_error(code):
    return urllib.error.HTTPError('http://x', code, 'err', {}, io.BytesIO(b''))


def timeout_error():
    return urllib.error.URLError(TimeoutError('timed out'))


def run_timeout():
    return subprocess.TimeoutExpired('himalaya', 30)


# ---- Duet entry-point environment -------------------------------------------------------------------

from datetime import datetime, timezone  # noqa: E402

from butler.compose import ComposerError  # noqa: E402
from butler.duet import composer as K  # noqa: E402
from butler.settings import defaults, save  # noqa: E402

TZ = 'America/Chicago'


def utc(hour, minute=0, day=30, month=11, year=2026):
    return datetime(year, month, day, hour, minute, tzinfo=timezone.utc)


class FakeDuetComposer:
    """Stands in for DuetComposer. Records calls; `fail` holds method names that raise ComposerError."""

    writer_model = 'sonnet'
    triage_model = 'haiku'

    def __init__(self):
        self.calls = []
        self.fail = set()
        self.brief_result = None      # ParsedBrief, or None to list every ref under "also"
        self.triage_result = None     # {ref: {...}}, or None to answer decision `now` for everything
        self.decisions = {}           # per-ref overrides of the default triage answer
        self.sweep_result = None      # ParsedSweep, or None to write one item per ref
        self.last_refs = None

    def _enter(self, name, refs):
        self.calls.append(name)
        self.last_refs = refs
        if name in self.fail:
            raise ComposerError(f'{name} failed')

    def brief(self, refs, excerpts, **kw):
        self._enter('brief', refs)
        if self.brief_result is not None:
            return self.brief_result
        parsed = K.ParsedBrief()
        parsed.sections['also'] = [K.Line(ref, f'item {ref}') for ref in list(refs)[:5]]
        return parsed

    def sweep_triage(self, refs, excerpts, **kw):
        self._enter('sweep_triage', refs)
        if self.triage_result is not None:
            return self.triage_result
        out = {}
        for ref in refs:
            out[ref] = {'decision': 'now', 'needs_reply': False, 'urgent': False, 'reason': 'ok'}
            out[ref].update(self.decisions.get(ref, {}))
        return out

    def sweep_write(self, refs, excerpts, **kw):
        self._enter('sweep_write', refs)
        if self.sweep_result is not None:
            return self.sweep_result
        return K.ParsedSweep(items=[K.Line(ref, f'item {ref}') for ref in list(refs)[:4]])


class DuetEnv:
    """Data dir, settings, host config and fakes for brief and sweep tests. No network, no real binaries."""

    def __init__(self, tmp_path, *, calendar=False, kanboard=False, news=False, **settings):
        self.dir = tmp_path
        base = dict(defaults(), notificationsEnabled=True, timezone=TZ, briefEnabled=True, sweepEnabled=True)
        base.update(settings)
        save(tmp_path, base)
        duet = {'mail': {'himalaya_bin': '/opt/himalaya', 'page_size': 30, 'accounts': [
            {'name': 'one', 'label': 'Lenley', 'address': 'contact@example.com'}]}}
        if calendar:
            (tmp_path / 'ha.env').write_text('HASS_URL=http://ha.local:8123\nHASS_TOKEN=tok\n')
            duet['calendar'] = {'env_file': str(tmp_path / 'ha.env'), 'labels': {'calendar.family': 'Family'}}
        if kanboard:
            (tmp_path / 'kb.token').write_text('kbtok')
            duet['kanboard'] = {'url': 'http://kb.example/jsonrpc.php', 'token_file': str(tmp_path / 'kb.token'),
                                'read_project_ids': [34], 'owner_user_id': 1}
        if news:
            duet['news'] = {'feeds': ['https://news.example/rss'], 'max': 2}
        self.host = {'duet': duet}
        self.composer = FakeDuetComposer()
        self.mail = FakeHimalaya()
        self.http = FakeHttp()
        self.online = True
        self.probes = 0
        self.http.on('/api/calendars/', [])
        self.http.on('jsonrpc.php', {'result': []})

    def settings(self, **changes):
        from butler.settings import load
        save(self.dir, dict(load(self.dir), **changes))

    def probe(self):
        self.probes += 1
        return self.online

    def options(self, now, **kw):
        opts = dict(host=self.host, now=now, composer=self.composer, runner=self.mail, opener=self.http,
                    probe=self.probe, config_timezone='')
        opts.update(kw)
        return opts

    def brief(self, now, **kw):
        from butler.brief import Brief
        return Brief(self.dir, **self.options(now, **kw)).run()

    def sweep(self, now, **kw):
        from butler.sweep import Sweep
        return Sweep(self.dir, **self.options(now, **kw)).run()

    def store(self):
        from butler.duet.store import DuetStore
        return DuetStore(self.dir / 'duet.sqlite3')

    def log(self, name):
        path = self.dir / f'{name}.log'
        return path.read_text() if path.exists() else ''
