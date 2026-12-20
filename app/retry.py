"""Retry schedule for failed deliveries.

Exponential backoff with a cap and jitter. Attempt numbers are
1 based: attempt 1 is the first try, made right away. The delay
returned for attempt N is how long to wait before attempt N + 1.

Default shape (before jitter):
  after attempt 1: 30s
  after attempt 2: 60s
  after attempt 3: 120s
  after attempt 4: 240s
  ... doubling until the cap, then flat.

After MAX_ATTEMPTS failed attempts a delivery is dead lettered and
stops retrying on its own. It can still be replayed by hand.
"""

import random
from datetime import datetime, timedelta, timezone

MAX_ATTEMPTS = 6
BASE_DELAY_SECONDS = 30
MAX_DELAY_SECONDS = 3600
JITTER_RATIO = 0.2


def base_delay(attempt: int) -> int:
    """Delay in seconds after the given failed attempt, before jitter."""
    if attempt < 1:
        raise ValueError("attempt is 1 based")
    return min(BASE_DELAY_SECONDS * (2 ** (attempt - 1)), MAX_DELAY_SECONDS)


def next_delay(attempt: int, rng: random.Random | None = None) -> float:
    """Delay after a failed attempt, with up to 20 percent jitter added.

    Jitter spreads retries out so many failing endpoints do not all
    come back at the same second. Pass a seeded rng in tests.
    """
    delay = base_delay(attempt)
    source = rng if rng is not None else random
    return delay + source.uniform(0, delay * JITTER_RATIO)


def is_exhausted(attempts_made: int, max_attempts: int = MAX_ATTEMPTS) -> bool:
    """True when no automatic retries are left."""
    return attempts_made >= max_attempts


def next_attempt_at(
    attempt: int,
    now: datetime | None = None,
    rng: random.Random | None = None,
) -> datetime:
    """When the next attempt should run, given the attempt that just failed."""
    start = now if now is not None else datetime.now(timezone.utc)
    return start + timedelta(seconds=next_delay(attempt, rng=rng))
