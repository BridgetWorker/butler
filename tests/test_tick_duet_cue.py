"""A scheduled non-negotiable always cues on its first episode of the local day (no triage)."""
from datetime import timedelta

import pytest

from tests.tick_helpers import NOW, Env

SCHEDULED = {'daily_time': '11:00', 'grace_minutes': 10}


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    e.composer.triage_result = {'action': 'skip', 'snooze_minutes': 60, 'reason': 'just active'}
    return e


def test_first_scheduled_non_negotiable_bypasses_triage(env):
    env.add('Workout', metadata=SCHEDULED)
    out = env.tick()
    assert out
    assert 'triage' not in env.composer.calls
    assert env.composer.calls == ['write_discord']
    assert 'triage bypassed' in env.log()


def test_second_episode_uses_triage(env):
    env.add('Workout', metadata=SCHEDULED)
    assert env.tick()
    store = env.store()
    store.close_episode(env.episodes()[-1]['id'], 'no_answer', NOW + timedelta(minutes=5))
    store.close()
    assert env.tick(NOW + timedelta(minutes=70)) == ''
    assert env.composer.calls.count('triage') == 1  # skip decision honoured on the later episode


def test_unscheduled_non_negotiable_still_uses_triage(env):
    env.add('Take meds')
    assert env.tick() == ''
    assert env.composer.calls == ['triage']
    assert 'triage bypassed' not in env.log()


def test_commitment_with_daily_metadata_still_uses_triage(env):
    env.add('Call mom', kind='commitment', metadata=SCHEDULED)
    assert env.tick() == ''
    assert env.composer.calls == ['triage']


@pytest.mark.parametrize('changes', [
    {'paused': True}, {'notificationsEnabled': False}, {'dailyLimit': 0}, {'maxUnanswered': 1},
])
def test_bypass_still_respects_policy_gates(tmp_path, changes):
    env = Env(tmp_path, **changes)
    env.add('Workout', metadata=SCHEDULED)
    if 'maxUnanswered' in changes:
        store = env.store()
        store.note_wake_sent(NOW - timedelta(hours=3))
        store.close()
    assert env.tick() == ''
    assert env.composer.calls == []
    assert env.episodes() == []


def test_bypass_respects_quiet_hours(tmp_path):
    env = Env(tmp_path, quietEnabled=True, quietStart='11:00', quietEnd='13:00')
    env.add('Workout', metadata=SCHEDULED)
    assert env.tick() == '' and env.composer.calls == []


def test_bypass_respects_min_wake_gap(tmp_path):
    env = Env(tmp_path, minWakeGapMinutes=60)
    env.add('Workout', metadata=SCHEDULED)
    store = env.store()
    store.note_wake_sent(NOW - timedelta(minutes=10))
    store.close()
    assert env.tick() == '' and env.composer.calls == []
