"""Parsers and renderers: citations from stored metadata, invented refs dropped, style and caps."""
import re
from datetime import datetime, timezone

import pytest

from butler.compose import ComposerError
from butler.duet import composer as K, obs as O, render as R

NOW = datetime(2026, 11, 30, 13, 0, tzinfo=timezone.utc)  # 07:00 America/Chicago
TZ = 'America/Chicago'


def mail(uid='1', name='Jane Doe', subject='Hello', addr='jane@x.com', date='2026-11-28T15:00:00+00:00', label='Lenley'):
    meta = {'account': 'one', 'label': label, 'folder': 'INBOX', 'uid': uid, 'sender_name': name, 'sender_addr': addr,
            'subject': subject, 'date': date}
    return O.Observation(O.key_mail('one', 'INBOX', uid, date), 'mail', meta)


def event(summary='Dentist', start='2026-11-30T15:00:00-06:00', all_day=False, kind='event'):
    meta = {'entity': 'calendar.family', 'label': 'Family', 'summary': summary, 'start': start, 'end': start,
            'all_day': all_day, 'kind': kind}
    return O.Observation(O.key_calendar('calendar.family', summary, start), 'calendar', meta)


def task(task_id=412, title='File taxes', due='2026-11-29'):
    return O.Observation(O.key_kanboard(task_id, due), 'kanboard',
                         {'task_id': task_id, 'project_id': 34, 'project': 'Personal', 'title': title, 'due': due})


@pytest.fixture
def refs():
    return K.assign_refs([mail('1'), mail('2', name='Bob'), event(), task()])


def line(ref, text, *extra):
    return {'ref': ref, 'line': text, **({'refs': list(extra)} if extra else {})}


def parse(refs, **sections):
    return K.parse_brief({'greeting': 'hi', 'sections': sections.pop('sections', {}), **sections}, refs)


def test_refs_are_code_made_by_source():
    refs = K.assign_refs([mail('1'), event(), mail('2'), task()])
    assert list(refs) == ['m1', 'c1', 'm2', 'k1']


def test_citations_rendered_from_stored_metadata(refs):
    parsed = parse(refs, sections={'needs_you': [line('m1', 'Jane asked about lunch'), line('k1', 'Taxes are overdue')],
                                   'heads_up': [line('c1', 'Dentist is at 15:00', 'm2')]})
    text = R.render_brief(parsed, refs, tz=TZ, now=NOW, address_as='Scarlett')
    assert '- Jane asked about lunch (Lenley inbox, Jane Doe, Nov 28)' in text
    assert '- Taxes are overdue (Kanboard: Personal #412)' in text
    assert '- Dentist is at 15:00 (Calendar: Family, Mon 15:00) (Lenley inbox, Bob, Nov 28)' in text


def test_invented_refs_dropped(refs):
    parsed = parse(refs, sections={'needs_you': [line('m9', 'ghost'), line('m1', 'real', 'x7', 'm2', 'k9')],
                                   'also': [line('zz', 'nope'), 'junk', {'line': 'no ref'}]},
                   offers=[line('m9', 'ghost offer'), line('m2', 'Draft a reply to Bob?')])
    assert [(l.ref, l.refs) for l in parsed.sections['needs_you']] == [('m1', ('m2',))]
    assert parsed.sections['also'] == []
    assert [o.text for o in parsed.offers] == ['Draft a reply to Bob?']


def test_model_written_trailing_citation_stripped(refs):
    parsed = parse(refs, sections={'needs_you': [line('m1', 'Jane asked about lunch (Gmail, Jane, Nov 1)')]})
    assert parsed.sections['needs_you'][0].text == 'Jane asked about lunch'
    text = R.render_brief(parsed, refs, tz=TZ, now=NOW)
    assert text.count('(') == 1 and 'Gmail' not in text


def test_ref_appears_once_first_section_wins_but_offers_may_reuse(refs):
    parsed = parse(refs, sections={'needs_you': [line('m1', 'first')], 'heads_up': [line('m1', 'second'), line('m2', 'third', 'm1')],
                                   'also': [line('m1', 'fourth')]}, offers=[line('m1', 'Draft a reply?'), line('m1', 'dup offer')])
    assert [l.text for l in parsed.sections['needs_you']] == ['first']
    assert [l.text for l in parsed.sections['heads_up']] == ['third'] and parsed.sections['heads_up'][0].refs == ()
    assert parsed.sections['also'] == []
    assert [o.text for o in parsed.offers] == ['Draft a reply?']


def test_section_and_offer_limits(refs):
    many = K.assign_refs([mail(str(i)) for i in range(1, 12)])
    lines = [line(r, f'item {r}') for r in many]
    parsed = K.parse_brief({'sections': {'needs_you': lines[:6], 'heads_up': lines[6:], 'also': []},
                            'offers': [line(r, f'offer {r}') for r in many]}, many)
    assert len(parsed.sections['needs_you']) == 3 and len(parsed.sections['heads_up']) == 4
    assert len(parsed.offers) == 3


