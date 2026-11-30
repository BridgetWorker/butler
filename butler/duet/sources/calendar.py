"""Home Assistant calendar events and weather. Secrets are read lazily from the configured env file."""
from __future__ import annotations

import json
import os
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from .. import config as duet_config
from . import SourceError

TIMEOUT = 15
UTC = timezone.utc

_CONDITIONS = {
    'clear-night': 'clear', 'sunny': 'sunny', 'cloudy': 'cloudy', 'partlycloudy': 'partly cloudy',
    'rainy': 'rainy', 'pouring': 'heavy rain', 'snowy': 'snowy', 'snowy-rainy': 'sleet', 'fog': 'foggy',
    'hail': 'hail', 'lightning': 'thunderstorms', 'lightning-rainy': 'thunderstorms', 'windy': 'windy',
    'windy-variant': 'windy', 'exceptional': 'unusual weather',
}


@dataclass(frozen=True)
class CalEvent:
    entity: str
    uid: str
    summary: str
    start: datetime          # aware; for all-day events midnight of the first day in the owner zone
    end: datetime
    all_day: bool


@dataclass(frozen=True)
class WeatherLine:
    text: str


def _http_error_category(code: int) -> str:
    return 'auth' if code in (401, 403) else f'http_{code}'


def request_json(opener, req, timeout):
    """Run a urllib request through `opener`, mapping every failure to a SourceError category."""
    try:
        with opener(req, timeout=timeout) as resp:
            raw = resp.read(2_000_000)
    except urllib.error.HTTPError as exc:
        raise SourceError(_http_error_category(exc.code)) from None
    except (socket.timeout, TimeoutError):
        raise SourceError('timeout') from None
    except urllib.error.URLError as exc:
        reason = getattr(exc, 'reason', None)
        raise SourceError('timeout' if isinstance(reason, (socket.timeout, TimeoutError)) else 'network') from None
    except (OSError, ValueError):
        raise SourceError('network') from None
    try:
        return json.loads(raw.decode('utf-8', 'replace') or 'null')
    except ValueError:
        raise SourceError('bad_output') from None


def _parse_when(node, tz):
    """(aware datetime, all_day) from a HA calendar start/end node (string or {dateTime|date})."""
    value = node
    if isinstance(node, dict):
        value = node.get('dateTime') or node.get('date')
    if not isinstance(value, str) or not value:
        return None, False
    if len(value) == 10:
        try:
            day = date.fromisoformat(value)
        except ValueError:
            return None, False
        return datetime(day.year, day.month, day.day, tzinfo=tz), True
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None, False
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=tz)), False


def _celsius(value, unit) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return (value - 32) * 5 / 9 if str(unit or '').strip().upper().startswith(('°F', 'F')) else float(value)


def _num(value):
    return None if isinstance(value, bool) or not isinstance(value, (int, float)) else value


class HassClient:
    def __init__(self, url: str, token: str, *, opener=urllib.request.urlopen, timeout: float = TIMEOUT):
        self.url = url.rstrip('/')
        self.token = token
        self.opener = opener
        self.timeout = timeout

    @classmethod
    def from_config(cls, cfg, *, opener=urllib.request.urlopen, timeout: float = TIMEOUT):
        if cfg is None:
            raise SourceError('not_configured')
        values = duet_config.read_env_file(cfg.env_file) if cfg.env_file else dict(os.environ)
        url, token = values.get(cfg.url_var, ''), values.get(cfg.token_var, '')
        if not url or not token or not url.startswith(('http://', 'https://')):
            raise SourceError('auth')
        return cls(url, token, opener=opener, timeout=timeout)

    def _request(self, path: str, *, data=None):
        headers = {'Authorization': f'Bearer {self.token}', 'Accept': 'application/json'}
        body = None
        if data is not None:
            body = json.dumps(data).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        req = urllib.request.Request(self.url + path, data=body, headers=headers,
                                     method='POST' if data is not None else 'GET')
        return request_json(self.opener, req, self.timeout)

    def calendar_events(self, entity: str, start: datetime, end: datetime, tz) -> list[CalEvent]:
        query = urllib.parse.urlencode({'start': start.isoformat(), 'end': end.isoformat()})
        data = self._request(f'/api/calendars/{urllib.parse.quote(entity, safe="._")}?{query}')
        if not isinstance(data, list):
            raise SourceError('bad_output')
        out = []
        for row in data:
            if not isinstance(row, dict):
                continue
            begin, all_day = _parse_when(row.get('start'), tz)
            finish, _ = _parse_when(row.get('end'), tz)
            if begin is None:
                continue
            summary = ' '.join(str(row.get('summary') or '').split())
            out.append(CalEvent(entity, str(row.get('uid') or summary), summary, begin,
                                finish or begin + timedelta(hours=1), all_day))
        return sorted(out, key=lambda e: (e.start, e.summary))

    def weather(self, entity: str) -> WeatherLine:
        """One line: `Weather: 18°C, cloudy. High 22, low 11, 30% rain.` The forecast half is dropped on an unknown shape."""
        state = self._request(f'/api/states/{urllib.parse.quote(entity, safe="._")}')
        if not isinstance(state, dict) or not isinstance(state.get('attributes'), dict):
            raise SourceError('bad_output')
        attrs = state['attributes']
        unit = attrs.get('temperature_unit')
        current = _celsius(attrs.get('temperature'), unit)
        condition = _CONDITIONS.get(str(state.get('state') or ''), str(state.get('state') or '').replace('-', ' ').replace('_', ' '))
        if current is None and not condition:
            raise SourceError('bad_output')
        head = 'Weather: '
        if current is not None:
            head += f'{round(current)}°C'
            head += f', {condition}' if condition and condition not in ('unknown', 'unavailable') else ''
        else:
            head += condition
        parts = [head + '.']
        try:
            forecast = self._forecast(entity)
        except SourceError:
            forecast = None
        if forecast:
            high = _celsius(_num(forecast.get('temperature')), unit)
            low = _celsius(_num(forecast.get('templow')), unit)
            rain = _num(forecast.get('precipitation_probability'))
            bits = []
            if high is not None:
                bits.append(f'High {round(high)}')
            if low is not None:
                bits.append(f'low {round(low)}')
            if rain is not None:
                bits.append(f'{round(rain)}% rain')
            if bits:
                parts.append(', '.join(bits) + '.')
        return WeatherLine(' '.join(parts))

    def _forecast(self, entity: str):
        data = self._request('/api/services/weather/get_forecasts?return_response',
                             data={'entity_id': entity, 'type': 'daily'})
        node = data.get('service_response') if isinstance(data, dict) else None
        node = node.get(entity) if isinstance(node, dict) else None
        rows = node.get('forecast') if isinstance(node, dict) else None
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            return rows[0]
        return None


def conflicts(events) -> list[tuple[CalEvent, CalEvent]]:
    """Overlapping timed events. All-day events are ignored; identical summary/start/end across calendars is a mirror."""
    timed = sorted((e for e in events if not e.all_day), key=lambda e: (e.start, e.end, e.entity, e.summary))
    unique, seen = [], set()
    for event in timed:  # mirrored copies of one event count once
        sig = (event.summary, event.start, event.end)
        if sig not in seen:
            seen.add(sig)
            unique.append(event)
    timed = unique
    out = []
    for i, first in enumerate(timed):
        for second in timed[i + 1:]:
            if second.start >= first.end:
                break
            if first.entity == second.entity and first.uid == second.uid and first.start == second.start:
                continue
            out.append((first, second))
    return out
