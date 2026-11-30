"""External tick: cron-driven check-ins that never run a Hermes agent turn.

One run (idempotent, quick, safe every 2 minutes): lock, load settings/store/host config, daily reset,
process new inbox lines, advance open escalation episodes (Discord -> SMS -> call), and start at most one
new episode. Stdout is the Discord message Hermes delivers (empty = silent). See docs/scarlett-build.md.
"""
from __future__ import annotations

import argparse
import fcntl
import os
import shutil
import sys
import tempfile
import time
import traceback
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import compose, escalation, inbox, owner
from .compose import Composer, ComposerError, clean_text, discord_safe
from .context import local_time, resolve_effective_timezone
from .phone import PhoneSafetyError, PhoneStore, check_number_allowed, mask_phone
from .policy import Policy
from .runner import _reset_daily
from .settings import load as load_settings
from .store import ResponsibilityStore
from .untrusted import sanitize
from .voice_worker import is_verbal_stop_request

UTC = timezone.utc
OUTPUT_LIMIT = 1800
LOG_MAX_BYTES = 1024 * 1024
LOG_KEEP_BYTES = 256 * 1024
MIN_SKIP_HOLD_MINUTES = 30
OPEN_ITEM_LIMIT = 20
FALLBACK_WINDOW = timedelta(hours=3)
TICK_BUDGET_SECONDS = 100
UNRELATED_NOTE_LIMIT = 300

_DONE_WORDS = frozenset({'done', 'did it', 'finished', 'completed', 'yes done', 'all done', 'done thanks'})
_LATER_WORDS = frozenset({'later', 'not now', 'snooze', 'in a bit', 'busy', 'later please'})


class TickLog:
    """Append-only decision log. Never receives message bodies, secrets or unmasked phone numbers."""

    def __init__(self, path: Path | None):
        self.path = path

    def __call__(self, message: str) -> None:
        if self.path is None:
            return
        line = f'{datetime.now(UTC).isoformat(timespec="seconds")} {message}\n'
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if self.path.exists() and self.path.stat().st_size > LOG_MAX_BYTES:
                tail = self.path.read_bytes()[-LOG_KEEP_BYTES:]
                self.path.write_bytes(tail[tail.find(b'\n') + 1:])
            with open(self.path, 'a', encoding='utf-8') as handle:
                handle.write(line)
        except OSError:
            pass


def _digits(value) -> str:
    return ''.join(ch for ch in str(value or '') if ch.isdigit())


def owner_lines(transcript) -> str:
    """Only what Scarlett said: lines starting with "Scarlett:" (the call worker also writes Bridget:, Voicemail:,
    Bridget (voicemail): and "(call connected)" lines, which must never drive classification or the stop latch)."""
    out = []
    for line in str(transcript or '').splitlines():
        stripped = line.strip()
        if stripped.lower().startswith('scarlett:'):
            out.append(stripped[len('scarlett:'):].strip())
    return '\n'.join(part for part in out if part)


def _normalize_reply(text: str) -> str:
    return ' '.join(''.join(ch if ch.isalnum() or ch.isspace() else ' ' for ch in text.lower()).split())


