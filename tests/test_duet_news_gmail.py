import json
import subprocess
from types import SimpleNamespace

import pytest

from butler.duet import config as C
from butler.duet.sources import SourceError
from butler.duet.sources.gmail import GmailSource
from butler.duet.sources.news import NewsClient, parse_feed
from tests.duet_helpers import FakeHttp, http_error, timeout_error

RSS = b'''<?xml version="1.0"?><rss version="2.0"><channel><title>Site</title>
<item><title>Older story</title><link>http://x/1</link><pubDate>Mon, 30 Nov 2026 08:00:00 +0000</pubDate></item>
<item><title>Newest   story
with break</title><pubDate>Mon, 30 Nov 2026 11:00:00 +0000</pubDate></item>
<item><title>Undated story</title></item></channel></rss>'''
ATOM = b'''<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><title>A</title>
<entry><title>Atom middle story</title><updated>2026-11-30T10:00:00Z</updated></entry>
<entry><title>Older story</title><updated>2026-11-30T09:00:00Z</updated></entry></feed>'''


def news(http, feeds=('https://a.example/rss', 'https://b.example/atom'), count=3):
    cfg = C.parse({'duet': {'news': {'feeds': list(feeds), 'max': count}}}).news
    return NewsClient(cfg, opener=http)


def test_headlines_newest_first_deduplicated_capped():
    http = FakeHttp().on('a.example', RSS).on('b.example', ATOM)
    assert news(http).headlines() == ['Newest story with break', 'Atom middle story', 'Older story']
    assert [r.timeout for r in http.requests] == [10, 10]


def test_max_and_dash_cleaning_and_length_cap():
    long_title = b'<rss><channel><item><title>' + b'Word ' * 60 + b'</title></item><item><title>A \xe2\x80\x94 b -- c</title><pubDate>Mon, 30 Nov 2026 11:00:00 +0000</pubDate></item></channel></rss>'
    http = FakeHttp().on('a.example', long_title)
    out = news(http, feeds=('https://a.example/rss',), count=2).headlines()
    assert out[0] == 'A - b - c' and len(out[1]) <= 120
    assert all('—' not in t and '--' not in t for t in out)
    assert len(news(FakeHttp().on('a.example', RSS), feeds=('https://a.example/rss',), count=1).headlines()) == 1


def test_one_feed_failing_is_fine_all_failing_raises():
    partial = FakeHttp().on('a.example', http_error(500)).on('b.example', ATOM)
    assert news(partial).headlines() == ['Atom middle story', 'Older story']
    with pytest.raises(SourceError) as exc:
        news(FakeHttp().on('a.example', http_error(500)).on('b.example', timeout_error())).headlines()
    assert exc.value.category == 'http_500'


def test_oversized_response_and_hostile_xml_rejected():
    big = FakeHttp().on('a.example', b'<rss>' + b'x' * 1_100_000)
    with pytest.raises(SourceError) as exc:
        news(big, feeds=('https://a.example/rss',)).headlines()
    assert exc.value.category == 'bad_output'
    bomb = b'<?xml version="1.0"?><!DOCTYPE l [<!ENTITY a "aaaa">]><rss><channel><item><title>&a;</title></item></channel></rss>'
    with pytest.raises(SourceError):
        parse_feed(bomb)
    with pytest.raises(SourceError):
        parse_feed(b'<rss><unclosed>')


def test_no_links_in_output():
    http = FakeHttp().on('a.example', RSS)
    assert all('http' not in t for t in news(http, feeds=('https://a.example/rss',)).headlines())


# ---- gmail ----------------------------------------------------------------------------------

def gmail_runner(stdout, returncode=0, record=None):
    def run(argv, input=None, **kw):
        if record is not None:
            record.append(SimpleNamespace(argv=argv, input=input, kw=kw))
        return subprocess.CompletedProcess(argv, returncode, stdout.encode(), b'')
    return run


def test_gmail_contract():
    rows = {'ok': True, 'messages': [
        {'id': 'g1', 'from_name': 'Ann', 'from_addr': 'Ann@X.com', 'subject': 'Hi', 'date': '2026-11-30T05:00:00+00:00',
         'snippet': 's' * 900, 'unread': True},
        {'id': 'g2', 'unread': False}, {'subject': 'no id'}]}
    record = []
    source = GmailSource(['/opt/gmail-read'], runner=gmail_runner(json.dumps(rows), record=record))
    out = source.fetch()
    assert [m.uid for m in out] == ['g1', 'g2'] and out[0].from_addr == 'ann@x.com' and len(out[0].snippet) == 500
    assert out[0].unread and not out[1].unread
    assert json.loads(record[0].input) == {'since_hours': 48, 'max': 30}
    assert record[0].kw['timeout'] == 45 and record[0].kw['shell'] is False


def test_gmail_disabled_and_failures():
    assert not GmailSource([]).enabled and not GmailSource(None).enabled
    with pytest.raises(SourceError) as exc:
        GmailSource([]).fetch()
    assert exc.value.category == 'not_configured'
    cases = [(gmail_runner('', returncode=2), 'exit_code'), (gmail_runner('nope'), 'bad_output'),
             (gmail_runner('{"ok": true}'), 'bad_output'), (gmail_runner('{"ok": false}'), 'bad_output')]
    for runner, category in cases:
        with pytest.raises(SourceError) as exc:
            GmailSource(['/x'], runner=runner).fetch()
        assert exc.value.category == category

    def missing(argv, **kw):
        raise FileNotFoundError()

    def slow(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 45)

    for runner, category in ((missing, 'missing_binary'), (slow, 'timeout')):
        with pytest.raises(SourceError) as exc:
            GmailSource(['/x'], runner=runner).fetch()
        assert exc.value.category == category
