"""Part 2: external tick, escalation episodes, inbox, locks, dry run."""
import json
import os
from datetime import timedelta

import pytest

from butler import inbox, tick as tick_module
from butler.compose import ComposerError
from butler.phone import PhoneStore
from tests.tick_helpers import NOW, PHONE, Env


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def minutes(n):
    return NOW + timedelta(minutes=n)


# ---- discord check-in ------------------------------------------------------------------------

def test_due_item_sends_exactly_one_discord_message(env):
    env.add('Take meds')
    out = env.tick()
    assert out == 'Hi Scar, did you take your meds? <3'
    assert env.composer.calls == ['triage', 'write_discord']
    (episode,) = env.episodes()
    assert episode['status'] == 'open' and episode['stage'] == 'discord' and episode['episode_no'] == 1
    assert env.sms.calls == [] and env.call.calls == []
    # the next tick (same minute) is idempotent: item is in an open episode, nothing more is said
    assert env.tick(minutes(2)) == ''
    assert len(env.episodes()) == 1 and env.composer.calls.count('write_discord') == 1


def test_nothing_due_prints_nothing_and_calls_nothing(env):
    env.add('Later', due=NOW + timedelta(hours=3))
    assert env.tick() == ''
    assert env.composer.calls == [] and env.episodes() == []


def test_future_daily_item_is_not_due(env):
    env.add('Meds tomorrow', due=NOW + timedelta(days=1))
    assert env.tick() == ''


def test_daily_cap_blocks_new_checkins(tmp_path):
    env = Env(tmp_path, dailyLimit=1)
    env.add('One')
    env.add('Two', due=minutes(30))
    assert env.tick() != ''
    for item in env.episodes():
        store = env.store()
        store.close_episode(item['id'], 'engaged', minutes(1))
        store.close()
    assert env.tick(minutes(40)) == ''
    assert 'daily_limit_reached' in env.log()


def test_min_wake_gap_blocks_second_checkin(tmp_path):
    env = Env(tmp_path, minWakeGapMinutes=30)
    env.add('One')
    env.add('Two', due=minutes(10))
    assert env.tick() != ''
    assert env.tick(minutes(15)) == ''
    assert 'min_wake_gap' in env.log()
    assert env.tick(minutes(31)) != ''


def test_max_unanswered_blocks_until_owner_replies(tmp_path):
    env = Env(tmp_path, maxUnanswered=1)
    env.add('One')
    env.add('Two', due=minutes(10))
    assert env.tick() != ''
    assert env.tick(minutes(20)) == ''
    assert 'max_unanswered' in env.log()


def test_paused_and_notifications_off_block_everything(tmp_path):
    env = Env(tmp_path, paused=True)
    env.add('One')
    assert env.tick() == '' and env.composer.calls == []
    env.settings(paused=False, notificationsEnabled=False)
    assert env.tick() == '' and env.composer.calls == []


def test_quiet_hours_block_checkin(tmp_path):
    env = Env(tmp_path, quietEnabled=True, quietStart='11:00', quietEnd='13:00')  # 12:00 local is quiet
    env.add('One')
    assert env.tick() == ''
    assert 'quiet_hours' in env.log()


def test_triage_skip_holds_items_and_avoids_repeat_claude_calls(env):
    env.composer.triage_result = {'action': 'skip', 'snooze_minutes': 60, 'reason': 'late'}
    env.add('Meds')
    assert env.tick() == ''
    assert env.tick(minutes(2)) == ''
    assert env.composer.calls == ['triage']  # held: no second claude call
    env.composer.triage_result = {'action': 'nudge', 'snooze_minutes': 60, 'reason': ''}
    assert env.tick(minutes(35)) != ''


def test_triage_snooze_moves_item_due_time(env):
    env.composer.triage_result = {'action': 'snooze', 'snooze_minutes': 90, 'reason': ''}
    item = env.add('Meds')
    assert env.tick() == ''
    store = env.store()
    assert store.get(item['id'])['due_at'] == minutes(90)
    store.close()


def test_composer_failure_falls_back_to_templates(env):
    env.composer.fail = {'triage', 'write_discord'}
    env.add('Take meds')
    out = env.tick()
    assert 'Take meds' in out and '--' not in out and '—' not in out
    assert 'triage failed' in env.log() and 'writer failed' in env.log()
    assert len(env.episodes()) == 1


