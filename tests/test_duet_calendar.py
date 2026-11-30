from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import pytest

from butler.duet import config as C
from butler.duet.sources import SourceError, calendar as cal
from tests.duet_helpers import FakeHttp, http_error

CHI = ZoneInfo('America/Chicago')
URL = 'http://ha.local:8123'


def client(http):
    return cal.HassClient(URL, 'tok', opener=http)


def ev(entity, summary, start, end, uid=None):
    return cal.CalEvent(entity, uid or summary, summary, start, end, False)


def at(h, m=0, day=30):
    return datetime(2026, 11, day, h, m, tzinfo=CHI)


def test_events_request_url_headers_and_parse():
    http = FakeHttp().on('/api/calendars/calendar.family', [
        {'summary': 'Dentist', 'start': {'dateTime': '2026-11-30T15:00:00-06:00'}, 'end': {'dateTime': '2026-11-30T16:00:00-06:00'}, 'uid': 'u1'},
        {'summary': "Ann's birthday", 'start': {'date': '2026-11-30'}, 'end': {'date': '2026-12-01'}},
        {'summary': 'String times', 'start': '2026-11-30T09:00:00+00:00', 'end': '2026-11-30T09:30:00+00:00'},
        {'summary': 'bad', 'start': 'nope'}, 'junk',
    ])
    start = datetime(2026, 11, 30, 0, 0, tzinfo=CHI)
    events = client(http).calendar_events('calendar.family', start, start + timedelta(days=2), CHI)
    (req,) = http.requests
    assert req.headers['authorization'] == 'Bearer tok'
    query = parse_qs(urlparse(req.url).query)
    assert query['start'] == ['2026-11-30T00:00:00-06:00']  # '+'/'-' offsets survive URL encoding
    assert [e.summary for e in events] == ["Ann's birthday", 'String times', 'Dentist']
    assert events[0].all_day and events[0].start == datetime(2026, 11, 30, tzinfo=CHI)
    assert not events[2].all_day and events[2].uid == 'u1' and events[2].start.hour == 15


def test_plus_offset_is_percent_encoded():
    http = FakeHttp().on('/api/calendars/', [])
    start = datetime(2026, 11, 30, 0, 0, tzinfo=timezone(timedelta(hours=2)))
    client(http).calendar_events('calendar.x', start, start + timedelta(days=1), CHI)
    assert '%2B02%3A00' in http.requests[0].url and '+02' not in http.requests[0].url


@pytest.mark.parametrize('failure, category', [(http_error(401), 'auth'), (http_error(404), 'http_404'), ('{bad', 'bad_output'),
                                               ({'a': 1}, 'bad_output')])
def test_calendar_errors(failure, category):
    with pytest.raises(SourceError) as exc:
        client(FakeHttp().on('/api/calendars/', failure)).calendar_events('calendar.x', at(0), at(23), CHI)
    assert exc.value.category == category


def test_conflicts_overlap_mirror_and_all_day():
    a = ev('calendar.family', 'Soccer', at(15), at(16))
    b = ev('calendar.lenley', 'Dentist', at(15, 30), at(16, 30))
    c = ev('calendar.lenley', 'Later', at(16, 30), at(17))   # touching, not overlapping
    mirror = ev('calendar.other', 'Soccer', at(15), at(16))  # same summary and times: a mirror
    allday = cal.CalEvent('calendar.birthdays', 'u', 'Birthday', at(0), at(0, day=1) + timedelta(days=0), True)
    pairs = cal.conflicts([c, b, a, mirror, allday])
    assert [(x.summary, y.summary) for x, y in pairs] == [('Soccer', 'Dentist')]
    assert cal.conflicts([a, mirror]) == [] and cal.conflicts([]) == []


def test_all_day_events_are_excluded_from_conflicts():
    day = cal.CalEvent('calendar.b', 'u', 'Birthday', at(0), at(23), True)
    assert cal.conflicts([day, ev('calendar.f', 'Meeting', at(10), at(11))]) == []


def weather_http(state, forecast=None):
    http = FakeHttp().on('/api/states/weather.home', state)
    if forecast is not None:
        http.on('get_forecasts', forecast)
    return http


STATE = {'state': 'partlycloudy', 'attributes': {'temperature': 18.4, 'temperature_unit': '°C'}}
FORECAST = {'service_response': {'weather.home': {'forecast': [
    {'datetime': 'x', 'temperature': 22.2, 'templow': 11, 'precipitation_probability': 30}]}}}


def test_weather_line_uses_degree_sign_and_forecast():
    http = weather_http(STATE, FORECAST)
    assert client(http).weather('weather.home').text == 'Weather: 18°C, partly cloudy. High 22, low 11, 30% rain.'
    post = http.requests[1]
    assert post.method == 'POST' and post.url.endswith('/api/services/weather/get_forecasts?return_response')
    assert b'"daily"' in post.body and b'weather.home' in post.body


def test_weather_converts_fahrenheit_to_celsius():
    state = {'state': 'sunny', 'attributes': {'temperature': 64.4, 'temperature_unit': '°F'}}
    forecast = {'service_response': {'weather.home': {'forecast': [{'temperature': 71.6, 'templow': 50}]}}}
    assert client(weather_http(state, forecast)).weather('weather.home').text == 'Weather: 18°C, sunny. High 22, low 10.'


@pytest.mark.parametrize('forecast', [http_error(500), {'unexpected': 1}, {'service_response': {}}, '{bad', None])
def test_unknown_forecast_shape_keeps_current_conditions(forecast):
    http = weather_http(STATE, forecast)
    assert client(http).weather('weather.home').text == 'Weather: 18°C, partly cloudy.'


def test_weather_bad_state_raises():
    with pytest.raises(SourceError):
        client(weather_http({'attributes': 'x'})).weather('weather.home')
    with pytest.raises(SourceError):
        client(weather_http(http_error(401))).weather('weather.home')


def test_from_config_reads_env_file_lazily(tmp_path):
    env = tmp_path / 'env'
    cfg = C.parse({'duet': {'calendar': {'env_file': str(env)}}}).calendar
    with pytest.raises(SourceError) as exc:
        cal.HassClient.from_config(cfg)
    assert exc.value.category == 'auth'
    env.write_text('HASS_URL=http://ha:8123/\nHASS_TOKEN=abc\n')
    client_ = cal.HassClient.from_config(cfg)
    assert client_.url == 'http://ha:8123' and client_.token == 'abc'
    with pytest.raises(SourceError) as exc:
        cal.HassClient.from_config(None)
    assert exc.value.category == 'not_configured'
