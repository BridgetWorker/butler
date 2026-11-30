"""Gmail through an operator-supplied argv (disabled unless `duet.gmail.command` is set). Butler only reads.

Contract: JSON on stdin {"since_hours": 48, "max": 30}, timeout 45 s, minimal env. Success is exit 0 and stdout
{"ok": true, "messages": [{"id","from_name","from_addr","subject","date","snippet","unread"}]}.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from ... import escalation
from . import SourceError

TIMEOUT = 45


@dataclass(frozen=True)
class GmailMessage:
    uid: str
    from_name: str
    from_addr: str
    subject: str
    date: str
    snippet: str
    unread: bool


class GmailSource:
    def __init__(self, command, *, runner=None):
        self.command = list(command or [])
        self.runner = runner

    @property
    def enabled(self) -> bool:
        return escalation.valid_command(self.command)

    def fetch(self, since_hours: int = 48, limit: int = 30) -> list[GmailMessage]:
        if not self.enabled:
            raise SourceError('not_configured')
        payload = json.dumps({'since_hours': since_hours, 'max': limit})
        ok, result, detail = escalation.run_json_command(self.command, payload, TIMEOUT, runner=self.runner)
        if not ok:
            if detail.startswith('timeout'):
                raise SourceError('timeout')
            if detail.startswith('exit'):
                raise SourceError('exit_code')
            raise SourceError('missing_binary' if detail.startswith('could not run') else 'bad_output')
        rows = result.get('messages')
        if not isinstance(rows, list):
            raise SourceError('bad_output')
        out = []
        for row in rows[:limit]:
            if not isinstance(row, dict) or not row.get('id'):
                continue
            out.append(GmailMessage(
                uid=str(row['id']), from_name=str(row.get('from_name') or ''),
                from_addr=str(row.get('from_addr') or '').strip().lower(), subject=str(row.get('subject') or ''),
                date=str(row.get('date') or ''), snippet=str(row.get('snippet') or '')[:500],
                unread=row.get('unread') is not False))
        return out
