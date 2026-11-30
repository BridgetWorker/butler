"""Duet sources: every adapter takes injectable I/O and raises SourceError with a category only (no detail text)."""
from __future__ import annotations

from dataclasses import dataclass, field

CATEGORIES = ('not_configured', 'missing_binary', 'timeout', 'exit_code', 'bad_output', 'auth', 'network',
              'budget', 'unavailable')


class SourceError(Exception):
    """A source could not be read. `category` is the only thing that is ever logged."""

    def __init__(self, category: str, detail: str = ''):
        super().__init__(category)
        self.category = category
        self.detail = detail  # kept for debugging only; callers must not log or print it


@dataclass
class SourceResult:
    items: list = field(default_factory=list)
    error: str = ''
