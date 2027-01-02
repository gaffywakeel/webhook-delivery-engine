"""FastAPI app: endpoint registration, event publish, delivery log,
replay and dead letter views.

Run locally:
  uvicorn app.main:app --reload

Set WEBHOOK_API_KEY to require an X-API-Key header on every route
except /health. Leave it unset for local development only.

Set WEBHOOK_DB_PATH to a SQLite file path to persist endpoints,
events, deliveries and idempotency keys across restarts. Unset means
in memory only, and everything is lost when the process stops.

Endpoint URLs go through an SSRF guard (app/ssrf.py): private,
loopback and metadata addresses are refused. For local development
against a receiver on your own machine, set
WEBHOOK_ALLOW_PRIVATE_ENDPOINTS=1. Never set it on a public deploy.
"""

import os
import re

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from .delivery import (
    DeliveryEngine,
    DeliveryNotCancellableError,
    DeliveryNotFoundError,
    EndpointInactiveError,
    EndpointNotFoundError,
    Sender,
)
from .ssrf import BlockedUrlError, check_endpoint_url
from .store import Store

EVENT_TYPE_RE = re.compile(r"^[a-z0-9]+(\.[a-z0-9_]+)*$")


class EndpointIn(BaseModel):
    url: str
    event_types: list[str] = Field(default_factory=list)
    secret: str | None = None


class EndpointPatch(BaseModel):
    active: bool | None = None
    event_types: list[str] | None = None


class EventIn(BaseModel):
    type: str
    payload: dict = Field(default_factory=dict)


def _check_url(url: str, allow_private: bool = False) -> None:
    try:
        check_endpoint_url(url, allow_private=allow_private)
    except BlockedUrlError as exc:
        raise HTTPException(422, str(exc)) from None


def _check_event_type(event_type: str) -> None:
    if not EVENT_TYPE_RE.match(event_type):
        raise HTTPException(
            422, "event type must look like order.created (lowercase, dot separated)"
        )


