"""Live time/lifetime pre_llm_call hook, live turn route capture, and butler_controls tool."""
from datetime import datetime, timezone
import inspect
import json
import logging
import threading
from pathlib import Path

from . import owner
from .context import (
    build_lifetime_awareness_context,
    detect_system_timezone,
    resolve_effective_timezone,
)
from .notifications import read_hermes_load_state
from .policy import Policy
from .followup import VISIBLE_WAKE_MARKER, WAKE_MARKER
from .settings import defaults, load, save

log = logging.getLogger(__name__)

# Safety boundary: the model may only change a short allowlist of style/pause settings.
# Everything else (capture/wake switches, limits, quiet hours, timezone, system-control sync,
# phone/SMS/call escalation, delivery mode) is owner-only: dashboard API or admin CLI.
_MODEL_MUTABLE_KEYS = frozenset({'tone', 'persistence', 'displayName', 'addressAs', 'paused'})
_PRIVACY_GATED_KEYS = frozenset(set(defaults()) - _MODEL_MUTABLE_KEYS)


def model_visible_settings(settings: dict) -> dict:
    """Settings safe to show the model: the owner's phone number never leaves the owner paths."""
    return {k: v for k, v in settings.items() if k != 'ownerPhone'}


def _setting_value_schema(key, value):
    """Expose validated model-mutable settings precisely to JSON-schema tool consumers."""
    if key == 'dailyLimit':
        return {'anyOf': [{'type': 'integer', 'minimum': 0, 'maximum': 1000}, {'type': 'null'}]}
    enums = {
        'tone': ['Gentle', 'Supportive', 'Balanced', 'Direct', 'Strict'],
        'persistence': ['Minimal', 'Occasional', 'Regular', 'Persistent'],
        'toolProgressMode': ['off', 'new', 'all'],
        'backgroundProcessNotifications': ['off', 'error', 'concise', 'result', 'all'],
        'memoryNotifications': ['off', 'on', 'verbose'],
    }
    if key in enums:
        return {'type': 'string', 'enum': enums[key]}
    if key in ('quietStart', 'quietEnd'):
        return {'type': 'string', 'pattern': r'^(?:|(?:[01][0-9]|2[0-3]):[0-5][0-9])$'}
    if key == 'timezone':
        return {'type': 'string', 'maxLength': 128}
    if isinstance(value, bool):
        return {'type': 'boolean'}
    if isinstance(value, int):
        return {'type': 'integer'}
    if isinstance(value, str):
        return {'type': 'string'}
    raise TypeError(f'No JSON schema for Butler setting {key}')


_SETTINGS_SCHEMA_PROPERTIES = {
    key: _setting_value_schema(key, value)
    for key, value in defaults().items()
    if key in _MODEL_MUTABLE_KEYS
}

_CONTROLS_SCHEMA = {
    'type': 'object',
    'properties': {
        'action': {
            'type': 'string',
            'enum': ['status', 'detect_timezone', 'update'],
            'description': 'status reads active time, cadence and quota; detect_timezone reports the local OS IANA timezone; update changes tone, persistence, displayName, addressAs or paused (all other settings are owner-only).',
        },
        'settings': {
            'type': 'object',
            'description': 'For update: partial Butler settings to update.',
            'properties': _SETTINGS_SCHEMA_PROPERTIES,
            'additionalProperties': False,
            'minProperties': 1,
        },
    },
    'required': ['action'],
    'additionalProperties': False,
}


class _NoopRouteRegistry:
    def record_route(self, route, preferred=True):
        return None

    def close(self):
        return None


def _call_capture_bound_turn_route():
    try:
        from . import routes as _routes
        return _routes.capture_bound_turn_route()
    except ImportError:
        return None


def _open_route_registry(db_path):
    try:
        from . import routes as _routes
        return _routes.RouteRegistry(db_path)
    except ImportError:
        return _NoopRouteRegistry()


def _call_describe_cadence(settings: dict) -> dict:
    try:
        from . import followup as _followup
        return _followup.describe_cadence(settings)
    except ImportError:
        return {
            'tone': settings.get('tone', 'Balanced'),
            'persistence': settings.get('persistence', 'Occasional'),
            'quiet_enabled': bool(settings.get('quietEnabled', False)),
            'quiet_window': (
                f"{settings.get('quietStart', '')}-{settings.get('quietEnd', '')}"
                if settings.get('quietEnabled') else None
            ),
            'daily_limit': settings.get('dailyLimit'),
        }


