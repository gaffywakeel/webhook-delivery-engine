"""Endpoint test ping: one signed delivery to a single endpoint,
never a fan out, and nothing sent to a disabled endpoint."""

import json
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


def test_ping_delivers_signed_test_to_target_only():
    client, sender, _ = make_client([200])
    # The target is not subscribed to endpoint.test, and the other
    # endpoint takes every type. The ping still goes to the target
    # alone, because a test checks that one receiver.
    target = register(client, ["order.created"])
    register(client, [], url="https://example.com/other")

    response = client.post(f"/endpoints/{target['id']}/test")
    assert response.status_code == 202
    data = response.json()
    assert data["event"]["type"] == "endpoint.test"
    assert data["event"]["payload"]["test"] is True
    assert data["event"]["payload"]["endpoint_id"] == target["id"]
    delivery = data["delivery"]
    assert delivery["event_id"] == data["event"]["id"]
    assert delivery["endpoint_id"] == target["id"]
    assert delivery["status"] == "delivered"
    assert delivery["attempt_count"] == 1

    assert len(sender.calls) == 1
    call = sender.calls[0]
    assert call["url"] == "https://example.com/hooks"
    assert call["headers"]["X-Webhook-Id"] == delivery["id"]
    assert call["headers"]["X-Webhook-Event"] == "endpoint.test"
    assert call["headers"]["X-Webhook-Attempt"] == "1"
    assert verify_signature(
        target["secret"], call["body"], call["headers"]["X-Webhook-Signature"]
    )
    body = json.loads(call["body"])
    assert body["id"] == data["event"]["id"]
    assert body["type"] == "endpoint.test"
    assert body["data"]["test"] is True

    # The delivery is in the normal log, findable by its ids.
    fetched = client.get(f"/deliveries/{delivery['id']}").json()
    assert fetched["status"] == "delivered"
    event = client.get(f"/events/{data['event']['id']}").json()
    assert [d["id"] for d in event["deliveries"]] == [delivery["id"]]


def test_ping_response_never_contains_the_secret():
    client, _, _ = make_client([200])
    target = register(client)
    response = client.post(f"/endpoints/{target['id']}/test")
    assert response.status_code == 202
    assert target["secret"] not in response.text
    assert "secret" not in response.text


def test_ping_unknown_endpoint_is_404_and_sends_nothing():
    client, sender, _ = make_client([200])
    register(client)
    response = client.post("/endpoints/ep_missing/test")
    assert response.status_code == 404
    assert sender.calls == []
    assert client.get("/events").json() == []


def test_ping_inactive_endpoint_is_409_and_sends_nothing():
    client, sender, _ = make_client([200])
    target = register(client)
    client.patch(f"/endpoints/{target['id']}", json={"active": False})
    response = client.post(f"/endpoints/{target['id']}/test")
    assert response.status_code == 409
    assert sender.calls == []
    # No test event or delivery was recorded either.
    assert client.get("/events").json() == []
    assert client.get("/deliveries").json() == []


def test_ping_requires_api_key_when_configured():
    client, sender, _ = make_client([200], api_key="test-key")
    headers = {"X-API-Key": "test-key"}
    target = client.post(
        "/endpoints",
        json={"url": "https://example.com/hooks", "event_types": []},
        headers=headers,
    ).json()
    assert client.post(f"/endpoints/{target['id']}/test").status_code == 401
    assert (
        client.post(
            f"/endpoints/{target['id']}/test", headers={"X-API-Key": "wrong"}
        ).status_code
        == 401
    )
    assert sender.calls == []
    ok = client.post(f"/endpoints/{target['id']}/test", headers=headers)
    assert ok.status_code == 202
    assert len(sender.calls) == 1


def test_failed_ping_retries_like_a_normal_delivery():
    client, sender, app = make_client([500, 200])
    target = register(client)
    data = client.post(f"/endpoints/{target['id']}/test").json()
    delivery = data["delivery"]
    assert delivery["status"] == "retrying"
    assert delivery["attempt_count"] == 1
    assert delivery["attempts"][0]["status_code"] == 500
    assert delivery["next_attempt_at"] is not None

    # The retry runs through the normal worker and signs again.
    stored = app.state.store.get_delivery(delivery["id"])
    stored.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    result = client.post("/worker/run-due").json()
    assert result["attempted"] == 1
    assert result["deliveries"][0]["status"] == "delivered"
    assert result["deliveries"][0]["attempt_count"] == 2
    assert sender.calls[1]["headers"]["X-Webhook-Attempt"] == "2"
    assert verify_signature(
        target["secret"],
        sender.calls[1]["body"],
        sender.calls[1]["headers"]["X-Webhook-Signature"],
    )


def test_each_ping_is_a_fresh_delivery():
    client, sender, _ = make_client([200, 200])
    target = register(client)
    first = client.post(f"/endpoints/{target['id']}/test").json()
    second = client.post(f"/endpoints/{target['id']}/test").json()
    assert first["event"]["id"] != second["event"]["id"]
    assert first["delivery"]["id"] != second["delivery"]["id"]
    assert len(sender.calls) == 2
