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
