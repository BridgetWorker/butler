"""Morning brief entry point: `python -m butler.brief [--data-dir DIR] [--dry-run | --preview]`.

One run: lock, settings, eligibility (enabled, not paused, outreach gate, time window, not yet delivered today),
connectivity probe, gather, compose (Sonnet, deterministic template on failure), render, commit, print.
An outage at briefTime writes no state, so the next 15 minute cron run retries until briefCatchupUntil.
"""
from __future__ import annotations

import sys

from .compose import ComposerError
from .duet import composer as K, entry, render
from .duet.gates import outreach_gate
from .duet.gather import gather
from .duet.obs import Observation


def _minutes(value: str) -> int:
    hour, minute = value.split(':')
    return int(hour) * 60 + int(minute)


class Brief(entry.DuetJob):
    name = 'brief'
    lock_name = 'brief.lock'
    budget_default = 300

    # ---- eligibility -------------------------------------------------------------------------

    def _blocked(self, store) -> str:
        """Why the brief must not run now ('' when it may). Sandboxed runs report it as a PLAN line and go on."""
        s = self.settings
        if not s['briefEnabled']:
            return 'brief is disabled (briefEnabled is false)'
        ok, reason = outreach_gate(self.data_dir, s, self.now, self.tz)
        if not ok:
            return f'outreach gate closed ({reason})'
        local = self.local_now
        minute = local.hour * 60 + local.minute
        if minute < _minutes(s['briefTime']):
            return f'before briefTime {s["briefTime"]}'
        if minute >= _minutes(s['briefCatchupUntil']):
            return f'past briefCatchupUntil {s["briefCatchupUntil"]}'
        if store.run_delivered('brief', self.local_day):
            return "today's brief was already delivered"
        return ''

    # ---- compose -----------------------------------------------------------------------------

    def _compose(self, refs, excerpts):
        """(ParsedBrief, detail). Claude first; the deterministic template when it fails or says nothing."""
        s = self.settings
        if not refs:
            return K.ParsedBrief(), 'empty'
        try:
            if not self.budget.ok(10):
                raise ComposerError('time budget used up')
            parsed = self.composer.brief(
                refs, excerpts, tz=self.tz, now=self.now, tone=s['tone'], address_as=s['addressAs'],
                vip=s['vipSenders'], ignore=s['ignoreSenders'], topics=s['topics'], budget=self.budget)
            if any(parsed.sections.values()) or parsed.offers:
                return parsed, 'claude'
            self.log('brief: Claude returned nothing usable; using template')
        except ComposerError as exc:
            self.log(f'brief: composer failed ({exc}); using template')
        return K.template_brief(refs, tz=self.tz, now=self.now, vip=s['vipSenders'], ignore=s['ignoreSenders']), 'template'

    @staticmethod
    def _included(parsed) -> list[str]:
        refs = []
        for lines in (*parsed.sections.values(), parsed.offers):
            for line in lines:
                refs.extend((line.ref, *line.refs))
        return refs

    # ---- run ---------------------------------------------------------------------------------

    def _run(self) -> str:
        if not self.load():
            return ''
        sandboxed = self.dry_run or self.preview
        store = self.open_store()
        try:
            reason = self._blocked(store)
            if reason:
                self.log(f'brief skipped: {reason}')
                if not sandboxed:
                    return ''
                self.plan(f'{reason}; this {"dry run" if self.dry_run else "preview"} continues anyway')
            else:
                self.plan(f'brief eligible: local {self.local_now.strftime("%H:%M")}, day {self.local_day}')
            if not sandboxed and not self.probe():
                self.log('brief deferred: offline')
                return ''
            counts = store.purge(self.now)
            self.log(f'purged {sum(counts.values())} old row(s)')
            result = gather(self.cfg, self.settings, mode='brief', now=self.now, tz=self.tz, store=store,
                            runner=self.runner, opener=self.opener, budget=self.budget, log=self.log,
                            read_previews=not self.dry_run, data_dir=self.data_dir, gmail_runner=self.gmail_runner)
            self.log('gathered ' + ' '.join(f'{k}={v}' for k, v in sorted(result.counts.items())))
            refs = K.assign_refs(result.observations)
            if self.dry_run:
                return self._plan_output(result, refs)
            parsed, detail = self._compose(refs, result.excerpts)
            text = render.render_brief(
                parsed, refs, tz=self.tz, now=self.now, address_as=self.settings['addressAs'],
                weather=result.weather, headlines=result.headlines, unreachable=result.unreachable,
                quiet_note='' if refs else 'Nothing needs you today.')
            keys = [refs[r].key for r in dict.fromkeys(self._included(parsed)) if r in refs]
            store.commit_run('brief', self.local_day, self.local_day, self.now, 'delivered', 1,
                             f'{detail} observations={len(refs)} included={len(keys)}',
                             [{'keys': keys, 'status': 'reported', 'decision': 'brief_included',
                               'local_day': self.local_day}])
            self.log(f'brief delivered ({detail}, {len(keys)} of {len(refs)} observations included)')
            return text
        finally:
            store.close()

    def _plan_output(self, result, refs) -> str:
        by_source: dict[str, int] = {}
        for obs in refs.values():
            by_source[obs.source] = by_source.get(obs.source, 0) + 1
        shown = ', '.join(f'{k}={v}' for k, v in sorted(by_source.items())) or 'none'
        self.plan(f'gathered observations: {shown}')
        self.plan(f'would read {result.counts.get("previews_planned", 0)} mail preview(s)')
        if refs:
            self.plan(f'would compose the brief with Claude ({self.composer.writer_model}) from {len(refs)} observation(s)')
        else:
            self.plan('no observations: the brief would be a greeting only, no model call')
        if result.weather:
            self.plan('weather line available')
        if result.headlines:
            self.plan(f'{len(result.headlines)} headline(s) available')
        if result.unreachable:
            self.plan("couldn't reach: " + ', '.join(result.unreachable))
        return self.output('')


def run_once(data_dir, *, dry_run=False, preview=False, host=None, config_timezone=None, **kwargs):
    return entry.run_once(Brief, data_dir, dry_run=dry_run, preview=preview, host=host,
                          config_timezone=config_timezone, **kwargs)


def main(argv=None) -> int:
    return entry.main(Brief, argv)


if __name__ == '__main__':  # pragma: no cover
    sys.exit(main())
