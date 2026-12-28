"""Endpoint secret rotation: a fresh secret returned once, the old
one stops signing, and the change survives a SQLite restart."""

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app.delivery import SendResult
from app.main import create_app
from app.signing import verify_signature
from app.store import Store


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


def register(client):
    response = client.post(
        "/endpoints",
        json={"url": "https://example.com/hooks", "event_types": ["order.created"]},
    )
    assert response.status_code == 201
    return response.json()


def rotate(client, endpoint_id, **kwargs):
    return client.post(f"/endpoints/{endpoint_id}/rotate-secret", **kwargs)


def assert_signed_with(call, secret):
    assert verify_signature(
        secret, call["body"], call["headers"]["X-Webhook-Signature"]
    )


def assert_not_signed_with(call, secret):
    assert not verify_signature(
        secret, call["body"], call["headers"]["X-Webhook-Signature"]
    )


def test_rotation_returns_a_fresh_strong_secret_once():
    client, _, app = make_client([200])
    created = register(client)

    response = rotate(client, created["id"])
    assert response.status_code == 200
    rotated = response.json()
    assert rotated["id"] == created["id"]
    assert rotated["secret"] != created["secret"]
    assert rotated["secret"].startswith("whsec_")
    # Same strength as a generated registration secret.
    assert len(rotated["secret"]) >= len("whsec_") + 43
    assert app.state.store.get_endpoint(created["id"]).secret == rotated["secret"]

    # Rotating again replaces it again, never repeats the last one.
    again = rotate(client, created["id"]).json()
    assert again["secret"] not in (created["secret"], rotated["secret"])


def test_delivery_after_rotation_signs_with_new_secret_not_old():
    client, sender, _ = make_client([200])
    created = register(client)
    rotated = rotate(client, created["id"]).json()

    response = client.post(
        "/events", json={"type": "order.created", "payload": {"order_id": 42}}
    )
    assert response.status_code == 202
    assert len(sender.calls) == 1
    assert_signed_with(sender.calls[0], rotated["secret"])
    assert_not_signed_with(sender.calls[0], created["secret"])


def test_retry_of_older_delivery_signs_with_current_secret():
    client, sender, app = make_client([500, 200])
    created = register(client)
    published = client.post(
        "/events", json={"type": "order.created", "payload": {"order_id": 1}}
    ).json()
    delivery = published["deliveries"][0]
    assert delivery["status"] == "retrying"
    assert_signed_with(sender.calls[0], created["secret"])

    # Rotate while the retry is waiting. The engine signs at attempt
    # time, so the retry carries the new secret, not the one the first
    # attempt used.
    rotated = rotate(client, created["id"]).json()
    stored = app.state.store.get_delivery(delivery["id"])
    stored.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    result = client.post("/worker/run-due").json()
    assert result["attempted"] == 1
    assert result["deliveries"][0]["status"] == "delivered"
    assert sender.calls[1]["headers"]["X-Webhook-Attempt"] == "2"
    assert_signed_with(sender.calls[1], rotated["secret"])
    assert_not_signed_with(sender.calls[1], created["secret"])


def test_rotation_survives_sqlite_restart(tmp_path):
    db_path = tmp_path / "webhooks.db"
    store = Store(db_path=db_path)
    client = TestClient(create_app(store=store, sender=FakeSender([200])))
    created = register(client)
    rotated = rotate(client, created["id"]).json()
    assert rotated["secret"] != created["secret"]
    store.close()

    # Restart on the same file: the new secret is what loaded, and a
    # delivery from the new process signs with it, not the old one.
    reopened = Store(db_path=db_path)
    assert reopened.get_endpoint(created["id"]).secret == rotated["secret"]
    sender = FakeSender([200])
    client2 = TestClient(create_app(store=reopened, sender=sender))
    response = client2.post(
        "/events", json={"type": "order.created", "payload": {"order_id": 2}}
    )
    assert response.status_code == 202
    assert len(sender.calls) == 1
    assert_signed_with(sender.calls[0], rotated["secret"])
    assert_not_signed_with(sender.calls[0], created["secret"])
    reopened.close()


def test_rotation_requires_api_key_when_configured():
    client, _, app = make_client([200], api_key="test-key")
    headers = {"X-API-Key": "test-key"}
    created = client.post(
        "/endpoints",
        json={"url": "https://example.com/hooks"},
        headers=headers,
    ).json()

    assert rotate(client, created["id"]).status_code == 401
    assert (
        rotate(client, created["id"], headers={"X-API-Key": "wrong"}).status_code
        == 401
    )
    # A refused rotation changes nothing.
    assert app.state.store.get_endpoint(created["id"]).secret == created["secret"]

    response = rotate(client, created["id"], headers=headers)
    assert response.status_code == 200
    assert response.json()["secret"] != created["secret"]


def test_rotation_unknown_endpoint_is_404():
    client, _, _ = make_client([200])
    assert rotate(client, "ep_missing").status_code == 404


def test_list_and_get_never_expose_rotated_secret():
    client, _, _ = make_client([200])
    created = register(client)
    rotated = rotate(client, created["id"]).json()

    listed = client.get("/endpoints")
    assert listed.status_code == 200
    assert "secret" not in listed.json()[0]
    assert created["secret"] not in listed.text
    assert rotated["secret"] not in listed.text

    fetched = client.get(f"/endpoints/{created['id']}")
    assert fetched.status_code == 200
    assert "secret" not in fetched.json()
    assert created["secret"] not in fetched.text
    assert rotated["secret"] not in fetched.text