def test_discord_text_cannot_ping_everyone(env):
    env.composer.text['discord'] = 'Hey @everyone look <@12345> and @here'
    env.add('Meds')
    out = env.tick()
    assert '@everyone' not in out and '@here' not in out and '<@12345>' not in out


def test_model_text_is_cleaned_of_emoji_and_dashes(env):
    env.composer.text['discord'] = 'Meds time \U0001F48A -- please — now – ok <3'
    env.add('Meds')
    out = env.tick()
    assert '\U0001F48A' not in out and '--' not in out and '—' not in out and '–' not in out
    assert '<3' in out


# ---- sms and call stages ---------------------------------------------------------------------

def test_sms_goes_out_only_after_smsAfterMinutes(env):
    env.add('Meds')
    env.tick()
    assert env.tick(minutes(14)) == '' and env.sms.calls == []
    assert env.tick(minutes(15)) == ''
    (call,) = env.sms.calls
    assert call.argv == ['/bin/sms-send']  # never a recipient
    assert call.input == 'Mira: meds still open. Reply done or later.'
    assert len(call.input) <= 280
    assert call.kwargs['timeout'] == 60 and call.kwargs['shell'] is False
    assert set(call.kwargs['env']) <= {'PATH', 'HOME', 'LANG', 'LC_ALL', 'TZ'}
    assert env.episodes()[0]['stage'] == 'sms'
    # no second sms for the same episode
    env.tick(minutes(16))
    assert len(env.sms.calls) == 1


def test_sms_body_is_clamped_to_280_and_cleaned(env):
    env.composer.text['sms'] = 'Meds \U0001F48A -- ' + 'x' * 400
    env.add('Meds')
    env.tick()
    env.tick(minutes(15))
    body = env.sms.calls[0].input
    assert len(body) <= 280 and '--' not in body and '\U0001F48A' not in body


def test_sms_failure_is_logged_and_does_not_block_the_call_stage(env):
    env.sms.returncode = 1
    env.add('Meds')
    env.tick()
    env.tick(minutes(15))
    assert 'sms failed: exit 1' in env.log()
    assert env.call.calls == []
    env.tick(minutes(30))  # callAfterMinutes after the failed sms attempt
    assert len(env.call.calls) == 1


def test_sms_non_json_stdout_counts_as_failure(env):
    env.sms.stdout = 'sent!'
    env.add('Meds')
    env.tick()
    env.tick(minutes(15))
    assert 'stdout was not JSON' in env.log()


def test_sms_disabled_skips_to_call_timing_from_discord(tmp_path):
    env = Env(tmp_path, smsEnabled=False)
    env.add('Meds')
    env.tick()
    env.tick(minutes(15))
    assert env.sms.calls == [] and len(env.call.calls) == 1


def test_sms_daily_cap(tmp_path):
    env = Env(tmp_path, maxSmsPerDay=1, persistence='Persistent')
    env.add('One')
    env.tick()
    env.tick(minutes(15))
    assert len(env.sms.calls) == 1
    store = env.store()
    store.close_episode(env.episodes()[0]['id'], 'no_answer', minutes(16))
    store.create('Two', NOW - timedelta(hours=1), kind='non_negotiable', timezone_name='America/Chicago')
    store.close()
    env.tick(minutes(80))
    env.tick(minutes(100))
    assert len(env.sms.calls) == 1


def test_call_after_callAfterMinutes_with_documented_payload(env):
    env.add('Meds', kind='non_negotiable')
    env.tick()
    env.tick(minutes(15))                  # sms
    assert env.call.calls == []
    env.tick(minutes(29))
    assert env.call.calls == []
    env.tick(minutes(30))                  # call
    (call,) = env.call.calls
    payload = json.loads(call.input)
    assert call.argv == ['/bin/call-go'] and call.kwargs['timeout'] == 30
    assert payload['to'] == PHONE
    assert payload['brief'] == 'Ask about meds.' and payload['opening'] == 'Hi Scar, it is Mira.'
    assert payload['items'] == [{'id': payload['items'][0]['id'], 'title': 'Meds', 'kind': 'non_negotiable'}]
    assert os.path.isabs(payload['inbox']) and payload['inbox'].endswith('inbox.jsonl')
    assert payload['episode_id'] == env.episodes()[0]['id']
    episode = env.episodes()[0]
    assert episode['stage'] == 'call' and episode['call_id'] == 'call-1' and episode['status'] == 'open'
    # never loops calls inside one episode
    env.tick(minutes(31))
    env.tick(minutes(40))
    assert len(env.call.calls) == 1