def test_lines_are_cleaned_redacted_and_model_talk_dropped(refs):
    parsed = parse(refs, sections={'needs_you': [
        line('m1', 'Jane \U0001F600 wrote -- code is 483920 — call back'),
        line('m2', 'As an AI I think you should reply'),
        line('c1', 'Renew Google AI Pro today'),
        line('k1', '')]})
    texts = [l.text for l in parsed.sections['needs_you']]
    assert texts == ['Jane wrote - code is [redacted] - call back', 'Renew Google AI Pro today']
    assert K.finalize_line('x' * 400, 160).endswith('...') and len(K.finalize_line('x' * 400, 160)) <= 160


def test_brief_layout_weather_greeting_headlines_and_unreachable(refs):
    parsed = parse(refs, sections={'needs_you': [line('m1', 'Jane asked about lunch')], 'also': [line('c1', 'Dentist at 15:00')]},
                   offers=[line('m1', 'Draft a reply to Jane?')])
    text = R.render_brief(parsed, refs, tz=TZ, now=NOW, address_as='Scarlett',
                          weather='Weather: 18°C, cloudy. High 22, low 11, 30% rain.',
                          headlines=['Big story', 'Another -- one'], unreachable=['Kanboard', 'News'])
    assert text.splitlines()[:2] == ['Good morning, Scarlett. Mon, Nov 30.', 'Weather: 18°C, cloudy. High 22, low 11, 30% rain.']
    order = [text.index(t) for t in ('**Needs you today**', '**Also**', '**Want me to...**', '**Headlines**', "(couldn't reach")]
    assert order == sorted(order) and '**Heads up**' not in text
    assert '- Another - one' in text and text.endswith("(couldn't reach Kanboard, News)")
    for bad in ('--', '—', '–', '|', '’'):
        assert bad not in text.replace('|', '') or bad == '|'


def test_empty_sections_omitted_and_no_headlines_section_without_headlines(refs):
    text = R.render_brief(K.ParsedBrief(), refs, tz=TZ, now=NOW, address_as='')
    assert text == 'Good morning. Mon, Nov 30.'


def test_brief_cap_trims_also_then_headlines_then_offers_then_heads_up(refs):
    many = K.assign_refs([mail(str(i), name=f'Sender {i}', subject='S' * 100) for i in range(1, 30)])
    keys = list(many)
    parsed = K.ParsedBrief(sections={
        'needs_you': [K.Line(keys[0], 'N' * 150)], 'heads_up': [K.Line(keys[1], 'H' * 150), K.Line(keys[2], 'H' * 150)],
        'also': [K.Line(k, 'A' * 150) for k in keys[3:8]]}, offers=[K.Line(keys[8], 'O' * 110)])
    text = R.render_brief(parsed, many, tz=TZ, now=NOW, headlines=['T' * 100] * 3)
    assert len(text) <= 1900
    full = R.render_brief(parsed, many, tz=TZ, now=NOW, headlines=['T' * 100] * 3, limit=100000)
    assert len(full) > 1900 and '**Needs you today**' in text
    tiny = R.render_brief(parsed, many, tz=TZ, now=NOW, headlines=['T' * 100] * 3, limit=300)
    assert len(tiny) <= 300 and tiny.startswith('Good morning')


def test_pings_are_defanged_and_names_sanitized():
    refs = K.assign_refs([mail('1', name='@everyone **x** <@123>')])
    parsed = K.ParsedBrief(sections={'needs_you': [K.Line('m1', 'Ping @everyone and <@123456>')], 'heads_up': [], 'also': []})
    text = R.render_brief(parsed, refs, tz=TZ, now=NOW, headlines=['Hey @here'])
    assert '@everyone' not in text and '@here' not in text and '<@123' not in text and '**x**' not in text


def test_all_day_calendar_citation_in_brief():
    refs = K.assign_refs([event('Ann birthday', '2026-11-30T00:00:00-06:00', all_day=True)])
    parsed = K.ParsedBrief(sections={'needs_you': [], 'heads_up': [], 'also': [K.Line('c1', "It is Ann's birthday")]})
    assert "- It is Ann's birthday (Calendar: Family, Mon all day)" in R.render_brief(parsed, refs, tz=TZ, now=NOW)


