"""When to try a model call again that the provider refused as busy.

A busy provider answers 429 or 529 before doing any work, so the call isn't billed and the same
request can go out again. The wait doubles with each try and is jittered, so many turns refused at
the same moment don't all come back together and meet the same overload.
"""

import secrets
from datetime import timedelta
from typing import Final

# The statuses a busy provider refuses with, before any work: not billed, and worth a retry.
BUSY_STATUSES: Final = frozenset({429, 529})

_RANDOM: Final = secrets.SystemRandom()


def backoff_seconds(attempt: int, base: timedelta) -> float:
    """How long to wait before retry number `attempt` (from 0): "equal jitter" on a doubling wait,
    so half of `base * 2**attempt` plus a random part of the other half."""
    ceiling = base.total_seconds() * 2.0**attempt
    return ceiling / 2 + _RANDOM.uniform(0, ceiling / 2)
