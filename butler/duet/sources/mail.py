"""Mail through himalaya. Read-only by construction: only `envelope list` and `message read --preview` can run.

`message read` without --preview marks a message seen, so --preview is mandatory and enforced by `_argv_ok`.
"""
from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from ... import escalation
from . import SourceError

TIMEOUT = 30
PREVIEW_LIMIT = 1500
_CTRL_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')


@dataclass(frozen=True)
class Envelope:
    account: str
    folder: str
    uid: str
    flags: tuple
    subject: str
    from_name: str
    from_addr: str
    to_name: str
    to_addr: str
    date: str
    has_attachment: bool = False

    @property
    def seen(self) -> bool:
        return any(str(f).lower() == 'seen' for f in self.flags)


def parse_date(value):
    """Aware datetime from a himalaya/RFC date string, or None. Naive values are taken as UTC."""
    text = str(value or '').strip()
    if not text:
        return None
    parsed = None
    try:
        parsed = datetime.fromisoformat(text.replace(' ', 'T', 1) if 'T' not in text else text)
    except ValueError:
        try:
            parsed = parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None
    if parsed is None:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _argv_ok(argv) -> bool:
    """Whitelist: exactly the two argv shapes Duet uses. Anything else (move, flag, delete, send...) is refused."""
    args = [str(a) for a in argv[1:]]
    if len(args) == 10 and args[:4] == ['--output', 'json', 'envelope', 'list']:
        return (args[4] == '--account' and args[6] == '--folder' and args[8] == '--page-size'
                and args[5] and args[7] and args[9].isdigit()
                and not args[5].startswith('-') and not args[7].startswith('-'))
    if len(args) == 9 and args[:2] == ['message', 'read']:
        return (args[2] == '--account' and args[4] == '--folder' and args[6:8] == ['--preview', '--no-headers']
                and args[3] and args[5] and args[8].isdigit()
                and not args[3].startswith('-') and not args[5].startswith('-'))
    return False


def _person(node):
    if isinstance(node, list):
        node = node[0] if node else {}
    if isinstance(node, dict):
        return str(node.get('name') or ''), str(node.get('addr') or node.get('address') or '')
    if isinstance(node, str):
        return '', node
    return '', ''


class HimalayaClient:
    def __init__(self, cfg, *, runner=subprocess.run, timeout: float = TIMEOUT):
        self.cfg = cfg
        self.runner = runner
        self.timeout = timeout

    def _run(self, argv) -> str:
        if not _argv_ok(argv):
            raise SourceError('bad_output', 'refused argv')  # structural safety, never reached in normal use
        try:
            proc = self.runner(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=self.timeout,
                               env=escalation.minimal_env(), shell=False)
        except subprocess.TimeoutExpired:
            raise SourceError('timeout') from None
        except FileNotFoundError:
            raise SourceError('missing_binary') from None
        except (OSError, ValueError):
            raise SourceError('missing_binary') from None
        if proc.returncode != 0:
            raise SourceError('exit_code')
        out = proc.stdout
        return out.decode('utf-8', 'replace') if isinstance(out, bytes) else str(out or '')

    def list_envelopes(self, account: str, folder: str, page_size: int) -> list[Envelope]:
        argv = [self.cfg.himalaya_bin, '--output', 'json', 'envelope', 'list', '--account', account,
                '--folder', folder, '--page-size', str(int(page_size))]
        try:
            data = json.loads(self._run(argv))
        except ValueError:
            raise SourceError('bad_output') from None
        if not isinstance(data, list):
            raise SourceError('bad_output')
        out = []
        for row in data:
            if not isinstance(row, dict) or row.get('id') in (None, ''):
                continue
            from_name, from_addr = _person(row.get('from'))
            to_name, to_addr = _person(row.get('to'))
            flags = row.get('flags')
            out.append(Envelope(
                account=account, folder=folder, uid=str(row['id']),
                flags=tuple(str(f) for f in flags) if isinstance(flags, list) else (),
                subject=str(row.get('subject') or ''), from_name=from_name, from_addr=from_addr.strip().lower(),
                to_name=to_name, to_addr=to_addr.strip().lower(), date=str(row.get('date') or ''),
                has_attachment=bool(row.get('has_attachment'))))
        return out

    def read_preview(self, account: str, folder: str, uid: str, limit: int = PREVIEW_LIMIT) -> str:
        """Text body without the seen flag, control characters removed, capped."""
        argv = [self.cfg.himalaya_bin, 'message', 'read', '--account', account, '--folder', folder,
                '--preview', '--no-headers', str(uid)]
        text = _CTRL_RE.sub('', self._run(argv)).strip()
        return text[:limit]
