"""Sensitive-data redaction for outgoing lines and detection for guards.

Verification codes (4-8 digits near code/verification/OTP/passcode), passwords, card numbers (Luhn) and US SSNs
become "[redacted]".
"""
from __future__ import annotations

import re

REDACTED = '[redacted]'

_CODE = r'(?:\d{4,8}|\d{3}[- ]\d{3})'
_CODE_AFTER_KEYWORD = re.compile(
    r'(?i)\b((?:verification|security|confirmation|login|sign[- ]?in|one[- ]time)?\s*(?:code|otp|passcode|pin)\b'
    r'[^\n\d]{0,40}?)(?<![\d-])' + _CODE + r'(?![\d-])')
_CODE_BEFORE_KEYWORD = re.compile(
    r'(?i)(?<![\d-])' + _CODE + r'(?![\d-])(?=[^\n\d]{0,30}\b(?:is|as)\b[^\n\d]{0,30}\b(?:code|otp|passcode|pin)\b)')
_PASSWORD = re.compile(r'(?i)\b(password|passwd|pwd|passphrase)(\s*(?:is|:|=)\s*)(?!\[redacted\])(\S+)')
_CARD = re.compile(r'(?<![\d-])(?:\d[ -]?){12,18}\d(?![\d-])')
_SSN = re.compile(r'(?<![\d-])\d{3}[- ]\d{2}[- ]\d{4}(?![\d-])')


def luhn_ok(digits: str) -> bool:
    digits = ''.join(ch for ch in digits if ch.isdigit())
    if not 13 <= len(digits) <= 19:
        return False
    total = 0
    for index, ch in enumerate(reversed(digits)):
        n = int(ch)
        if index % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _card_sub(match):
    return REDACTED if luhn_ok(match.group(0)) else match.group(0)


def redact_text(text) -> str:
    out = str(text if text is not None else '')
    out = _CARD.sub(_card_sub, out)
    out = _SSN.sub(REDACTED, out)
    out = _PASSWORD.sub(lambda m: f'{m.group(1)}{m.group(2)}{REDACTED}', out)
    out = _CODE_AFTER_KEYWORD.sub(lambda m: f'{m.group(1)}{REDACTED}', out)
    out = _CODE_BEFORE_KEYWORD.sub(REDACTED, out)
    return out


def find_sensitive(text) -> list[str]:
    """Category names present in `text`: card, ssn, password, code."""
    value = str(text if text is not None else '')
    found = []
    if any(luhn_ok(m.group(0)) for m in _CARD.finditer(value)):
        found.append('card')
    if _SSN.search(value):
        found.append('ssn')
    if _PASSWORD.search(value):
        found.append('password')
    if _CODE_AFTER_KEYWORD.search(value) or _CODE_BEFORE_KEYWORD.search(value):
        found.append('code')
    return found
