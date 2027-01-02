"""Store for endpoints, events and deliveries.

In memory by default. Set the WEBHOOK_DB_PATH environment variable (or
pass db_path) to persist everything to a SQLite file instead, so
endpoints, events, deliveries, attempt logs and idempotency keys
survive a restart. The public interface is the same either way, so the
API and the delivery engine do not care which mode is on.

When persistence is on, rows are loaded into memory at startup and
every change is written through to SQLite before the call returns.
That keeps reads fast and the code simple, at one cost: run a single
process per database file. Two processes sharing one file would each
hold their own copy in memory and could overwrite each other.

Endpoint secrets are stored in the database file in plain form, the
same as they are held in memory. Protect the file like a credential.
See SECURITY.md.
"""

import json
import os
import secrets
import sqlite3
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path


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
#   cancelled    stopped by hand before it finished, never retried
DELIVERY_STATUSES = ("pending", "delivered", "retrying", "dead_letter", "cancelled")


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


_SCHEMA = """
CREATE TABLE IF NOT EXISTS endpoints (
    id TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    secret TEXT NOT NULL,
    event_types TEXT NOT NULL,
    active INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    payload TEXT NOT NULL,
    idempotency_key TEXT UNIQUE,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS deliveries (
    id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL,
    endpoint_id TEXT NOT NULL,
    status TEXT NOT NULL,
    next_attempt_at TEXT,
    replay_of TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS deliveries_event_id ON deliveries (event_id);
CREATE INDEX IF NOT EXISTS deliveries_status ON deliveries (status);
CREATE TABLE IF NOT EXISTS attempts (
    delivery_id TEXT NOT NULL,
    number INTEGER NOT NULL,
    attempted_at TEXT NOT NULL,
    status_code INTEGER,
    error TEXT,
    duration_ms INTEGER NOT NULL,
    response_excerpt TEXT,
    PRIMARY KEY (delivery_id, number)
);
"""


def _parse_dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


