"""Deterministic gather: sources -> observations stored in duet.sqlite3. No model, no mail state changes.

Returns the observations that are actionable now (status `new`, plus `queued_for_brief` for the brief), the source
labels that could not be reached, counts, optional weather and headline lines, mail excerpts (never stored) and the
deterministic calibration rules (`now` or `brief`) the sweep applies on top of triage.
"""
from __future__ import annotations

import subprocess
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import obs as O
from .prefilter import classify_sender, is_automated
from .sources import SourceError
from .sources import calendar as cal
from .sources.gmail import GmailSource
from .sources.kanboard import KanboardClient
from .sources.mail import HimalayaClient, parse_date
from .sources.news import NewsClient

UTC = timezone.utc
STALE_MAIL_HOURS = 72
MAX_CANDIDATES = 25
MAX_FOLLOWUPS = 5
SWEEP_PREVIEWS = 10
BRIEF_PREVIEWS = 15
EVENT_SOON = timedelta(hours=3)
CONFLICT_NOW = timedelta(hours=12)
SWEEP_WINDOW = timedelta(hours=26)
MIN_STEP_SECONDS = 5


@dataclass
class GatherResult:
    observations: list = field(default_factory=list)
    unreachable: list = field(default_factory=list)
    counts: dict = field(default_factory=dict)
    weather: str = ''
    headlines: list = field(default_factory=list)
    excerpts: dict = field(default_factory=dict)
    rules: dict = field(default_factory=dict)


def _iso(value: datetime) -> str:
    return value.isoformat(timespec='seconds')


def _label_for_entity(entity: str, labels: dict) -> str:
    return labels.get(entity) or entity.split('.', 1)[-1].replace('_', ' ').title()


