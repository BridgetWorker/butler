"""Round 2 review fixes: at-most-once sends, ack rules, time budget, scoping, sender match, dry-run purity,
transcript handling, output queue, late outcomes, oversized inbox lines, timeouts."""
import hashlib
import json
import subprocess
from datetime import timedelta

import pytest

from butler import inbox
from butler.compose import Composer
from butler.phone import PhoneStore
from butler.store import ResponsibilityStore
from butler.tick import Tick
from tests.tick_helpers import NOW, PHONE, Env


def minutes(n):
    return NOW + timedelta(minutes=n)


def sms(text, sender=PHONE, mid='s1', **extra):
    return dict({'type': 'sms_reply', 'from': sender, 'text': text, 'received_at': '2026-11-11T18:20:00Z',
                 'message_id': mid}, **extra)


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


# ---- 1. at-most-once -------------------------------------------------------------------------

@pytest.mark.parametrize('breaker', ['record_fails', 'command_crashes'])
def test_sms_is_sent_at_most_once_even_if_recording_or_the_process_fails(env, monkeypatch, breaker):
    env.add('Meds')
    env.tick()
    if breaker == 'record_fails':
        for name in ('finish_attempt', 'record_escalation_event'):
            monkeypatch.setattr(ResponsibilityStore, name,
                                lambda *a, **k: (_ for _ in ()).throw(RuntimeError('database is locked')), raising=False)
        env.tick(minutes(15))
    else:
        def crash(argv, input=None, **kw):
            env.sms.calls.append(argv)
            raise RuntimeError('killed mid-send')
        env.sms = crash
        env.sms.calls = []
        with pytest.raises(RuntimeError):
            env.tick(minutes(15))
    monkeypatch.undo()
    for later in (16, 17, 25):
        try:
            env.tick(minutes(later))
        except RuntimeError:
            pass
    assert len(env.sms.calls) == 1


@pytest.mark.parametrize('breaker', ['record_fails', 'command_crashes'])
def test_call_is_placed_at_most_once_even_if_recording_or_the_process_fails(env, monkeypatch, breaker):
    env.add('Meds')
    env.tick()
    env.tick(minutes(15))
    if breaker == 'record_fails':
        for name in ('finish_attempt', 'record_escalation_event', 'update_episode'):
            if name == 'update_episode':
                continue
            monkeypatch.setattr(ResponsibilityStore, name,
                                lambda *a, **k: (_ for _ in ()).throw(RuntimeError('disk full')), raising=False)
        env.tick(minutes(30))
    else:
        calls = []

        def crash(argv, input=None, **kw):
            calls.append(argv)
            raise RuntimeError('killed mid-call')
        env.call = crash
        env.call.calls = calls
        with pytest.raises(RuntimeError):
            env.tick(minutes(30))
    monkeypatch.undo()
    for later in (31, 33, 40):
        try:
            env.tick(minutes(later))
        except RuntimeError:
            pass
    assert len(env.call.calls) == 1


def test_attempts_count_toward_daily_caps_even_with_unknown_outcome(tmp_path):
    env = Env(tmp_path, maxSmsPerDay=1, persistence='Persistent')
    env.sms.stdout = 'garbage'  # outcome unknown/failed
    env.add('One')
    env.tick()
    env.tick(minutes(15))
    assert len(env.sms.calls) == 1
    store = env.store()
    store.close_episode(env.episodes()[0]['id'], 'no_answer', minutes(16))
    store.close()
    env.add('Two', due=minutes(60))
    env.tick(minutes(80))
    env.tick(minutes(100))
    assert len(env.sms.calls) == 1


# ---- 2. acknowledgement rules ----------------------------------------------------------------

def test_unrelated_text_without_items_or_episodes_gets_no_sms_ack_but_a_note(env):
    env.inbox(sms('what is the wifi password'))
    out = env.tick()
    assert out == ('You texted me: "what is the wifi password". '
                   "It wasn't about a check-in, so I didn't change anything.")
    assert env.sms.calls == []
    store = env.store()
    assert store.get_engagement()['last_user_at'] is not None  # still counts as engagement
    store.close()


def test_unrelated_note_is_sanitized_and_capped_at_300_chars(env):
    env.inbox(sms('x' * 900 + '\x07'))
    out = env.tick()
    quoted = out.split('"', 2)[1]
    assert len(quoted) <= 304 and '\x07' not in out and env.sms.calls == []


def test_unrelated_text_during_open_episode_keeps_ack_and_note(env):
    env.add('Meds')
    env.tick()
    env.inbox(sms('what is for dinner'))
    out = env.tick(minutes(5))
    assert 'You texted: "what is for dinner"' in out
    assert len(env.sms.calls) == 1 and env.sms.calls[0].input == 'Got it, thanks! <3'


