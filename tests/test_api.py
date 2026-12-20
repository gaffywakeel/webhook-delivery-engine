from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app.delivery import SendResult
from app.main import create_app
from app.signing import verify_signature


class FakeSender:
    """Records every call, replies with queued status codes."""

    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.calls = []

    def __call__(self, url, body, headers):
        self.calls.append({"url": url, "body": body, "headers": headers})
        status = self.statuses.pop(0) if self.statuses else 200
        if status is None:
            return SendResult(status_code=None, error="connection refused")
        return SendResult(status_code=status, body="ok" if status < 300 else "no")


def make_client(statuses, **kwargs):
    sender = FakeSender(statuses)
    app = create_app(sender=sender, **kwargs)
    return TestClient(app), sender, app


def register(client, event_types=None, url="https://example.com/hooks"):
    response = client.post(
        "/endpoints", json={"url": url, "event_types": event_types or []}
    )
    assert response.status_code == 201
    return response.json()


def test_register_endpoint_returns_secret_once():
    client, _, _ = make_client([200])
    created = register(client, ["order.created"])
    assert created["secret"].startswith("whsec_")
    assert created["active"] is True

    listed = client.get("/endpoints").json()
    assert len(listed) == 1
    assert "secret" not in listed[0]


def test_register_rejects_bad_url_and_short_secret():
    client, _, _ = make_client([200])
    assert client.post("/endpoints", json={"url": "not-a-url"}).status_code == 422
    assert client.post("/endpoints", json={"url": "ftp://x.com/h"}).status_code == 422
    short = client.post(
        "/endpoints", json={"url": "https://x.com/h", "secret": "short"}
    )
    assert short.status_code == 422


def test_publish_delivers_signed_request_to_matching_endpoints():
    client, sender, _ = make_client([200, 200])
    mine = register(client, ["order.created"])
    register(client, ["user.deleted"], url="https://example.com/other")

    response = client.post(
        "/events", json={"type": "order.created", "payload": {"order_id": 42}}
    )
    assert response.status_code == 202
    data = response.json()
    assert data["created"] is True
    assert len(data["deliveries"]) == 1
    delivery = data["deliveries"][0]
    assert delivery["status"] == "delivered"
    assert delivery["attempt_count"] == 1
    assert delivery["attempts"][0]["status_code"] == 200

    # Only the matching endpoint was called, with a valid signature.
    assert len(sender.calls) == 1
    call = sender.calls[0]
    assert call["headers"]["X-Webhook-Event"] == "order.created"
    assert call["headers"]["X-Webhook-Attempt"] == "1"
    assert verify_signature(
        mine["secret"], call["body"], call["headers"]["X-Webhook-Signature"]
    )


def test_publish_with_no_matching_endpoint_still_records_event():
    client, sender, _ = make_client([200])
    register(client, ["user.deleted"])
    data = client.post("/events", json={"type": "order.created", "payload": {}}).json()
    assert data["deliveries"] == []
    assert sender.calls == []


def test_idempotency_key_prevents_double_delivery():
    client, sender, _ = make_client([200, 200])
    register(client)
    headers = {"Idempotency-Key": "order-42-created"}
    first = client.post(
        "/events", json={"type": "order.created", "payload": {}}, headers=headers
    ).json()
    second = client.post(
        "/events", json={"type": "order.created", "payload": {}}, headers=headers
    ).json()
    assert first["created"] is True
    assert second["created"] is False
    assert second["event"]["id"] == first["event"]["id"]
    assert len(sender.calls) == 1


def test_failed_delivery_schedules_retry_then_succeeds():
    client, sender, app = make_client([500, 200])
    register(client)
    data = client.post("/events", json={"type": "order.created", "payload": {}}).json()
    delivery = data["deliveries"][0]
    assert delivery["status"] == "retrying"
    assert delivery["next_attempt_at"] is not None

    # Not due yet, so the worker does nothing.
    assert client.post("/worker/run-due").json()["attempted"] == 0

    # Move the schedule into the past, then run the worker.
    stored = app.state.store.get_delivery(delivery["id"])
    stored.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    result = client.post("/worker/run-due").json()
    assert result["attempted"] == 1
    assert result["deliveries"][0]["status"] == "delivered"
    assert result["deliveries"][0]["attempt_count"] == 2
    assert sender.calls[1]["headers"]["X-Webhook-Attempt"] == "2"


def test_network_error_counts_as_failed_attempt():
    client, _, _ = make_client([None])
    register(client)
    data = client.post("/events", json={"type": "order.created", "payload": {}}).json()
    delivery = data["deliveries"][0]
    assert delivery["status"] == "retrying"
    assert delivery["attempts"][0]["status_code"] is None
    assert "connection refused" in delivery["attempts"][0]["error"]


def test_disabled_endpoint_gets_nothing():
    client, sender, _ = make_client([200])
    endpoint = register(client)
    patched = client.patch(
        f"/endpoints/{endpoint['id']}", json={"active": False}
    ).json()
    assert patched["active"] is False
    data = client.post("/events", json={"type": "order.created", "payload": {}}).json()
    assert data["deliveries"] == []
    assert sender.calls == []


def test_api_key_required_when_configured():
    client, _, _ = make_client([200], api_key="test-key")
    assert client.get("/health").status_code == 200
    assert client.get("/endpoints").status_code == 401
    assert client.get("/endpoints", headers={"X-API-Key": "test-key"}).status_code == 200


def test_unknown_ids_return_404():
    client, _, _ = make_client([200])
    assert client.get("/endpoints/ep_missing").status_code == 404
    assert client.get("/deliveries/dlv_missing").status_code == 404
    assert client.post("/deliveries/dlv_missing/replay").status_code == 404
