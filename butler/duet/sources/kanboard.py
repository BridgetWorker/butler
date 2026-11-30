"""Kanboard JSON-RPC (read-only in Phase 1). Kanboard is often down, so the first failure opens a circuit breaker."""
from __future__ import annotations

import base64
import json
import urllib.request

from .. import config as duet_config
from . import SourceError
from .calendar import request_json

TIMEOUT = 15
USER_AGENT = 'curl/8.5.0'  # Kanboard answers 403 to urllib's default User-Agent


class KanboardClient:
    def __init__(self, url: str, token: str, *, opener=urllib.request.urlopen, timeout: float = TIMEOUT):
        self.url = url
        self.token = token
        self.opener = opener
        self.timeout = timeout
        self.down = False
        self._down_category = 'unavailable'
        self._names: dict[int, str] = {}
        self._next_id = 1

    @classmethod
    def from_config(cls, cfg, *, opener=urllib.request.urlopen, timeout: float = TIMEOUT):
        if cfg is None:
            raise SourceError('not_configured')
        token = duet_config.read_secret_file(cfg.token_file)
        if not token:
            raise SourceError('auth')
        return cls(cfg.url, token, opener=opener, timeout=timeout)

    def call(self, method: str, params: dict | None = None):
        """One JSON-RPC call. After any failure every later call in this run short-circuits with the same category."""
        if self.down:
            raise SourceError(self._down_category)
        auth = base64.b64encode(f'jsonrpc:{self.token}'.encode()).decode()
        body = json.dumps({'jsonrpc': '2.0', 'method': method, 'id': self._next_id, 'params': params or {}}).encode()
        self._next_id += 1
        req = urllib.request.Request(self.url, data=body, method='POST', headers={
            'Authorization': f'Basic {auth}', 'Content-Type': 'application/json', 'User-Agent': USER_AGENT})
        try:
            payload = request_json(self.opener, req, self.timeout)
            if not isinstance(payload, dict) or payload.get('error') or 'result' not in payload:
                raise SourceError('bad_output')
        except SourceError as exc:
            self.down = True
            self._down_category = exc.category
            raise
        return payload['result']

    def open_tasks(self, project_id: int) -> list[dict]:
        result = self.call('getAllTasks', {'project_id': project_id, 'status_id': 1})
        if result is False or result is None:
            return []
        if not isinstance(result, list):
            self.down, self._down_category = True, 'bad_output'
            raise SourceError('bad_output')
        return [t for t in result if isinstance(t, dict)]

    def project_name(self, project_id: int) -> str:
        if project_id not in self._names:
            try:
                result = self.call('getProjectById', {'project_id': project_id})
            except SourceError:
                return ''
            self._names[project_id] = str(result.get('name') or '') if isinstance(result, dict) else ''
        return self._names[project_id]
