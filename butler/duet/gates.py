"""Outreach gate shared by brief and sweep: paused, notifications and quiet hours. Never reserves a wake."""
from __future__ import annotations

from datetime import datetime

from ..policy import Policy


def outreach_gate(data_dir, settings: dict, now: datetime, tz: str) -> tuple[bool, str]:
    if settings.get('paused'):
        return False, 'paused'
    if not settings.get('notificationsEnabled'):
        return False, 'notifications_off'
    verdict = Policy(data_dir).evaluate_outreach(now, fallback_timezone=tz)
    if not verdict.get('allowed'):
        return False, str(verdict.get('reason') or 'blocked')
    return True, 'ok'