def test_text_after_recently_ended_episode_keeps_ack_but_old_episode_does_not(tmp_path):
    env = Env(tmp_path, persistence='Minimal')  # one episode per day: the item is not re-nudged later
    env.add('Meds')
    env.tick()
    store = env.store()
    store.close_episode(env.episodes()[0]['id'], 'no_answer', minutes(10))
    store.close()
    env.inbox(sms('random thought', mid='a'))
    env.tick(minutes(10 + 170))  # 2h50m after the episode ended: still recent
    assert len(env.sms.calls) == 1
    env.inbox(sms('another random thought', mid='b'))
    out = env.tick(minutes(10 + 200))  # more than 3h
    assert len(env.sms.calls) == 1 and "It wasn't about a check-in" in out


def test_intent_applied_without_episode_keeps_ack(env):
    item = env.add('Meds')  # due now, no episode yet
    env.composer.classify_result = [{'item_id': item['id'], 'action': 'done', 'minutes': 60}]
    env.inbox(sms('done'))
    out = env.tick()
    assert 'I marked Meds done' in out and len(env.sms.calls) == 1


# ---- 3. time budget --------------------------------------------------------------------------

def test_tick_budget_defers_remaining_inbox_lines_and_new_claude_calls(env):
    clock = [0.0]
    item = env.add('Meds')
    env.tick(clock=lambda: clock[0])  # starts the episode (budget is per tick; fresh clock reading)
    env.add('Later thing', due=minutes(1))
    base = env.composer.classify

    def slow_classify(*a, **k):
        clock[0] += 50
        return base(*a, **k)

    env.composer.classify = slow_classify
    env.composer.classify_result = []
    env.inbox(sms('one', mid='1'), sms('two', mid='2'), sms('three', mid='3'))
    calls_before = list(env.composer.calls)
    out = env.tick(minutes(2), clock=lambda: clock[0])
    assert env.composer.calls[len(calls_before):].count('classify') == 2
    assert 'You texted: "one"' in out and 'You texted: "two"' in out and '"three"' not in out
    assert 'triage' not in env.composer.calls[len(calls_before):]  # no new claude call once the budget is gone
    # acknowledgement for the second text was not sent either (budget used up by its classification)
    assert len(env.sms.calls) == 1
    lines = inbox.inbox_path(env.dir).read_bytes().split(b'\n')
    third_start = len(lines[0]) + len(lines[1]) + 2
    assert int((env.dir / 'inbox.offset').read_text()) == third_start
    assert 'time budget' in env.log()
    clock[0] = 0.0
    out = env.tick(minutes(3), clock=lambda: clock[0])
    assert 'You texted: "three"' in out


def test_budget_blocks_sms_and_call_commands(env):
    clock = [0.0]
    env.add('Meds')
    env.tick(clock=lambda: clock[0])
    env.composer.write = lambda *a, **k: (_ for _ in ()).throw(AssertionError('no claude call'))
    t = Tick(env.dir, host=env.host, now=minutes(15), composer=env.composer, sms_runner=env.sms,
             call_runner=env.call, clock=lambda: clock[0], budget_seconds=-1)
    t.run()
    assert env.sms.calls == []
    assert env.episodes()[0]['stage'] == 'discord'  # nothing advanced: retried next tick


# ---- 4. scope --------------------------------------------------------------------------------

def test_morning_done_does_not_complete_a_future_evening_item(env):
    morning = env.add('Morning meds')
    evening = env.add('Evening meds', due=NOW + timedelta(hours=8))
    env.composer.classify_result = [{'item_id': morning['id'], 'action': 'done', 'minutes': 60},
                                    {'item_id': evening['id'], 'action': 'done', 'minutes': 60}]
    env.inbox(sms('done'))
    env.tick()
    store = env.store()
    assert store.get(morning['id'])['status'] == 'completed'
    assert store.get(evening['id'])['status'] == 'active'
    store.close()
    shown_ids = [i['id'] for i in env.composer.last_classify[2]]
    assert shown_ids == [morning['id']]


def test_deterministic_fallback_also_leaves_future_items_alone(env):
    morning = env.add('Morning meds')
    evening = env.add('Evening meds', due=NOW + timedelta(hours=8))
    env.composer.fail = {'classify'}
    env.inbox(sms('done'))
    env.tick()
    store = env.store()
    assert store.get(evening['id'])['status'] == 'active'
    store.close()


# ---- 5. sender match -------------------------------------------------------------------------