def test_call_only_for_configured_kinds(env):
    env.add('Check on plant', kind='check_in')
    env.tick()
    env.tick(minutes(15))
    env.tick(minutes(30))
    assert env.call.calls == []
    assert env.episodes()[0]['status'] == 'closed' and env.episodes()[0]['end_reason'] == 'exhausted'
    assert 'no item kind in callKinds' in env.log()


def test_call_kinds_setting_is_honored(tmp_path):
    env = Env(tmp_path, callKinds=['check_in'])
    env.add('Check on plant', kind='check_in')
    env.tick()
    env.tick(minutes(15))
    env.tick(minutes(30))
    assert len(env.call.calls) == 1


@pytest.mark.parametrize('changes, reason', [
    ({'callEscalationEnabled': False}, 'call escalation disabled'),
    ({'ownerRingEnabled': False}, 'call escalation disabled'),
    ({'maxCallsPerDay': 0}, 'daily call cap'),
    ({'ownerPhone': ''}, 'ownerPhone rejected'),
])
def test_call_blocked_by_settings(tmp_path, changes, reason):
    env = Env(tmp_path, **changes)
    env.add('Meds')
    env.tick()
    env.tick(minutes(15))
    env.tick(minutes(30))
    assert env.call.calls == []
    assert reason in env.log()
    assert env.episodes()[0]['end_reason'] == 'exhausted'


def test_phone_stopped_blocks_calls(env):
    PhoneStore(env.dir).set_phone_stopped(True, reason='test')
    env.add('Meds')
    env.tick()
    env.tick(minutes(15))
    env.tick(minutes(30))
    assert env.call.calls == [] and 'phone_stopped latch' in env.log()


def test_call_waits_while_hourly_ring_limit_is_reached(tmp_path):
    env = Env(tmp_path, maxRingsPerHour=1)
    env.add('Meds')
    env.tick()
    store = env.store()
    store.record_escalation_event(None, 'call', minutes(-10), ok=True, ref='earlier')
    store.close()
    env.tick(minutes(15))
    env.tick(minutes(30))
    assert env.call.calls == [] and 'hourly ring limit' in env.log()
    assert env.episodes()[0]['status'] == 'open'  # temporary block: still waiting, not exhausted
    env.tick(minutes(75))  # the earlier ring is now more than an hour old
    assert len(env.call.calls) == 1


def test_call_waits_for_minimum_ring_gap(tmp_path):
    env = Env(tmp_path, minRingGapSeconds=3600, maxRingsPerHour=20)
    env.add('Meds')
    env.tick()
    store = env.store()
    store.record_escalation_event(None, 'call', minutes(5), ok=True, ref='earlier')
    store.close()
    env.tick(minutes(15))
    env.tick(minutes(30))
    assert env.call.calls == [] and 'minimum ring gap' in env.log()
    env.tick(minutes(66))
    assert len(env.call.calls) == 1


def test_quiet_hours_hold_sms_and_calls(tmp_path):
    env = Env(tmp_path)
    env.add('Meds')
    env.tick()
    env.settings(quietEnabled=True, quietStart='12:00', quietEnd='13:30')
    env.tick(minutes(15))
    assert env.sms.calls == [] and 'quiet_hours' in env.log()
    assert env.episodes()[0]['status'] == 'open'


def test_failed_call_command_closes_episode_without_retry(env):
    env.call.returncode = 2
    env.add('Meds')
    env.tick()
    env.tick(minutes(15))
    env.tick(minutes(30))
    assert env.episodes()[0]['end_reason'] == 'call_failed'
    env.tick(minutes(31))
    assert len(env.call.calls) == 1


# ---- engagement and episode endings ----------------------------------------------------------