class _Run:
    def __init__(self, cfg, settings, mode, now, tz, store, runner, opener, budget, log, read_previews, data_dir,
                 gmail_runner=None):
        self.cfg, self.settings, self.mode, self.now = cfg, settings, mode, now
        self.zone = ZoneInfo(tz or 'UTC')
        self.local_now = now.astimezone(self.zone)
        self.local_day = self.local_now.date().isoformat()
        self.store, self.budget = store, budget
        self.runner = runner or subprocess.run
        self.opener = opener or urllib.request.urlopen
        self.log_fn = log or (lambda message: None)
        self.read_previews = read_previews
        self.data_dir = data_dir
        self.gmail_runner = gmail_runner
        self.result = GatherResult()
        self.counts = self.result.counts
        self.vip = settings.get('vipSenders') or []
        self.ignore = settings.get('ignoreSenders') or []
        self.own = {a.address for a in cfg.mail.accounts if a.address} if cfg.mail else set()
        self.inboxes: dict[str, list] = {}   # account -> INBOX envelopes (successful listings only)
        self.cur = {'kanboard': None, 'butler': None}
        self._hass = None

    # ---- helpers ---------------------------------------------------------------------------

    def bump(self, key, n=1):
        self.counts[key] = self.counts.get(key, 0) + n

    def log(self, message):
        self.log_fn(message)

    def can_call(self) -> bool:
        return self.budget is None or self.budget.ok(MIN_STEP_SECONDS)

    def unreachable(self, label, category):
        if label not in self.result.unreachable:
            self.result.unreachable.append(label)
        self.log(f'source unreachable: {label} ({category})')

    def hass(self):
        if self._hass is None:
            self._hass = cal.HassClient.from_config(self.cfg.calendar, opener=self.opener)
        return self._hass

    # ---- mail ------------------------------------------------------------------------------

    def _mail_obs(self, account, label, folder, uid, sender_name, sender_addr, subject, date):
        meta = {'account': account, 'label': label, 'folder': folder, 'uid': uid, 'sender_name': O.short(sender_name, 80),
                'sender_addr': sender_addr, 'subject': O.short(subject), 'date': date}
        return O.Observation(O.key_mail(account, folder, uid, date), 'mail', meta)

    def _screen(self, obs, sender_addr, sent_at, fresh_only=True) -> None:
        """Set status/decision for stale or prefiltered mail so it is stored once and never evaluated again."""
        kind = classify_sender(sender_addr, self.vip, self.ignore)
        if kind in ('ignore', 'automated'):
            obs.status, obs.decision = 'ignored', 'prefilter'
            self.bump('mail_prefiltered')
        elif sent_at is not None and self.now - sent_at > timedelta(hours=STALE_MAIL_HOURS):
            obs.status, obs.decision = 'ignored', 'stale'
            self.bump('mail_stale')

    def gather_mail(self):
        mail = self.cfg.mail
        if mail is None:
            self._gather_gmail()
            return
        client = HimalayaClient(mail, runner=self.runner)
        top = mail.page_size
        for account in mail.accounts:
            if not self.can_call():
                self.bump('skipped_budget')
                continue
            try:
                envelopes = client.list_envelopes(account.name, 'INBOX', max(top, 50))
            except SourceError as exc:
                self.unreachable(account.label, exc.category)
                continue
            self.inboxes[account.name] = envelopes
            ordered = sorted(envelopes, key=lambda e: parse_date(e.date) or datetime.min.replace(tzinfo=UTC), reverse=True)
            unread = [e for e in ordered[:top] if not e.seen]
            fresh = []
            for env in unread:
                obs = self._mail_obs(account.name, account.label, 'INBOX', env.uid, env.from_name, env.from_addr,
                                     env.subject, env.date)
                self._screen(obs, env.from_addr, parse_date(env.date))
                fresh.append(obs)
            self.store.upsert_observations(fresh, self.now)
            current = {e.uid for e in envelopes if not e.seen}
            gone = [o.key for o in self.store.list_observations(status='new', source='mail')
                    if o.meta.get('account') == account.name and o.meta.get('folder') == 'INBOX'
                    and str(o.meta.get('uid')) not in current]
            if gone:
                self.store.set_status(gone, 'resolved', self.now, decision='seen')
        self._gather_gmail()

    def _gather_gmail(self):
        gmail = self.cfg.gmail
        if gmail is None or not self.can_call():
            return
        source = GmailSource(gmail.command, runner=self.gmail_runner)
        try:
            messages = source.fetch()
        except SourceError as exc:
            self.unreachable('Gmail', exc.category)
            return
        fresh = []
        for msg in messages:
            if not msg.unread:
                continue
            obs = self._mail_obs('gmail', 'Gmail', 'INBOX', msg.uid, msg.from_name, msg.from_addr, msg.subject, msg.date)
            self._screen(obs, msg.from_addr, parse_date(msg.date))
            fresh.append(obs)
            if obs.status == 'new':
                self.result.excerpts[obs.key] = msg.snippet
        self.store.upsert_observations(fresh, self.now)

    # ---- quiet threads -----------------------------------------------------------------------

    def gather_followups(self):
        mail = self.cfg.mail
        if mail is None:
            return
        after = timedelta(days=int(self.settings.get('followupAfterDays', 3)))
        max_age = timedelta(days=int(self.settings.get('followupMaxAgeDays', 14)))
        client = HimalayaClient(mail, runner=self.runner)
        candidates = []
        for account in mail.accounts:
            inbox = self.inboxes.get(account.name)
            if inbox is None or not self.can_call():
                continue
            try:
                sent = client.list_envelopes(account.name, 'Sent', max(mail.page_size, 50))
            except SourceError as exc:
                self.unreachable(account.label, exc.category)
                continue
            replies = {}
            for env in inbox:
                when = parse_date(env.date)
                if when is not None:
                    replies[env.from_addr] = max(replies.get(env.from_addr, when), when)
            for env in sent:
                when = parse_date(env.date)
                if when is None or not (after <= self.now - when <= max_age):
                    continue
                to = env.to_addr
                if (not to or '@' not in to or to in self.own or is_automated(to)
                        or classify_sender(to, [], self.ignore) == 'ignore'):
                    continue
                if to in replies and replies[to] > when:
                    continue
                key = O.key_followup(account.name, env.uid)
                if self.store.get(key) is not None:
                    continue
                meta = {'account': account.name, 'label': account.label, 'uid': env.uid,
                        'to_name': O.short(env.to_name, 80), 'to_addr': to, 'subject': O.short(env.subject),
                        'sent_date': env.date}
                candidates.append((when, O.Observation(key, 'followup', meta)))
        candidates.sort(key=lambda row: row[0], reverse=True)
        picked = [obs for _, obs in candidates[:MAX_FOLLOWUPS]]
        self.store.upsert_observations(picked, self.now)
        self.bump('followups', len(picked))
        # A reply that arrived later closes an older suggestion.
        replied = []
        for obs in self.store.list_observations(status='new', source='followup'):
            inbox = self.inboxes.get(obs.meta.get('account'))
            sent_at = parse_date(obs.meta.get('sent_date'))
            if inbox is None or sent_at is None:
                continue
            if any(e.from_addr == obs.meta.get('to_addr') and (parse_date(e.date) or sent_at) > sent_at for e in inbox):
                replied.append(obs.key)
        if replied:
            self.store.set_status(replied, 'resolved', self.now, decision='replied')

    # ---- calendar ----------------------------------------------------------------------------

    def gather_calendar(self):
        entities = self.settings.get('calendars') or []
        if self.cfg.calendar is None or not entities:
            return
        if self.mode == 'brief':
            start = datetime.combine(self.local_now.date(), dtime.min, tzinfo=self.zone)
            end = start + timedelta(days=2)
        else:
            start, end = self.now, self.now + SWEEP_WINDOW
        labels = self.cfg.calendar.labels
        events, failed = [], False
        try:
            client = self.hass()
        except SourceError as exc:
            self.unreachable('Calendar', exc.category)
            return
        for entity in entities:
            if not self.can_call():
                self.bump('skipped_budget')
                failed = True
                continue
            try:
                got = client.calendar_events(entity, start, end, self.zone)
            except SourceError as exc:
                failed = True
                self.unreachable('Calendar', exc.category)
                continue
            events.extend((ev, _label_for_entity(entity, labels)) for ev in got)
        seen, unique = set(), []
        for ev, label in events:  # a mirrored event (same summary and times on two calendars) counts once
            sig = (ev.summary, ev.start, ev.end, ev.all_day)
            if sig not in seen:
                seen.add(sig)
                unique.append((ev, label))
        label_of = {id(ev): label for ev, label in unique}
        fresh = []
        today = self.local_now.date()
        for ev, label in unique:
            starts_in = ev.start - self.now
            if self.mode == 'brief':
                if ev.all_day:
                    if not (ev.start.astimezone(self.zone).date() <= today < ev.end.astimezone(self.zone).date()
                            or ev.start.astimezone(self.zone).date() == today):
                        continue
                elif not (ev.end > self.now and ev.start.astimezone(self.zone).date() == today):
                    continue
            else:
                if ev.all_day or not timedelta(0) <= starts_in <= EVENT_SOON:
                    continue
            key = O.key_calendar(ev.entity, ev.uid, _iso(ev.start))
            meta = {'entity': ev.entity, 'label': label, 'summary': O.short(ev.summary), 'start': _iso(ev.start),
                    'end': _iso(ev.end), 'all_day': ev.all_day, 'kind': 'event'}
            obs = O.Observation(key, 'calendar', meta)
            fresh.append(obs)
            if self.mode == 'sweep':
                self.result.rules[key] = 'now'
        for first, second in cal.conflicts([ev for ev, _ in unique]):
            if second.end <= self.now:
                continue
            ka = O.key_calendar(first.entity, first.uid, _iso(first.start))
            kb = O.key_calendar(second.entity, second.uid, _iso(second.start))
            key = O.key_conflict(ka, kb)
            meta = {'entity': second.entity, 'label': label_of[id(second)], 'summary': O.short(second.summary),
                    'start': _iso(second.start), 'end': _iso(second.end), 'all_day': False, 'kind': 'conflict',
                    'other_summary': O.short(first.summary), 'other_label': label_of[id(first)],
                    'other_start': _iso(first.start)}
            fresh.append(O.Observation(key, 'calendar', meta))
            if self.mode == 'sweep':
                self.result.rules[key] = 'now' if second.start - self.now <= CONFLICT_NOW else 'brief'
        self.store.upsert_observations(fresh, self.now)
        self.bump('calendar', sum(1 for o in fresh if o.meta['kind'] == 'event'))
        self.bump('conflicts', sum(1 for o in fresh if o.meta['kind'] == 'conflict'))
        stale = [o.key for o in self.store.list_observations(status='new', source='calendar')
                 if (parse_date(o.meta.get('end')) or self.now + timedelta(days=1)) <= self.now]
        if stale:
            self.store.set_status(stale, 'resolved', self.now, decision='stale')
        if failed:
            self.log('calendar partially read')

    # ---- weather and headlines -----------------------------------------------------------------

    def gather_weather(self):
        entity = self.settings.get('weatherEntity') or ''
        if self.mode != 'brief' or self.cfg.calendar is None or not entity or not self.can_call():
            return
        try:
            self.result.weather = self.hass().weather(entity).text
        except SourceError as exc:
            self.unreachable('Weather', exc.category)

    def gather_news(self):
        if self.mode != 'brief' or self.cfg.news is None or not self.can_call():
            return
        try:
            self.result.headlines = NewsClient(self.cfg.news, opener=self.opener).headlines()
        except SourceError as exc:
            self.unreachable('News', exc.category)

    # ---- kanboard ------------------------------------------------------------------------------

    def gather_kanboard(self):
        kb = self.cfg.kanboard
        if kb is None:
            return
        try:
            client = KanboardClient.from_config(kb, opener=self.opener)
        except SourceError as exc:
            self.unreachable('Kanboard', exc.category)
            return
        tomorrow = self.local_now.date() + timedelta(days=1)
        fresh, current = [], set()
        try:
            for project_id in kb.read_project_ids:
                if not self.can_call():
                    self.bump('skipped_budget')
                    return
                project = None
                for task in client.open_tasks(project_id):
                    if str(task.get('owner_id')) != str(kb.owner_user_id):
                        continue
                    try:
                        due_ts = int(task.get('date_due') or 0)
                    except (TypeError, ValueError):
                        continue
                    if due_ts <= 0:
                        continue
                    due = datetime.fromtimestamp(due_ts, self.zone).date()
                    if due > tomorrow:
                        continue
                    if project is None:
                        project = client.project_name(project_id)
                    key = O.key_kanboard(task.get('id'), task.get('date_due'))
                    current.add(key)
                    fresh.append(O.Observation(key, 'kanboard', {
                        'task_id': task.get('id'), 'project_id': project_id, 'project': O.short(project, 60),
                        'title': O.short(task.get('title')), 'due': due.isoformat()}))
        except SourceError as exc:
            self.unreachable('Kanboard', exc.category)
            return
        self.store.upsert_observations(fresh, self.now)
        self.bump('kanboard', len(fresh))
        gone = [o.key for o in self.store.list_observations(status='new', source='kanboard') if o.key not in current]
        if gone:
            self.store.set_status(gone, 'resolved', self.now, decision='stale')

    # ---- butler items --------------------------------------------------------------------------

    def gather_butler(self):
        path = Path(self.data_dir) / 'responsibilities.sqlite3' if self.data_dir else None
        if self.mode != 'brief' or path is None or not path.exists():
            return
        from ..store import ResponsibilityStore
        end_of_day = datetime.combine(self.local_now.date() + timedelta(days=1), dtime.min, tzinfo=self.zone)
        try:
            store = ResponsibilityStore(path)
            try:
                items = store.list()
            finally:
                store.close()
        except Exception:
            self.log('butler items unreadable')
            return
        fresh, current = [], set()
        for item in items:
            if item.get('status') != 'active' or item.get('completed_day') == self.local_day:
                continue
            due = item.get('due_at')
            if not isinstance(due, datetime) or due >= end_of_day:
                continue
            key = O.key_butler(item['id'], self.local_day)
            current.add(key)
            fresh.append(O.Observation(key, 'butler', {
                'item_id': item['id'], 'title': O.short(item.get('title'), 80),
                'due_local': due.astimezone(self.zone).strftime('%H:%M')}))
        self.store.upsert_observations(fresh, self.now)
        self.bump('butler', len(fresh))
        gone = [o.key for o in self.store.list_observations(status='new', source='butler') if o.key not in current]
        if gone:
            self.store.set_status(gone, 'resolved', self.now, decision='stale')

    # ---- assemble ------------------------------------------------------------------------------

    def _is_vip(self, obs) -> bool:
        return obs.source == 'mail' and classify_sender(obs.meta.get('sender_addr'), self.vip, self.ignore) == 'vip'

    def finish(self) -> GatherResult:
        statuses = ['new'] + (['queued_for_brief'] if self.mode == 'brief' else [])
        rows = [o for status in statuses for o in self.store.list_observations(status=status)]
        mail = [o for o in rows if o.source == 'mail' and o.status == 'new']
        other = [o for o in rows if not (o.source == 'mail' and o.status == 'new')]
        if self.mode == 'sweep':
            # The sweep sees calendar facts only through its deterministic catches (event within 3 h, conflicts) and never
            # Butler items: those, and all-day events such as birthdays, belong to the brief.
            other = [o for o in other if o.source != 'butler'
                     and (o.source != 'calendar' or o.key in self.result.rules or o.status == 'queued_for_brief')]
        mail.sort(key=lambda o: str(o.meta.get('date')), reverse=True)
        mail.sort(key=lambda o: not self._is_vip(o))
        if len(mail) > MAX_CANDIDATES:
            self.bump('mail_deferred', len(mail) - MAX_CANDIDATES)
            mail = mail[:MAX_CANDIDATES]
        for obs in mail:
            if self._is_vip(obs):
                self.result.rules.setdefault(obs.key, 'now')
        self.result.observations = mail + other
        self.bump('mail_new', len(mail))
        self._previews(mail)
        return self.result

    def _previews(self, mail):
        limit = BRIEF_PREVIEWS if self.mode == 'brief' else SWEEP_PREVIEWS
        wanted = [o for o in mail if o.meta.get('account') != 'gmail' and o.key not in self.result.excerpts][:limit]
        if not self.read_previews:
            self.counts['previews_planned'] = len(wanted)
            return
        client = HimalayaClient(self.cfg.mail, runner=self.runner)
        for obs in wanted:
            if not self.can_call():
                self.bump('skipped_budget')
                break
            try:
                text = client.read_preview(obs.meta['account'], obs.meta['folder'], obs.meta['uid'])
            except SourceError as exc:
                self.bump('preview_failures')
                self.log(f'preview failed ({exc.category})')
                continue
            if text:
                self.result.excerpts[obs.key] = text
                self.bump('previews')


def gather(cfg, settings, *, mode, now, tz, store, runner=None, opener=None, budget=None, log=None,
           read_previews=True, data_dir=None, gmail_runner=None) -> GatherResult:
    """Run every configured source and return what is actionable. `mode` is 'brief' or 'sweep'."""
    if mode not in ('brief', 'sweep'):
        raise ValueError('mode must be brief or sweep')
    run = _Run(cfg, settings, mode, now, tz, store, runner, opener, budget, log, read_previews, data_dir,
               gmail_runner)
    run.gather_mail()
    run.gather_followups()
    run.gather_calendar()
    run.gather_weather()
    run.gather_news()
    run.gather_kanboard()
    run.gather_butler()
    return run.finish()
