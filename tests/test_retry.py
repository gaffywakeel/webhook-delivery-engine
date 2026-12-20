import random
from datetime import datetime, timezone

from app.retry import (
    MAX_ATTEMPTS,
    MAX_DELAY_SECONDS,
    base_delay,
    is_exhausted,
    next_attempt_at,
    next_delay,
)


def test_backoff_doubles_each_attempt():
    assert [base_delay(n) for n in range(1, 6)] == [30, 60, 120, 240, 480]


def test_backoff_is_capped():
    assert base_delay(20) == MAX_DELAY_SECONDS
    delays = [base_delay(n) for n in range(1, 30)]
    assert delays == sorted(delays)


def test_jitter_stays_within_twenty_percent():
    rng = random.Random(7)
    for attempt in range(1, 8):
        delay = next_delay(attempt, rng=rng)
        base = base_delay(attempt)
        assert base <= delay <= base * 1.2


def test_exhaustion_at_max_attempts():
    assert not is_exhausted(MAX_ATTEMPTS - 1)
    assert is_exhausted(MAX_ATTEMPTS)
    assert is_exhausted(MAX_ATTEMPTS + 3)


def test_next_attempt_at_is_in_the_future():
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    when = next_attempt_at(1, now=now, rng=random.Random(1))
    assert 30 <= (when - now).total_seconds() <= 36