def test_owner_dm_engagement_stops_escalation(env):
    env.add('Meds')
    env.tick()
    store = env.store()
    store.note_user_reply(minutes(5))
    store.close()
    env.tick(minutes(16))
    assert env.sms.calls == [] and env.call.calls == []
    assert env.episodes()[0]['status'] == 'closed' and env.episodes()[0]['end_reason'] == 'engaged'


def test_engagement_after_sms_prevents_call(env):
    env.add('Meds')
    env.tick()
    env.tick(minutes(15))
    store = env.store()
    store.note_user_reply(minutes(20))
    store.close()
    env.tick(minutes(31))
    assert env.call.calls == [] and env.episodes()[0]['end_reason'] == 'engaged'


def test_completed_item_ends_episode_as_done(env):
    item = env.add('Meds')
    env.tick()
    store = env.store()
    store.mark_non_negotiable_done(item['id'], '2026-11-11')
    store.close()
    env.tick(minutes(16))
    assert env.sms.calls == [] and env.episodes()[0]['end_reason'] == 'done'


def test_snoozed_item_ends_episode_as_rescheduled(env):
    item = env.add('Meds')
    env.tick()
    store = env.store()
    store.snooze(item['id'], minutes(300))
    store.close()
    env.tick(minutes(16))
    assert env.sms.calls == [] and env.episodes()[0]['end_reason'] == 'rescheduled'


def test_stale_open_episode_expires(env):
    env.add('Meds', kind='check_in')
    env.tick()
    env.settings(smsEnabled=False, callEscalationEnabled=False)
    env.tick(minutes(400))
    assert env.episodes()[0]['end_reason'] == 'expired'


def test_call_without_outcome_times_out_as_no_answer(env):
    env.add('Meds')
    env.tick()
    env.tick(minutes(15))
    env.tick(minutes(30))
    out = env.tick(minutes(30 + 46))
    assert env.episodes()[0]['end_reason'] == 'no_answer'
    assert 'did not hear back' in out


# ---- persistence -----------------------------------------------------------------------------

@pytest.mark.parametrize('persistence, max_eps, spacing', [
    ('Minimal', 1, 0), ('Occasional', 2, 120), ('Regular', 3, 90), ('Persistent', 4, 60),
])
def test_persistence_episode_counts_and_spacing(tmp_path, persistence, max_eps, spacing):
    env = Env(tmp_path, persistence=persistence)
    env.add('Meds')
    clock = NOW
    started = 0
    for _ in range(6):
        out = env.tick(clock)
        if out:
            started += 1
            assert len(env.episodes()) == started
            ended = clock + timedelta(minutes=5)
            store = env.store()
            store.close_episode(env.episodes()[-1]['id'], 'no_answer', ended)
            store.close()
            if spacing:
                assert env.tick(ended + timedelta(minutes=spacing - 1)) == ''
            clock = ended + timedelta(minutes=spacing)
        else:
            clock += timedelta(minutes=10)
    assert started == max_eps
    assert env.tick(clock + timedelta(hours=1)) == ''  # capped for the local day


def _run_episode_to_call_stage(env, start, expect_calls):
    env.tick(start)
    env.tick(start + timedelta(minutes=15))
    env.tick(start + timedelta(minutes=30))
    assert len(env.call.calls) == expect_calls


@pytest.mark.parametrize('persistence, call_episodes', [('Minimal', 1), ('Occasional', 1), ('Regular', 2), ('Persistent', 4)])
def test_calls_allowed_only_in_leading_episodes(tmp_path, persistence, call_episodes):
    env = Env(tmp_path, persistence=persistence, minRingGapSeconds=30, maxCallsPerDay=10)
    env.add('Meds')
    start = NOW
    for number in range(1, 5):
        if number > {'Minimal': 1, 'Occasional': 2, 'Regular': 3, 'Persistent': 4}[persistence]:
            break
        before = len(env.call.calls)
        env.tick(start)
        env.tick(start + timedelta(minutes=15))
        env.tick(start + timedelta(minutes=30))
        placed = len(env.call.calls) - before
        assert placed == (1 if number <= call_episodes else 0), (persistence, number)
        store = env.store()
        for ep in env.episodes(status='open'):
            store.close_episode(ep['id'], 'no_answer', start + timedelta(minutes=40))
        store.close()
        start += timedelta(hours=3)
        assert env.episodes()[-1]['episode_no'] == number