def create_app(
    store: Store | None = None,
    sender: Sender | None = None,
    api_key: str | None = None,
    max_attempts: int | None = None,
    allow_private_endpoints: bool | None = None,
) -> FastAPI:
    store = store or Store()
    if allow_private_endpoints is None:
        allow_private_endpoints = os.environ.get(
            "WEBHOOK_ALLOW_PRIVATE_ENDPOINTS", ""
        ).lower() in ("1", "true", "yes")
    engine_kwargs = {"allow_private_endpoints": allow_private_endpoints}
    if max_attempts is not None:
        engine_kwargs["max_attempts"] = max_attempts
    engine = DeliveryEngine(store, sender=sender, **engine_kwargs)
    expected_key = api_key if api_key is not None else os.environ.get("WEBHOOK_API_KEY")

    app = FastAPI(title="Webhook Delivery Engine", version="0.1.0")
    app.state.store = store
    app.state.engine = engine

    def require_key(x_api_key: str | None = Header(default=None)) -> None:
        if expected_key and x_api_key != expected_key:
            raise HTTPException(401, "missing or wrong X-API-Key")

    protected = [Depends(require_key)]

    def page_headers(response: Response, total: int, limit: int, offset: int) -> None:
        # The body stays a bare list, as it always was, so existing
        # clients keep working. The page facts ride in headers.
        response.headers["X-Total-Count"] = str(total)
        response.headers["X-Limit"] = str(limit)
        response.headers["X-Offset"] = str(offset)

    @app.get("/health")
    def health():
        return {"status": "ok"}

    # Endpoints -------------------------------------------------------
    @app.post("/endpoints", status_code=201, dependencies=protected)
    def create_endpoint(body: EndpointIn):
        _check_url(body.url, allow_private=allow_private_endpoints)
        for event_type in body.event_types:
            _check_event_type(event_type)
        if body.secret is not None and len(body.secret) < 16:
            raise HTTPException(422, "secret must be at least 16 characters")
        endpoint = store.create_endpoint(body.url, body.event_types, body.secret)
        # Secret is returned once here so the receiver can store it.
        # Later reads never include it.
        return endpoint.public(include_secret=True)

    @app.get("/endpoints", dependencies=protected)
    def list_endpoints(
        response: Response,
        active: bool | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ):
        rows, total = store.list_endpoints_page(
            active=active, limit=limit, offset=offset
        )
        page_headers(response, total, limit, offset)
        return [e.public() for e in rows]

    @app.get("/endpoints/{endpoint_id}", dependencies=protected)
    def get_endpoint(endpoint_id: str):
        endpoint = store.get_endpoint(endpoint_id)
        if endpoint is None:
            raise HTTPException(404, "endpoint not found")
        return endpoint.public()

    @app.get("/endpoints/{endpoint_id}/stats", dependencies=protected)
    def endpoint_stats(endpoint_id: str):
        """Delivery counts for this endpoint only, by status, plus
        its attempt total and last delivered and attempt times.
        Counts and times only, never the secret."""
        result = store.endpoint_stats(endpoint_id)
        if result is None:
            raise HTTPException(404, "endpoint not found")
        return result

    @app.patch("/endpoints/{endpoint_id}", dependencies=protected)
    def patch_endpoint(endpoint_id: str, body: EndpointPatch):
        endpoint = store.get_endpoint(endpoint_id)
        if endpoint is None:
            raise HTTPException(404, "endpoint not found")
        if body.event_types is not None:
            for event_type in body.event_types:
                _check_event_type(event_type)
            endpoint.event_types = body.event_types
        if body.active is not None:
            endpoint.active = body.active
        store.save_endpoint(endpoint)
        return endpoint.public()

    @app.post("/endpoints/{endpoint_id}/rotate-secret", dependencies=protected)
    def rotate_endpoint_secret(endpoint_id: str):
        endpoint = store.rotate_endpoint_secret(endpoint_id)
        if endpoint is None:
            raise HTTPException(404, "endpoint not found")
        # The new secret is returned once here, like at registration.
        # Later reads never include it, and the old secret stops being
        # used for signing from the next attempt on, retries included.
        return {"id": endpoint.id, "secret": endpoint.secret}

    @app.post(
        "/endpoints/{endpoint_id}/test", status_code=202, dependencies=protected
    )
    def test_endpoint(endpoint_id: str):
        """Send one signed test delivery to this endpoint only.

        Ignores event type subscriptions and never reaches other
        endpoints. A disabled endpoint returns 409 and nothing is
        sent, so a test cannot wake an endpoint that was switched
        off. The response carries the event and delivery, ids and
        status included, and never the secret.
        """
        try:
            event, delivery = engine.send_test(endpoint_id)
        except EndpointNotFoundError:
            raise HTTPException(404, "endpoint not found") from None
        except EndpointInactiveError:
            raise HTTPException(
                409, "endpoint is inactive, enable it before sending a test"
            ) from None
        return {"event": event.public(), "delivery": delivery.public()}

    @app.delete("/endpoints/{endpoint_id}", status_code=204, dependencies=protected)
    def delete_endpoint(endpoint_id: str):
        if not store.delete_endpoint(endpoint_id):
            raise HTTPException(404, "endpoint not found")
        return None

    # Events ----------------------------------------------------------
    @app.post("/events", status_code=202, dependencies=protected)
    def publish_event(
        body: EventIn,
        request: Request,
        idempotency_key: str | None = Header(default=None),
    ):
        _check_event_type(body.type)
        event, deliveries, created = engine.publish(
            body.type, body.payload, idempotency_key=idempotency_key
        )
        return {
            "event": event.public(),
            "created": created,
            "deliveries": [d.public() for d in deliveries],
        }

    @app.get("/events", dependencies=protected)
    def list_events(
        response: Response,
        event_type: str | None = Query(default=None, alias="type"),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ):
        rows, total = store.list_events_page(
            event_type=event_type, limit=limit, offset=offset
        )
        page_headers(response, total, limit, offset)
        return [e.public() for e in rows]

    @app.get("/events/{event_id}", dependencies=protected)
    def get_event(event_id: str):
        event = store.get_event(event_id)
        if event is None:
            raise HTTPException(404, "event not found")
        return {
            "event": event.public(),
            "deliveries": [d.public() for d in store.list_deliveries(event_id=event_id)],
        }

    # Deliveries ------------------------------------------------------
    @app.get("/deliveries", dependencies=protected)
    def list_deliveries(
        response: Response,
        status: str | None = None,
        event_id: str | None = None,
        endpoint_id: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ):
        rows, total = store.list_deliveries_page(
            status=status,
            event_id=event_id,
            endpoint_id=endpoint_id,
            limit=limit,
            offset=offset,
        )
        page_headers(response, total, limit, offset)
        return [d.public() for d in rows]

    @app.get("/deliveries/{delivery_id}", dependencies=protected)
    def get_delivery(delivery_id: str):
        delivery = store.get_delivery(delivery_id)
        if delivery is None:
            raise HTTPException(404, "delivery not found")
        return delivery.public()

    @app.post("/deliveries/{delivery_id}/cancel", dependencies=protected)
    def cancel_delivery(delivery_id: str):
        """Stop a pending or retrying delivery for good.

        The attempt log stays, the retry schedule is cleared, and
        the worker never picks it up again. A delivery that already
        finished (delivered, dead letter or cancelled) is a 409.
        """
        try:
            delivery = engine.cancel(delivery_id)
        except DeliveryNotFoundError:
            raise HTTPException(404, "delivery not found") from None
        except DeliveryNotCancellableError:
            raise HTTPException(
                409, "only a pending or retrying delivery can be cancelled"
            ) from None
        return delivery.public()

    @app.post("/deliveries/{delivery_id}/replay", status_code=202, dependencies=protected)
    def replay_delivery(delivery_id: str):
        fresh = engine.replay(delivery_id)
        if fresh is None:
            raise HTTPException(404, "delivery not found")
        return fresh.public()

    @app.get("/dead-letters", dependencies=protected)
    def list_dead_letters(
        response: Response,
        endpoint_id: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ):
        rows, total = store.list_deliveries_page(
            status="dead_letter",
            endpoint_id=endpoint_id,
            limit=limit,
            offset=offset,
        )
        page_headers(response, total, limit, offset)
        return [d.public() for d in rows]

    @app.post("/dead-letters/replay", status_code=202, dependencies=protected)
    def replay_dead_letters(
        endpoint_id: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
    ):
        """Replay dead letters in bulk, oldest first.

        Same semantics as replaying one delivery by hand: originals
        stay dead_letter untouched and each fresh delivery is linked
        by replay_of and attempted right away. The limit caps how
        many one call sends, and endpoint_id narrows the set to one
        endpoint, like the dead letter list. No matches is a 202
        with replayed 0, not an error.
        """
        fresh = engine.replay_dead_letters(limit=limit, endpoint_id=endpoint_id)
        return {
            "replayed": len(fresh),
            "deliveries": [d.public() for d in fresh],
        }

    # Stats -----------------------------------------------------------
    @app.get("/stats", dependencies=protected)
    def stats():
        """Summary counts: endpoints, events, deliveries by status,
        and total attempts. Counts only, no secrets or payloads."""
        return store.stats()

    # Worker ----------------------------------------------------------
    @app.post("/worker/run-due", dependencies=protected)
    def run_due():
        """Attempt every retry that is due now.

        In production a scheduler or background worker calls this on a
        short interval, or calls DeliveryEngine.run_due directly.
        """
        attempted = engine.run_due()
        return {
            "attempted": len(attempted),
            "deliveries": [d.public() for d in attempted],
        }

    return app


app = create_app()
