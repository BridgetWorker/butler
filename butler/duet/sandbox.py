"""Throwaway copies of the data dir for dry runs and previews, and per-job locks."""
from __future__ import annotations

import fcntl
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

DEFAULT_SKIP = ('tick.lock', 'brief.lock', 'sweep.lock')


def clone_data_dir(src, dst, skip=DEFAULT_SKIP) -> None:
    """Copy files of `src` into `dst` without opening or writing anything in `src`.

    SQLite databases are copied byte for byte together with their write-ahead log, then merged in the copy, so the
    clone sees committed state and the live files (including -wal and -shm) are never touched.
    """
    src, dst = Path(src), Path(dst)
    dst.mkdir(parents=True, exist_ok=True)
    if not src.is_dir():
        return
    for entry in src.iterdir():
        if not entry.is_file() or entry.name in skip or entry.name.endswith('-shm'):
            continue
        shutil.copy2(entry, dst / entry.name)
    for db_file in dst.glob('*.sqlite3'):
        try:
            with closing(sqlite3.connect(db_file, timeout=30)) as db:
                db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        except sqlite3.Error:
            pass


def acquire_lock(data_dir, name: str):
    """Non-blocking exclusive flock on `<data_dir>/<name>`. Returns the open handle, or None when busy."""
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle = open(data_dir / name, 'a+')
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    return handle


def lock_is_held(data_dir, name: str) -> bool:
    """True when another process holds the lock right now (does not keep it)."""
    path = Path(data_dir) / name
    if not path.exists():
        return False
    handle = acquire_lock(data_dir, name)
    if handle is None:
        return True
    handle.close()
    return False
