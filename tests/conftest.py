"""Shared fixtures.

Most legacy tests exercise hooks and tools directly with fakes and no Hermes session. They run with the
owner gate open; tests that verify the gate itself are marked ``real_owner_gate`` and keep the real one.
Legacy wake-injection tests need the upstream delivery mode, so ``Runner._external_delivery`` is forced to
False for tests not marked ``external_default``.
"""
import pytest


def pytest_configure(config):
    config.addinivalue_line('markers', 'real_owner_gate: keep the real owner gate (no autouse bypass)')
    config.addinivalue_line('markers', 'external_default: keep the shipped wakeDelivery default (external)')


@pytest.fixture(autouse=True)
def _legacy_owner_gate_open(request, monkeypatch):
    from butler import owner
    if request.node.get_closest_marker('real_owner_gate') is None:
        monkeypatch.setattr(owner, 'owner_turn_allowed', lambda **kw: True)
        monkeypatch.setattr(owner, 'owner_matches', lambda *a, **kw: True)
    if request.node.get_closest_marker('external_default') is None:
        from butler.runner import Runner
        monkeypatch.setattr(Runner, '_external_delivery', lambda self: False)
