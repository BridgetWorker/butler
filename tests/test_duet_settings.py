"""Duet preference and schedule settings: validation, model allowlist, list_changes, legacy files."""
import json

import pytest

from butler import settings as S
from butler.awareness import _MODEL_MUTABLE_KEYS, _PRIVACY_GATED_KEYS, register_awareness_and_controls


class Ctx:
    def __init__(self):
        self.tools = {}

    def register_tool(self, **kw):
        self.tools[kw['name']] = kw

    def register_hook(self, name, callback):
        pass


@pytest.fixture
def handler(tmp_path):
    ctx = Ctx()
    register_awareness_and_controls(ctx, directory=lambda: tmp_path)
    return ctx.tools['butler_controls']['handler']


def call(handler, **args):
    return json.loads(handler(args))


def test_defaults_are_valid_and_disabled():
    d = S.defaults()
    assert S.validate(d) == d
    assert d['briefEnabled'] is False and d['sweepEnabled'] is False
    assert (d['briefTime'], d['briefCatchupUntil']) == ('06:30', '11:00')
    assert (d['sweepIntervalMinutes'], d['sweepWindowStart'], d['sweepWindowEnd']) == (120, '07:00', '23:00')
    assert (d['sweepDailyLimit'], d['followupAfterDays'], d['followupMaxAgeDays']) == (6, 3, 14)


def test_new_keys_validate():
    base = S.defaults()
    ok = S.validate(dict(base, vipSenders=['Jane@Example.com', '@Corp.io', '*.big.org', 'jane@example.com'],
                         topics=['Invoice', 'Invoice', 'Google AI Pro'], calendars=['calendar.family'],
                         weatherEntity='weather.forecast_home'))
    assert ok['vipSenders'] == ['jane@example.com', 'corp.io', 'big.org']
    assert ok['topics'] == ['Invoice', 'Google AI Pro']  # case preserved, de-duplicated
    bad = [
        dict(vipSenders=['not an address']), dict(vipSenders='jane@example.com'), dict(vipSenders=[1]),
        dict(vipSenders=['a@b.co'] * 1 + [f'u{i}@x.com' for i in range(100)]),
        dict(vipSenders=['x' * 201 + '@a.com']), dict(topics=['bad\x00topic']), dict(topics=['']),
        dict(calendars=['family']), dict(calendars=['calendar.A']), dict(calendars=[f'calendar.c{i}' for i in range(31)]),
        dict(weatherEntity='forecast'), dict(briefEnabled='yes'), dict(sweepEnabled=1),
        dict(briefTime='6:30'), dict(briefTime='24:00'), dict(briefCatchupUntil='06:30'),
        dict(briefTime='12:00'), dict(sweepWindowStart='23:00'), dict(sweepWindowStart='07:00', sweepWindowEnd='07:00'),
        dict(sweepIntervalMinutes=59), dict(sweepIntervalMinutes=481), dict(sweepIntervalMinutes=True),
        dict(sweepDailyLimit=-1), dict(sweepDailyLimit=25), dict(followupAfterDays=0), dict(followupAfterDays=15),
        dict(followupMaxAgeDays=1), dict(followupMaxAgeDays=61), dict(followupAfterDays=14, followupMaxAgeDays=14),
    ]
    for patch in bad:
        with pytest.raises(ValueError):
            S.validate(dict(base, **patch))


def test_legacy_settings_file_loads_new_defaults(tmp_path):
    legacy = {k: v for k, v in S.defaults().items() if k in S._LEGACY_BASE_KEYS}
    (tmp_path / 'settings.json').write_text(json.dumps(legacy))
    loaded = S.load(tmp_path)
    assert loaded['vipSenders'] == [] and loaded['briefTime'] == '06:30' and loaded['sweepDailyLimit'] == 6


