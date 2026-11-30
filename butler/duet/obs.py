"""Observations: normalized facts from sources with stable keys and code-rendered citations."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

SOURCES = ('mail', 'calendar', 'kanboard', 'followup', 'butler')
SUBJECT_LIMIT = 120
_NAME_STRIP_RE = re.compile(r'[\[\]()<>*_~|`]')


@dataclass
class Observation:
    key: str
    source: str
    meta: dict = field(default_factory=dict)
    status: str = 'new'
    decision: str = ''
    needs_reply: bool = False
    first_seen_at: str = ''
    reported_day: str = ''


def _sha(*parts) -> str:
    return hashlib.sha256('|'.join(str(p) for p in parts).encode('utf-8')).hexdigest()


def key_mail(account, folder, uid, date) -> str:
    return _sha(account, folder, uid, date)


def key_calendar(entity, uid_or_summary, start) -> str:
    return _sha(entity, uid_or_summary, start)


def key_kanboard(task_id, date_due) -> str:
    return _sha(task_id, date_due)


def key_followup(account, uid) -> str:
    return _sha('followup', account, uid)


def key_conflict(key_a, key_b) -> str:
    first, second = sorted((key_a, key_b))
    return _sha('conflict', first, second)


def key_butler(item_id, local_day) -> str:
    return _sha('butler', item_id, local_day)


def short(text, limit: int = SUBJECT_LIMIT) -> str:
    value = ' '.join(str(text or '').split())
    return value if len(value) <= limit else value[:limit].rstrip()


def safe_name(name, limit: int = 40) -> str:
    """Display name for a citation: no markdown or bracket characters, bounded, no pings."""
    text = ' '.join(_NAME_STRIP_RE.sub(' ', str(name or '')).split())
    text = text.replace('@', '')
    return text[:limit].rstrip()


def _parse(value):
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _local(value, tz):
    parsed = _parse(value)
    if parsed is None:
        return None
    zone = ZoneInfo(tz) if isinstance(tz, str) and tz else None
    if parsed.tzinfo is None:
        return parsed
    return parsed.astimezone(zone) if zone else parsed


def render_citation(obs: Observation, tz: str = 'UTC') -> str:
    """Source tag built from stored metadata only; the model never writes or sees it."""
    meta = obs.meta or {}
    source = obs.source
    if source == 'mail':
        when = _local(meta.get('date'), tz)
        date_text = when.strftime('%b %-d') if when else ''
        who = safe_name(meta.get('sender_name') or meta.get('sender_addr', '').split('@')[0])
        parts = [f'{safe_name(meta.get("label") or meta.get("account") or "Mail")} inbox']
        parts += [p for p in (who, date_text) if p]
        return '(' + ', '.join(parts) + ')'
    if source == 'calendar':
        label = safe_name(meta.get('label') or meta.get('entity') or 'Calendar')
        if meta.get('all_day'):
            when = _local(meta.get('start'), tz)
            day = when.strftime('%a') + ' ' if when else ''
            return f'(Calendar: {label}, {day}all day)'
        when = _local(meta.get('start'), tz)
        return f'(Calendar: {label}, {when.strftime("%a %H:%M")})' if when else f'(Calendar: {label})'
    if source == 'kanboard':
        project = safe_name(meta.get('project') or f'Project {meta.get("project_id", "")}'.strip())
        return f'(Kanboard: {project} #{meta.get("task_id", "")})'
    if source == 'followup':
        when = _local(meta.get('sent_date'), tz)
        who = safe_name(meta.get('to_name') or meta.get('to_addr', '').split('@')[0])
        date_text = f' on {when.strftime("%b %-d")}' if when else ''
        return f'(You emailed {who}{date_text}, no reply)'
    if source == 'butler':
        return f'(Butler: {safe_name(meta.get("title", ""))})'
    return ''