class Tick:
    def __init__(
        self,
        data_dir,
        *,
        host: dict | None = None,
        now: datetime | None = None,
        composer=None,
        sms_runner=None,
        call_runner=None,
        dry_run: bool = False,
        config_timezone: str = '',
        log=None,
        clock=time.monotonic,
        budget_seconds: float = TICK_BUDGET_SECONDS,
    ):
        self.data_dir = Path(data_dir)
        self.host = host if isinstance(host, dict) else {}
        self.now = now or datetime.now(UTC)
        self.composer = composer or Composer(self.host.get('composer'))
        self.sms_runner = sms_runner
        self.call_runner = call_runner
        self.dry_run = dry_run
        self.config_timezone = config_timezone
        self.log = log or (TickLog(None) if dry_run else TickLog(self.data_dir / 'tick.log'))
        self.clock = clock
        self.budget_seconds = budget_seconds
        self._deadline = None
        self._owner_unset_logged = False
        self.plans: list[str] = []
        self.settings: dict = {}
        self.tz = 'UTC'

    # ---- helpers ---------------------------------------------------------------------------

    def plan(self, message: str) -> None:
        self.plans.append(message)

    def _local_day(self) -> str:
        return local_time(self.now, self.tz).date().isoformat()

    def _day_start(self) -> datetime:
        day = local_time(self.now, self.tz).date()
        return datetime.combine(day, dtime.min, tzinfo=ZoneInfo(self.tz)).astimezone(UTC)

    def _local_clock(self) -> str:
        return local_time(self.now, self.tz).strftime('%A %Y-%m-%d %H:%M %Z')

    def _view(self, item: dict) -> dict:
        due = item.get('due_at')
        overdue = max(0, int((self.now - due).total_seconds() // 60)) if isinstance(due, datetime) else None
        meta = item.get('metadata') if isinstance(item.get('metadata'), dict) else {}
        return {'id': item['id'], 'title': item['title'], 'kind': item.get('kind') or 'commitment',
                'overdue_minutes': overdue, 'notes': meta.get('notes')}

    def _is_open(self, item: dict | None) -> bool:
        return bool(item) and item['status'] == 'active' and item['due_at'] <= self.now

    def _budget_ok(self) -> bool:
        """False once the tick-wide deadline has passed: no new claude call, sms or call command may start."""
        return self._deadline is None or self.clock() < self._deadline

    def _open_items(self, store, ids) -> list[dict]:
        return [it for it in (store.get(i) for i in ids) if self._is_open(it)]

    def _recent_episodes(self, store) -> list[dict]:
        """Open episodes plus episodes that ended within FALLBACK_WINDOW."""
        return [ep for ep in store.list_episodes()
                if ep['status'] == 'open' or (ep.get('ended_at') and self.now - ep['ended_at'] <= FALLBACK_WINDOW)]

    def _scope_items(self, store, episodes=None) -> list[dict]:
        """Items a text may act on: due now, or part of an open/recently ended episode. Nothing else."""
        episodes = self._recent_episodes(store) if episodes is None else episodes
        in_episode = {i for ep in episodes for i in ep['item_ids']}
        out = []
        for item in store.list():
            if item['status'] not in ('active', 'submitted'):
                continue
            if item.get('completed_day') == self._local_day():
                continue
            if self._is_open(item) or item['id'] in in_episode:
                out.append(item)
        return out[:OPEN_ITEM_LIMIT]

    def _sms_command(self):
        cmd = self.host.get('sms_command')
        return cmd if escalation.valid_command(cmd) else None

    def _call_command(self):
        cmd = self.host.get('call_command')
        return cmd if escalation.valid_command(cmd) else None

    # ---- main ------------------------------------------------------------------------------

    def run(self) -> str:
        self._deadline = self.clock() + self.budget_seconds
        if not self.dry_run:
            return self._run()
        # Dry run works on a throwaway copy of the data dir so the real sqlite files are never opened,
        # migrated or written.
        original = self.data_dir
        with tempfile.TemporaryDirectory(prefix='butler-dry-') as tmp:
            if original.is_dir():
                for entry in original.iterdir():
                    if entry.is_file() and entry.name != 'tick.lock':
                        shutil.copy2(entry, Path(tmp) / entry.name)
            self.data_dir = Path(tmp)
            try:
                return self._run()
            finally:
                self.data_dir = original

    def _run(self) -> str:
        try:
            self.settings = load_settings(self.data_dir)
        except (ValueError, OSError) as exc:
            self.log(f'settings unreadable ({type(exc).__name__}); tick skipped')
            return ''
        self.tz, _ = resolve_effective_timezone(self.settings, config_timezone=self.config_timezone)
        self.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        store = ResponsibilityStore(self.data_dir / 'responsibilities.sqlite3')
        try:
            if not self.dry_run:
                reset = _reset_daily(store, self._local_day(), self.now, self.tz)
                if reset:
                    self.log(f'daily reset reopened {reset} item(s)')
            self._process_inbox(store)
            for episode in store.list_episodes(status='open'):
                self._advance_episode(store, episode)
            checkin = self._maybe_start_episode(store, self._due_candidates(store))
            return self._assemble_output(store, checkin)
        finally:
            store.close()

    # ---- inbox -----------------------------------------------------------------------------

    def _process_inbox(self, store) -> None:
        events, new_offset = inbox.read_new(self.data_dir, self.log)
        if self.dry_run:
            if events:
                self.plan(f'process {len(events)} pending inbox event(s)')
            return
        for record in events:
            if not self._budget_ok():
                # Out of time: leave this line and the rest for the next tick (do not advance past them).
                new_offset = record['_start']
                self.log('tick time budget used up; remaining inbox lines deferred')
                break
            key = inbox.dedupe_key(record)
            if not store.mark_inbox_seen(key, self.now):
                self.log(f'inbox duplicate skipped ({record["type"]})')
                continue
            try:
                if record['type'] == 'sms_reply':
                    self._handle_sms_reply(store, record)
                else:
                    self._handle_call_outcome(store, record)
            except Exception as exc:  # one bad record must not wedge the inbox
                self.log(f'inbox record failed: {type(exc).__name__}')
        inbox.commit_offset(self.data_dir, new_offset)

    def _is_owner_sender(self, sender) -> bool:
        """Equality of the last 10 digits of the sender's local part with the last 10 digits of ownerPhone."""
        owner_digits = _digits(self.settings.get('ownerPhone'))[-10:]
        if not sender or len(owner_digits) < 7:
            return False
        local = str(sender).split('@', 1)[0]
        return _digits(local)[-10:] == owner_digits

    def _note_owner_phone_unset(self, store) -> None:
        if not self._owner_unset_logged:
            self._owner_unset_logged = True
            self.log('inbound text ignored: ownerPhone is not set')
        if store.count_escalation_events('notice', self._day_start(), ok_only=False) == 0:
            store.record_escalation_event(None, 'notice', self.now, ok=True, ref='owner_phone_unset')
            store.add_discord_note('I got a text but ownerPhone is not set, so I am ignoring texts until it is.', self.now)

    def _close_open_episodes(self, store, reason: str, only_id: str | None = None) -> None:
        for ep in store.list_episodes(status='open'):
            if only_id is None or ep['id'] == only_id:
                store.close_episode(ep['id'], reason, self.now)

    def _recent_episode_items(self, store) -> list[dict]:
        """Items of the open episode (or the latest recent one) that are still active."""
        episodes = store.list_episodes(status='open')
        if not episodes:
            episodes = [ep for ep in store.list_episodes()
                        if ep.get('ended_at') and self.now - ep['ended_at'] <= FALLBACK_WINDOW][-1:]
        ids = []
        for ep in episodes[-1:]:
            ids.extend(ep['item_ids'])
        return [it for it in (store.get(i) for i in ids) if it and it['status'] in ('active', 'submitted')]

    def _fallback_intents(self, text: str, items: list[dict]) -> list[dict]:
        norm = _normalize_reply(text)
        if norm in _DONE_WORDS:
            return [{'item_id': it['id'], 'action': 'done', 'minutes': 60} for it in items]
        if norm in _LATER_WORDS:
            return [{'item_id': it['id'], 'action': 'snooze', 'minutes': 60} for it in items]
        return []

    def _classify(self, source: str, text: str, items: list[dict], fallback_items: list[dict]) -> list[dict]:
        if not items:
            return []
        try:
            if not self._budget_ok():
                raise ComposerError('tick time budget used up')
            return self.composer.classify(source, text, [self._view(it) for it in items])
        except ComposerError as exc:
            self.log(f'classifier failed ({exc}); using deterministic fallback')
            return self._fallback_intents(text, fallback_items) if source == 'sms' else []

    def _apply_intents(self, store, intents: list[dict], items: list[dict]):
        by_id = {it['id']: it for it in items}
        done, snoozed, skipped = [], [], []
        next_midnight = self._day_start() + timedelta(days=1)
        for intent in intents:
            item = by_id.get(intent['item_id'])
            if item is None:
                continue
            action = intent['action']
            if action == 'done':
                if item.get('kind') == 'non_negotiable':
                    ok = store.mark_non_negotiable_done(item['id'], self._local_day())
                else:
                    ok = store.complete(item['id'])
                if ok:
                    done.append(item['title'])
            elif action == 'snooze':
                minutes = int(intent.get('minutes') or 60)
                if store.snooze(item['id'], self.now + timedelta(minutes=minutes)):
                    snoozed.append((item['title'], minutes))
            elif action == 'skip_today':
                store.set_hold(item['id'], next_midnight)
                skipped.append(item['title'])
        return done, snoozed, skipped

    @staticmethod
    def _summary(done, snoozed, skipped) -> str:
        parts = []
        if done:
            parts.append('I marked ' + ', '.join(done) + ' done.')
        for title, minutes in snoozed:
            parts.append(f'I will check on {title} in {minutes} min.')
        if skipped:
            parts.append('I am leaving ' + ', '.join(skipped) + ' for today.')
        return ' '.join(parts) if parts else 'No changes made.'

    def _handle_sms_reply(self, store, record: dict) -> None:
        if not self.settings.get('ownerPhone'):
            self._note_owner_phone_unset(store)
            return
        if not self._is_owner_sender(record.get('from')):
            self.log('inbound text ignored: sender did not match the owner')
            return
        received = inbox.parse_time(record.get('received_at'), self.now)
        store.note_user_reply(min(received, self.now))
        text = record['text']
        episodes = self._recent_episodes(store)  # open, or ended within the last 3 hours
        open_eps = [ep for ep in episodes if ep['status'] == 'open']
        fallback_items = self._recent_episode_items(store)
        items = self._scope_items(store, episodes)
        self._close_open_episodes(store, 'engaged')
        intents = self._classify('sms', text, items, fallback_items)
        done, snoozed, skipped = self._apply_intents(store, intents, items)
        applied = bool(done or snoozed or skipped)
        self.log(f'inbound text handled: {len(intents)} intent(s), {len(open_eps)} episode(s) closed')
        if not applied and not episodes:
            shown = ' '.join(sanitize(text, UNRELATED_NOTE_LIMIT).split())
            store.add_discord_note(
                f'You texted me: "{shown}". It wasn\'t about a check-in, so I didn\'t change anything.', self.now)
            return
        shown = ' '.join(sanitize(text, 140).split())
        store.add_discord_note(f'You texted: "{shown}". {self._summary(done, snoozed, skipped)}', self.now)
        self._send_ack(store, done, snoozed, skipped, open_eps[-1]['id'] if open_eps else None)

    def _send_ack(self, store, done, snoozed, skipped, episode_id) -> None:
        command = self._sms_command()
        if not self.settings.get('smsEnabled') or command is None:
            return
        if not self._budget_ok():
            self.log('acknowledgement sms skipped: tick time budget used up')
            return
        body = compose.template_ack(done, snoozed, skipped)
        event_id = store.begin_attempt(episode_id, 'sms_ack', self.now)
        ok, ref, detail = escalation.send_sms(command, body, runner=self.sms_runner)
        self._finish(store, event_id, ok, ref, detail)
        self.log(f'acknowledgement sms {"sent" if ok else "failed: " + detail}')

    def _finish(self, store, event_id, ok, ref, detail) -> None:
        """Record an attempt's result. The attempt row already counts, so a failure here cannot cause a resend."""
        try:
            store.finish_attempt(event_id, ok, ref, detail)
        except Exception as exc:
            self.log(f'could not record attempt result ({type(exc).__name__}); attempt still counted')

    def _handle_call_outcome(self, store, record: dict) -> None:
        call_id = record['call_id'].strip()
        episode = None
        episode_id = str(record.get('episode_id') or '').strip()
        if episode_id:
            episode = store.get_episode(episode_id)
        else:
            episode = next((ep for ep in store.list_episodes() if ep.get('call_id') == call_id), None)
        if episode is None or (episode.get('call_id') and episode['call_id'] != call_id):
            self.log('call outcome ignored: unknown episode or call id')
            return
        outcome = record['outcome']
        store.record_escalation_event(episode['id'], 'call_outcome', self.now, ok=outcome == 'answered',
                                      ref=call_id, detail=outcome)
        if outcome != 'answered':
            if store.close_episode(episode['id'], 'no_answer', self.now):
                store.add_discord_note(
                    f'I tried calling you but did not reach you ({outcome.replace("_", " ")}).', self.now)
                self.log(f'call outcome {outcome}: episode closed')
            else:
                self.log(f'late call outcome {outcome} for an already closed episode ignored')
            return
        store.note_user_reply(self.now)
        fallback = [it for it in (store.get(i) for i in episode['item_ids']) if it and it['status'] in ('active', 'submitted')]
        store.close_episode(episode['id'], 'engaged', self.now)
        transcript = owner_lines(record.get('transcript'))
        done = snoozed = skipped = []
        if transcript.strip():
            intents = self._classify('call', transcript, fallback, fallback)
            done, snoozed, skipped = self._apply_intents(store, intents, fallback)
        note = 'We spoke on the phone. ' + self._summary(done, snoozed, skipped)
        if transcript and is_verbal_stop_request(transcript):
            PhoneStore(self.data_dir).set_phone_stopped(True, reason='verbal stop request during a call', now=self.now)
            note += ' I will not call you again until you turn calls back on.'
            self.log('verbal stop request: phone_stopped latched')
        store.add_discord_note(note, self.now)
        self.log('answered call handled')

    # ---- episodes --------------------------------------------------------------------------

    def _advance_episode(self, store, ep: dict) -> None:
        now = self.now
        items = [store.get(i) for i in ep['item_ids']]
        open_items = [it for it in items if self._is_open(it)]
        if not open_items:
            gone = all((it is None or it['status'] in ('completed', 'stopped')) for it in items)
            self._end(store, ep, 'done' if gone else 'rescheduled')
            return
        last_user = store.get_engagement()['last_user_at']
        if last_user is not None and ep.get('discord_at') and last_user > ep['discord_at']:
            self._end(store, ep, 'engaged')
            return
        if now - ep['started_at'] > timedelta(minutes=escalation.EPISODE_MAX_AGE_MINUTES):
            self._end(store, ep, 'expired')
            return
        if ep['stage'] == 'call':
            if ep.get('call_at') and now - ep['call_at'] >= timedelta(minutes=escalation.CALL_OUTCOME_WAIT_MINUTES):
                self._end(store, ep, 'no_answer')
                if not self.dry_run:
                    store.add_discord_note('I tried calling you but did not hear back.', now)
            return
        if self.dry_run:
            self._plan_advance(ep)
            return
        outreach = Policy(self.data_dir).evaluate_outreach(now, fallback_timezone=self.tz)
        if not outreach['allowed']:
            self.log(f'episode {ep["id"]} waiting: {outreach["reason"]}')
            return
        if not self._budget_ok():
            self.log(f'episode {ep["id"]} deferred: tick time budget used up')
            return
        if ep['stage'] == 'discord':
            if now - ep['discord_at'] < timedelta(minutes=int(self.settings['smsAfterMinutes'])):
                return
            state = self._try_sms(store, ep, open_items)
            if state == 'wait':
                return
            if state == 'skipped':
                store.update_episode(ep['id'], stage='sms')
            ep = store.get_episode(ep['id'])
        if ep['stage'] == 'sms':
            reference = ep.get('sms_at') or ep['discord_at']
            if now - reference < timedelta(minutes=int(self.settings['callAfterMinutes'])):
                return
            if not self._budget_ok():
                self.log(f'episode {ep["id"]} call deferred: tick time budget used up')
                return
            state = self._try_call(store, ep, open_items)
            if state == 'failed':
                self._end(store, ep, 'call_failed')
            elif state == 'blocked':
                self._end(store, ep, 'exhausted')

    def _plan_advance(self, ep: dict) -> None:
        now = self.now
        if ep['stage'] == 'discord' and now - ep['discord_at'] >= timedelta(minutes=int(self.settings['smsAfterMinutes'])):
            self.plan(f'episode {ep["id"]}: would send SMS')
        elif ep['stage'] == 'sms' and now - (ep.get('sms_at') or ep['discord_at']) >= timedelta(
                minutes=int(self.settings['callAfterMinutes'])):
            self.plan(f'episode {ep["id"]}: would consider a call')
        else:
            self.plan(f'episode {ep["id"]}: waiting at stage {ep["stage"]}')

    def _end(self, store, ep: dict, reason: str) -> None:
        if self.dry_run:
            self.plan(f'episode {ep["id"]}: would close ({reason})')
            return
        if store.close_episode(ep['id'], reason, self.now):
            self.log(f'episode {ep["id"]} closed: {reason}')

    def _try_sms(self, store, ep: dict, open_items: list[dict]) -> str:
        command = self._sms_command()
        if not self.settings.get('smsEnabled') or command is None:
            self.log(f'episode {ep["id"]}: sms skipped (disabled or no sms_command)')
            return 'skipped'
        if store.count_escalation_events('sms', self._day_start(), ok_only=False) >= int(self.settings['maxSmsPerDay']):
            self.log(f'episode {ep["id"]}: sms skipped (daily cap)')
            return 'skipped'
        views = [self._view(it) for it in open_items]
        address = self.settings.get('addressAs', '')
        try:
            if not self._budget_ok():
                raise ComposerError('tick time budget used up')
            body = self.composer.write('sms', views, tone=self.settings['tone'], address_as=address,
                                       local_time=self._local_clock())
        except ComposerError as exc:
            self.log(f'sms composer failed ({exc}); using template')
            body = compose.template_sms(open_items, address)
        body = clean_text(body, compose.SMS_LIMIT)
        # At-most-once: the attempt row and the stage advance are committed BEFORE the command runs.
        event_id = store.begin_attempt(ep['id'], 'sms', self.now, stage='sms', sms_at=self.now)
        ok, ref, detail = escalation.send_sms(command, body, runner=self.sms_runner)
        self._finish(store, event_id, ok, ref, detail)
        self.log(f'episode {ep["id"]}: sms {"sent" if ok else "failed: " + detail}')
        return 'sent' if ok else 'failed'

    def _try_call(self, store, ep: dict, open_items: list[dict]) -> str:
        s, now = self.settings, self.now
        _, _, call_episodes = escalation.persistence_rule(s['persistence'])
        command = self._call_command()
        eligible = [it for it in open_items if (it.get('kind') or 'commitment') in s['callKinds']]

        def blocked(reason: str, state: str = 'blocked') -> str:
            self.log(f'episode {ep["id"]}: call {"waiting" if state == "wait" else "blocked"} ({reason})')
            return state

        if not s.get('callEscalationEnabled') or not s.get('ownerRingEnabled'):
            return blocked('call escalation disabled')
        if command is None:
            return blocked('no call_command')
        if ep['episode_no'] > call_episodes:
            return blocked('persistence does not allow calls in this episode')
        if not eligible:
            return blocked('no item kind in callKinds')
        try:
            to_number = check_number_allowed(str(s.get('ownerPhone') or ''))
        except PhoneSafetyError as exc:
            return blocked(f'ownerPhone rejected: {exc.code}')
        if PhoneStore(self.data_dir).is_phone_stopped():
            return blocked('phone_stopped latch')
        if store.count_escalation_events('call', self._day_start(), ok_only=False) >= int(s['maxCallsPerDay']):
            return blocked('daily call cap')
        if store.count_escalation_events('call', now - timedelta(hours=1), ok_only=False) >= int(s['maxRingsPerHour']):
            return blocked('hourly ring limit', 'wait')
        last = store.last_escalation_event_at('call', ok_only=False)
        if last is not None and (now - last).total_seconds() < int(s['minRingGapSeconds']):
            return blocked('minimum ring gap', 'wait')
        views = [self._view(it) for it in eligible]
        address = s.get('addressAs', '')
        try:
            if not self._budget_ok():
                raise ComposerError('tick time budget used up')
            brief, opening = self.composer.write_call(views, tone=s['tone'], address_as=address,
                                                      local_time=self._local_clock())
        except ComposerError as exc:
            self.log(f'call composer failed ({exc}); using template')
            brief, opening = compose.template_call(eligible, address)
        payload = {
            'to': to_number,
            'episode_id': ep['id'],
            'items': [{'id': it['id'], 'title': it['title'], 'kind': it.get('kind') or 'commitment'} for it in eligible],
            'brief': clean_text(brief, compose.BRIEF_LIMIT),
            'opening': clean_text(opening, compose.OPENING_LIMIT),
            'inbox': str(inbox.inbox_path(self.data_dir).resolve()),
        }
        # At-most-once: the attempt row and stage='call' are committed BEFORE the command runs, so an unknown
        # outcome (crash, kill, lost record) counts as placed and is never retried.
        event_id = store.begin_attempt(ep['id'], 'call', now, stage='call', call_at=now)
        ok, call_id, detail = escalation.place_call(command, payload, runner=self.call_runner)
        self._finish(store, event_id, ok, call_id, detail)
        self.log(f'episode {ep["id"]}: call to {mask_phone(to_number)} {"placed" if ok else "failed: " + detail}')
        if not ok:
            return 'failed'
        if call_id:
            try:
                store.update_episode(ep['id'], call_id=call_id)
            except Exception as exc:
                self.log(f'could not record call id ({type(exc).__name__})')
        return 'placed'

    # ---- new episodes ----------------------------------------------------------------------

    def _due_candidates(self, store) -> list[dict]:
        now = self.now
        max_episodes, spacing_minutes, _ = escalation.persistence_rule(self.settings['persistence'])
        holds = store.active_holds(now)
        in_episode = {i for ep in store.list_episodes(status='open') for i in ep['item_ids']}
        history = store.episode_history(self._local_day())
        out = []
        for item in store.list():
            if not self._is_open(item) or item['id'] in holds or item['id'] in in_episode:
                continue
            if item.get('claim_until') and item['claim_until'] > now:
                continue
            meta = item.get('metadata') or {}
            if item.get('kind') == 'watch' and meta.get('watch'):
                continue
            count, last_end = history.get(item['id'], (0, None))
            if count >= max_episodes:
                continue
            if last_end is not None and now - last_end < timedelta(minutes=spacing_minutes):
                continue
            out.append(item)
        return out

    @staticmethod
    def _is_first_scheduled_cue(item: dict, history: dict) -> bool:
        return (item.get('kind') == 'non_negotiable'
                and ResponsibilityStore._daily_spec(item.get('metadata') or {}) is not None
                and history.get(item['id'], (0, None))[0] == 0)

    def _maybe_start_episode(self, store, candidates: list[dict]) -> str:
        if not candidates:
            return ''
        now, s = self.now, self.settings
        titles = ', '.join(it['title'] for it in candidates)
        policy = Policy(self.data_dir)
        verdict = policy.evaluate_wake(now, fallback_timezone=self.tz)
        if not verdict.get('allowed'):
            self.log(f'check-in blocked by policy: {verdict.get("reason")}')
            if self.dry_run:
                self.plan(f'blocked by policy ({verdict.get("reason")}): {titles}')
            return ''
        engagement = store.get_engagement()
        cap = int(s.get('maxUnanswered') or 0)
        gap = int(s.get('minWakeGapMinutes') or 0)
        reason = ''
        if cap and engagement['unanswered_wakes'] >= cap:
            reason = 'max_unanswered'
        elif gap and engagement['last_wake_at'] is not None and now - engagement['last_wake_at'] < timedelta(minutes=gap):
            reason = 'min_wake_gap'
        if reason:
            self.log(f'check-in blocked: {reason}')
            if self.dry_run:
                self.plan(f'blocked ({reason}): {titles}')
            return ''
        if self.dry_run:
            self.plan(f'would triage and send a Discord check-in for: {titles}')
            return ''

        views = [self._view(it) for it in candidates]
        last_user = engagement['last_user_at']
        context = {
            'minutes_since_owner_message': int((now - last_user).total_seconds() // 60) if last_user else None,
            'unanswered_checkins': engagement['unanswered_wakes'],
        }
        if not self._budget_ok():
            self.log('check-in deferred: tick time budget used up')
            return ''
        history = store.episode_history(self._local_day())
        if any(self._is_first_scheduled_cue(it, history) for it in candidates):
            # A scheduled non-negotiable always cues on its first episode of the day; triage would
            # otherwise skip or snooze it right after the owner was active. Later episodes still triage.
            decision = {'action': 'nudge'}
            self.log('triage bypassed: first scheduled non-negotiable cue today')
        else:
            try:
                decision = self.composer.triage(views, local_time=self._local_clock(), tone=s['tone'],
                                                persistence=s['persistence'], context=context)
            except ComposerError as exc:
                self.log(f'triage failed ({exc}); defaulting to nudge')
                decision = {'action': 'nudge'}
        if decision['action'] == 'skip':
            hold = now + timedelta(minutes=max(gap, MIN_SKIP_HOLD_MINUTES))
            for item in candidates:
                store.set_hold(item['id'], hold)
            self.log('triage: skip')
            return ''
        if decision['action'] == 'snooze':
            minutes = int(decision.get('snooze_minutes') or 60)
            for item in candidates:
                store.snooze(item['id'], now + timedelta(minutes=minutes))
            self.log(f'triage: snooze {minutes} min')
            return ''
        if not policy.reserve_wake(now, fallback_timezone=self.tz):
            self.log('check-in not reserved by policy')
            return ''
        address = s.get('addressAs', '')
        try:
            if not self._budget_ok():
                raise ComposerError('tick time budget used up')
            text = self.composer.write('discord', views, tone=s['tone'], address_as=address,
                                       local_time=self._local_clock())
        except ComposerError as exc:
            self.log(f'writer failed ({exc}); using template')
            text = compose.template_discord(candidates, address)
        text = clean_text(text, compose.DISCORD_LIMIT) or compose.template_discord(candidates, address)
        episode_no = 1 + max(history.get(item['id'], (0, None))[0] for item in candidates)
        episode = store.create_episode([it['id'] for it in candidates], self._local_day(), episode_no, now)
        store.record_escalation_event(episode['id'], 'discord', now, ok=True, detail=f'{len(candidates)} item(s)')
        store.note_wake_sent(now)
        self.log(f'episode {episode["id"]} started #{episode_no} with {len(candidates)} item(s)')
        return text

    # ---- output ----------------------------------------------------------------------------

    def _assemble_output(self, store, checkin: str) -> str:
        if self.dry_run:
            return '\n'.join(f'PLAN: {line}' for line in self.plans)
        parts = [discord_safe(checkin)] if checkin else []
        total = len(parts[0]) if parts else 0
        included = []
        for note in store.pending_discord_notes():
            line = discord_safe(' '.join(note['text'].split()))
            room = OUTPUT_LIMIT - total - (1 if parts else 0)
            if len(line) > room:
                if parts and len(line) <= OUTPUT_LIMIT:
                    break  # fits in a message of its own: send it next tick
                if room < 40:
                    break
                line = line[: room - 3].rstrip() + '...'  # larger than any message: truncate, never block the queue
            parts.append(line)
            total += 1 + len(line)
            included.append(note['id'])
        store.mark_notes_sent(included)
        return '\n'.join(parts)


# ---- entry point ---------------------------------------------------------------------------


def resolve_data_dir(arg: str = '') -> Path:
    if arg:
        return Path(arg).expanduser()
    env = os.environ.get('BUTLER_DATA_DIR')
    if env:
        return Path(env).expanduser()
    try:
        from plugins.plugin_storage import plugin_data_dir
        return Path(plugin_data_dir('butler'))
    except ImportError:
        from .paths import butler_data_dir
        return butler_data_dir(create=True)


def acquire_lock(data_dir: Path):
    """Non-blocking exclusive flock on tick.lock. Returns the open handle, or None when busy."""
    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle = open(data_dir / 'tick.lock', 'a+')
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    return handle


def run_once(data_dir, *, dry_run: bool = False, host: dict | None = None, config_timezone: str | None = None,
             **kwargs) -> str | None:
    """Lock, run one tick, return its stdout text. Returns None when another tick holds the lock."""
    data_dir = Path(data_dir)
    lock = acquire_lock(data_dir)
    if lock is None:
        return None
    try:
        if host is None:
            cfg = owner.load_host_config()
            host = owner.host_settings(config=cfg)
            if config_timezone is None:
                config_timezone = cfg.get('timezone', '') if isinstance(cfg.get('timezone'), str) else ''
        return Tick(data_dir, host=host, dry_run=dry_run, config_timezone=config_timezone or '', **kwargs).run()
    finally:
        lock.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog='butler.tick', description='Run one Butler external tick.')
    parser.add_argument('--data-dir', default='', help='Override the Butler data directory (also BUTLER_DATA_DIR)')
    parser.add_argument('--dry-run', action='store_true', help='Plan only: no sends, no claude calls, no state changes')
    args = parser.parse_args(argv)
    data_dir = resolve_data_dir(args.data_dir)
    try:
        output = run_once(data_dir, dry_run=args.dry_run)
    except Exception:
        TickLog(data_dir / 'tick.log')('tick crashed: ' + traceback.format_exc().strip().splitlines()[-1])
        print('butler tick crashed; see tick.log', file=sys.stderr)
        return 1
    if output:
        sys.stdout.write(output + '\n')
    return 0


if __name__ == '__main__':  # pragma: no cover
    sys.exit(main())