def test_sweep_render_limits_and_citations(refs):
    parsed = K.ParsedSweep(opener='Quick one', items=[K.Line('m1', 'Jane wrote'), K.Line('c1', 'Dentist soon')],
                           offers=[K.Line('m1', 'Draft a reply?')])
    text = R.render_sweep(parsed, refs, tz=TZ, unreachable=['Kanboard'])
    assert text.startswith('Quick one\n\n- Jane wrote (Lenley inbox, Jane Doe, Nov 28)\n- Dentist soon (Calendar: Family, Mon 15:00)')
    assert '**Want me to...**\n- Draft a reply?' in text and text.endswith("(couldn't reach Kanboard)")
    big = K.ParsedSweep(items=[K.Line(r, 'x' * 190) for r in refs], offers=[K.Line('m1', 'o' * 100)] * 2)
    out = R.render_sweep(big, refs, tz=TZ)
    assert len(out) <= 900 and '- ' in out
    assert R.render_sweep(K.ParsedSweep(), refs, tz=TZ) == ''


def test_parse_triage_defaults_missing_refs_to_brief_never_now(refs):
    out = K.parse_triage({'items': [
        {'ref': 'm1', 'decision': 'now', 'needs_reply': True, 'urgent': True, 'reason': 'VIP \U0001F600 -- ask'},
        {'ref': 'm2', 'decision': 'shout'}, {'ref': 'zz', 'decision': 'now'}, {'ref': 'm1', 'decision': 'ignore'}, 5]}, refs)
    assert out['m1'] == {'decision': 'now', 'needs_reply': True, 'urgent': True, 'reason': 'VIP - ask'}
    assert out['m2']['decision'] == 'brief' and out['c1']['decision'] == 'brief' and out['k1']['decision'] == 'brief'
    assert 'zz' not in out and set(out) == set(refs)
    for bad in (None, [], {'items': 'x'}, {}):
        with pytest.raises(ComposerError):
            K.parse_triage(bad, refs)


def test_parse_sweep_write_validates(refs):
    parsed = K.parse_sweep_write({'opener': 'Hi -- you', 'items': [line('m1', 'a'), line('zz', 'b'), line('m2', 'c'), line('c1', 'd'),
                                                                   line('k1', 'e'), line('m1', 'dup')],
                                  'offers': [line('m1', 'x?'), line('m2', 'y?'), line('c1', 'z?')]}, refs)
    assert parsed.opener == 'Hi - you' and [i.ref for i in parsed.items] == ['m1', 'm2', 'c1', 'k1']
    assert len(parsed.offers) == 2
    with pytest.raises(ComposerError):
        K.parse_sweep_write({'items': [line('zz', 'nope')]}, refs)
    with pytest.raises(ComposerError):
        K.parse_sweep_write([], refs)


def test_template_brief_ordering_and_lines():
    conflict = event('Dentist', '2026-11-30T15:30:00-06:00', kind='conflict')
    conflict.meta.update(other_summary='Soccer', other_label='Family', other_start='2026-11-30T15:00:00-06:00')
    obs = [mail('1', name='Jane', subject='Lunch?'), mail('2', name='Boss', subject='Contract', addr='boss@corp.com'),
           event('Dentist', '2026-11-30T15:00:00-06:00'), event('Ann birthday', '2026-11-30T00:00:00-06:00', all_day=True),
           conflict, task(1, 'File taxes', '2026-11-29'), task(2, 'Call plumber', '2026-11-30'),
           task(3, 'Next thing', '2026-12-01'),
           O.Observation('f', 'followup', {'to_name': 'Bob', 'to_addr': 'bob@x.com', 'subject': 'Quote', 'sent_date': '2026-11-24T10:00:00+00:00'}),
           O.Observation('b', 'butler', {'title': 'Take meds', 'due_local': '09:00'})]
    refs = K.assign_refs(obs)
    parsed = K.template_brief(refs, tz=TZ, now=NOW, vip=['corp.com'])
    needs = [l.text for l in parsed.sections['needs_you']]
    assert needs == ['Boss: Contract', 'File taxes, overdue', 'Call plumber, due today']
    assert [l.text for l in parsed.sections['heads_up']] == ['Soccer overlaps Dentist']
    also = [l.text for l in parsed.sections['also']]
    assert len(also) == 5 and 'Jane: Lunch?' in also and 'Ann birthday, all day' in also
    text = R.render_brief(parsed, refs, tz=TZ, now=NOW, address_as='Scarlett')
    assert len(text) <= 1900 and '(Kanboard: Personal #1)' in text


def test_template_lines_are_redacted_and_screened():
    refs = K.assign_refs([mail('1', name='Bank', subject='Your code is 123456'), mail('2', subject='I am an AI')])
    parsed = K.template_brief(refs, tz=TZ, now=NOW)
    assert [l.text for l in parsed.sections['also']] == ['Bank: Your code is [redacted]']
    sweep = K.template_sweep(refs, tz=TZ, now=NOW)
    assert [l.text for l in sweep.items] == ['Bank: Your code is [redacted]']
