import io
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import Message
from email.utils import format_datetime

import pytest

from app.delivery import DeliveryEngine, SendResult, _NoRedirectHandler, urllib_sender
from app.store import Store

NOW = datetime(2026, 12, 30, 15, 0, tzinfo=timezone.utc)
# Normal backoff after attempt 1, before jitter.
BACKOFF = timedelta(seconds=30)


class NoJitter:
    """Rng stand-in that adds no jitter, so schedules are exact."""

    def uniform(self, low, high):
        return 0.0


class FakeSender:
    """Replies with queued results, never touches the network."""

    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    def __call__(self, url, body, headers):
        self.calls.append({"url": url, "body": body, "headers": headers})
        return self.results.pop(0)


def publish_one(results, max_attempts=6):
    store = Store(db_path="")
    store.create_endpoint("https://example.com/hooks", [])
    engine = DeliveryEngine(
        store,
        sender=FakeSender(results),
        max_attempts=max_attempts,
        clock=lambda: NOW,
        rng=NoJitter(),
    )
    _, deliveries, _ = engine.publish("order.created", {"order_id": 42})
    return engine, deliveries[0]


def failed(status, retry_after=None, header_name="Retry-After"):
    headers = {} if retry_after is None else {header_name: retry_after}
    return SendResult(status_code=status, body="no", headers=headers)


def test_429_retry_after_later_than_backoff_wins():
    _, delivery = publish_one([failed(429, "300")])
    assert delivery.status == "retrying"
    assert delivery.next_attempt_at == NOW + timedelta(seconds=300)


def test_429_retry_after_smaller_than_backoff_keeps_backoff():
    _, delivery = publish_one([failed(429, "10")])
    assert delivery.status == "retrying"
    assert delivery.next_attempt_at == NOW + BACKOFF


def test_retry_after_http_date_form_is_honored():
    when = NOW + timedelta(seconds=600)
    # Lowercase name on purpose: header casing must not matter.
    _, delivery = publish_one(
        [failed(429, format_datetime(when, usegmt=True), header_name="retry-after")]
    )
    assert delivery.status == "retrying"
    assert delivery.next_attempt_at == when


@pytest.mark.parametrize(
    "retry_after",
    [
        "soon",
        "-60",
        "1.5",
        format_datetime(NOW - timedelta(seconds=60), usegmt=True),
    ],
)
def test_invalid_or_past_retry_after_is_ignored(retry_after):
    _, delivery = publish_one([failed(429, retry_after)])
    assert delivery.status == "retrying"
    assert delivery.next_attempt_at == NOW + BACKOFF


def test_retry_after_is_capped_at_one_hour():
    _, delivery = publish_one([failed(429, "86400")])
    assert delivery.status == "retrying"
    assert delivery.next_attempt_at == NOW + timedelta(hours=1)


def test_500_ignores_retry_after():
    _, delivery = publish_one([failed(500, "300")])
    assert delivery.status == "retrying"
    assert delivery.next_attempt_at == NOW + BACKOFF


def test_503_retry_after_is_honored():
    _, delivery = publish_one([failed(503, "300")])
    assert delivery.status == "retrying"
    assert delivery.next_attempt_at == NOW + timedelta(seconds=300)


def test_retry_after_does_not_add_attempts():
    engine, delivery = publish_one(
        [failed(429, "300"), failed(429, "300")], max_attempts=2
    )
    assert delivery.status == "retrying"
    engine.attempt(delivery)
    assert delivery.status == "dead_letter"
    assert delivery.next_attempt_at is None
    assert len(delivery.attempts) == 2


def test_success_ignores_retry_after():
    _, delivery = publish_one(
        [SendResult(status_code=200, body="ok", headers={"Retry-After": "300"})]
    )
    assert delivery.status == "delivered"
    assert delivery.next_attempt_at is None


class FakeResponse:
    def __init__(self, status, headers, body=b"ok"):
        self.status = status
        self.headers = headers
        self._body = body

    def read(self, size=-1):
        return self._body[:size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def fake_opener(monkeypatch, outcome):
    """Point urllib_sender at a canned outcome, no network involved."""
    seen = {}

    class FakeOpener:
        def open(self, request, timeout=None):
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

    def build_opener(*handlers):
        seen["handlers"] = handlers
        return FakeOpener()

    monkeypatch.setattr(urllib.request, "build_opener", build_opener)
    return seen


def test_urllib_sender_captures_success_headers(monkeypatch):
    headers = Message()
    headers["Retry-After"] = "300"
    seen = fake_opener(monkeypatch, FakeResponse(200, headers))
    result = urllib_sender(
        "https://example.com/hooks", b"{}", {}, allow_private=True
    )
    assert result.status_code == 200
    assert result.headers["Retry-After"] == "300"
    # Redirects still never followed, exactly as before.
    assert seen["handlers"] == (_NoRedirectHandler,)


def test_urllib_sender_captures_error_headers(monkeypatch):
    headers = Message()
    headers["Retry-After"] = "300"
    error = urllib.error.HTTPError(
        "https://example.com/hooks",
        429,
        "Too Many Requests",
        headers,
        io.BytesIO(b"slow down"),
    )
    fake_opener(monkeypatch, error)
    result = urllib_sender(
        "https://example.com/hooks", b"{}", {}, allow_private=True
    )
    assert result.status_code == 429
    assert result.body == "slow down"
    assert result.headers["Retry-After"] == "300"
