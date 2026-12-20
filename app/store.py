"""In memory store for endpoints, events and deliveries.

This is the v1 scaffold store. It sits behind a small class so it can
be swapped for SQLite or Postgres later without touching the API or
the delivery engine. Nothing here survives a restart yet, and the
README says so plainly.
"""

import secrets
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:24]}"


@dataclass
class Endpoint:
    id: str
    url: str
    secret: str
    event_types: list[str]  # empty list means every event type
    active: bool = True
    created_at: datetime = field(default_factory=utcnow)

    def wants(self, event_type: str) -> bool:
        return self.active and (not self.event_types or event_type in self.event_types)

    def public(self, include_secret: bool = False) -> dict:
        data = {
            "id": self.id,
            "url": self.url,
            "event_types": self.event_types,
            "active": self.active,
            "created_at": self.created_at.isoformat(),
        }
        if include_secret:
            data["secret"] = self.secret
        return data


@dataclass
class Event:
    id: str
    type: str
    payload: dict
    idempotency_key: str | None = None
    created_at: datetime = field(default_factory=utcnow)

    def public(self) -> dict:
        return {
            "id": self.id,
            "type": self.type,
            "payload": self.payload,
            "created_at": self.created_at.isoformat(),
        }


@dataclass
class Attempt:
    number: int
    attempted_at: datetime
    status_code: int | None
    error: str | None
    duration_ms: int
    response_excerpt: str | None = None

    def public(self) -> dict:
        return {
            "number": self.number,
            "attempted_at": self.attempted_at.isoformat(),
            "status_code": self.status_code,
            "error": self.error,
            "duration_ms": self.duration_ms,
            "response_excerpt": self.response_excerpt,
        }


# Delivery statuses:
#   pending      created, first attempt not made yet
#   delivered    receiver returned 2xx
#   retrying     failed, next attempt scheduled
#   dead_letter  failed for the last time, needs a human or a replay
@dataclass
class Delivery:
    id: str
    event_id: str
    endpoint_id: str
    status: str = "pending"
    attempts: list[Attempt] = field(default_factory=list)
    next_attempt_at: datetime | None = None
    replay_of: str | None = None
    created_at: datetime = field(default_factory=utcnow)
    updated_at: datetime = field(default_factory=utcnow)

    def public(self) -> dict:
        return {
            "id": self.id,
            "event_id": self.event_id,
            "endpoint_id": self.endpoint_id,
            "status": self.status,
            "attempt_count": len(self.attempts),
            "attempts": [a.public() for a in self.attempts],
            "next_attempt_at": (
                self.next_attempt_at.isoformat() if self.next_attempt_at else None
            ),
            "replay_of": self.replay_of,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }


class Store:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.endpoints: dict[str, Endpoint] = {}
        self.events: dict[str, Event] = {}
        self.deliveries: dict[str, Delivery] = {}
        self._idempotency: dict[str, str] = {}  # key -> event id

    # Endpoints -------------------------------------------------------
    def create_endpoint(
        self, url: str, event_types: list[str], secret: str | None = None
    ) -> Endpoint:
        endpoint = Endpoint(
            id=new_id("ep"),
            url=url,
            secret=secret or f"whsec_{secrets.token_urlsafe(32)}",
            event_types=list(event_types),
        )
        with self._lock:
            self.endpoints[endpoint.id] = endpoint
        return endpoint

    def get_endpoint(self, endpoint_id: str) -> Endpoint | None:
        return self.endpoints.get(endpoint_id)

    def list_endpoints(self) -> list[Endpoint]:
        return sorted(self.endpoints.values(), key=lambda e: e.created_at)

    def delete_endpoint(self, endpoint_id: str) -> bool:
        with self._lock:
            return self.endpoints.pop(endpoint_id, None) is not None

    # Events ----------------------------------------------------------
    def create_event(
        self, event_type: str, payload: dict, idempotency_key: str | None = None
    ) -> tuple[Event, bool]:
        """Return (event, created). A repeated idempotency key returns
        the first event with created=False and makes no new deliveries."""
        with self._lock:
            if idempotency_key and idempotency_key in self._idempotency:
                return self.events[self._idempotency[idempotency_key]], False
            event = Event(
                id=new_id("evt"),
                type=event_type,
                payload=payload,
                idempotency_key=idempotency_key,
            )
            self.events[event.id] = event
            if idempotency_key:
                self._idempotency[idempotency_key] = event.id
            return event, True

    def get_event(self, event_id: str) -> Event | None:
        return self.events.get(event_id)

    # Deliveries ------------------------------------------------------
    def create_delivery(
        self, event_id: str, endpoint_id: str, replay_of: str | None = None
    ) -> Delivery:
        delivery = Delivery(
            id=new_id("dlv"),
            event_id=event_id,
            endpoint_id=endpoint_id,
            replay_of=replay_of,
        )
        with self._lock:
            self.deliveries[delivery.id] = delivery
        return delivery

    def get_delivery(self, delivery_id: str) -> Delivery | None:
        return self.deliveries.get(delivery_id)

    def list_deliveries(
        self, status: str | None = None, event_id: str | None = None
    ) -> list[Delivery]:
        rows = sorted(self.deliveries.values(), key=lambda d: d.created_at)
        if status:
            rows = [d for d in rows if d.status == status]
        if event_id:
            rows = [d for d in rows if d.event_id == event_id]
        return rows

    def due_deliveries(self, now: datetime) -> list[Delivery]:
        return [
            d
            for d in self.list_deliveries(status="retrying")
            if d.next_attempt_at is not None and d.next_attempt_at <= now
        ]
