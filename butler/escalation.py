"""Escalation rules and external command runners for the tick (SMS and call).

SMS command contract: argv list from host config; SMS body on stdin (UTF-8); timeout 60 s; minimal env;
success is exit 0 and stdout JSON {"ok": true, "message_id": "..."}. The tick never passes a recipient.
Call command contract: argv list from host config; JSON on stdin; timeout 30 s; success is exit 0 and
stdout JSON {"ok": true, "call_id": "..."} (the command detaches the real call).
"""
from __future__ import annotations

import json
import os
import subprocess

SMS_TIMEOUT = 60
CALL_TIMEOUT = 30
CALL_OUTCOME_WAIT_MINUTES = 45
EPISODE_MAX_AGE_MINUTES = 360

# persistence -> (max episodes per item per local day, minutes between episodes, episodes that may include a call)
PERSISTENCE_RULES = {
    'Minimal': (1, 0, 1),
    'Occasional': (2, 120, 1),
    'Regular': (3, 90, 2),
    'Persistent': (4, 60, 4),
}


def persistence_rule(persistence: str) -> tuple[int, int, int]:
    return PERSISTENCE_RULES.get(persistence, PERSISTENCE_RULES['Occasional'])


def valid_command(value) -> bool:
    return (isinstance(value, list) and bool(value)
            and all(isinstance(part, str) and part for part in value))


def minimal_env() -> dict:
    """Environment for owner-configured commands: PATH, HOME, locale only."""
    env = {'PATH': os.environ.get('PATH', '/usr/local/bin:/usr/bin:/bin')}
    for key in ('HOME', 'LANG', 'LC_ALL', 'TZ'):
        if os.environ.get(key):
            env[key] = os.environ[key]
    return env


def run_json_command(argv, stdin_text: str, timeout: int, *, runner=None) -> tuple[bool, dict, str]:
    """Run argv with stdin_text. Returns (ok, parsed_stdout_dict, short_detail). Never raises."""
    run = runner or subprocess.run
    try:
        proc = run(argv, input=stdin_text.encode('utf-8'), capture_output=True, timeout=timeout,
                   env=minimal_env(), shell=False)
    except subprocess.TimeoutExpired:
        return False, {}, f'timeout after {timeout}s'
    except (OSError, ValueError) as exc:
        return False, {}, f'could not run: {type(exc).__name__}'
    if proc.returncode != 0:
        return False, {}, f'exit {proc.returncode}'
    stdout = proc.stdout.decode('utf-8', 'replace') if isinstance(proc.stdout, bytes) else str(proc.stdout or '')
    try:
        payload = json.loads(stdout)
    except ValueError:
        return False, {}, 'stdout was not JSON'
    if not isinstance(payload, dict) or payload.get('ok') is not True:
        return False, {}, 'command reported failure'
    return True, payload, 'ok'


def send_sms(argv, body: str, *, runner=None) -> tuple[bool, str, str]:
    ok, payload, detail = run_json_command(argv, body, SMS_TIMEOUT, runner=runner)
    return ok, str(payload.get('message_id') or '') if ok else '', detail


def place_call(argv, payload: dict, *, runner=None) -> tuple[bool, str, str]:
    ok, result, detail = run_json_command(argv, json.dumps(payload), CALL_TIMEOUT, runner=runner)
    return ok, str(result.get('call_id') or '') if ok else '', detail
