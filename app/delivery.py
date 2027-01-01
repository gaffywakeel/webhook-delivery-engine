"""Delivery engine: build the request, sign it, send it, log the result.

The sender is injectable. Production uses urllib from the standard
library so there is no extra HTTP dependency. Tests pass a fake sender
and never touch the network.
"""

import json
import random
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable
from urllib.parse import urlparse

from . import retry as retry_policy
from .signing import SIGNATURE_HEADER, sign_payload
from .ssrf import BlockedUrlError, check_resolved_host
from .store import Attempt, Delivery, Endpoint, Event, Store, utcnow

class EndpointNotFoundError(Exception):
    """The endpoint id does not exist."""


class EndpointInactiveError(Exception):
    """The endpoint exists but is disabled, so nothing is sent."""


class DeliveryNotFoundError(Exception):
    """The delivery id does not exist."""


class DeliveryNotCancellableError(Exception):
    """The delivery already finished, so it cannot be cancelled."""


TIMEOUT_SECONDS = 10
MAX_RESPONSE_EXCERPT = 500


@dataclass
class SendResult:
    status_code: int | None
    body: str = ""
    error: str | None = None
    # Response headers, when the sender captured them. Defaults to
    # empty so senders written before headers existed keep working.
    # The engine reads Retry-After from here on 429 and 503 replies.
    headers: dict = field(default_factory=dict)


# Statuses where a receiver's Retry-After header is honored. On any
# other failure the header is ignored and plain backoff applies.
RETRY_AFTER_STATUSES = (429, 503)


def _response_headers(headers) -> dict:
    """Response headers as a plain dict, empty when there are none."""
    if headers is None:
        return {}
    try:
        return {str(name): str(value) for name, value in headers.items()}
    except AttributeError:
        return {}


def _retry_after_header(headers) -> str | None:
    """The Retry-After value from response headers, any casing."""
    if not headers:
        return None
    try:
        items = headers.items()
    except AttributeError:
        return None
    for name, value in items:
        if str(name).lower() == "retry-after":
            return value
    return None


