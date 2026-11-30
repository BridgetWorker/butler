import subprocess

import pytest

from butler.duet import config as C
from butler.duet.sources import SourceError
from butler.duet.sources.mail import HimalayaClient, _argv_ok, parse_date
from tests.duet_helpers import FakeHimalaya, envelope, run_timeout

CFG = C.parse({'duet': {'mail': {'himalaya_bin': '/opt/himalaya', 'accounts': [{'name': 'one', 'label': 'One'}]}}}).mail


def client(fake=None):
    fake = fake or FakeHimalaya()
    return HimalayaClient(CFG, runner=fake), fake


def test_every_message_read_argv_contains_preview():
    c, fake = client()
    fake.previews[('one', 'INBOX', '7')] = 'hello body'
    assert c.read_preview('one', 'INBOX', '7') == 'hello body'
    (argv,) = fake.read_calls()
    assert argv == ['/opt/himalaya', 'message', 'read', '--account', 'one', '--folder', 'INBOX', '--preview',
                    '--no-headers', '7']
    assert all('--preview' in call for call in fake.read_calls())


def test_himalaya_whitelist_refuses_other_subcommands():
    bad = [
        ['/h', 'message', 'read', '--account', 'a', '--folder', 'INBOX', '--no-headers', '--x', '7'],  # no --preview
        ['/h', 'message', 'read', '--account', 'a', '--folder', 'INBOX', '7'],
        ['/h', 'message', 'move', '--account', 'a', '--folder', 'INBOX', 'Trash', '7'],
        ['/h', 'message', 'delete', '--account', 'a', '--folder', 'INBOX', '7'],
        ['/h', 'flag', 'add', '--account', 'a', '--folder', 'INBOX', 'seen', '7'],
        ['/h', 'message', 'send'], ['/h', 'template', 'reply', '7'], ['/h'],
        ['/h', '--output', 'json', 'envelope', 'list', '--account', '-x', '--folder', 'INBOX', '--page-size', '5'],
        ['/h', '--output', 'json', 'envelope', 'list', '--account', 'a', '--folder', 'INBOX', '--page-size', 'x'],
        ['/h', 'message', 'read', '--account', 'a', '--folder', 'INBOX', '--preview', '--no-headers', '7;rm'],
    ]
    for argv in bad:
        assert not _argv_ok(argv), argv
    c, fake = client()
    with pytest.raises(SourceError):
        c._run(['/h', 'message', 'delete', '--account', 'a', '--folder', 'INBOX', '7'])
    assert fake.calls == []
    assert _argv_ok(['/h', '--output', 'json', 'envelope', 'list', '--account', 'a', '--folder', 'Sent', '--page-size', '30'])


def test_list_envelopes_parses_himalaya_json():
    c, fake = client()
    fake.add('one', 'INBOX', envelope(1, flags=['Seen']), envelope(2, sender='Bob@X.com', name=''),
             {'id': 3, 'from': [{'name': 'L', 'addr': 'l@x.com'}], 'to': [], 'subject': None}, {'nope': True})
    rows = c.list_envelopes('one', 'INBOX', 30)
    assert [r.uid for r in rows] == ['1', '2', '3']
    assert rows[0].seen and not rows[1].seen
    assert rows[1].from_addr == 'bob@x.com' and rows[2].from_addr == 'l@x.com' and rows[2].subject == ''
    assert fake.calls[0] == ['/opt/himalaya', '--output', 'json', 'envelope', 'list', '--account', 'one',
                             '--folder', 'INBOX', '--page-size', '30']


def test_preview_is_capped_and_stripped_of_control_chars():
    c, fake = client()
    fake.previews[('one', 'INBOX', '1')] = 'a\x00b\x07c' + 'x' * 5000
    out = c.read_preview('one', 'INBOX', '1', limit=100)
    assert len(out) == 100 and out.startswith('abc')


@pytest.mark.parametrize('failure, category', [
    (run_timeout(), 'timeout'), (FileNotFoundError('x'), 'missing_binary'), (PermissionError('x'), 'missing_binary'),
])
def test_runner_failures_map_to_categories(failure, category):
    c, fake = client()
    fake.envelopes[('one', 'INBOX')] = failure
    with pytest.raises(SourceError) as exc:
        c.list_envelopes('one', 'INBOX', 5)
    assert exc.value.category == category


def test_exit_code_and_bad_output():
    def failing(argv, **kw):
        return subprocess.CompletedProcess(argv, 1, b'', b'boom')

    def garbage(argv, **kw):
        return subprocess.CompletedProcess(argv, 0, b'not json', b'')

    def not_list(argv, **kw):
        return subprocess.CompletedProcess(argv, 0, b'{"a": 1}', b'')

    for runner, category in ((failing, 'exit_code'), (garbage, 'bad_output'), (not_list, 'bad_output')):
        with pytest.raises(SourceError) as exc:
            HimalayaClient(CFG, runner=runner).list_envelopes('one', 'INBOX', 5)
        assert exc.value.category == category


def test_runner_gets_shell_false_timeout_and_minimal_env():
    seen = {}

    def spy(argv, **kw):
        seen.update(kw)
        return subprocess.CompletedProcess(argv, 0, b'[]', b'')

    HimalayaClient(CFG, runner=spy).list_envelopes('one', 'INBOX', 5)
    assert seen['shell'] is False and seen['timeout'] == 30 and 'PATH' in seen['env']
    assert 'ANTHROPIC_API_KEY' not in seen['env']


def test_parse_date_variants():
    assert parse_date('2026-11-28 15:00+00:00').hour == 15
    assert parse_date('2026-11-28T15:00:00Z'.replace('Z', '+00:00')).tzinfo is not None
    assert parse_date('Sat, 28 Nov 2026 15:00:00 +0000').day == 28
    assert parse_date('2026-11-28 15:00:00').tzinfo is not None
    assert parse_date('garbage') is None and parse_date('') is None