class Store:
    """Endpoints, events, deliveries and idempotency keys.

    db_path=None reads WEBHOOK_DB_PATH from the environment. Unset or
    empty means in memory only. Pass db_path="" to force in memory
    even when the variable is set.
    """

    def __init__(self, db_path: str | Path | None = None) -> None:
        if db_path is None:
            db_path = os.environ.get("WEBHOOK_DB_PATH", "")
        self.db_path: str | None = str(db_path).strip() or None
        self._lock = threading.RLock()
        self.endpoints: dict[str, Endpoint] = {}
        self.events: dict[str, Event] = {}
        self.deliveries: dict[str, Delivery] = {}
        self._idempotency: dict[str, str] = {}  # key -> event id
        self._conn: sqlite3.Connection | None = None
        if self.db_path is not None:
            parent = Path(self.db_path).expanduser().parent
            if str(parent) not in ("", "."):
                parent.mkdir(parents=True, exist_ok=True)
            # One connection shared across FastAPI's thread pool. Every
            # use goes through self._lock, so check_same_thread=False
            # is safe here.
            self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
            self._conn.execute("PRAGMA busy_timeout = 5000")
            self._conn.executescript(_SCHEMA)
            self._conn.commit()
            self._load()

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    # SQLite write-through -------------------------------------------
    # Each helper runs inside the caller's lock and commits before
    # returning, so a change the API reported as done is on disk.
    def _load(self) -> None:
        conn = self._conn
        assert conn is not None
        for row in conn.execute(
            "SELECT id, url, secret, event_types, active, created_at"
            " FROM endpoints ORDER BY created_at, id"
        ):
            endpoint = Endpoint(
                id=row[0],
                url=row[1],
                secret=row[2],
                event_types=json.loads(row[3]),
                active=bool(row[4]),
                created_at=_parse_dt(row[5]),
            )
            self.endpoints[endpoint.id] = endpoint
        for row in conn.execute(
            "SELECT id, type, payload, idempotency_key, created_at"
            " FROM events ORDER BY created_at, id"
        ):
            event = Event(
                id=row[0],
                type=row[1],
                payload=json.loads(row[2]),
                idempotency_key=row[3],
                created_at=_parse_dt(row[4]),
            )
            self.events[event.id] = event
            if event.idempotency_key:
                self._idempotency[event.idempotency_key] = event.id
        attempts: dict[str, list[Attempt]] = {}
        for row in conn.execute(
            "SELECT delivery_id, number, attempted_at, status_code, error,"
            " duration_ms, response_excerpt FROM attempts"
            " ORDER BY delivery_id, number"
        ):
            attempts.setdefault(row[0], []).append(
                Attempt(
                    number=row[1],
                    attempted_at=_parse_dt(row[2]),
                    status_code=row[3],
                    error=row[4],
                    duration_ms=row[5],
                    response_excerpt=row[6],
                )
            )
        for row in conn.execute(
            "SELECT id, event_id, endpoint_id, status, next_attempt_at,"
            " replay_of, created_at, updated_at"
            " FROM deliveries ORDER BY created_at, id"
        ):
            delivery = Delivery(
                id=row[0],
                event_id=row[1],
                endpoint_id=row[2],
                status=row[3],
                attempts=attempts.get(row[0], []),
                next_attempt_at=_parse_dt(row[4]),
                replay_of=row[5],
                created_at=_parse_dt(row[6]),
                updated_at=_parse_dt(row[7]),
            )
            self.deliveries[delivery.id] = delivery

    def _persist_endpoint(self, endpoint: Endpoint) -> None:
        if self._conn is None:
            return
        with self._conn:
            self._conn.execute(
                "INSERT INTO endpoints"
                " (id, url, secret, event_types, active, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(id) DO UPDATE SET url=excluded.url,"
                " secret=excluded.secret, event_types=excluded.event_types,"
                " active=excluded.active, created_at=excluded.created_at",
                (
                    endpoint.id,
                    endpoint.url,
                    endpoint.secret,
                    json.dumps(endpoint.event_types),
                    int(endpoint.active),
                    endpoint.created_at.isoformat(),
                ),
            )

    def _persist_event(self, event: Event) -> None:
        if self._conn is None:
            return
        with self._conn:
            self._conn.execute(
                "INSERT INTO events"
                " (id, type, payload, idempotency_key, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    event.id,
                    event.type,
                    json.dumps(event.payload),
                    event.idempotency_key,
                    event.created_at.isoformat(),
                ),
            )

    def _persist_delivery(self, delivery: Delivery) -> None:
        if self._conn is None:
            return
        with self._conn:
            self._conn.execute(
                "INSERT INTO deliveries"
                " (id, event_id, endpoint_id, status, next_attempt_at,"
                " replay_of, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(id) DO UPDATE SET event_id=excluded.event_id,"
                " endpoint_id=excluded.endpoint_id, status=excluded.status,"
                " next_attempt_at=excluded.next_attempt_at,"
                " replay_of=excluded.replay_of,"
                " created_at=excluded.created_at,"
                " updated_at=excluded.updated_at",
                (
                    delivery.id,
                    delivery.event_id,
                    delivery.endpoint_id,
                    delivery.status,
                    delivery.next_attempt_at.isoformat()
                    if delivery.next_attempt_at
                    else None,
                    delivery.replay_of,
                    delivery.created_at.isoformat(),
                    delivery.updated_at.isoformat(),
                ),
            )
            for attempt in delivery.attempts:
                self._conn.execute(
                    "INSERT INTO attempts"
                    " (delivery_id, number, attempted_at, status_code,"
                    " error, duration_ms, response_excerpt)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT(delivery_id, number) DO UPDATE SET"
                    " attempted_at=excluded.attempted_at,"
                    " status_code=excluded.status_code,"
                    " error=excluded.error,"
                    " duration_ms=excluded.duration_ms,"
                    " response_excerpt=excluded.response_excerpt",
                    (
                        delivery.id,
                        attempt.number,
                        attempt.attempted_at.isoformat(),
                        attempt.status_code,
                        attempt.error,
                        attempt.duration_ms,
                        attempt.response_excerpt,
                    ),
                )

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
            self._persist_endpoint(endpoint)
            self.endpoints[endpoint.id] = endpoint
        return endpoint

    def save_endpoint(self, endpoint: Endpoint) -> Endpoint:
        """Persist an endpoint changed in place, for example by PATCH."""
        with self._lock:
            self._persist_endpoint(endpoint)
            self.endpoints[endpoint.id] = endpoint
        return endpoint

    def rotate_endpoint_secret(self, endpoint_id: str) -> Endpoint | None:
        """Replace an endpoint secret with a fresh generated one.

        The new secret is persisted before this returns, so a restart
        keeps it and the old secret is gone. There is no grace period
        where both secrets work: the delivery engine reads the current
        secret at attempt time, so every attempt made after rotation,
        including retries and replays of older deliveries, signs with
        the new secret. An attempt already signed and in flight keeps
        the signature it was sent with. Returns None for an unknown id.
        """
        with self._lock:
            endpoint = self.endpoints.get(endpoint_id)
            if endpoint is None:
                return None
            new_secret = f"whsec_{secrets.token_urlsafe(32)}"
            while new_secret == endpoint.secret:
                new_secret = f"whsec_{secrets.token_urlsafe(32)}"
            endpoint.secret = new_secret
            self._persist_endpoint(endpoint)
            return endpoint

    def get_endpoint(self, endpoint_id: str) -> Endpoint | None:
        with self._lock:
            return self.endpoints.get(endpoint_id)

    def list_endpoints(self) -> list[Endpoint]:
        with self._lock:
            return sorted(self.endpoints.values(), key=lambda e: e.created_at)

    def list_endpoints_page(
        self,
        active: bool | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[Endpoint], int]:
        """One page of endpoints plus the filtered total, oldest first.

        The active filter applies before paging, and the page and the
        total are read under one lock so they agree with each other.
        Internal callers that need every endpoint (delivery fan out)
        keep using list_endpoints.
        """
        with self._lock:
            rows = sorted(self.endpoints.values(), key=lambda e: e.created_at)
            if active is not None:
                rows = [e for e in rows if e.active == active]
            return rows[offset : offset + limit], len(rows)

    def delete_endpoint(self, endpoint_id: str) -> bool:
        with self._lock:
            if endpoint_id not in self.endpoints:
                return False
            if self._conn is not None:
                with self._conn:
                    self._conn.execute(
                        "DELETE FROM endpoints WHERE id = ?", (endpoint_id,)
                    )
            del self.endpoints[endpoint_id]
            return True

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
            self._persist_event(event)
            self.events[event.id] = event
            if idempotency_key:
                self._idempotency[idempotency_key] = event.id
            return event, True

    def get_event(self, event_id: str) -> Event | None:
        with self._lock:
            return self.events.get(event_id)

    def list_events_page(
        self,
        event_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[Event], int]:
        """One page of events plus the filtered total, oldest first.

        The type filter applies before paging, and the page and the
        total are read under one lock so they agree with each other.
        """
        with self._lock:
            rows = sorted(self.events.values(), key=lambda e: e.created_at)
            if event_type is not None:
                rows = [e for e in rows if e.type == event_type]
            return rows[offset : offset + limit], len(rows)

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
            self._persist_delivery(delivery)
            self.deliveries[delivery.id] = delivery
        return delivery

    def save_delivery(self, delivery: Delivery) -> Delivery:
        """Persist a delivery changed in place by an attempt: status,
        attempt log, next_attempt_at and replay_of included."""
        with self._lock:
            self._persist_delivery(delivery)
            self.deliveries[delivery.id] = delivery
        return delivery

    def get_delivery(self, delivery_id: str) -> Delivery | None:
        with self._lock:
            return self.deliveries.get(delivery_id)

    def _delivery_rows(
        self,
        status: str | None = None,
        event_id: str | None = None,
        endpoint_id: str | None = None,
    ) -> list[Delivery]:
        """Filtered deliveries, oldest first. Caller holds the lock.

        Filters intersect: a row must match every filter given. An
        unknown event or endpoint id simply matches nothing.
        """
        rows = sorted(self.deliveries.values(), key=lambda d: d.created_at)
        if status:
            rows = [d for d in rows if d.status == status]
        if event_id:
            rows = [d for d in rows if d.event_id == event_id]
        if endpoint_id:
            rows = [d for d in rows if d.endpoint_id == endpoint_id]
        return rows

    def list_deliveries(
        self,
        status: str | None = None,
        event_id: str | None = None,
        endpoint_id: str | None = None,
    ) -> list[Delivery]:
        with self._lock:
            return self._delivery_rows(
                status=status, event_id=event_id, endpoint_id=endpoint_id
            )

    def list_deliveries_page(
        self,
        status: str | None = None,
        event_id: str | None = None,
        endpoint_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[Delivery], int]:
        """One page of the delivery log plus the filtered total.

        Same oldest first ordering as list_deliveries. The filters
        apply before paging, so the total counts only matching rows.
        The page and the total are read under one lock so they agree
        with each other. Internal callers that need every row (due
        retries, one event's deliveries) keep using list_deliveries.
        """
        with self._lock:
            rows = self._delivery_rows(
                status=status, event_id=event_id, endpoint_id=endpoint_id
            )
            return rows[offset : offset + limit], len(rows)

    def due_deliveries(self, now: datetime) -> list[Delivery]:
        return [
            d
            for d in self.list_deliveries(status="retrying")
            if d.next_attempt_at is not None and d.next_attempt_at <= now
        ]

    # Stats -----------------------------------------------------------
    def stats(self) -> dict:
        """Summary counts for the whole store, read under one lock so
        the numbers agree with each other. Every delivery status is
        present, zero filled when nothing is in that state. Counts
        only, never endpoint secrets or payloads. Works the same in
        memory and with SQLite, since persisted rows are loaded into
        memory at startup and every change is written through."""
        with self._lock:
            active = sum(1 for e in self.endpoints.values() if e.active)
            by_status = {status: 0 for status in DELIVERY_STATUSES}
            attempts = 0
            for delivery in self.deliveries.values():
                if delivery.status in by_status:
                    by_status[delivery.status] += 1
                attempts += len(delivery.attempts)
            return {
                "endpoints": {
                    "total": len(self.endpoints),
                    "active": active,
                    "inactive": len(self.endpoints) - active,
                },
                "events": {"total": len(self.events)},
                "deliveries": {
                    "total": len(self.deliveries),
                    "by_status": by_status,
                },
                "attempts": {"total": attempts},
            }

    def endpoint_stats(self, endpoint_id: str) -> dict | None:
        """Summary counts for one endpoint, or None for an unknown id.

        Only this endpoint's deliveries are counted, read under one
        lock so the numbers agree with each other. Every delivery
        status is present, zero filled when nothing is in that state.
        last_attempt_at is the newest attempt time across this
        endpoint's deliveries, and last_delivered_at is when the most
        recent delivered delivery succeeded: its newest attempt time,
        or its updated_at if it somehow has no logged attempt. Either
        one is None when there is nothing of that kind yet. Counts
        and times only, never the secret. Works
        the same in memory and with SQLite, since persisted rows are
        loaded into memory at startup."""
        with self._lock:
            if endpoint_id not in self.endpoints:
                return None
            by_status = {status: 0 for status in DELIVERY_STATUSES}
            total = 0
            attempts = 0
            last_attempt_at: datetime | None = None
            last_delivered_at: datetime | None = None
            for delivery in self.deliveries.values():
                if delivery.endpoint_id != endpoint_id:
                    continue
                total += 1
                if delivery.status in by_status:
                    by_status[delivery.status] += 1
                attempts += len(delivery.attempts)
                for attempt in delivery.attempts:
                    if (
                        last_attempt_at is None
                        or attempt.attempted_at > last_attempt_at
                    ):
                        last_attempt_at = attempt.attempted_at
                if delivery.status == "delivered":
                    delivered_at = (
                        max(a.attempted_at for a in delivery.attempts)
                        if delivery.attempts
                        else delivery.updated_at
                    )
                    if last_delivered_at is None or delivered_at > last_delivered_at:
                        last_delivered_at = delivered_at
            return {
                "endpoint_id": endpoint_id,
                "deliveries": {
                    "total": total,
                    "by_status": by_status,
                },
                "attempts": {"total": attempts},
                "last_delivered_at": (
                    last_delivered_at.isoformat() if last_delivered_at else None
                ),
                "last_attempt_at": (
                    last_attempt_at.isoformat() if last_attempt_at else None
                ),
            }