def test_items_due_together_are_coalesced_into_one_episode_message_sms_and_call(env):
    env.settings(callKinds=['non_negotiable', 'commitment'])
    env.add('Meds')
    env.add('Stretch', kind='commitment')
    out = env.tick()
    assert out and env.composer.calls.count('write_discord') == 1
    (episode,) = env.episodes()
    assert len(episode['item_ids']) == 2
    env.tick(minutes(15))
    env.tick(minutes(30))
    assert len(env.sms.calls) == 1 and len(env.call.calls) == 1
    assert {i['title'] for i in json.loads(env.call.calls[0].input)['items']} == {'Meds', 'Stretch'}


def test_new_item_joins_a_later_episode_not_the_open_one(env):
    env.add('Meds')
    env.tick()
    newer = env.add('New thing', kind='commitment', due=minutes(5))
    assert env.tick(minutes(6)) != ''
    first, second = env.episodes()
    assert second['item_ids'] == [newer['id']] and newer['id'] not in first['item_ids']


# ---- inbox -----------------------------------------------------------------------------------

def sms(text, sender=PHONE, mid='sms-1'):
    return {'type': 'sms_reply', 'from': sender, 'text': text, 'received_at': '2026-11-11T18:20:00Z', 'message_id': mid}


def test_sms_reply_done_marks_item_done_acks_once_and_adds_discord_note(env):
    item = env.add('Meds')
    env.tick()
    env.tick(minutes(15))
    env.composer.classify_result = [{'item_id': item['id'], 'action': 'done', 'minutes': 60}]
    env.inbox(sms('done'))
    out = env.tick(minutes(20))
    store = env.store()
    got = store.get(item['id'])
    assert got['status'] == 'completed' and got['completed_day'] == '2026-11-11'
    store.close()
    assert 'You texted: "done"' in out and 'Meds' in out and 'done' in out
    acks = [c for c in env.sms.calls if 'Marked done' in c.input]
    assert len(acks) == 1 and len(env.sms.calls) == 2  # one escalation sms + one ack
    assert env.episodes()[0]['status'] == 'closed' and env.episodes()[0]['end_reason'] == 'engaged'
    # counted as owner engagement and the ack does not count against maxSmsPerDay
    store = env.store()
    assert store.get_engagement()['unanswered_wakes'] == 0
    assert store.count_escalation_events('sms', NOW - timedelta(days=1)) == 1
    store.close()
    # processed once: same line again (new tick) does nothing, notes are not repeated
    assert env.tick(minutes(25)) == ''
    assert len(env.sms.calls) == 2


def test_sms_reply_later_snoozes(env):
    item = env.add('Meds')
    env.tick()
    env.composer.classify_result = [{'item_id': item['id'], 'action': 'snooze', 'minutes': 45}]
    env.inbox(sms('later'))
    out = env.tick(minutes(20))
    store = env.store()
    assert store.get(item['id'])['due_at'] == minutes(65)
    store.close()
    assert 'check on Meds in 45 min' in out


def test_sms_reply_skip_today_holds_item(env):
    item = env.add('Meds')
    env.tick()
    env.composer.classify_result = [{'item_id': item['id'], 'action': 'skip_today', 'minutes': 0}]
    env.inbox(sms('skip it today'))
    env.tick(minutes(20))
    store = env.store()
    assert item['id'] in store.active_holds(minutes(21))
    store.close()


def test_sms_reply_classifier_failure_uses_deterministic_fallback(env):
    item = env.add('Meds')
    env.tick()
    env.composer.fail = {'classify'}
    env.inbox(sms('Done!'))
    env.tick(minutes(20))
    store = env.store()
    assert store.get(item['id'])['status'] == 'completed'
    store.close()
    assert 'deterministic fallback' in env.log()


def test_sms_reply_classifier_failure_unknown_text_changes_nothing(env):
    item = env.add('Meds')
    env.tick()
    env.composer.fail = {'classify'}
    env.inbox(sms('what is for dinner'))
    out = env.tick(minutes(20))
    store = env.store()
    assert store.get(item['id'])['status'] == 'active'
    store.close()
    assert 'No changes made' in out


