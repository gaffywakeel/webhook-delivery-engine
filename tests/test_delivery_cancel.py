"""Cancelling a delivery: pending and retrying deliveries stop for
good, finished ones cannot be cancelled, and the worker never sends
a cancelled delivery again."""

from datetime import timedelta

from fastapi.testclient import TestClient

from app.delivery import SendResult
from app.main import create_app
from app.store import Store, utcnow


class FakeSender:
    """Records every call, replies with queued status codes."""

    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.calls = []

    def __call__(self, url, body, headers):
        self.calls.append({"url": url, "body": body, "headers": headers})
        status = self.statuses.pop(0) if self.statuses else 200
        return SendResult(status_code=status, body="ok" if status < 300 else "no")


def make_client(statuses, **kwargs):
    sender = FakeSender(statuses)
    app = create_app(sender=sender, **kwargs)
    return TestClient(app), sender, app


def register(client, url="https://example.com/hooks"):
    response = client.post("/endpoints", json={"url": url, "event_types": []})
    assert response.status_code == 201
    return response.json()


def publish(client):
    response = client.post(
        "/events", json={"type": "order.created", "payload": {"order_id": 42}}
    )
    assert response.status_code == 202
    return response.json()["deliveries"][0]


def test_cancel_retrying_delivery_stops_the_worker():
    client, sender, app = make_client([500])
    endpoint = register(client)
    delivery = publish(client)
    assert delivery["status"] == "retrying"
    assert delivery["next_attempt_at"] is not None

    response = client.post(f"/deliveries/{delivery['id']}/cancel")
    assert response.status_code == 200
    cancelled = response.json()
    assert cancelled["status"] == "cancelled"
    assert cancelled["next_attempt_at"] is None
    # The attempt that already happened stays in the log.
    assert cancelled["attempt_count"] == 1
    assert cancelled["attempts"][0]["status_code"] == 500
    assert endpoint["secret"] not in response.text
    assert "secret" not in response.text

    # Even with a due time forced back on, the worker sends nothing.
    stored = app.state.store.get_delivery(delivery["id"])
    stored.next_attempt_at = utcnow() - timedelta(seconds=1)
    result = client.post("/worker/run-due").json()
    assert result["attempted"] == 0
    assert len(sender.calls) == 1

    fetched = client.get(f"/deliveries/{delivery['id']}").json()
    assert fetched["status"] == "cancelled"
    listed = client.get("/deliveries", params={"status": "cancelled"}).json()
    assert [d["id"] for d in listed] == [delivery["id"]]
    stats = client.get("/stats").json()
    assert stats["deliveries"]["by_status"]["cancelled"] == 1
    assert stats["deliveries"]["by_status"]["retrying"] == 0


def test_cancel_pending_delivery_never_sends():
    store = Store(db_path="")
    client, sender, _ = make_client([200], store=store)
    endpoint = register(client)
    event, _ = store.create_event("order.created", {"order_id": 1})
    delivery = store.create_delivery(event.id, endpoint["id"])
    assert delivery.status == "pending"

    response = client.post(f"/deliveries/{delivery.id}/cancel")
    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"
    assert response.json()["attempt_count"] == 0
    assert sender.calls == []


def test_cancel_unknown_delivery_is_404():
    client, sender, _ = make_client([200])
    register(client)
    assert client.post("/deliveries/dlv_missing/cancel").status_code == 404
    assert sender.calls == []


def test_cancel_delivered_delivery_is_409():
    client, sender, _ = make_client([200])
    register(client)
    delivery = publish(client)
    assert delivery["status"] == "delivered"
    response = client.post(f"/deliveries/{delivery['id']}/cancel")
    assert response.status_code == 409
    assert client.get(f"/deliveries/{delivery['id']}").json()["status"] == "delivered"
    assert len(sender.calls) == 1


