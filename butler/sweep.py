"""Check-in sweep entry point: `python -m butler.sweep [--data-dir DIR] [--dry-run | --preview]`.

Runs every cron tick but acts at most once per slot (`sweepWindowStart + k * sweepIntervalMinutes`, DST-safe). A slot
with nothing new makes no model call and prints nothing. Otherwise: deterministic catches, Haiku triage of the rest,
calibration, a Sonnet writer (deterministic template on failure), then commit and print.
Waiting cases write no state, so a later run inside the same slot grace retries.
"""
from __future__ import annotations

import sys
from datetime import timedelta

from .compose import ComposerError
from .duet import composer as K, entry, render
from .duet.gates import outreach_gate
from .duet.gather import gather
from .duet.sandbox import lock_is_held
from .duet.slots import Slot, current_slot
from .store import ResponsibilityStore

TICK_CHECKIN_QUIET = timedelta(minutes=10)
LATE_HOUR = 21


def _minutes(value: str) -> int:
    hour, minute = value.split(':')
    return int(hour) * 60 + int(minute)


class Sweep(entry.DuetJob):
    name = 'sweep'
    lock_name = 'sweep.lock'
    budget_default = 240

    # ---- gates -------------------------------------------------------------------------------

    def _tick_checkin_recent(self) -> bool:
        path = self.data_dir / 'responsibilities.sqlite3'
        if not path.exists():
            return False
        try:
            store = ResponsibilityStore(path)
            try:
                last = store.last_escalation_event_at('discord', ok_only=True)
            finally:
                store.close()
        except Exception:
            return False
        return last is not None and timedelta(0) <= self.now - last < TICK_CHECKIN_QUIET

    def _brief_pending(self, store) -> bool:
        s = self.settings
        if not s['briefEnabled']:
            return False
        local = self.local_now
        minute = local.hour * 60 + local.minute
        return (_minutes(s['briefTime']) <= minute < _minutes(s['briefCatchupUntil'])
                and not store.run_delivered('brief', self.local_day))

    def _hold(self, store, slot) -> str:
        """Why the sweep must not act right now ('' when it may). No state is written for any of these."""
        s = self.settings
        if not s['sweepEnabled']:
            return 'sweeps are disabled (sweepEnabled is false)'
        ok, reason = outreach_gate(self.data_dir, s, self.now, self.tz)
        if not ok:
            return f'outreach gate closed ({reason})'
        if slot is None:
            return 'no check-in slot is open now'
        if store.run_exists('sweep', slot.key):
            return f'slot {slot.key} already ran'
        if self._brief_pending(store):
            return "waiting for today's brief"
        if self._tick_checkin_recent():
            return 'a Butler check-in went out in the last 10 minutes'
        if store.messages_today('sweep', self.local_day) >= s['sweepDailyLimit']:
            return f'sweepDailyLimit {s["sweepDailyLimit"]} reached'
        return ''

    # ---- decide ------------------------------------------------------------------------------

    def _is_late(self) -> bool:
        return self.local_now.hour >= LATE_HOUR

    def _triage(self, refs, excerpts):
        """{ref: decision dict} for observations needing a model call; None when Claude failed."""
        s = self.settings
        if not refs:
            return {}
        if not self.budget.ok(10):
            self.log('sweep: time budget used up before triage')
            return None
        try:
            return self.composer.sweep_triage(refs, excerpts, tz=self.tz, now=self.now, vip=s['vipSenders'],
                                              ignore=s['ignoreSenders'], topics=s['topics'], budget=self.budget)
        except ComposerError as exc:
            self.log(f'sweep: triage failed ({exc})')
            return None

    def _write(self, refs, excerpts):
        s = self.settings
        try:
            if not self.budget.ok(10):
                raise ComposerError('time budget used up')
            return self.composer.sweep_write(refs, excerpts, tz=self.tz, now=self.now, tone=s['tone'],
                                             address_as=s['addressAs'], vip=s['vipSenders'], ignore=s['ignoreSenders'],
                                             topics=s['topics'], budget=self.budget), 'claude'
        except ComposerError as exc:
            self.log(f'sweep: writer failed ({exc}); using template')
            parsed = K.template_sweep(refs, tz=self.tz, now=self.now)
            return parsed, 'template'

    def _classify(self, result, store):
        """Split observations into (now, brief, ignore, undecided) lists of (obs, needs_reply) using rules and triage."""
        s = self.settings
        now_keys, brief_keys, ignore_keys, replies = [], [], [], {}
        refs = K.assign_refs(result.observations)
        by_key = {o.key: ref for ref, o in refs.items()}
        to_triage = {}
        for ref, obs in refs.items():
            rule = result.rules.get(obs.key)
            if rule == 'now':
                now_keys.append(obs.key)
            elif rule == 'brief':
                brief_keys.append(obs.key)
            elif obs.decision == 'now' and obs.status == 'new':
                now_keys.append(obs.key)  # waited for a later slot (daily limit or message cap): skip triage
            else:
                to_triage[ref] = obs
        decided = self._triage({r: o for r, o in to_triage.items()}, result.excerpts)
        failed = decided is None
        undecided = []
        if not failed:
            for ref, obs in to_triage.items():
                verdict = decided.get(ref) or {'decision': 'brief', 'needs_reply': False, 'urgent': False}
                replies[obs.key] = verdict['needs_reply']
                decision = verdict['decision']
                if decision == 'now' and self._is_late() and not verdict['urgent']:
                    decision = 'brief'  # after 21:00 prefer the morning brief unless it is urgent
                {'now': now_keys, 'brief': brief_keys, 'ignore': ignore_keys}[decision].append(obs.key)
        else:
            undecided = [o.key for o in to_triage.values()]
        mentioned = store.mentioned_on(now_keys, self.local_day)
        now_keys = [k for k in now_keys if k not in mentioned]
        return refs, by_key, now_keys, brief_keys, ignore_keys, replies, undecided, failed

    # ---- run ---------------------------------------------------------------------------------

    def _run(self) -> str:
        if not self.load():
            return ''
        sandboxed = self.dry_run or self.preview
        store = self.open_store()
        try:
            s = self.settings
            slot = current_slot(self.now, self.tz, s['sweepWindowStart'], s['sweepWindowEnd'], s['sweepIntervalMinutes'])
            reason = self._hold(store, slot)
            if not sandboxed and not reason and lock_is_held(self.data_dir, 'brief.lock'):
                reason = 'the brief is running'
            if reason:
                self.log(f'sweep waiting: {reason}')
                if not sandboxed:
                    return ''
                self.plan(f'{reason}; this {"dry run" if self.dry_run else "preview"} continues anyway')
            elif slot is not None:
                self.plan(f'slot {slot.key} eligible')
            if slot is None:
                slot = Slot('preview', self.local_day, self.now)
            if not sandboxed and not self.probe():
                self.log('sweep deferred: offline')
                return ''
            store.purge(self.now)
            result = gather(self.cfg, s, mode='sweep', now=self.now, tz=self.tz, store=store, runner=self.runner,
                            opener=self.opener, budget=self.budget, log=self.log, read_previews=not self.dry_run,
                            data_dir=self.data_dir, gmail_runner=self.gmail_runner)
            self.log('gathered ' + ' '.join(f'{k}={v}' for k, v in sorted(result.counts.items())))
            if not result.observations:
                self.plan('nothing new: no model call, no message')
                return self._finish_silent(store, slot, 'nothing new', [])
            if self.dry_run:
                return self._plan_output(result)
            refs, by_key, now_keys, brief_keys, ignore_keys, replies, undecided, failed = self._classify(result, store)
            updates = self._status_updates(brief_keys, ignore_keys, replies)
            if not now_keys:
                if failed:
                    self.log(f'sweep: nothing to send and triage failed for {len(undecided)} observation(s); will retry')
                    return self._sandbox_text('')
                return self._finish_silent(store, slot, f'triaged={len(refs)} now=0', updates)
            now_refs = {ref: refs[ref] for ref in (by_key[k] for k in now_keys)}
            parsed, detail = self._write(now_refs, result.excerpts)
            fresh_labels = self._fresh_unreachable(store, result.unreachable)
            text = render.render_sweep(parsed, now_refs, tz=self.tz, unreachable=fresh_labels)
            if not text:
                return self._finish_silent(store, slot, 'empty message', updates)
            mentioned = {r for line in (*parsed.items, *parsed.offers) for r in (line.ref, *line.refs)}
            sent_keys = [now_refs[r].key for r in now_refs if r in mentioned]
            waiting = [k for k in now_keys if k not in sent_keys]
            updates += [{'keys': [key], 'status': 'reported', 'decision': 'now', 'local_day': self.local_day,
                         'needs_reply': replies.get(key)} for key in sent_keys]
            if waiting:
                updates.append({'keys': waiting, 'status': 'new', 'decision': 'now'})
            store.commit_run('sweep', slot.key, self.local_day, self.now, 'delivered', 1,
                             f'{detail} triaged={len(refs)} now={len(sent_keys)} waiting={len(waiting)}', updates)
            if not sandboxed:
                for label in fresh_labels:
                    store.meta_set(f'unreach:{label}:{self.local_day}', '1')
            self.log(f'sweep delivered ({detail}, {len(sent_keys)} item(s), {len(waiting)} waiting)')
            return text
        finally:
            store.close()

    # ---- helpers -----------------------------------------------------------------------------

    @staticmethod
    def _status_updates(brief_keys, ignore_keys, replies) -> list[dict]:
        updates = []
        for status, decision, keys in (('queued_for_brief', 'brief', brief_keys), ('ignored', 'ignore', ignore_keys)):
            for key in keys:
                updates.append({'keys': [key], 'status': status, 'decision': decision, 'needs_reply': replies.get(key)})
        return updates

    def _fresh_unreachable(self, store, labels) -> list[str]:
        return [label for label in labels if store.meta_get(f'unreach:{label}:{self.local_day}') is None]

    def _finish_silent(self, store, slot, detail, updates) -> str:
        store.commit_run('sweep', slot.key, self.local_day, self.now, 'silent', 0, detail, updates)
        self.log(f'sweep silent ({detail})')
        return self._sandbox_text('')

    def _sandbox_text(self, text: str) -> str:
        if self.dry_run:
            return self.output('')
        if self.preview and not text:
            return 'Nothing to send.'
        return text

    def _plan_output(self, result) -> str:
        by_source: dict[str, int] = {}
        for obs in result.observations:
            by_source[obs.source] = by_source.get(obs.source, 0) + 1
        self.plan('gathered observations: ' + ', '.join(f'{k}={v}' for k, v in sorted(by_source.items())))
        fixed = sum(1 for o in result.observations if o.key in result.rules)
        self.plan(f'{fixed} deterministic catch(es), would triage {len(result.observations) - fixed} observation(s)')
        self.plan(f'would read {result.counts.get("previews_planned", 0)} mail preview(s)')
        self.plan(f'would write a message with Claude ({self.composer.writer_model}) if anything is marked now')
        if result.unreachable:
            self.plan("couldn't reach: " + ', '.join(result.unreachable))
        return self.output('')


def run_once(data_dir, *, dry_run=False, preview=False, host=None, config_timezone=None, **kwargs):
    return entry.run_once(Sweep, data_dir, dry_run=dry_run, preview=preview, host=host,
                          config_timezone=config_timezone, **kwargs)


def main(argv=None) -> int:
    return entry.main(Sweep, argv)


if __name__ == '__main__':  # pragma: no cover
    sys.exit(main())
