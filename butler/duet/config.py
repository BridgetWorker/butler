"""Host config for Duet: `plugins.entries.butler.settings.duet`. Missing or invalid sections disable that feature.

Secrets (Home Assistant token, Kanboard token) are read lazily at call time from the configured files and are
never stored in settings, logs, prompts or tool results.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from .. import escalation

# The assistant's own inbox must never be read by Duet.
FORBIDDEN_ACCOUNTS = frozenset({'bridget'})
_ACCOUNT_NAME_RE = re.compile(r'^[A-Za-z0-9._-]{1,40}$')
_ENTITY_RE = re.compile(r'^calendar\.[a-z0-9_]+$')
_VAR_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,63}$')
MAX_NEWS_FEEDS = 5


@dataclass(frozen=True)
class MailAccount:
    name: str
    label: str
    address: str = ''
    signature: str = ''


@dataclass(frozen=True)
class MailConfig:
    himalaya_bin: str
    page_size: int
    accounts: tuple
    send_command: tuple = ()


@dataclass(frozen=True)
class CalendarConfig:
    env_file: str = ''
    url_var: str = 'HASS_URL'
    token_var: str = 'HASS_TOKEN'
    labels: dict = field(default_factory=dict)


@dataclass(frozen=True)
class KanboardConfig:
    url: str
    token_file: str
    read_project_ids: tuple
    owner_user_id: int = 1
    swimlane_id: int = 1


@dataclass(frozen=True)
class GmailConfig:
    command: tuple


@dataclass(frozen=True)
class NewsConfig:
    feeds: tuple
    max: int = 3


@dataclass(frozen=True)
class DuetConfig:
    mail: MailConfig | None = None
    calendar: CalendarConfig | None = None
    kanboard: KanboardConfig | None = None
    gmail: GmailConfig | None = None
    news: NewsConfig | None = None
    warnings: tuple = ()

    def account(self, name: str):
        if self.mail is None:
            return None
        return next((a for a in self.mail.accounts if a.name == name), None)


def _is_int(value) -> bool:
    return type(value) is int


def _http_url(value) -> bool:
    if not isinstance(value, str) or len(value) > 500:
        return False
    parsed = urlparse(value)
    return parsed.scheme in ('http', 'https') and bool(parsed.netloc)


def _abs_path(value) -> bool:
    return isinstance(value, str) and value.startswith('/') and '\x00' not in value


def _parse_mail(node, warnings):
    if not isinstance(node, dict):
        return None
    binary = node.get('himalaya_bin')
    if not _abs_path(binary):
        warnings.append('mail: himalaya_bin must be an absolute path')
        return None
    page = node.get('page_size', 30)
    if not _is_int(page) or not 1 <= page <= 100:
        warnings.append('mail: page_size must be 1-100')
        page = 30
    accounts, seen = [], set()
    for raw in node.get('accounts') or []:
        if not isinstance(raw, dict):
            continue
        name = raw.get('name')
        if not isinstance(name, str) or not _ACCOUNT_NAME_RE.fullmatch(name) or name.lower() in FORBIDDEN_ACCOUNTS:
            warnings.append('mail: an account was rejected')
            continue
        if name in seen:
            continue
        seen.add(name)
        label = raw.get('label') if isinstance(raw.get('label'), str) and raw.get('label').strip() else name
        address = raw.get('address') if isinstance(raw.get('address'), str) else ''
        signature = raw.get('signature') if isinstance(raw.get('signature'), str) else ''
        accounts.append(MailAccount(name, label.strip()[:40], address.strip().lower(), signature.strip()[:120]))
    if not accounts:
        return None
    send = node.get('send_command')
    return MailConfig(binary, page, tuple(accounts), tuple(send) if escalation.valid_command(send) else ())


def _parse_calendar(node, warnings):
    if not isinstance(node, dict) or not node:
        return None
    env_file = node.get('env_file', '')
    if env_file and not _abs_path(env_file):
        warnings.append('calendar: env_file must be an absolute path')
        return None
    url_var, token_var = node.get('url_var', 'HASS_URL'), node.get('token_var', 'HASS_TOKEN')
    if not (isinstance(url_var, str) and _VAR_RE.fullmatch(url_var) and isinstance(token_var, str)
            and _VAR_RE.fullmatch(token_var)):
        warnings.append('calendar: invalid variable names')
        return None
    labels = {}
    raw_labels = node.get('labels')
    if isinstance(raw_labels, dict):
        for entity, label in raw_labels.items():
            if isinstance(entity, str) and _ENTITY_RE.fullmatch(entity) and isinstance(label, str) and label.strip():
                labels[entity] = label.strip()[:40]
    return CalendarConfig(env_file or '', url_var, token_var, labels)


def _parse_kanboard(node, warnings):
    if not isinstance(node, dict) or not node:
        return None
    if not _http_url(node.get('url')) or not _abs_path(node.get('token_file')):
        warnings.append('kanboard: url and token_file are required')
        return None
    ids = node.get('read_project_ids')
    if not isinstance(ids, list) or not ids or not all(_is_int(i) and i > 0 for i in ids):
        warnings.append('kanboard: read_project_ids must be a list of project ids')
        return None
    owner_id = node.get('owner_user_id', 1)
    swimlane = node.get('swimlane_id', 1)
    if not _is_int(owner_id) or owner_id < 1 or not _is_int(swimlane) or swimlane < 1:
        warnings.append('kanboard: invalid owner_user_id or swimlane_id')
        return None
    return KanboardConfig(node['url'], node['token_file'], tuple(ids[:10]), owner_id, swimlane)


def _parse_gmail(node, warnings):
    if not isinstance(node, dict):
        return None
    command = node.get('command')
    if not escalation.valid_command(command):
        return None  # empty or unset means disabled
    return GmailConfig(tuple(command))


def _parse_news(node, warnings):
    if not isinstance(node, dict):
        return None
    feeds = [f for f in (node.get('feeds') or []) if _http_url(f)]
    if not feeds:
        return None
    count = node.get('max', 3)
    if not _is_int(count) or not 1 <= count <= 10:
        warnings.append('news: max must be 1-10')
        count = 3
    return NewsConfig(tuple(dict.fromkeys(feeds))[:MAX_NEWS_FEEDS], count)


def parse(host) -> DuetConfig:
    """Parse the `duet` host section. Anything missing or invalid disables only that feature."""
    node = host.get('duet') if isinstance(host, dict) else None
    if not isinstance(node, dict):
        return DuetConfig()
    warnings: list[str] = []
    return DuetConfig(
        mail=_parse_mail(node.get('mail'), warnings),
        calendar=_parse_calendar(node.get('calendar'), warnings),
        kanboard=_parse_kanboard(node.get('kanboard'), warnings),
        gmail=_parse_gmail(node.get('gmail'), warnings),
        news=_parse_news(node.get('news'), warnings),
        warnings=tuple(warnings),
    )


def read_env_file(path) -> dict:
    """Parse KEY=VALUE lines (optional `export`, optional quotes). Returns {} when unreadable. Never logged."""
    out = {}
    try:
        text = Path(path).read_text(encoding='utf-8', errors='replace')
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        if line.startswith('export '):
            line = line[len('export '):].lstrip()
        key, _, value = line.partition('=')
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in '"\'':
            value = value[1:-1]
        out[key.strip()] = value
    return out


def read_secret_file(path) -> str:
    try:
        return Path(path).read_text(encoding='utf-8').strip()
    except OSError:
        return ''