def _quota_status(prof_dir: Path, settings: dict, now: datetime, effective_timezone: str) -> dict:
    policy = Policy(prof_dir)
    if hasattr(policy, 'wake_quota_status'):
        try:
            return policy.wake_quota_status(now, fallback_timezone=effective_timezone)
        except Exception:
            log.debug('Butler could not read wake quota status', exc_info=True)
    return {
        'notifications_enabled': bool(settings.get('notificationsEnabled', False)),
        'paused': bool(settings.get('paused', False)),
        'daily_limit': settings.get('dailyLimit'),
        'used_today': 0,
    }


capture_bound_turn_route = _call_capture_bound_turn_route
RouteRegistry = _open_route_registry
describe_cadence = _call_describe_cadence


def _default_directory():
    from plugins.plugin_storage import plugin_data_dir
    return plugin_data_dir('butler')


class AwarenessHooks:
    def __init__(
        self,
        directory=_default_directory,
        load_state=read_hermes_load_state,
        now_fn=lambda: datetime.now(timezone.utc),
        system_tz_fn=detect_system_timezone,
        *,
        on_bound_turn=None,
        store_factory=None,
        route_registry_factory=None,
    ):
        self.directory = directory
        self.load_state = load_state
        self.now_fn = now_fn
        self.system_tz_fn = system_tz_fn
        self.on_bound_turn = on_bound_turn
        self.store_factory = store_factory
        self.route_registry_factory = route_registry_factory
        self._wake_claims = {}
        self._wake_claims_lock = threading.Lock()

    def _capture_turn_route_and_start(self, prof_dir: Path) -> dict | None:
        if not owner.owner_turn_allowed():
            return None
        route = capture_bound_turn_route()
        if not isinstance(route, dict) or not route.get('route_id'):
            return None
        try:
            prof_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            reg = (
                self.route_registry_factory()
                if self.route_registry_factory is not None
                else RouteRegistry(prof_dir / 'responsibilities.sqlite3')
            )
            if reg is not None:
                try:
                    reg.record_route(route, preferred=True)
                finally:
                    if hasattr(reg, 'close'):
                        reg.close()
        except Exception:
            log.debug('Butler could not record bound turn route', exc_info=True)
        if callable(self.on_bound_turn):
            try:
                self.on_bound_turn()
            except Exception:
                log.warning('Butler bound-turn starter failed', exc_info=True)
        return route

    def _load_last_checkin(self, prof_dir: Path) -> dict | None:
        db_file = prof_dir / 'responsibilities.sqlite3'
        if self.store_factory is None and not db_file.exists():
            return None
        try:
            from .store import ResponsibilityStore
            store = self.store_factory() if self.store_factory is not None else ResponsibilityStore(db_file)
            try:
                return store.latest_escalation() if hasattr(store, 'latest_escalation') else None
            finally:
                if hasattr(store, 'close'):
                    store.close()
        except Exception:
            log.debug('Butler could not read the latest check-in', exc_info=True)
            return None

    def _load_active_responsibilities(self, prof_dir: Path, *, route_id=None) -> list[dict]:
        db_file = prof_dir / 'responsibilities.sqlite3'
        if self.store_factory is None and not db_file.exists():
            return []
        try:
            from .store import ResponsibilityStore
            store = self.store_factory() if self.store_factory is not None else ResponsibilityStore(db_file)
            try:
                return [
                    it for it in store.list()
                    if isinstance(it, dict)
                    and it.get('status') in ('active', 'submitted', 'paused')
                ]
            finally:
                if hasattr(store, 'close'):
                    store.close()
        except Exception:
            log.debug('Butler could not read active responsibilities', exc_info=True)
            return []

    def _track_engagement(self, prof_dir: Path, user_message) -> dict | None:
        """A real owner message resets the unanswered-nudge counter; Butler's own wake prompts do not."""
        if not owner.owner_turn_allowed():
            return None
        db_file = prof_dir / 'responsibilities.sqlite3'
        if self.store_factory is None and not db_file.exists():
            return None
        try:
            from .store import ResponsibilityStore
            store = self.store_factory() if self.store_factory is not None else ResponsibilityStore(db_file)
            try:
                text = user_message if isinstance(user_message, str) else ''
                if text.strip() and text.strip() != VISIBLE_WAKE_MARKER and not text.lstrip().startswith(WAKE_MARKER):
                    store.note_user_reply(self.now_fn())
                return store.get_engagement()
            finally:
                if hasattr(store, 'close'):
                    store.close()
        except Exception:
            log.debug('Butler could not track engagement', exc_info=True)
            return None

    @staticmethod
    def _wake_claim_key(session_id, turn_id, route_id):
        if turn_id:
            return f'turn:{turn_id}'
        return str(session_id or (f'route:{route_id}' if route_id else ''))

    def post_llm_call(self, *, user_message=None, assistant_response=None, session_id=None, turn_id=None, **kwargs):
        """Finalize a hidden wake after its model turn; count only non-silent assistant output."""
        text = user_message if isinstance(user_message, str) else ''
        if text.strip() != VISIBLE_WAKE_MARKER:
            return None
        if not owner.owner_turn_allowed():
            return None
        route = capture_bound_turn_route()
        route_id = route.get('route_id') if isinstance(route, dict) else None
        claim_key = self._wake_claim_key(session_id, turn_id, route_id)
        if not claim_key:
            return None
        with self._wake_claims_lock:
            claim = self._wake_claims.pop(claim_key, None)
        if not claim:
            return None
        response = assistant_response if isinstance(assistant_response, str) else ''
        visible = bool(response.strip()) and response.strip().upper() != '[SILENT]'
        try:
            from .store import ResponsibilityStore
            prof_dir = Path(self.directory())
            store = self.store_factory() if self.store_factory is not None else ResponsibilityStore(prof_dir / 'responsibilities.sqlite3')
            try:
                store.finish_pending_wake(claim['id'], claim['claim_token'], self.now_fn(), visible_response=visible)
            finally:
                if hasattr(store, 'close'):
                    store.close()
        except Exception:
            log.debug('Butler could not finalize its proactive response', exc_info=True)
        return None

    def pre_llm_call(
        self,
        *,
        conversation_history=None,
        is_first_turn=False,
        platform='',
        parent_session_id='',
        user_message=None,
        session_id=None,
        turn_id=None,
        **kwargs,
    ):
        # Skip delegated child subagent turns so child prompts stay clean.
        if parent_session_id:
            return None
        # Owner-DM gate: public chats, other users and cron never get context, route capture or engagement.
        if not owner.owner_turn_allowed():
            return None
        try:
            prof_dir = Path(self.directory())
            current_route = self._capture_turn_route_and_start(prof_dir)
            route_id = current_route.get('route_id') if isinstance(current_route, dict) else None
            settings = load(prof_dir)
            live_cfg = self.load_state()
            cfg_tz = live_cfg.get('timezone', '') if isinstance(live_cfg, dict) else ''
            now_dt = self.now_fn()
            sys_tz = self.system_tz_fn()
            eff_tz, _ = resolve_effective_timezone(settings, config_timezone=cfg_tz, system_timezone=sys_tz)
            active_items = self._load_active_responsibilities(prof_dir, route_id=route_id)
            engagement = self._track_engagement(prof_dir, user_message)
            last_checkin = self._load_last_checkin(prof_dir)
            pending = None
            if isinstance(user_message, str) and user_message.strip() == VISIBLE_WAKE_MARKER and route_id:
                from .store import ResponsibilityStore
                store = self.store_factory() if self.store_factory is not None else ResponsibilityStore(prof_dir / 'responsibilities.sqlite3')
                try:
                    pending = store.claim_pending_wake(route_id, self.now_fn())
                finally:
                    if hasattr(store, 'close'):
                        store.close()
                if pending:
                    claim_key = self._wake_claim_key(session_id, turn_id, route_id)
                    if claim_key:
                        with self._wake_claims_lock:
                            self._wake_claims[claim_key] = {
                                'id': pending['id'],
                                'claim_token': pending['claim_token'],
                            }

            ctx_kwargs = dict(
                now=self.now_fn(),
                conversation_history=conversation_history,
                is_first_turn=bool(is_first_turn),
                platform=platform or '',
                config_timezone=cfg_tz,
                system_timezone=self.system_tz_fn(),
            )
            ctx_kwargs['active_responsibilities'] = active_items
            ctx_kwargs['last_checkin'] = last_checkin

            text = build_lifetime_awareness_context(settings, **ctx_kwargs) or ''
            if pending:
                text = (text + '\n\n' if text else '') + pending['payload']
            return {'context': text} if text else None
        except Exception:
            log.exception('Butler could not build lifetime awareness context')
            return None


