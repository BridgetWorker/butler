"""Owner/operator admin CLI: `python -m butler.admin`. Never a model tool.

Owner-only changes (every setting, daily items, call latch) live here and in the dashboard API. Output that
mentions the owner's phone number is masked.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timedelta, timezone

from . import inbox, owner
from .context import local_time, resolve_effective_timezone
from .phone import PhoneSafetyError, PhoneStore, check_number_allowed, mask_phone
from .policy import Policy
from .settings import defaults, load as load_settings, save as save_settings
from .store import ResponsibilityStore
from . import brief as brief_module, sweep as sweep_module
from .tick import resolve_data_dir, run_once

UTC = timezone.utc
_TIME_RE = re.compile(r'^(?:[01][0-9]|2[0-3]):[0-5][0-9]$')
_KINDS = ('commitment', 'non_negotiable', 'check_in', 'open_loop')


def _masked(settings: dict) -> dict:
    out = dict(settings)
    out['ownerPhone'] = mask_phone(out.get('ownerPhone')) if out.get('ownerPhone') else ''
    return out


def _store(data_dir) -> ResponsibilityStore:
    return ResponsibilityStore(data_dir / 'responsibilities.sqlite3')


def _tz(data_dir, settings=None) -> str:
    cfg = owner.load_host_config()
    settings = settings if settings is not None else load_settings(data_dir)
    return resolve_effective_timezone(
        settings, config_timezone=cfg.get('timezone', '') if isinstance(cfg.get('timezone'), str) else '')[0]


def _fmt_item(item: dict, tz: str) -> str:
    due = local_time(item['due_at'], tz).strftime('%Y-%m-%d %H:%M')
    meta = item.get('metadata') or {}
    daily = f' daily {meta["daily_time"]}+{meta.get("grace_minutes", 10)}m' if meta.get('daily_time') else ''
    return f"{item['id']}  [{item['status']}] {item['kind']}  due {due}{daily}  {item['title']}"


def cmd_paths(args, data_dir) -> int:
    print(json.dumps({
        'data_dir': str(data_dir),
        'store': str(data_dir / 'responsibilities.sqlite3'),
        'settings': str(data_dir / 'settings.json'),
        'inbox': str(inbox.inbox_path(data_dir)),
        'inbox_offset': str(data_dir / inbox.OFFSET_NAME),
        'tick_log': str(data_dir / 'tick.log'),
        'tick_lock': str(data_dir / 'tick.lock'),
        'phone_db': str(data_dir / 'phone.sqlite3'),
        'duet_db': str(data_dir / 'duet.sqlite3'),
        'brief_lock': str(data_dir / 'brief.lock'),
        'sweep_lock': str(data_dir / 'sweep.lock'),
        'brief_log': str(data_dir / 'brief.log'),
        'sweep_log': str(data_dir / 'sweep.log'),
    }, indent=2))
    return 0


def cmd_status(args, data_dir) -> int:
    settings = load_settings(data_dir)
    tz = _tz(data_dir, settings)
    now = datetime.now(UTC)
    store = _store(data_dir)
    try:
        today = local_time(now, tz).date().isoformat()
        day_start = datetime.combine(local_time(now, tz).date(), datetime.min.time(), tzinfo=local_time(now, tz).tzinfo).astimezone(UTC)
        print(f'timezone: {tz}   wakeDelivery: {settings["wakeDelivery"]}   paused: {settings["paused"]}')
        print(f'owner phone: {mask_phone(settings["ownerPhone"]) or "(unset)"}   '
              f'phone_stopped: {PhoneStore(data_dir).is_phone_stopped()}')
        quota = Policy(data_dir).wake_quota_status(now, fallback_timezone=tz)
        print(f'discord check-ins today: {quota["used_today"]}/{quota["daily_limit"] if quota["daily_limit"] is not None else "unlimited"}'
              f'   sms today: {store.count_escalation_events("sms", day_start, ok_only=False)}/{settings["maxSmsPerDay"]}'
              f'   calls today: {store.count_escalation_events("call", day_start, ok_only=False)}/{settings["maxCallsPerDay"]}')
        print('items:')
        items = store.list()
        for item in items:
            print('  ' + _fmt_item(item, tz))
        if not items:
            print('  (none)')
        print(f'episodes today ({today}):')
        episodes = store.list_episodes(local_day=today)
        for ep in episodes:
            titles = ', '.join((store.get(i) or {'title': '?'})['title'] for i in ep['item_ids'])
            print(f"  {ep['id']} #{ep['episode_no']} {ep['status']}/{ep['stage']}"
                  f"{' (' + ep['end_reason'] + ')' if ep.get('end_reason') else ''}: {titles}")
        if not episodes:
            print('  (none)')
    finally:
        store.close()
    return 0


def cmd_settings_get(args, data_dir) -> int:
    settings = _masked(load_settings(data_dir))
    if args.key:
        if args.key not in settings:
            print(f'unknown setting {args.key}', file=sys.stderr)
            return 2
        print(json.dumps(settings[args.key]))
    else:
        print(json.dumps(settings, indent=2, sort_keys=True))
    return 0


def cmd_settings_set(args, data_dir) -> int:
    if args.key not in defaults():
        print(f'unknown setting {args.key}', file=sys.stderr)
        return 2
    try:
        value = json.loads(args.value)
    except ValueError:
        print('VALUE must be JSON (strings need quotes, e.g. \'"Direct"\')', file=sys.stderr)
        return 2
    try:
        if args.key == 'ownerPhone' and value:
            value = check_number_allowed(value)
        candidate = dict(load_settings(data_dir), **{args.key: value})
        saved = save_settings(data_dir, candidate)
    except (ValueError, PhoneSafetyError) as exc:
        print(f'rejected: {exc}', file=sys.stderr)
        return 2
    shown = _masked(saved)[args.key]
    print(f'{args.key} = {json.dumps(shown)}')
    return 0


def cmd_add_daily(args, data_dir) -> int:
    if not _TIME_RE.match(args.time):
        print('--time must be HH:MM (24h, owner local time)', file=sys.stderr)
        return 2
    if not 0 <= args.grace <= 1440:
        print('--grace must be 0-1440 minutes', file=sys.stderr)
        return 2
    tz = _tz(data_dir)
    now = datetime.now(UTC)
    store = _store(data_dir)
    try:
        local_today = local_time(now, tz).date()
        due = store.daily_due_at(local_today.isoformat(), args.time, args.grace, tz)
        if due <= now:
            due = store.daily_due_at((local_today + timedelta(days=1)).isoformat(), args.time, args.grace, tz)
        item = store.create(args.title, due, timezone_name=tz, kind=args.kind,
                            metadata={'daily_time': args.time, 'grace_minutes': args.grace})
        print(_fmt_item(item, tz))
    finally:
        store.close()
    return 0


def cmd_list(args, data_dir) -> int:
    tz = _tz(data_dir)
    store = _store(data_dir)
    try:
        for item in store.list():
            print(_fmt_item(item, tz))
    finally:
        store.close()
    return 0


def cmd_done(args, data_dir) -> int:
    tz = _tz(data_dir)
    store = _store(data_dir)
    try:
        item = store.get(args.id)
        if item is None:
            print('not found', file=sys.stderr)
            return 1
        if item['kind'] == 'non_negotiable':
            ok = store.mark_non_negotiable_done(args.id, local_time(datetime.now(UTC), tz).date().isoformat())
        else:
            ok = store.complete(args.id)
        print('done' if ok else 'transition not allowed')
        return 0 if ok else 1
    finally:
        store.close()


def cmd_snooze(args, data_dir) -> int:
    if not 1 <= args.minutes <= 60 * 24 * 30:
        print('--minutes must be between 1 and 43200', file=sys.stderr)
        return 2
    store = _store(data_dir)
    try:
        ok = store.snooze(args.id, datetime.now(UTC) + timedelta(minutes=args.minutes))
        print('snoozed' if ok else 'not found or transition not allowed')
        return 0 if ok else 1
    finally:
        store.close()


def cmd_delete(args, data_dir) -> int:
    store = _store(data_dir)
    try:
        ok = store.delete(args.id)
        print('deleted' if ok else 'not found')
        return 0 if ok else 1
    finally:
        store.close()


def cmd_tick(args, data_dir) -> int:
    output = run_once(data_dir, dry_run=args.dry_run)
    if output is None:
        print('another tick is running', file=sys.stderr)
        return 0
    if output:
        print(output)
    elif args.dry_run:
        print('PLAN: nothing to do')
    return 0


def _cmd_duet(module, name, args, data_dir) -> int:
    output = module.run_once(data_dir, dry_run=args.dry_run, preview=args.preview)
    if output is None:
        print(f'another {name} is running', file=sys.stderr)
        return 0
    if output:
        print(output)
    elif args.dry_run:
        print('PLAN: nothing to do')
    return 0


def cmd_brief(args, data_dir) -> int:
    return _cmd_duet(brief_module, 'brief', args, data_dir)


def cmd_sweep(args, data_dir) -> int:
    return _cmd_duet(sweep_module, 'sweep', args, data_dir)


def cmd_stop_calls(args, data_dir) -> int:
    PhoneStore(data_dir).set_phone_stopped(True, reason='stopped by owner via admin CLI')
    print('calls stopped (phone_stopped latched)')
    return 0


def cmd_resume_calls(args, data_dir) -> int:
    PhoneStore(data_dir).set_phone_stopped(False)
    print('calls resumed (phone_stopped cleared)')
    return 0


def cmd_inbox_append(args, data_dir) -> int:
    if args.type != 'sms_reply':
        print('only --type sms_reply can be appended from the CLI', file=sys.stderr)
        return 2
    record = {'type': 'sms_reply', 'from': args.sender, 'text': args.text,
              'received_at': datetime.now(UTC).isoformat(timespec='seconds')}
    if args.message_id:
        record['message_id'] = args.message_id
    inbox.append(data_dir, record)
    print('appended')
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog='python -m butler.admin', description='Butler owner/operator admin.')
    parser.add_argument('--data-dir', default='', help='Butler data directory (default: BUTLER_DATA_DIR or the Hermes plugin dir)')
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('paths').set_defaults(func=cmd_paths)
    sub.add_parser('status').set_defaults(func=cmd_status)
    p = sub.add_parser('settings-get')
    p.add_argument('key', nargs='?')
    p.set_defaults(func=cmd_settings_get)
    p = sub.add_parser('settings-set')
    p.add_argument('key')
    p.add_argument('value')
    p.set_defaults(func=cmd_settings_set)
    p = sub.add_parser('add-daily')
    p.add_argument('--title', required=True)
    p.add_argument('--time', required=True)
    p.add_argument('--grace', type=int, default=10)
    p.add_argument('--kind', default='non_negotiable', choices=_KINDS)
    p.set_defaults(func=cmd_add_daily)
    sub.add_parser('list').set_defaults(func=cmd_list)
    p = sub.add_parser('done')
    p.add_argument('id')
    p.set_defaults(func=cmd_done)
    p = sub.add_parser('snooze')
    p.add_argument('id')
    p.add_argument('--minutes', type=int, required=True)
    p.set_defaults(func=cmd_snooze)
    p = sub.add_parser('delete')
    p.add_argument('id')
    p.set_defaults(func=cmd_delete)
    p = sub.add_parser('tick')
    p.add_argument('--dry-run', action='store_true')
    p.set_defaults(func=cmd_tick)
    for name, func in (('brief', cmd_brief), ('sweep', cmd_sweep)):
        p = sub.add_parser(name)
        mode = p.add_mutually_exclusive_group()
        mode.add_argument('--dry-run', action='store_true')
        mode.add_argument('--preview', action='store_true')
        p.set_defaults(func=func)
    sub.add_parser('stop-calls').set_defaults(func=cmd_stop_calls)
    sub.add_parser('resume-calls').set_defaults(func=cmd_resume_calls)
    p = sub.add_parser('inbox-append')
    p.add_argument('--type', required=True)
    p.add_argument('--from', dest='sender', required=True)
    p.add_argument('--text', required=True)
    p.add_argument('--message-id', default='')
    p.set_defaults(func=cmd_inbox_append)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args, resolve_data_dir(args.data_dir))


if __name__ == '__main__':  # pragma: no cover
    sys.exit(main())