def test_sms_from_unknown_sender_is_ignored(env):
    item = env.add('Meds')
    env.tick()
    env.inbox(sms('done', sender='+19995550000'), sms('done', sender='', mid='sms-2'))
    assert env.tick(minutes(20)) == ''
    store = env.store()
    assert store.get(item['id'])['status'] == 'active'
    store.close()
    assert env.episodes()[0]['status'] == 'open'
    assert 'did not match the owner' in env.log()


def test_sms_from_email_gateway_address_matches_owner_digits(env):
    item = env.add('Meds')
    env.tick()
    env.composer.classify_result = [{'item_id': item['id'], 'action': 'done', 'minutes': 60}]
    env.inbox(sms('done', sender='14155550123@msg.fi.google.com'))
    env.tick(minutes(20))
    store = env.store()
    assert store.get(item['id'])['status'] == 'completed'
    store.close()


def test_sms_reply_dedupes_by_message_id_even_if_offset_is_lost(env):
    item = env.add('Meds')
    env.tick()
    env.composer.classify_result = [{'item_id': item['id'], 'action': 'snooze', 'minutes': 30}]
    env.inbox(sms('later', mid='dup'))
    env.tick(minutes(20))
    (env.dir / 'inbox.offset').unlink()  # simulate a lost offset: the whole file is re-read
    store = env.store()
    store.snooze(item['id'], minutes(100))
    store.close()
    env.tick(minutes(21))
    store = env.store()
    assert store.get(item['id'])['due_at'] == minutes(100)  # not re-applied
    store.close()
    assert 'duplicate' in env.log()


def test_sms_ack_not_sent_when_sms_disabled(tmp_path):
    env = Env(tmp_path, smsEnabled=False)
    env.add('Meds')
    env.tick()
    env.inbox(sms('done'))
    out = env.tick(minutes(20))
    assert 'You texted' in out and env.sms.calls == []


def test_answered_call_classifies_transcript_and_closes_episode(env):
    item = env.add('Meds')
    env.tick()
    env.tick(minutes(15))
    env.tick(minutes(30))
    env.composer.classify_result = [{'item_id': item['id'], 'action': 'done', 'minutes': 60}]
    env.inbox({'type': 'call_outcome', 'call_id': 'call-1', 'episode_id': env.episodes()[0]['id'],
               'outcome': 'answered', 'transcript': '(call connected)\nBridget: Did you take your meds?\nScarlett: yes I took them', 'started_at': '2026-11-11T18:31:00Z',
               'ended_at': '2026-11-11T18:32:00Z'})
    out = env.tick(minutes(33))
    store = env.store()
    assert store.get(item['id'])['status'] == 'completed'
    assert store.get_engagement()['unanswered_wakes'] == 0
    store.close()
    assert env.episodes()[0]['end_reason'] == 'engaged'
    assert 'We spoke on the phone' in out and 'Meds' in out
    assert env.composer.last_classify[0] == 'call'
    assert not PhoneStore(env.dir).is_phone_stopped()


def test_verbal_stop_request_in_transcript_latches_phone_stopped(env):
    env.add('Meds')
    env.tick()
    env.tick(minutes(15))
    env.tick(minutes(30))
    env.inbox({'type': 'call_outcome', 'call_id': 'call-1', 'outcome': 'answered',
               'transcript': 'Bridget: hi\nScarlett: please stop calling me', 'episode_id': env.episodes()[0]['id']})
    out = env.tick(minutes(33))
    assert PhoneStore(env.dir).is_phone_stopped()
    assert 'will not call you again' in out


@pytest.mark.parametrize('outcome', ['no_answer', 'voicemail', 'busy', 'failed'])
def test_unanswered_call_closes_episode_with_discord_note(env, outcome):
    env.add('Meds')
    env.tick()
    env.tick(minutes(15))
    env.tick(minutes(30))
    env.inbox({'type': 'call_outcome', 'call_id': 'call-1', 'outcome': outcome})  # episode found by call id
    out = env.tick(minutes(35))
    assert env.episodes()[0]['status'] == 'closed' and env.episodes()[0]['end_reason'] == 'no_answer'
    assert 'did not reach you' in out
    assert len(env.call.calls) == 1


