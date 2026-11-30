"""Wall-clock budget for one entry-point run: once spent, no new Claude call or send may start."""
from __future__ import annotations

import time


class Budget:
    def __init__(self, seconds: float, clock=time.monotonic):
        self._clock = clock
        self._deadline = clock() + seconds

    def remaining(self) -> float:
        return max(0.0, self._deadline - self._clock())

    def ok(self, minimum: float = 0.0) -> bool:
        return self.remaining() > minimum

    def timeout(self, default: float, floor: float = 5) -> float:
        """Per-call timeout: `default` capped by what is left; 0 (do not start) when less than `floor` remains."""
        left = self.remaining()
        if left < floor:
            return 0
        return min(default, left)
