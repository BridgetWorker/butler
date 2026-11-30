"""Sender classification for mail: ignore list, automated senders, VIPs."""
from __future__ import annotations

import re

_AUTOMATED_RE = re.compile(
    r'(?i)(?:no[-_.]?reply|do[-_.]?not[-_.]?reply|donotreply|mailer-daemon|postmaster)')


def _clean(addr) -> str:
    text = str(addr or '').strip().lower()
    if '<' in text and '>' in text:
        text = text[text.index('<') + 1:text.index('>')]
    return text.strip()


def sender_matches(addr, patterns) -> bool:
    """Case-insensitive. A pattern is a full address or a domain; a domain also matches its subdomains."""
    address = _clean(addr)
    if '@' not in address:
        return False
    domain = address.rsplit('@', 1)[1]
    for raw in patterns or ():
        pattern = _clean(raw)
        for prefix in ('*.', '@'):
            if pattern.startswith(prefix):
                pattern = pattern[len(prefix):]
        if not pattern:
            continue
        if '@' in pattern:
            if address == pattern:
                return True
        elif domain == pattern or domain.endswith('.' + pattern):
            return True
    return False


def is_automated(addr) -> bool:
    address = _clean(addr)
    if '@' not in address:
        return False
    local = address.rsplit('@', 1)[0]
    return bool(_AUTOMATED_RE.search(local)) or local.startswith('notification')


def classify_sender(addr, vip, ignore) -> str:
    """'ignore' | 'vip' | 'automated' | 'normal'. Ignore always wins; a VIP is never dropped as automated."""
    if sender_matches(addr, ignore):
        return 'ignore'
    if sender_matches(addr, vip):
        return 'vip'
    if is_automated(addr):
        return 'automated'
    return 'normal'
