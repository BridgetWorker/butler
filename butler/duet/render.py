"""Code-side rendering of the brief and the sweep message: citations, redaction, style and length caps.

Layout rules: Discord markdown, no tables, no emoji, 24-hour times, no `--`, no em or en dashes, no pings, and
no line that talks about itself as an AI. Citations are built from stored observation metadata only.
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from ..compose import clean_text, discord_safe, mentions_model
from . import obs as O
from .redact import redact_text

BRIEF_LIMIT = 1900
SWEEP_LIMIT = 900
HEADLINE_LIMIT = 120
CITATION_LIMIT = 120


def _cite(obs, tz: str) -> str:
    return clean_text(O.render_citation(obs, tz), CITATION_LIMIT)


def _line(parsed_line, refs: dict, tz: str) -> str:
    cites = [_cite(refs[r], tz) for r in (parsed_line.ref, *parsed_line.refs) if r in refs]
    return ' '.join([parsed_line.text, *[c for c in cites if c]])


def greeting(address_as: str, now: datetime, tz: str) -> str:
    local = now.astimezone(ZoneInfo(tz or 'UTC'))
    name = clean_text(address_as, 40)
    head = f'Good morning, {name}.' if name else 'Good morning.'
    return f'{head} {local.strftime("%a, %b %-d")}.'


def unreachable_line(labels) -> str:
    names = [clean_text(label, 40) for label in labels if label]
    return '' if not names else f"(couldn't reach {', '.join(names)})"


def _headlines(titles) -> list[str]:
    out = []
    for title in titles or ():
        text = redact_text(clean_text(title, HEADLINE_LIMIT))
        if text:
            out.append(text)
    return out


def _bullets(lines) -> list[str]:
    return [f'- {line}' for line in lines]


def render_brief(parsed, refs: dict, *, tz: str, now: datetime, address_as: str = '', weather: str = '',
                 headlines=(), unreachable=(), quiet_note: str = '', limit: int = BRIEF_LIMIT) -> str:
    """Brief text, at most `limit` chars. Empty sections are omitted. Greeting and weather are written by code."""
    sections = {
        'needs_you': [_line(l, refs, tz) for l in parsed.sections.get('needs_you', [])],
        'heads_up': [_line(l, refs, tz) for l in parsed.sections.get('heads_up', [])],
        'also': [_line(l, refs, tz) for l in parsed.sections.get('also', [])],
        'offers': [l.text for l in parsed.offers],
        'headlines': _headlines(headlines),
    }
    sections = {k: [l for l in v if not mentions_model(l)] for k, v in sections.items()}
    head = [greeting(address_as, now, tz)]
    weather_line = redact_text(clean_text(weather, 160)) if weather else ''
    if weather_line:
        head.append(weather_line)
    tail = unreachable_line(unreachable)
    note = clean_text(quiet_note, 80) if quiet_note and not any(sections.values()) else ''
    titles = (('needs_you', '**Needs you today**'), ('heads_up', '**Heads up**'), ('also', '**Also**'),
              ('offers', '**Want me to...**'), ('headlines', '**Headlines**'))

    def build() -> str:
        blocks = ['\n'.join(head)]
        if note:
            blocks.append(note)
        for key, title in titles:
            if sections[key]:
                blocks.append('\n'.join([title, *_bullets(sections[key])]))
        if tail:
            blocks.append(tail)
        return discord_safe('\n\n'.join(blocks))

    text = build()
    for key in ('also', 'headlines', 'offers', 'heads_up'):  # trim order: least important first
        while len(text) > limit and sections[key]:
            sections[key].pop()
            text = build()
    if len(text) > limit:
        text = text[: limit - 3].rstrip() + '...'
    return text


def render_sweep(parsed, refs: dict, *, tz: str, unreachable=(), limit: int = SWEEP_LIMIT) -> str:
    """Check-in text, at most `limit` chars, 1 to 4 items and at most 2 offers."""
    items = [l for l in (_line(i, refs, tz) for i in parsed.items) if not mentions_model(l)]
    offers = [o.text for o in parsed.offers if not mentions_model(o.text)]
    opener = parsed.opener if parsed.opener and not mentions_model(parsed.opener) else ''
    tail = unreachable_line(unreachable)

    def build() -> str:
        blocks = []
        if opener:
            blocks.append(opener)
        blocks.append('\n'.join(_bullets(items)))
        if offers:
            blocks.append('\n'.join(['**Want me to...**', *_bullets(offers)]))
        if tail:
            blocks.append(tail)
        return discord_safe('\n\n'.join(blocks))

    text = build()
    while len(text) > limit and offers:
        offers.pop()
        text = build()
    while len(text) > limit and len(items) > 1:
        items.pop()
        text = build()
    if len(text) > limit:
        text = text[: limit - 3].rstrip() + '...'
    return text if items else ''
