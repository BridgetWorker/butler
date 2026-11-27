"""Append-only inbox contract: other programs append JSON lines under flock; the tick reads them.

`<data_dir>/inbox.jsonl` lines:
  {"type": "sms_reply", "from": "...", "text": "...", "received_at": ISO8601, "message_id": "..."}
  {"type": "call_outcome", "call_id": "...", "episode_id": "...", "outcome": "answered"|"no_answer"|
   "voicemail"|"busy"|"failed", "transcript": "...", "started_at": ISO, "ended_at": ISO}
The tick keeps a byte offset in `<data_dir>/inbox.offset` (atomic replace).
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

INBOX_NAME = 'inbox.jsonl'
OFFSET_NAME = 'inbox.offset'
MAX_READ_BYTES = 1024 * 1024
CALL_OUTCOMES = ('answered', 'no_answer', 'voicemail', 'busy', 'failed')
TYPES = ('sms_reply', 'call_outcome')


def inbox_path(data_dir) -> Path:
    return Path(data_dir) / INBOX_NAME


def _read_offset(data_dir) -> int:
    try:
        return max(0, int((Path(data_dir) / OFFSET_NAME).read_text().strip() or '0'))
    except (OSError, ValueError):
        return 0


def commit_offset(data_dir, offset: int) -> None:
    directory = Path(data_dir)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(prefix='.inbox-offset-', dir=directory)
    try:
        with os.fdopen(fd, 'w') as handle:
            handle.write(str(int(offset)))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, directory / OFFSET_NAME)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def append(data_dir, record: dict) -> None:
    """Append one record under an exclusive flock (used by the admin CLI and tests)."""
    path = inbox_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    line = (json.dumps(record, ensure_ascii=False) + '\n').encode('utf-8')
    with open(path, 'ab') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def read_new(data_dir, log=lambda msg: None) -> tuple[list[dict], int]:
    """Return (valid events, new byte offset). Malformed lines are skipped and logged.

    Only complete (newline-terminated) lines are consumed so a writer mid-append is picked up next run.
    Each event carries `_start`/`_end` byte offsets of its line. A line over MAX_READ_BYTES with no newline
    is skipped (to the next newline, or to EOF) so it cannot stall the inbox forever.
    The offset is NOT persisted here: call :func:`commit_offset` after processing.
    """
    path = inbox_path(data_dir)
    offset = _read_offset(data_dir)
    try:
        handle = open(path, 'rb')
    except FileNotFoundError:
        return [], offset
    with handle:
        fcntl.flock(handle, fcntl.LOCK_SH)
        try:
            size = os.fstat(handle.fileno()).st_size
            if offset > size:
                log(f'inbox shrank (offset {offset} > size {size}); restarting from 0')
                offset = 0
            while True:
                handle.seek(offset)
                data = handle.read(MAX_READ_BYTES)
                if b'\n' in data or len(data) < MAX_READ_BYTES:
                    break
                # more than MAX_READ_BYTES buffered with no newline: skip forward to the next newline
                skipped_to = offset + len(data)
                while True:
                    more = handle.read(MAX_READ_BYTES)
                    if not more:
                        break
                    pos = more.find(b'\n')
                    if pos >= 0:
                        skipped_to += pos + 1
                        break
                    skipped_to += len(more)
                log(f'skipped an oversized inbox line ({skipped_to - offset} bytes without a newline)')
                offset = skipped_to
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
    last_newline = data.rfind(b'\n')
    if last_newline < 0:
        return [], offset
    chunk = data[: last_newline + 1]
    events = []
    position = offset
    for number, raw in enumerate(chunk.split(b'\n')[:-1], start=1):
        start, position = position, position + len(raw) + 1
        if not raw.strip():
            continue
        try:
            record = json.loads(raw.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            log(f'skipped malformed inbox line {number} (not JSON)')
            continue
        reason = validate_record(record)
        if reason:
            log(f'skipped invalid inbox line {number}: {reason}')
            continue
        record['_start'], record['_end'] = start, position
        events.append(record)
    return events, offset + len(chunk)


def validate_record(record) -> str:
    """Return '' when valid, else a short reason."""
    if not isinstance(record, dict):
        return 'not an object'
    kind = record.get('type')
    if kind not in TYPES:
        return f'unknown type {kind!r}'
    if kind == 'sms_reply':
        if not isinstance(record.get('text'), str):
            return 'sms_reply needs text'
        for key in ('from', 'message_id'):
            if key in record and not isinstance(record[key], str):
                return f'sms_reply {key} must be a string'
    else:
        if not isinstance(record.get('call_id'), str) or not record['call_id'].strip():
            return 'call_outcome needs call_id'
        if record.get('outcome') not in CALL_OUTCOMES:
            return 'call_outcome has an invalid outcome'
        for key in ('episode_id', 'transcript'):
            if key in record and not isinstance(record[key], str):
                return f'call_outcome {key} must be a string'
    return ''


def parse_time(value, default: datetime) -> datetime:
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
        except ValueError:
            pass
    return default


def dedupe_key(record: dict) -> str:
    """Stable key: message_id for texts, call_id for call outcomes (hash fallback for texts without an id)."""
    if record['type'] == 'call_outcome':
        return 'call:' + record['call_id'].strip()
    message_id = str(record.get('message_id') or '').strip()
    if message_id:
        return 'sms:' + message_id
    digest = hashlib.sha256(
        '|'.join(str(record.get(k, '')) for k in ('from', 'text', 'received_at')).encode('utf-8')
    ).hexdigest()[:24]
    return 'sms:h:' + digest