def test_call_outcome_for_unknown_episode_or_mismatched_call_is_ignored(env):
    env.add('Meds')
    env.tick()
    env.tick(minutes(15))
    env.tick(minutes(30))
    env.inbox({'type': 'call_outcome', 'call_id': 'x', 'episode_id': 'ep_nope', 'outcome': 'answered'},
              {'type': 'call_outcome', 'call_id': 'other', 'episode_id': env.episodes()[0]['id'], 'outcome': 'no_answer'})
    assert env.tick(minutes(35)) == ''
    assert env.episodes()[0]['status'] == 'open'


def test_malformed_inbox_lines_are_skipped_and_logged(env):
    env.add('Meds')
    env.tick()
    path = inbox.inbox_path(env.dir)
    with open(path, 'ab') as handle:
        handle.write(b'not json\n')
        handle.write(b'[1,2]\n')
        handle.write(b'{"type": "mystery"}\n')
        handle.write(b'{"type": "sms_reply"}\n')
        handle.write(b'{"type": "call_outcome", "call_id": "c", "outcome": "weird"}\n')
        handle.write(b'\xff\xfe\n')
        handle.write(b'\n')
    env.inbox(sms('done', mid='good'))
    env.composer.classify_result = []
    out = env.tick(minutes(20))
    log = env.log()
    assert log.count('skipped') >= 5
    assert 'You texted: "done"' in out  # the valid line after the junk was still processed


def test_inbox_offset_persists_and_partial_lines_wait(env):
    env.add('Meds', kind='check_in')
    env.tick()
    path = inbox.inbox_path(env.dir)
    path.write_bytes(b'')
    with open(path, 'ab') as handle:
        handle.write(json.dumps(sms('later', mid='a')).encode() + b'\n')
        handle.write(b'{"type": "sms_reply", "text": "par')  # writer mid-append
    env.composer.classify_result = []
    env.tick(minutes(20))
    offset = int((env.dir / 'inbox.offset').read_text())
    first_line = len(json.dumps(sms('later', mid='a')).encode()) + 1
    assert offset == first_line
    with open(path, 'ab') as handle:
        handle.write(b'tial", "from": "' + PHONE.encode() + b'", "message_id": "b"}\n')
    out = env.tick(minutes(25))
    assert 'You texted: "partial"' in out
    assert int((env.dir / 'inbox.offset').read_text()) == path.stat().st_size
    assert env.tick(minutes(30)) == ''


def test_inbox_truncation_resets_offset(env):
    path = inbox.inbox_path(env.dir)
    env.inbox(sms('x', mid='1'))
    (env.dir / 'inbox.offset').write_text('99999')
    events, offset = inbox.read_new(env.dir)
    assert len(events) == 1 and offset == path.stat().st_size


# ---- lock, output, dry run, entry points -----------------------------------------------------

def test_tick_lock_exits_silently_when_busy(tmp_path, capsys):
    Env(tmp_path)
    held = tick_module.acquire_lock(tmp_path)
    assert held is not None
    try:
        assert tick_module.acquire_lock(tmp_path) is None
        assert tick_module.run_once(tmp_path, host={}) is None
        assert tick_module.main(['--data-dir', str(tmp_path)]) == 0
        assert capsys.readouterr().out == ''
    finally:
        held.close()
    again = tick_module.acquire_lock(tmp_path)
    assert again is not None
    again.close()


def test_output_never_exceeds_1800_chars_and_unsent_notes_wait(env):
    store = env.store()
    for index in range(12):
        store.add_discord_note(f'Note {index}: ' + 'n' * 200, NOW)
    store.close()
    out = env.tick()
    assert 0 < len(out) <= 1800
    store = env.store()
    remaining = store.pending_discord_notes()
    store.close()
    assert remaining and 'Note 0' in out and all(f"Note {n['id']}" not in out for n in remaining[:1])
    assert env.tick(minutes(2)).startswith('Note ')


def test_dry_run_sends_nothing_calls_no_claude_and_changes_no_state(env):
    env.add('Meds')
    env.inbox(sms('done'))
    out = env.tick(dry_run=True)
    assert out.startswith('PLAN:') and 'Meds' in out and 'inbox' in out
    assert env.composer.calls == [] and env.sms.calls == [] and env.call.calls == []
    assert env.episodes() == []
    assert not (env.dir / 'inbox.offset').exists() and not (env.dir / 'tick.log').exists()
    store = env.store()
    assert store.pending_discord_notes() == [] and store.get_engagement()['last_wake_at'] is None
    store.close()


