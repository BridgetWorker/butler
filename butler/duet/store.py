"""Duet sqlite state (`duet.sqlite3`): observations, job runs and small meta values.

All datetimes are aware. Phase tables are created idempotently, so an older database upgrades in place.
The responsibilities database is never touched.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from ..store import stamp
from .obs import Observation

OBSERVATION_STATUSES = ('new', 'reported', 'queued_for_brief', 'ignored', 'resolved')
OBSERVATION_RETENTION_DAYS = 30
FOLLOWUP_RETENTION_DAYS = 65
JOB_RUN_RETENTION_DAYS = 60
UNREACH_RETENTION_DAYS = 2

_PHASE1 = '''
CREATE TABLE IF NOT EXISTS duet_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS observations (
  key TEXT PRIMARY KEY,
  source TEXT NOT NULL CHECK(source IN ('mail','calendar','kanboard','followup','butler')),
  status TEXT NOT NULL DEFAULT 'new'
    CHECK(status IN ('new','reported','queued_for_brief','ignored','resolved')),
  first_seen_at TEXT NOT NULL,
  reported_at TEXT,
  reported_day TEXT,
  decision TEXT NOT NULL DEFAULT '',
  needs_reply INTEGER NOT NULL DEFAULT 0,
  meta TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS observations_status ON observations(status, first_seen_at);
CREATE INDEX IF NOT EXISTS observations_seen ON observations(first_seen_at);

CREATE TABLE IF NOT EXISTS job_runs (
  job TEXT NOT NULL CHECK(job IN ('brief','sweep')),
  slot TEXT NOT NULL,
  local_day TEXT NOT NULL,
  at TEXT NOT NULL,
  outcome TEXT NOT NULL CHECK(outcome IN ('delivered','silent','failed')),
  messages INTEGER NOT NULL DEFAULT 0,
  detail TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (job, slot)
);
CREATE INDEX IF NOT EXISTS job_runs_day ON job_runs(job, local_day);
'''


class DuetStore:
    def __init__(self, path):
        path_str = str(path)
        if path_str != ':memory:':
            Path(path_str).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(path_str, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA busy_timeout=30000')
        self.db.execute('PRAGMA journal_mode=WAL')
        self._migrate_phase1()

    def close(self):
        self.db.close()

    def _migrate_phase1(self):
        self.db.executescript(_PHASE1)
        self.db.execute('PRAGMA user_version=1')

    # ---- meta ------------------------------------------------------------------------------

    def meta_get(self, key, default=None):
        row = self.db.execute('SELECT value FROM duet_meta WHERE key=?', (key,)).fetchone()
        return row['value'] if row else default

    def meta_set(self, key, value):
        self.db.execute('INSERT OR REPLACE INTO duet_meta(key,value) VALUES(?,?)', (key, str(value)))

    # ---- observations ----------------------------------------------------------------------

    @staticmethod
    def _row(row) -> Observation:
        return Observation(
            key=row['key'], source=row['source'], meta=json.loads(row['meta'] or '{}'), status=row['status'],
            decision=row['decision'], needs_reply=bool(row['needs_reply']), first_seen_at=row['first_seen_at'],
            reported_day=row['reported_day'] or '')

    def upsert_observations(self, observations, now: datetime) -> list[str]:
        """Insert unseen observations as `new`. Existing rows keep their state. Returns the keys that were inserted."""
        inserted = []
        self.db.execute('BEGIN IMMEDIATE')
        try:
            for obs in observations:
                cursor = self.db.execute(
                    'INSERT OR IGNORE INTO observations(key,source,status,first_seen_at,decision,needs_reply,meta) '
                    'VALUES(?,?,?,?,?,?,?)',
                    (obs.key, obs.source, obs.status or 'new', stamp(now), obs.decision or '',
                     int(bool(obs.needs_reply)), json.dumps(obs.meta, sort_keys=True)))
                if cursor.rowcount:
                    inserted.append(obs.key)
            self.db.execute('COMMIT')
        except Exception:
            self.db.execute('ROLLBACK')
            raise
        return inserted

    def get(self, key) -> Observation | None:
        row = self.db.execute('SELECT * FROM observations WHERE key=?', (key,)).fetchone()
        return self._row(row) if row else None

    def get_many(self, keys) -> dict[str, Observation]:
        out = {}
        for key in keys:
            obs = self.get(key)
            if obs is not None:
                out[key] = obs
        return out

    def list_observations(self, status=None, source=None, limit=None) -> list[Observation]:
        clauses, args = [], []
        if status is not None:
            clauses.append('status=?')
            args.append(status)
        if source is not None:
            clauses.append('source=?')
            args.append(source)
        sql = 'SELECT * FROM observations' + (' WHERE ' + ' AND '.join(clauses) if clauses else '')
        sql += ' ORDER BY first_seen_at, key'
        if limit is not None:
            sql += f' LIMIT {int(limit)}'
        return [self._row(r) for r in self.db.execute(sql, args).fetchall()]

    def _set_status_locked(self, keys, status, now, decision='', local_day=None, needs_reply=None):
        if status not in OBSERVATION_STATUSES:
            raise ValueError('invalid observation status')
        for key in keys:
            sets, args = ['status=?', 'decision=?'], [status, decision]
            if status == 'reported':
                sets += ['reported_at=?', 'reported_day=?']
                args += [stamp(now), local_day]
            if needs_reply is not None:
                sets.append('needs_reply=?')
                args.append(int(bool(needs_reply)))
            self.db.execute(f'UPDATE observations SET {", ".join(sets)} WHERE key=?', (*args, key))

    def set_status(self, keys, status, now, decision='', local_day=None, needs_reply=None):
        self.db.execute('BEGIN IMMEDIATE')
        try:
            self._set_status_locked(list(keys), status, now, decision, local_day, needs_reply)
            self.db.execute('COMMIT')
        except Exception:
            self.db.execute('ROLLBACK')
            raise

    def mentioned_on(self, keys, local_day) -> set[str]:
        out = set()
        for key in keys:
            row = self.db.execute('SELECT 1 FROM observations WHERE key=? AND reported_day=?', (key, local_day)).fetchone()
            if row:
                out.add(key)
        return out

    # ---- job runs --------------------------------------------------------------------------

    def run_exists(self, job, slot) -> bool:
        return self.db.execute('SELECT 1 FROM job_runs WHERE job=? AND slot=?', (job, slot)).fetchone() is not None

    def run_delivered(self, job, slot) -> bool:
        return self.db.execute("SELECT 1 FROM job_runs WHERE job=? AND slot=? AND outcome='delivered'",
                               (job, slot)).fetchone() is not None

    def messages_today(self, job, local_day) -> int:
        row = self.db.execute('SELECT COALESCE(SUM(messages),0) AS n FROM job_runs WHERE job=? AND local_day=?',
                              (job, local_day)).fetchone()
        return int(row['n'])

    def commit_run(self, job, slot, local_day, now, outcome, messages, detail='', obs_updates=()):
        """One transaction: the job_runs row and every observation status change. Call before printing."""
        self.db.execute('BEGIN IMMEDIATE')
        try:
            self.db.execute(
                'INSERT OR REPLACE INTO job_runs(job,slot,local_day,at,outcome,messages,detail) VALUES(?,?,?,?,?,?,?)',
                (job, slot, local_day, stamp(now), outcome, int(messages), str(detail)[:200]))
            for update in obs_updates:
                self._set_status_locked(
                    list(update['keys']), update['status'], now, update.get('decision', ''),
                    update.get('local_day', local_day), update.get('needs_reply'))
            self.db.execute('COMMIT')
        except Exception:
            self.db.execute('ROLLBACK')
            raise

    # ---- housekeeping ----------------------------------------------------------------------

    def purge(self, now: datetime) -> dict:
        obs_cut = stamp(now - timedelta(days=OBSERVATION_RETENTION_DAYS))
        follow_cut = stamp(now - timedelta(days=FOLLOWUP_RETENTION_DAYS))
        run_cut = stamp(now - timedelta(days=JOB_RUN_RETENTION_DAYS))
        unreach_cut = (now - timedelta(days=UNREACH_RETENTION_DAYS)).date().isoformat()
        counts = {}
        self.db.execute('BEGIN IMMEDIATE')
        try:
            counts['observations'] = self.db.execute(
                "DELETE FROM observations WHERE (source!='followup' AND first_seen_at<?) "
                "OR (source='followup' AND first_seen_at<?)", (obs_cut, follow_cut)).rowcount
            counts['job_runs'] = self.db.execute('DELETE FROM job_runs WHERE at<?', (run_cut,)).rowcount
            stale = [r['key'] for r in self.db.execute("SELECT key FROM duet_meta WHERE key LIKE 'unreach:%'")
                     if r['key'].rsplit(':', 1)[-1] < unreach_cut]
            for key in stale:
                self.db.execute('DELETE FROM duet_meta WHERE key=?', (key,))
            counts['meta'] = len(stale)
            self.db.execute('COMMIT')
        except Exception:
            self.db.execute('ROLLBACK')
            raise
        return counts