def register_awareness_and_controls(
    ctx,
    *,
    directory=_default_directory,
    config_loader=None,
    config_saver=None,
    ip_tz_fn=None,
    system_tz_fn=detect_system_timezone,
    now_fn=lambda: datetime.now(timezone.utc),
    on_bound_turn=None,
    store_factory=None,
    route_registry_factory=None,
):
    hooks = AwarenessHooks(
        directory=directory,
        load_state=lambda: read_hermes_load_state(config_loader=config_loader),
        now_fn=now_fn,
        system_tz_fn=system_tz_fn,
        on_bound_turn=on_bound_turn,
        store_factory=store_factory,
        route_registry_factory=route_registry_factory,
    )
    ctx.register_hook('pre_llm_call', hooks.pre_llm_call)
    ctx.register_hook('post_llm_call', hooks.post_llm_call)

    def controls(args, **_):
        try:
            args = args or {}
            action = args.get('action')
            prof_dir = Path(directory())
            current = load(prof_dir)
            live_cfg = read_hermes_load_state(config_loader=config_loader)
            sys_tz = system_tz_fn()

            if action == 'status':
                eff_tz, eff_src = resolve_effective_timezone(
                    current, config_timezone=live_cfg.get('timezone', ''), system_timezone=sys_tz,
                )
                now = now_fn()
                return json.dumps({
                    'ok': True,
                    'effective_timezone': eff_tz,
                    'effective_timezone_source': eff_src,
                    'detected_system_timezone': sys_tz,
                    'settings': model_visible_settings(current),
                    'cadence': describe_cadence(current),
                    'quota': _quota_status(prof_dir, current, now, eff_tz),
                }, default=str)

            if action == 'detect_timezone':
                if args.get('use_ip'):
                    return json.dumps({'ok': False, 'error': 'use_ip_removed', 'message': 'IP timezone lookup is not available to the model.'})
                eff_tz, eff_src = resolve_effective_timezone(
                    current, config_timezone=live_cfg.get('timezone', ''), system_timezone=sys_tz,
                )
                return json.dumps({
                    'ok': True,
                    'configured_timezone': current.get('timezone', ''),
                    'detected_system_timezone': sys_tz,
                    'effective_timezone': eff_tz,
                    'effective_timezone_source': eff_src,
                })

            if action == 'update':
                patch = args.get('settings')
                if not isinstance(patch, dict) or not patch:
                    return json.dumps({'ok': False, 'error': 'settings must be a non-empty object'})
                forbidden = sorted(set(patch) - _MODEL_MUTABLE_KEYS)
                if forbidden:
                    return json.dumps({
                        'ok': False,
                        'error': f'Disallowed or unknown setting(s): {", ".join(forbidden)}. These are owner-only (dashboard or admin CLI).',
                    })
                candidate = dict(current)
                candidate.update(patch)
                saved = save(prof_dir, candidate)
                return json.dumps({'ok': True, 'settings': model_visible_settings(saved)})

            return json.dumps({'ok': False, 'error': 'Unsupported action'})
        except ValueError as exc:
            return json.dumps({'ok': False, 'error': str(exc)})

    ctx.register_tool(
        name='butler_controls',
        toolset='butler',
        schema=_CONTROLS_SCHEMA,
        handler=owner.guarded(controls),
        description=(
            'Inspect Butler time awareness and check-in cadence/quota, or update tone, persistence, '
            'displayName, addressAs and paused. All other settings are owner-only.'
        ),
    )
    return hooks