def test_dry_run_plans_escalation_stages(env):
    env.add('Meds')
    env.tick()
    assert 'would send SMS' in env.tick(minutes(15), dry_run=True)
    assert env.sms.calls == []
    assert 'waiting' in env.tick(minutes(5), dry_run=True)


def test_main_uses_data_dir_flag_and_prints_message(tmp_path, monkeypatch, capsys):
    env = Env(tmp_path)
    env.add('Meds')
    monkeypatch.setattr(tick_module, 'Composer', lambda cfg=None: env.composer)
    monkeypatch.setattr(tick_module.owner, 'load_host_config', lambda *a, **k: {
        'plugins': {'entries': {'butler': {'settings': {'sms_command': ['/bin/sms-send']}}}}})
    rc = tick_module.main(['--data-dir', str(tmp_path)])
    assert rc == 0 and 'meds' in capsys.readouterr().out.lower()


def test_resolve_data_dir_precedence(tmp_path, monkeypatch):
    monkeypatch.setenv('BUTLER_DATA_DIR', str(tmp_path / 'env'))
    assert tick_module.resolve_data_dir(str(tmp_path / 'flag')) == tmp_path / 'flag'
    assert tick_module.resolve_data_dir('') == tmp_path / 'env'


def test_main_returns_nonzero_only_for_real_crashes(tmp_path, monkeypatch, capsys):
    Env(tmp_path)

    def boom(*a, **k):
        raise RuntimeError('disk on fire')

    monkeypatch.setattr(tick_module, 'run_once', boom)
    assert tick_module.main(['--data-dir', str(tmp_path)]) == 1
    assert 'crashed' in (tmp_path / 'tick.log').read_text()


def test_unreadable_settings_are_a_handled_error(tmp_path):
    (tmp_path / 'settings.json').write_text('{ nope')
    from butler.tick import Tick
    assert Tick(tmp_path, host={}, now=NOW).run() == ''


def test_tick_never_logs_phone_numbers_or_message_bodies(env):
    env.add('Meds')
    env.tick()
    env.tick(minutes(15))
    env.tick(minutes(30))
    env.inbox(sms('secret body text'))
    env.tick(minutes(35))
    log = env.log()
    assert PHONE not in log and '4155550123' not in log and 'secret body text' not in log
    assert '+1******0123' in log


def test_daily_item_reset_then_nudged_at_its_own_time(env):
    store = env.store()
    item = store.create('Meds', NOW - timedelta(days=1), kind='non_negotiable', timezone_name='America/Chicago',
                        metadata={'daily_time': '13:00', 'grace_minutes': 10})
    store.mark_non_negotiable_done(item['id'], '2026-11-10')
    store.close()
    assert env.tick(NOW) == ''  # reset to 13:10 local (19:10Z): not due at 12:00 local
    store = env.store()
    assert store.get(item['id'])['due_at'] == NOW + timedelta(hours=1, minutes=10)
    store.close()
    assert env.tick(NOW + timedelta(hours=1, minutes=11)) != ''


def test_store_migration_is_idempotent_on_existing_database(tmp_path):
    from butler.store import ResponsibilityStore
    first = ResponsibilityStore(tmp_path / 'db.sqlite3')
    first.create('x', NOW)
    first.close()
    second = ResponsibilityStore(tmp_path / 'db.sqlite3')
    assert second.list_episodes() == [] and second.latest_escalation() is None
    second.close()


def test_latest_escalation_feeds_awareness_context(env):
    env.add('Meds')
    env.tick()
    from butler.awareness import AwarenessHooks
    hooks = AwarenessHooks(directory=lambda: env.dir, load_state=lambda: {}, now_fn=lambda: minutes(5),
                           system_tz_fn=lambda: 'UTC')
    text = hooks.pre_llm_call(user_message='hi', conversation_history=[])['context']
    assert 'Latest Butler check-in: 2026-11-11 12:00 via discord (items: Meds).' in text