def test_model_mutable_new_keys_accepted_and_bounded(handler, tmp_path):
    out = call(handler, action='update', settings={
        'briefEnabled': True, 'briefTime': '07:15', 'sweepEnabled': True, 'sweepIntervalMinutes': 180,
        'sweepWindowStart': '08:00', 'sweepWindowEnd': '22:00', 'followupAfterDays': 5,
        'vipSenders': ['Boss@Work.com'], 'ignoreSenders': ['spam.example'], 'topics': ['Tax']})
    assert out['ok'] is True
    saved = S.load(tmp_path)
    assert saved['briefEnabled'] and saved['briefTime'] == '07:15' and saved['sweepIntervalMinutes'] == 180
    assert saved['vipSenders'] == ['boss@work.com'] and saved['topics'] == ['Tax']
    for patch in ({'sweepIntervalMinutes': 10}, {'briefTime': '99:00'}, {'followupAfterDays': 50},
                  {'vipSenders': ['nonsense']}, {'sweepWindowStart': '23:30'}):
        assert call(handler, action='update', settings=patch)['ok'] is False
    assert S.load(tmp_path)['sweepIntervalMinutes'] == 180


@pytest.mark.parametrize('key,value', [
    ('calendars', ['calendar.family']), ('weatherEntity', 'weather.home'), ('briefCatchupUntil', '12:00'),
    ('sweepDailyLimit', 3), ('followupMaxAgeDays', 20),
])
def test_owner_only_keys_rejected_from_model_path(handler, tmp_path, key, value):
    assert key in _PRIVACY_GATED_KEYS and key not in _MODEL_MUTABLE_KEYS
    out = call(handler, action='update', settings={key: value})
    assert out['ok'] is False and key in out['error']
    assert S.load(tmp_path)[key] == S.defaults()[key]
    # the owner path (admin CLI / dashboard) can set them
    S.save(tmp_path, dict(S.load(tmp_path), **{key: value}))
    assert S.load(tmp_path)[key] == value


def test_schema_exposes_bounded_duet_properties():
    ctx = Ctx()
    register_awareness_and_controls(ctx, directory=lambda: None)
    top = ctx.tools['butler_controls']['schema']['properties']
    props = top['settings']['properties']
    assert props['vipSenders'] == {'type': 'array', 'maxItems': 100, 'items': {'type': 'string', 'maxLength': 200}}
    assert props['sweepIntervalMinutes'] == {'type': 'integer', 'minimum': 60, 'maximum': 480}
    assert props['briefTime']['pattern'].startswith('^')
    assert set(top['list_changes']['properties']) == {'vipSenders', 'ignoreSenders', 'topics'}


def test_list_changes_add_remove(handler, tmp_path):
    S.save(tmp_path, dict(S.defaults(), vipSenders=['a@x.com', 'b@x.com']))
    out = call(handler, action='update', list_changes={'vipSenders': {'add': ['C@X.com', 'a@x.com'], 'remove': ['B@x.com']}})
    assert out['ok'] is True
    assert S.load(tmp_path)['vipSenders'] == ['a@x.com', 'c@x.com']
    out = call(handler, action='update', list_changes={'topics': {'add': ['Tax'], 'remove': ['missing']}},
               settings={'briefEnabled': True})
    assert out['ok'] and S.load(tmp_path)['topics'] == ['Tax'] and S.load(tmp_path)['briefEnabled'] is True
    for bad in ({'calendars': {'add': ['calendar.x']}}, {'vipSenders': {'add': ['junk']}},
                {'vipSenders': {'add': 'a@x.com'}}, {'vipSenders': {'zap': []}}, {}):
        assert call(handler, action='update', list_changes=bad)['ok'] is False
    assert S.load(tmp_path)['vipSenders'] == ['a@x.com', 'c@x.com']
    assert call(handler, action='update')['ok'] is False


def test_unrelated_update_path_still_works(handler, tmp_path):
    assert call(handler, action='update', settings={'tone': 'Direct'})['ok'] is True
    assert S.load(tmp_path)['tone'] == 'Direct'
    assert call(handler, action='update', settings={'activityEnabled': True})['ok'] is False