@pytest.mark.parametrize('sender, accepted', [
    (PHONE, True), ('+1 (415) 555-0123', True), ('4155550123', True),
    ('14155550123@msg.fi.google.com', True),
    ('+441555501239', False),                 # longer number that merely contains the digits
    ('+14155550124', False),
    ('+14155550123999', False), ('+19995550123', False),
    ('bob4155550123@evil.example', True),     # local part digits equal the owner's last 10
    ('spam@4155550123.example', False),       # digits only in the domain
    ('', False),
])
def test_sender_must_equal_owner_number(env, sender, accepted):
    item = env.add('Meds')
    env.composer.classify_result = [{'item_id': item['id'], 'action': 'done', 'minutes': 60}]
    env.inbox(sms('done', sender=sender))
    env.tick()
    store = env.store()
    assert (store.get(item['id'])['status'] == 'completed') is accepted
    store.close()


def test_unset_owner_phone_logged_once_per_tick_and_noted_once_per_day(tmp_path):
    env = Env(tmp_path, ownerPhone='')
    env.inbox(sms('a', mid='1'), sms('b', mid='2'))
    out = env.tick()
    assert env.log().count('ownerPhone is not set') == 1
    assert out.count('ownerPhone is not set') == 1 and 'ignoring texts' in out
    env.inbox(sms('c', mid='3'))
    assert env.tick(minutes(30)) == ''  # same local day: no second note
    env.inbox(sms('d', mid='4'))
    assert 'ownerPhone is not set' in env.tick(minutes(60 * 24))  # next local day
    assert env.sms.calls == []


# ---- 6. dry run purity -----------------------------------------------------------------------

def _hashes(path):
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(path.iterdir()) if p.is_file()}


def test_dry_run_leaves_every_file_byte_identical(env):
    item = env.add('Meds')
    env.tick()
    store = env.store()
    store.mark_non_negotiable_done(item['id'], '2026-11-11')  # a real tick would close the episode and note
    store.add_discord_note('pending note', NOW)
    store.close()
    env.inbox(sms('hello', mid='x'))
    env.add('Another', kind='check_in')
    before = _hashes(env.dir)
    out = env.tick(minutes(16), dry_run=True)
    assert out.startswith('PLAN:') and 'would close (done)' in out
    assert _hashes(env.dir) == before
    assert env.episodes(status='open')  # still open: nothing was closed
    store = env.store()
    assert [n['text'] for n in store.pending_discord_notes()] == ['pending note']
    store.close()


def test_dry_run_on_missing_data_dir_creates_nothing(tmp_path):
    target = tmp_path / 'never-created'
    out = Tick(target, host={}, now=NOW, dry_run=True).run()
    assert out == '' and not target.exists()


def test_dry_run_of_late_call_stage_does_not_write(env):
    env.add('Meds')
    env.tick()
    env.tick(minutes(15))
    env.tick(minutes(30))
    before = _hashes(env.dir)
    env.tick(minutes(30 + 50), dry_run=True)
    assert _hashes(env.dir) == before


# ---- 7. callKinds default --------------------------------------------------------------------

def test_default_call_kinds_exclude_commitments(env):
    env.add('Pay rent', kind='commitment')
    env.tick()
    env.tick(minutes(15))
    env.tick(minutes(30))
    assert env.call.calls == [] and env.episodes()[0]['end_reason'] == 'exhausted'


# ---- 8. transcripts --------------------------------------------------------------------------

def _answered(env, transcript):
    env.add('Meds')
    env.tick()
    env.tick(minutes(15))
    env.tick(minutes(30))
    env.inbox({'type': 'call_outcome', 'call_id': 'call-1', 'outcome': 'answered', 'transcript': transcript,
               'episode_id': env.episodes()[0]['id']})
    return env.tick(minutes(33))


def test_voicemail_greeting_or_bridget_lines_never_latch_the_stop_switch(env):
    out = _answered(env, '(call connected)\nVoicemail: If you want me to stop calling me, leave a message. '
                         "I will never call me again after the tone.\nBridget (voicemail): Hi, it's Mira.\n"
                         "Bridget: I won't stop calling me... stop calling me is not something I say.")
    assert not PhoneStore(env.dir).is_phone_stopped()
    assert 'will not call you again' not in out
    assert 'classify' not in env.composer.calls  # nothing Scarlett said: nothing to classify


def test_only_scarlett_lines_reach_the_classifier_and_stop_detector(env):
    out = _answered(env, 'Bridget: Did you do it? stop calling me\nVoicemail: beep\nScarlett: yes, done\nScarlett: thanks')
    assert env.composer.last_classify[1] == 'yes, done\nthanks'
    assert not PhoneStore(env.dir).is_phone_stopped()


def test_stop_request_spoken_by_scarlett_still_latches(env):
    out = _answered(env, 'Bridget: hi\nScarlett: please never call me again')
    assert PhoneStore(env.dir).is_phone_stopped() and 'will not call you again' in out


