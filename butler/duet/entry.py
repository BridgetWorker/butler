"""Shared plumbing for the brief and sweep entry points: job base class, locked run_once, argparse main.

Exit codes: 0 for any handled outcome (silent, busy, offline, nothing new), 1 only for a real crash (one stderr
line, the exception type in `<job>.log`), 2 for argparse errors. Dry runs and previews work on a throwaway copy of
the data dir and never write to the real one.
"""
from __future__ import annotations

import argparse
import sys
import tempfile
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .. import owner
from ..context import resolve_effective_timezone
from ..settings import load as load_settings
from ..tick import TickLog, resolve_data_dir
from . import config as duet_config
from .budget import Budget
from .composer import DuetComposer
from .connectivity import online
from .sandbox import acquire_lock, clone_data_dir
from .store import DuetStore

UTC = timezone.utc


class DuetJob:
    """Common state for Brief and Sweep. Subclasses set `name`, `lock_name`, `budget_default` and implement `_run`."""

    name = ''
    lock_name = ''
    budget_default = 300

    def __init__(self, data_dir, *, host=None, now=None, composer=None, dry_run=False, preview=False,
                 config_timezone='', log=None, clock=time.monotonic, budget_seconds=None, probe=None,
                 runner=None, opener=None, gmail_runner=None):
        self.data_dir = Path(data_dir)
        self.host = host if isinstance(host, dict) else {}
        self.now = now or datetime.now(UTC)
        self.composer = composer or DuetComposer(self.host.get('composer'))
        self.dry_run = dry_run
        self.preview = preview
        self.config_timezone = config_timezone or ''
        sandboxed = dry_run or preview
        self.log = log or (TickLog(None) if sandboxed else TickLog(self.data_dir / f'{self.name}.log'))
        self.budget = Budget(budget_seconds if budget_seconds is not None else self.budget_default, clock=clock)
        self.probe = probe or online
        self.runner, self.opener, self.gmail_runner = runner, opener, gmail_runner
        self.settings: dict = {}
        self.tz = 'UTC'
        self.cfg = duet_config.DuetConfig()
        self.plans: list[str] = []

    def plan(self, message: str) -> None:
        self.plans.append(message)

    @property
    def local_now(self) -> datetime:
        return self.now.astimezone(ZoneInfo(self.tz))

    @property
    def local_day(self) -> str:
        return self.local_now.date().isoformat()

    def load(self) -> bool:
        """Load settings, timezone and host config. False (logged) when settings are unreadable."""
        try:
            self.settings = load_settings(self.data_dir)
        except (ValueError, OSError) as exc:
            self.log(f'settings unreadable ({type(exc).__name__}); {self.name} skipped')
            return False
        self.tz, _ = resolve_effective_timezone(self.settings, config_timezone=self.config_timezone)
        self.cfg = duet_config.parse(self.host)
        return True

    def open_store(self) -> DuetStore:
        return DuetStore(self.data_dir / 'duet.sqlite3')

    def output(self, text: str) -> str:
        if self.dry_run:
            return '\n'.join(f'PLAN: {line}' for line in self.plans)
        return text

    def run(self) -> str:
        return self._run()

    def _run(self) -> str:  # pragma: no cover - overridden
        raise NotImplementedError


def run_once(job_cls, data_dir, *, dry_run=False, preview=False, host=None, config_timezone=None, **kwargs):
    """Lock, run one job, return its stdout text. Returns None when another run holds the lock."""
    data_dir = Path(data_dir)
    lock = acquire_lock(data_dir, job_cls.lock_name)
    if lock is None:
        return None
    try:
        if host is None:
            cfg = owner.load_host_config()
            host = owner.host_settings(config=cfg)
            if config_timezone is None:
                config_timezone = cfg.get('timezone', '') if isinstance(cfg.get('timezone'), str) else ''
        options = dict(host=host, dry_run=dry_run, preview=preview, config_timezone=config_timezone or '', **kwargs)
        if dry_run or preview:
            with tempfile.TemporaryDirectory(prefix=f'butler-{job_cls.name}-') as tmp:
                clone_data_dir(data_dir, tmp)
                return job_cls(Path(tmp), **options).run()
        return job_cls(data_dir, **options).run()
    finally:
        lock.close()


def main(job_cls, argv=None) -> int:
    parser = argparse.ArgumentParser(prog=f'butler.{job_cls.name}', description=f'Run one Butler {job_cls.name}.')
    parser.add_argument('--data-dir', default='', help='Override the Butler data directory (also BUTLER_DATA_DIR)')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--dry-run', action='store_true',
                      help='Plan only: gathers read-only, no previews, no Claude calls, no state changes')
    mode.add_argument('--preview', action='store_true',
                      help='Compose with Claude and print the message, recording nothing')
    args = parser.parse_args(argv)
    data_dir = resolve_data_dir(args.data_dir)
    try:
        output = run_once(job_cls, data_dir, dry_run=args.dry_run, preview=args.preview)
    except Exception as exc:
        TickLog(data_dir / f'{job_cls.name}.log')(f'{job_cls.name} crashed: {type(exc).__name__}')
        traceback.print_exc(limit=0, file=sys.stderr)
        print(f'butler {job_cls.name} crashed; see {job_cls.name}.log', file=sys.stderr)
        return 1
    if output:
        sys.stdout.write(output + '\n')
    return 0
