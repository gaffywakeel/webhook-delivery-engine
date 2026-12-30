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

A receiver that answers 429 or 503 can ask for a longer wait with a
Retry-After header, in delta-seconds or HTTP-date form. The next
attempt then runs at whichever is later, the normal backoff or the
time the receiver asked for, with the receiver's ask capped at the
same 1 hour as the backoff so it cannot park a delivery forever.
Invalid, negative or past values are ignored and the normal backoff
stands. Retry-After never adds attempts: a delivery that runs out
of attempts still dead letters.

After MAX_ATTEMPTS failed attempts a delivery is dead lettered and
stops retrying on its own. It can still be replayed by hand.
"""

import random
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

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


def _retry_after_time(value: str | None, now: datetime) -> datetime | None:
    """When a Retry-After header asks for the next attempt, or None.

    Accepts delta-seconds (digits only, so negative and fractional
    values do not parse) and HTTP-date. Anything else, and any time
    already past, returns None so the caller keeps the normal
    backoff. A delta past the cap is clamped to the cap here, which
    also keeps absurd values from overflowing timedelta.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.isascii() and text.isdigit():
        # More than 9 digits is far past the cap anyway. Clamping
        # before int() also avoids Python's limit on huge literals.
        seconds = int(text) if len(text) <= 9 else MAX_DELAY_SECONDS
        return now + timedelta(seconds=min(seconds, MAX_DELAY_SECONDS))
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        # HTTP-date is always GMT, so a naive parse means UTC.
        when = when.replace(tzinfo=timezone.utc)
    if now.tzinfo is None:
        when = when.astimezone(timezone.utc).replace(tzinfo=None)
    if when <= now:
        return None
    return when


def next_attempt_at(
    attempt: int,
    now: datetime | None = None,
    rng: random.Random | None = None,
    retry_after: str | None = None,
) -> datetime:
    """When the next attempt should run, given the attempt that just failed.

    retry_after is the raw Retry-After header from the failed
    attempt, when the caller decided to honor it. The result is the
    later of the normal backoff and the receiver's ask, with the
    ask capped at MAX_DELAY_SECONDS from now.
    """
    start = now if now is not None else datetime.now(timezone.utc)
    scheduled = start + timedelta(seconds=next_delay(attempt, rng=rng))
    asked = _retry_after_time(retry_after, start)
    if asked is None:
        return scheduled
    capped = min(asked, start + timedelta(seconds=MAX_DELAY_SECONDS))
    return max(scheduled, capped)