def test_cancel_dead_letter_is_409():
    client, _, _ = make_client([500], max_attempts=1)
    register(client)
    delivery = publish(client)
    assert delivery["status"] == "dead_letter"
    assert client.post(f"/deliveries/{delivery['id']}/cancel").status_code == 409
    assert client.get(f"/deliveries/{delivery['id']}").json()["status"] == "dead_letter"


def test_cancel_twice_is_409():
    client, _, _ = make_client([500])
    register(client)
    delivery = publish(client)
    assert client.post(f"/deliveries/{delivery['id']}/cancel").status_code == 200
    assert client.post(f"/deliveries/{delivery['id']}/cancel").status_code == 409
    assert client.get(f"/deliveries/{delivery['id']}").json()["status"] == "cancelled"


def test_cancel_requires_api_key_when_configured():
    client, _, _ = make_client([500], api_key="test-key")
    headers = {"X-API-Key": "test-key"}
    client.post(
        "/endpoints",
        json={"url": "https://example.com/hooks", "event_types": []},
        headers=headers,
    )
    delivery = client.post(
        "/events",
        json={"type": "order.created", "payload": {}},
        headers=headers,
    ).json()["deliveries"][0]
    assert delivery["status"] == "retrying"
    assert client.post(f"/deliveries/{delivery['id']}/cancel").status_code == 401
    wrong = client.post(
        f"/deliveries/{delivery['id']}/cancel", headers={"X-API-Key": "wrong"}
    )
    assert wrong.status_code == 401
    # The failed calls changed nothing.
    still = client.get(f"/deliveries/{delivery['id']}", headers=headers).json()
    assert still["status"] == "retrying"
    ok = client.post(f"/deliveries/{delivery['id']}/cancel", headers=headers)
    assert ok.status_code == 200
    assert ok.json()["status"] == "cancelled"


def test_cancel_survives_a_sqlite_restart(tmp_path):
    db_path = tmp_path / "webhooks.db"
    store = Store(db_path=db_path)
    client, _, _ = make_client([500], store=store)
    register(client)
    delivery = publish(client)
    assert client.post(f"/deliveries/{delivery['id']}/cancel").status_code == 200
    store.close()

    reopened = Store(db_path=db_path)
    client, sender, _ = make_client([200], store=reopened)
    fetched = client.get(f"/deliveries/{delivery['id']}").json()
    assert fetched["status"] == "cancelled"
    assert fetched["next_attempt_at"] is None
    assert fetched["attempt_count"] == 1
    assert client.post("/worker/run-due").json()["attempted"] == 0
    assert sender.calls == []
    reopened.close()


def test_cancel_during_an_attempt_keeps_the_cancel():
    # The receiver is slow and someone cancels while the attempt is
    # in flight. The attempt is logged, but no retry is scheduled.
    holder = {}

    def cancelling_sender(url, body, headers):
        delivery_id = headers["X-Webhook-Id"]
        holder["app"].state.engine.cancel(delivery_id)
        return SendResult(status_code=500, body="no")

    app = create_app(sender=cancelling_sender)
    holder["app"] = app
    client = TestClient(app)
    register(client)
    delivery = publish(client)
    assert delivery["status"] == "cancelled"
    assert delivery["next_attempt_at"] is None
    assert delivery["attempt_count"] == 1
    assert delivery["attempts"][0]["status_code"] == 500
    assert client.post("/worker/run-due").json()["attempted"] == 0


def test_replay_of_a_cancelled_delivery_sends_a_fresh_one():
    client, sender, _ = make_client([500, 200])
    register(client)
    delivery = publish(client)
    client.post(f"/deliveries/{delivery['id']}/cancel")

    response = client.post(f"/deliveries/{delivery['id']}/replay")
    assert response.status_code == 202
    fresh = response.json()
    assert fresh["id"] != delivery["id"]
    assert fresh["replay_of"] == delivery["id"]
    assert fresh["status"] == "delivered"
    assert len(sender.calls) == 2
    # The cancelled original is untouched.
    original = client.get(f"/deliveries/{delivery['id']}").json()
    assert original["status"] == "cancelled"
    assert original["attempt_count"] == 1
