"""Hermes plugin entry point."""
import logging
import threading

from .butler import owner
from .butler.awareness import register_awareness_and_controls
from .butler.event_hooks import register_event_hooks
from .butler.expressions import register_expression_tools
from .butler.imessage_tools import register_imessage_tools
from .butler.phone_tools import register_phone_tools
from .butler.runner import Runner, get_active_runner, set_active_runner
from .butler.tools import register_tools

__all__ = ['register', 'get_active_runner']


def register(ctx, *, config_loader=None):
    state = {}
    lock = threading.Lock()

    # Resolve profile-scoped storage lazily inside an admitted gateway turn or
    # authenticated bound local/TUI/desktop turn, never at registration time.
    def start(**kwargs):
        # Runs inside post_gateway_admission and the pre_llm_call bound-turn path:
        # never let storage/thread start failures propagate into a user's turn.
        try:
            _start()
        except Exception:
            logging.getLogger(__name__).warning('Butler runner start failed', exc_info=True)

    def _start():
        with lock:
            if state.get('closed'):
                return
            if 'runner' not in state:
                from plugins.plugin_storage import plugin_data_dir
                from .butler.store import ResponsibilityStore
                prof_dir = plugin_data_dir('butler')
                path = prof_dir / 'responsibilities.sqlite3'
                state['runner'] = Runner(
                    ctx,
                    lambda: ResponsibilityStore(path),
                    directory=prof_dir,
                )
            runner = state['runner']
            set_active_runner(runner)
            runner.start()

    def close():
        with lock:
            state['closed'] = True
            runner = state.get('runner')
        if runner:
            runner.close()

    register_tools(ctx)
    # LiveKit phone, iMessage and expression tools stay unregistered unless the host operator
    # sets plugins.entries.butler.settings.minimal_tools: false (default true in this build).
    # butler.voice_worker is never started by the plugin.
    if not owner.minimal_tools_enabled(config_loader):
        register_expression_tools(ctx)
        register_imessage_tools(ctx)
        register_phone_tools(ctx)
    register_event_hooks(ctx)
    register_awareness_and_controls(ctx, on_bound_turn=start)
    ctx.register_hook('post_gateway_admission', start)
    ctx.on_unload(close)