def test_long_transcript_keeps_the_tail_for_the_classifier(tmp_path):
    class Fake:
        def __init__(self):
            self.calls = []

        def __call__(self, argv, **kw):
            self.calls.append(kw['input'])
            from types import SimpleNamespace
            return SimpleNamespace(returncode=0, stdout=json.dumps({'result': '{"intents": []}'}), stderr='')

    fake = Fake()
    text = 'HEAD-MARKER ' + 'blah ' * 1500 + ' FINAL-ANSWER yes it is done'
    Composer({'workdir': str(tmp_path)}, runner=fake).classify('call', text, [{'id': 'a', 'title': 'T', 'kind': 'commitment'}])
    assert 'FINAL-ANSWER yes it is done' in fake.calls[0] and 'HEAD-MARKER' not in fake.calls[0]


# ---- 9. output queue -------------------------------------------------------------------------

def test_one_huge_note_is_truncated_and_does_not_block_later_notes(env):
    store = env.store()
    store.add_discord_note('H' * 5000, NOW)
    store.add_discord_note('second note', NOW)
    store.close()
    first = env.tick()
    assert 0 < len(first) <= 1800 and first.endswith('...')
    assert env.tick(minutes(2)) == 'second note'
    assert env.tick(minutes(4)) == ''


def test_note_that_does_not_fit_beside_checkin_is_deferred_not_lost(env):
    store = env.store()
    store.add_discord_note('N' * 1790, NOW)
    store.close()
    env.add('Meds')
    out = env.tick()
    assert len(out) <= 1800 and 'NNNN' not in out
    assert env.tick(minutes(2)) == 'N' * 1790


# ---- 10. late outcomes -----------------------------------------------------------------------

def test_late_no_answer_for_closed_episode_adds_no_note(env):
    env.add('Meds')
    env.tick()
    env.tick(minutes(15))
    env.tick(minutes(30))
    out = env.tick(minutes(30 + 46))
    assert 'did not hear back' in out
    env.inbox({'type': 'call_outcome', 'call_id': 'call-1', 'outcome': 'no_answer',
               'episode_id': env.episodes()[0]['id']})
    assert env.tick(minutes(30 + 50)) == ''
    assert 'late call outcome' in env.log()


# ---- 11. oversized inbox lines ---------------------------------------------------------------

def test_oversized_line_without_newline_is_skipped_and_following_lines_are_read(tmp_path):
    path = inbox.inbox_path(tmp_path)
    good = json.dumps(sms('after the big one', mid='g')).encode() + b'\n'
    path.write_bytes(b'x' * (inbox.MAX_READ_BYTES + 10) + b'\n' + good)
    logs = []
    events, offset = inbox.read_new(tmp_path, logs.append)
    assert [e['text'] for e in events] == ['after the big one']
    assert offset == path.stat().st_size and any('oversized' in m for m in logs)


def test_oversized_trailing_line_with_no_newline_moves_offset_to_eof(env):
    path = inbox.inbox_path(env.dir)
    path.write_bytes(b'y' * (inbox.MAX_READ_BYTES * 2 + 5))
    env.tick()
    assert int((env.dir / 'inbox.offset').read_text()) == path.stat().st_size
    env.inbox(sms('done', mid='n'))  # a later well-formed line still gets through
    assert env.tick(minutes(2)) != ''
    assert 'oversized' in env.log()


# ---- timeouts --------------------------------------------------------------------------------

def _raise_timeout(seconds):
    def runner(argv, input=None, **kw):
        runner.calls.append(kw['timeout'])
        raise subprocess.TimeoutExpired(argv, seconds)
    runner.calls = []
    return runner


def test_sms_command_timeout_is_handled_and_not_retried(env):
    env.sms = _raise_timeout(60)
    env.add('Meds')
    env.tick()
    env.tick(minutes(15))
    assert env.sms.calls == [60] and 'sms failed: timeout after 60s' in env.log()
    env.tick(minutes(16))
    assert env.sms.calls == [60]
    env.tick(minutes(30))  # call stage follows the failed attempt
    assert len(env.call.calls) == 1


def test_call_command_timeout_closes_episode_without_retry(env):
    env.call = _raise_timeout(30)
    env.add('Meds')
    env.tick()
    env.tick(minutes(15))
    env.tick(minutes(30))
    assert env.call.calls == [30] and 'call to +1******0123 failed: timeout after 30s' in env.log()
    assert env.episodes()[0]['end_reason'] == 'call_failed'
    env.tick(minutes(40))
    assert env.call.calls == [30]


def test_composer_timeout_falls_back_to_templates_end_to_end(env, tmp_path):
    def runner(argv, **kw):
        runner.timeouts.append(kw['timeout'])
        raise subprocess.TimeoutExpired(argv, kw['timeout'])
    runner.timeouts = []
    env.add('Take meds')
    out = env.tick(composer=Composer({'workdir': str(tmp_path / 'w')}, runner=runner))
    assert 'Take meds' in out and runner.timeouts == [45, 60]
    assert 'timed out after 45s' in env.log() and 'timed out after 60s' in env.log()
