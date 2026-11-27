"""Owner-DM gate and host-config access for the Scarlett build.

Every Butler hook and tool that can read or change state on behalf of a chat
turn is gated by :func:`owner_turn_allowed`. The rules (fail closed):

* cron sessions are always denied;
* local operator surfaces (cli, tui, desktop, local) are allowed;
* gateway sessions are allowed only when the platform matches the configured
  owner platform, the chat type is ``dm`` and the user id is listed in
  ``plugins.entries.butler.settings.owner.user_ids``;
* a missing or invalid owner configuration denies every gateway session.

Session values are read through the public
``gateway.session_context.get_session_env`` seam and the owner identity comes
from host config read through ``hermes_cli.config.load_config``.
"""
from __future__ import annotations

import functools
import json
import logging

log = logging.getLogger(__name__)

LOCAL_SURFACES = frozenset({'cli', 'tui', 'desktop', 'local'})
DENIED_ERROR = 'butler_owner_dm_only'
DENIED_MESSAGE = 'Butler tools only work in the owner\'s direct messages or a local operator session.'


def load_host_config(config_loader=None) -> dict:
    """Return the merged Hermes config, or {} when it cannot be read."""
    try:
        if config_loader is not None:
            cfg = config_loader()
        else:
            try:
                from hermes_cli.config import load_config
            except ImportError:
                # Standalone processes (cron/admin) without Hermes on sys.path: read config.yaml directly.
                return _read_config_yaml()
            cfg = load_config()
    except Exception:
        log.debug('Butler could not load host config', exc_info=True)
        return {}
    return cfg if isinstance(cfg, dict) else {}


def _read_config_yaml() -> dict:
    try:
        import yaml
        from .paths import hermes_home
        with open(hermes_home() / 'config.yaml', encoding='utf-8') as handle:
            data = yaml.safe_load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def host_settings(config_loader=None, *, config=None) -> dict:
    """`plugins.entries.butler.settings` from host config ({} when absent/invalid)."""
    cfg = config if isinstance(config, dict) else load_host_config(config_loader)
    node = cfg
    for key in ('plugins', 'entries', 'butler', 'settings'):
        node = node.get(key) if isinstance(node, dict) else None
        if node is None:
            return {}
    return node if isinstance(node, dict) else {}


def host_setting(name: str, default=None, *, config_loader=None, config=None):
    return host_settings(config_loader, config=config).get(name, default)


def minimal_tools_enabled(config_loader=None, *, config=None) -> bool:
    """Default True: only the three core tools are registered."""
    return host_settings(config_loader, config=config).get('minimal_tools', True) is not False


def owner_config(settings: dict) -> dict | None:
    """Validated owner identity or None."""
    owner = settings.get('owner') if isinstance(settings, dict) else None
    if not isinstance(owner, dict):
        return None
    platform = owner.get('platform')
    user_ids = owner.get('user_ids')
    if not isinstance(platform, str) or not platform.strip():
        return None
    if not isinstance(user_ids, (list, tuple)) or not user_ids:
        return None
    ids = frozenset(str(u).strip() for u in user_ids if isinstance(u, (str, int)) and not isinstance(u, bool) and str(u).strip())
    if not ids:
        return None
    return {'platform': platform.strip().lower(), 'user_ids': ids}


def owner_matches(platform, chat_type, user_id, *, config_loader=None, config=None) -> bool:
    """True when (platform, chat_type, user_id) is the owner's direct message."""
    owner = owner_config(host_settings(config_loader, config=config))
    if owner is None:
        return False
    if str(platform or '').strip().lower() != owner['platform']:
        return False
    if str(chat_type or '').strip().lower() != 'dm':
        return False
    uid = str(user_id).strip() if isinstance(user_id, (str, int)) and not isinstance(user_id, bool) else ''
    return bool(uid) and uid in owner['user_ids']


def _default_env_reader():
    from gateway.session_context import get_session_env
    return get_session_env


def owner_turn_allowed(*, config_loader=None, config=None, env_reader=None) -> bool:
    """Whether the current turn is the owner's DM or a local operator session."""
    try:
        read = env_reader or _default_env_reader()

        def get(name):
            value = read(name, '')
            return str(value).strip() if value is not None else ''

        if get('HERMES_CRON_SESSION') == '1':
            return False
        platform = get('HERMES_SESSION_PLATFORM').lower()
        source = get('HERMES_SESSION_SOURCE').lower()
        chat_type = get('HERMES_SESSION_CHAT_TYPE').lower()
        # Local operator surfaces bind a local platform/source and no chat type.
        if platform in LOCAL_SURFACES or (not platform and source in LOCAL_SURFACES):
            return True
        if not platform:
            return False
        return owner_matches(
            platform, chat_type, get('HERMES_SESSION_USER_ID'),
            config_loader=config_loader, config=config,
        )
    except Exception:
        log.debug('Butler owner gate failed closed', exc_info=True)
        return False


def denied_result() -> str:
    return json.dumps({'ok': False, 'error': DENIED_ERROR, 'message': DENIED_MESSAGE})


def guarded(handler):
    """Wrap a tool handler so it refuses, without side effects, outside the owner's DM.

    The gate is looked up on this module at call time so tests can substitute it.
    """
    @functools.wraps(handler)
    def wrapper(*args, **kwargs):
        if not owner_turn_allowed():
            return denied_result()
        return handler(*args, **kwargs)
    return wrapper
