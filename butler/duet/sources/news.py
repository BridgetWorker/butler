"""Headlines from RSS or Atom feeds (brief only, code-only, no model, no links)."""
from __future__ import annotations

import re
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from ...compose import clean_text
from . import SourceError
from .calendar import _http_error_category  # noqa: F401  (shared HTTP mapping lives next to request_json)

TIMEOUT = 10
MAX_BYTES = 1_000_000
TITLE_LIMIT = 120
USER_AGENT = 'butler-duet/1.0'
_CTRL_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')


def _local(tag: str) -> str:
    return tag.rsplit('}', 1)[-1]


def _parse_date(value):
    text = str(value or '').strip()
    if not text:
        return None
    for parse in (lambda t: datetime.fromisoformat(t.replace('Z', '+00:00')), parsedate_to_datetime):
        try:
            parsed = parse(text)
        except (TypeError, ValueError):
            continue
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def parse_feed(raw: bytes) -> list[tuple]:
    """[(title, datetime|None)] in feed order. Raises SourceError('bad_output') on invalid or hostile XML."""
    head = raw[:4096].lower()
    if b'<!doctype' in head or b'<!entity' in raw.lower():
        raise SourceError('bad_output')  # no DTDs: blocks entity expansion attacks
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        raise SourceError('bad_output') from None
    out = []
    for node in root.iter():
        if _local(node.tag) not in ('item', 'entry'):
            continue
        title, when = '', None
        for child in node:
            name = _local(child.tag)
            if name == 'title' and not title:
                title = ''.join(child.itertext())
            elif name in ('pubDate', 'published', 'updated', 'date') and when is None:
                when = _parse_date(child.text)
        title = _CTRL_RE.sub('', title)
        if title.strip():
            out.append((title, when))
    return out


def _clean_title(title: str) -> str:
    return clean_text(' '.join(title.split()), TITLE_LIMIT)


class NewsClient:
    def __init__(self, cfg, *, opener=urllib.request.urlopen, timeout: float = TIMEOUT):
        self.cfg = cfg
        self.opener = opener
        self.timeout = timeout

    def _fetch_one(self, url: str) -> list[tuple]:
        import socket
        import urllib.error
        req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT, 'Accept': 'application/rss+xml, application/atom+xml, */*'})
        try:
            with self.opener(req, timeout=self.timeout) as resp:
                raw = resp.read(MAX_BYTES + 1)
        except urllib.error.HTTPError as exc:
            raise SourceError(_http_error_category(exc.code)) from None
        except (socket.timeout, TimeoutError):
            raise SourceError('timeout') from None
        except (urllib.error.URLError, OSError, ValueError):
            raise SourceError('network') from None
        if len(raw) > MAX_BYTES:
            raise SourceError('bad_output')
        return parse_feed(raw)

    def headlines(self) -> list[str]:
        """Newest titles across feeds, de-duplicated, sanitized, capped at cfg.max. Raises only if every feed failed."""
        collected, errors = [], []
        for url in self.cfg.feeds:
            try:
                for index, (title, when) in enumerate(self._fetch_one(url)):
                    collected.append((title, when, index))
            except SourceError as exc:
                errors.append(exc)
        if errors and len(errors) == len(self.cfg.feeds):
            raise errors[0]
        floor = datetime.min.replace(tzinfo=timezone.utc)
        collected.sort(key=lambda row: (row[1] or floor, -row[2]), reverse=True)
        out, seen = [], set()
        for title, _, _ in collected:
            clean = _clean_title(title)
            key = re.sub(r'[^a-z0-9]+', ' ', clean.lower()).strip()
            if not clean or key in seen:
                continue
            seen.add(key)
            out.append(clean)
            if len(out) >= self.cfg.max:
                break
        return out