# sender(url, body_bytes, headers) -> SendResult
Sender = Callable[[str, bytes, dict], SendResult]


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Never follow redirects.

    A public URL that redirects to a private address would walk
    straight past the SSRF check, and a webhook receiver that answers
    3xx has not accepted the delivery anyway. The 3xx is returned as
    a failed attempt like any other non 2xx.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def urllib_sender(
    url: str,
    body: bytes,
    headers: dict,
    allow_private: bool = False,
    resolver=None,
) -> SendResult:
    parsed = urlparse(url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        check_resolved_host(
            parsed.hostname or "", port, allow_private=allow_private, resolver=resolver
        )
    except BlockedUrlError as exc:
        return SendResult(status_code=None, error=f"blocked endpoint url: {exc}")
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    opener = urllib.request.build_opener(_NoRedirectHandler)
    try:
        with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            text = response.read(MAX_RESPONSE_EXCERPT).decode("utf-8", "replace")
            return SendResult(
                status_code=response.status,
                body=text,
                headers=_response_headers(getattr(response, "headers", None)),
            )
    except urllib.error.HTTPError as exc:
        text = exc.read(MAX_RESPONSE_EXCERPT).decode("utf-8", "replace")
        return SendResult(
            status_code=exc.code,
            body=text,
            headers=_response_headers(
                getattr(exc, "headers", None) or getattr(exc, "hdrs", None)
            ),
        )
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return SendResult(status_code=None, error=str(exc))


def build_body(event: Event, delivery: Delivery) -> bytes:
    """Canonical JSON body. Sorted keys, no spaces, so signing is stable."""
    payload = {
        "id": event.id,
        "type": event.type,
        "created_at": event.created_at.isoformat(),
        "data": event.payload,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()


class DeliveryEngine:
    def __init__(
        self,
        store: Store,
        sender: Sender | None = None,
        max_attempts: int = retry_policy.MAX_ATTEMPTS,
        clock: Callable[[], datetime] | None = None,
        rng: random.Random | None = None,
        allow_private_endpoints: bool = False,
    ) -> None:
        self.store = store
        if sender is not None:
            self.sender = sender
        else:
            self.sender = lambda url, body, headers: urllib_sender(
                url, body, headers, allow_private=allow_private_endpoints
            )
        self.max_attempts = max_attempts
        self.clock = clock or utcnow
        self.rng = rng

    def publish(
        self, event_type: str, payload: dict, idempotency_key: str | None = None
    ) -> tuple[Event, list[Delivery], bool]:
        """Create an event, fan out to matching endpoints, try each once.

        Returns (event, deliveries, created). A repeated idempotency
        key returns the original event and its deliveries, created=False.
        """
        event, created = self.store.create_event(event_type, payload, idempotency_key)
        if not created:
            return event, self.store.list_deliveries(event_id=event.id), False
        deliveries = []
        for endpoint in self.store.list_endpoints():
            if endpoint.wants(event.type):
                delivery = self.store.create_delivery(event.id, endpoint.id)
                self.attempt(delivery)
                deliveries.append(delivery)
        return event, deliveries, True

    def send_test(self, endpoint_id: str) -> tuple[Event, Delivery]:
        """Send one signed test delivery to a single endpoint.

        The test ignores the endpoint's event type subscriptions, since
        checking a receiver should work whatever it subscribed to, but
        it never fans out: only this endpoint gets a delivery, even if
        other endpoints take every event type. A disabled endpoint gets
        nothing and raises EndpointInactiveError, so a test cannot wake
        an endpoint its owner switched off. Each call is a fresh ping,
        like a replay, so there is no idempotency key: pressing test
        twice sends two pings on purpose. The delivery itself is a
        normal one, signed, logged and retried on failure exactly like
        a published event.
        """
        endpoint = self.store.get_endpoint(endpoint_id)
        if endpoint is None:
            raise EndpointNotFoundError(endpoint_id)
        if not endpoint.active:
            raise EndpointInactiveError(endpoint_id)
        event, _ = self.store.create_event(
            "endpoint.test",
            {
                "test": True,
                "endpoint_id": endpoint.id,
                "message": "This is a test delivery from the webhook engine.",
            },
        )
        delivery = self.store.create_delivery(event.id, endpoint.id)
        self.attempt(delivery)
        return event, delivery

    def attempt(self, delivery: Delivery) -> Delivery:
        """Make one delivery attempt and update status and schedule."""
        if delivery.status == "cancelled":
            # Cancelled by hand: never send, never log a new attempt.
            return delivery
        endpoint = self.store.get_endpoint(delivery.endpoint_id)
        event = self.store.get_event(delivery.event_id)
        if endpoint is None or event is None:
            delivery.status = "dead_letter"
            delivery.next_attempt_at = None
            delivery.updated_at = self.clock()
            return self.store.save_delivery(delivery)

        body = build_body(event, delivery)
        attempt_number = len(delivery.attempts) + 1
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "webhook-delivery-engine/0.1",
            "X-Webhook-Id": delivery.id,
            "X-Webhook-Event": event.type,
            "X-Webhook-Attempt": str(attempt_number),
            SIGNATURE_HEADER: sign_payload(
                endpoint.secret, body, timestamp=int(self.clock().timestamp())
            ),
        }

        started = time.monotonic()
        try:
            result = self.sender(endpoint.url, body, headers)
        except Exception as exc:  # a broken sender counts as a failed attempt
            result = SendResult(status_code=None, error=str(exc))
        duration_ms = int((time.monotonic() - started) * 1000)

        delivery.attempts.append(
            Attempt(
                number=attempt_number,
                attempted_at=self.clock(),
                status_code=result.status_code,
                error=result.error,
                duration_ms=duration_ms,
                response_excerpt=(result.body or "")[:MAX_RESPONSE_EXCERPT] or None,
            )
        )
        delivery.updated_at = self.clock()

        if delivery.status == "cancelled":
            # Cancelled while this attempt was in flight. The attempt
            # above is logged so history stays honest, but the cancel
            # stands: no delivered mark and no retry is scheduled.
            delivery.next_attempt_at = None
        elif result.status_code is not None and 200 <= result.status_code < 300:
            delivery.status = "delivered"
            delivery.next_attempt_at = None
        elif retry_policy.is_exhausted(len(delivery.attempts), self.max_attempts):
            delivery.status = "dead_letter"
            delivery.next_attempt_at = None
        else:
            delivery.status = "retrying"
            # A 429 or 503 receiver can ask for a longer wait with
            # Retry-After. Other statuses ignore the header, and a
            # sender that returns no headers keeps plain backoff.
            retry_after = None
            if result.status_code in RETRY_AFTER_STATUSES:
                retry_after = _retry_after_header(
                    getattr(result, "headers", None)
                )
            delivery.next_attempt_at = retry_policy.next_attempt_at(
                len(delivery.attempts),
                now=self.clock(),
                rng=self.rng,
                retry_after=retry_after,
            )
        return self.store.save_delivery(delivery)

    def run_due(self, now: datetime | None = None) -> list[Delivery]:
        """Attempt every retry that is due. Called by a worker or cron."""
        moment = now or self.clock()
        due = self.store.due_deliveries(moment)
        for delivery in due:
            self.attempt(delivery)
        return due

    def cancel(self, delivery_id: str) -> Delivery:
        """Cancel a delivery that has not finished yet.

        Only pending and retrying deliveries can be cancelled: they
        are the ones still waiting to be sent, so cancelling stops
        every future attempt and clears the retry schedule. A
        delivered, dead letter or already cancelled delivery raises
        DeliveryNotCancellableError, since there is nothing left to
        stop. The attempt log is kept as it was. A cancelled delivery
        can still be replayed, which sends a fresh linked delivery.
        """
        delivery = self.store.get_delivery(delivery_id)
        if delivery is None:
            raise DeliveryNotFoundError(delivery_id)
        if delivery.status not in ("pending", "retrying"):
            raise DeliveryNotCancellableError(delivery_id)
        delivery.status = "cancelled"
        delivery.next_attempt_at = None
        delivery.updated_at = self.clock()
        return self.store.save_delivery(delivery)

    def replay(self, delivery_id: str) -> Delivery | None:
        """Replay a delivery as a fresh delivery linked to the original.

        Works for dead letter and delivered deliveries alike. The
        original log stays untouched so history is never rewritten.
        """
        original = self.store.get_delivery(delivery_id)
        if original is None:
            return None
        fresh = self.store.create_delivery(
            original.event_id, original.endpoint_id, replay_of=original.id
        )
        self.attempt(fresh)
        return fresh

    def replay_dead_letters(
        self, limit: int = 50, endpoint_id: str | None = None
    ) -> list[Delivery]:
        """Replay dead letter deliveries in bulk, oldest first.

        Each one goes through replay(), so bulk and single replay
        behave exactly the same: the original stays dead_letter with
        its log untouched, a fresh delivery linked by replay_of is
        attempted right away, and signing, SSRF and retry rules are
        unchanged. That also means a disabled endpoint still gets
        the replay, like a single replay, while a deleted endpoint
        makes the fresh delivery dead letter at once with no attempt
        logged and nothing sent.

        The matching set is read once, up front, capped at limit and
        narrowed to one endpoint when endpoint_id is given, the same
        filter as the dead letter list. Fresh deliveries created by
        this call are never picked up by it, even when one fails
        straight back into dead letter. Only rows still in
        dead_letter when their turn comes are replayed, so nothing
        pending, retrying, delivered or cancelled is ever sent.
        An empty match is an empty list, not an error.
        """
        rows, _total = self.store.list_deliveries_page(
            status="dead_letter",
            endpoint_id=endpoint_id,
            limit=limit,
            offset=0,
        )
        fresh_deliveries = []
        for original in rows:
            current = self.store.get_delivery(original.id)
            if current is None or current.status != "dead_letter":
                continue
            fresh = self.replay(original.id)
            if fresh is not None:
                fresh_deliveries.append(fresh)
        return fresh_deliveries
