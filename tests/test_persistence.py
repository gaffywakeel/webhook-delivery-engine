"""SQLite persistence: data survives a restart when WEBHOOK_DB_PATH
is set, and the in memory default is unchanged when it is not."""

from fastapi.testclient import TestClient

from app.delivery import DeliveryEngine, SendResult
from app.main import create_app
from app.store import Store


class FakeSender:
    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.calls = []

    def __call__(self, url, body, headers):
        self.calls.append(headers)
        status = self.statuses.pop(0) if self.statuses else 200
        if status is None:
            return SendResult(status_code=None, error="connection refused")
        return SendResult(status_code=status, body="ok" if status < 300 else "no")


def test_sqlite_store_survives_restart(tmp_path):
    db_path = tmp_path / "webhooks.db"
    store = Store(db_path=db_path)
    sender = FakeSender([500, 500, 200, None])
    engine = DeliveryEngine(store, sender=sender, max_attempts=2)

    endpoint = store.create_endpoint(
        "https://example.com/hooks",
        ["order.created"],
        secret="whsec_testsecret123456",
    )
    other = store.create_endpoint("https://example.com/pay", ["payment.failed"])
    gone = store.create_endpoint("https://example.com/gone", [])
    assert store.delete_endpoint(gone.id) is True

    # Disabled through save_endpoint, the way PATCH does it.
    other.active = False
    store.save_endpoint(other)

    event, deliveries, created = engine.publish(
        "order.created", {"order_id": 42}, idempotency_key="order-42-created"
    )
    assert created is True
    delivery = deliveries[0]
    assert delivery.status == "retrying"
    assert delivery.next_attempt_at is not None

    # Second failure exhausts max_attempts=2 and dead letters it.
    engine.run_due(now=delivery.next_attempt_at)
    assert delivery.status == "dead_letter"
    assert delivery.next_attempt_at is None

    replay = engine.replay(delivery.id)
    assert replay.status == "delivered"
    assert replay.replay_of == delivery.id

    # A separate delivery left mid retry, with a network error logged.
    store.create_endpoint("https://example.com/all", ["payment.failed"])
    _, retrying, _ = engine.publish("payment.failed", {"id": 7})
    retrying = retrying[0]
    assert retrying.status == "retrying"
    assert retrying.attempts[0].error == "connection refused"
    next_attempt_at = retrying.next_attempt_at
    store.close()

    # Restart: a fresh store on the same file sees everything.
    reopened = Store(db_path=db_path)
    loaded = reopened.get_endpoint(endpoint.id)
    assert loaded.url == "https://example.com/hooks"
    assert loaded.secret == "whsec_testsecret123456"
    assert loaded.event_types == ["order.created"]
    assert loaded.active is True
    assert reopened.get_endpoint(other.id).active is False
    assert reopened.get_endpoint(gone.id) is None

    loaded_event = reopened.get_event(event.id)
    assert loaded_event.type == "order.created"
    assert loaded_event.payload == {"order_id": 42}
    assert loaded_event.idempotency_key == "order-42-created"

    dead = reopened.get_delivery(delivery.id)
    assert dead.status == "dead_letter"
    assert dead.next_attempt_at is None
    assert [a.number for a in dead.attempts] == [1, 2]
    assert [a.status_code for a in dead.attempts] == [500, 500]
    assert dead.attempts[0].response_excerpt == "no"

    loaded_replay = reopened.get_delivery(replay.id)
    assert loaded_replay.status == "delivered"
    assert loaded_replay.replay_of == delivery.id
    assert len(loaded_replay.attempts) == 1

    loaded_retrying = reopened.get_delivery(retrying.id)
    assert loaded_retrying.status == "retrying"
    assert loaded_retrying.next_attempt_at == next_attempt_at
    assert loaded_retrying.attempts[0].error == "connection refused"
    assert loaded_retrying.attempts[0].status_code is None
    assert [d.id for d in reopened.due_deliveries(next_attempt_at)] == [retrying.id]
    assert [d.id for d in reopened.list_deliveries(status="dead_letter")] == [
        delivery.id
    ]

    # The idempotency key still blocks a double publish after restart,
    # and the due retry can be finished by the new process.
    sender2 = FakeSender([200])
    engine2 = DeliveryEngine(reopened, sender=sender2, max_attempts=2)
    again, again_deliveries, again_created = engine2.publish(
        "order.created", {"order_id": 42}, idempotency_key="order-42-created"
    )
    assert again_created is False
    assert again.id == event.id
    assert {d.id for d in again_deliveries} == {delivery.id, replay.id}
    assert sender2.calls == []

    engine2.run_due(now=next_attempt_at)
    assert reopened.get_delivery(retrying.id).status == "delivered"
    reopened.close()

    # And that last state change persisted too.
    third = Store(db_path=db_path)
    assert third.get_delivery(retrying.id).status == "delivered"
    assert len(third.get_delivery(retrying.id).attempts) == 2
    third.close()


def test_env_var_enables_persistence_through_the_api(tmp_path, monkeypatch):
    monkeypatch.setenv("WEBHOOK_DB_PATH", str(tmp_path / "api.db"))
    sender = FakeSender([500])
    client = TestClient(create_app(sender=sender))

    created = client.post(
        "/endpoints",
        json={"url": "https://example.com/hooks", "event_types": ["order.created"]},
    ).json()
    published = client.post(
        "/events",
        json={"type": "order.created", "payload": {"order_id": 1}},
        headers={"Idempotency-Key": "order-1-created"},
    ).json()
    assert published["deliveries"][0]["status"] == "retrying"
    patched = client.patch(
        f"/endpoints/{created['id']}", json={"active": False}
    ).json()
    assert patched["active"] is False

    # A new app instance reads the same file, like a process restart.
    sender2 = FakeSender([200])
    client2 = TestClient(create_app(sender=sender2))
    endpoints = client2.get("/endpoints").json()
    assert [e["id"] for e in endpoints] == [created["id"]]
    assert endpoints[0]["active"] is False
    assert "secret" not in endpoints[0]

    deliveries = client2.get("/deliveries").json()
    assert len(deliveries) == 1
    assert deliveries[0]["status"] == "retrying"
    assert deliveries[0]["next_attempt_at"] is not None
    assert deliveries[0]["attempts"][0]["status_code"] == 500

    repeat = client2.post(
        "/events",
        json={"type": "order.created", "payload": {"order_id": 1}},
        headers={"Idempotency-Key": "order-1-created"},
    ).json()
    assert repeat["created"] is False
    assert repeat["event"]["id"] == published["event"]["id"]
    assert sender2.calls == []


def test_in_memory_is_still_the_default(monkeypatch):
    monkeypatch.delenv("WEBHOOK_DB_PATH", raising=False)
    store = Store()
    assert store.db_path is None
    endpoint = store.create_endpoint("https://example.com/hooks", [])
    assert store.get_endpoint(endpoint.id) is not None

    # Nothing is shared with a new store, same as before persistence.
    assert Store().list_endpoints() == []

    # An empty path forces in memory even when the variable is set.
    monkeypatch.setenv("WEBHOOK_DB_PATH", "/tmp/should-not-be-used.db")
    assert Store(db_path="").db_path is None


def test_endpoint_id_filter_survives_sqlite_restart(tmp_path):
    db_path = tmp_path / "filter.db"
    store = Store(db_path=db_path)
    # First endpoint fails once and dead letters, second delivers.
    client = TestClient(
        create_app(store=store, sender=FakeSender([500, 200]), max_attempts=1)
    )
    first = client.post(
        "/endpoints", json={"url": "https://example.com/hooks-a"}
    ).json()
    second = client.post(
        "/endpoints", json={"url": "https://example.com/hooks-b"}
    ).json()
    published = client.post(
        "/events", json={"type": "order.created", "payload": {"order_id": 1}}
    ).json()
    first_delivery, second_delivery = [d["id"] for d in published["deliveries"]]
    store.close()

    # Restart on the same file: the filter reads the loaded rows.
    reopened = Store(db_path=db_path)
    client2 = TestClient(create_app(store=reopened, sender=FakeSender([])))

    response = client2.get("/deliveries", params={"endpoint_id": first["id"]})
    assert [d["id"] for d in response.json()] == [first_delivery]
    assert response.headers["x-total-count"] == "1"
    assert first["secret"] not in response.text

    response = client2.get("/deliveries", params={"endpoint_id": second["id"]})
    assert [d["id"] for d in response.json()] == [second_delivery]

    response = client2.get("/dead-letters", params={"endpoint_id": first["id"]})
    assert [d["id"] for d in response.json()] == [first_delivery]
    assert response.headers["x-total-count"] == "1"

    response = client2.get("/dead-letters", params={"endpoint_id": second["id"]})
    assert response.json() == []
    assert response.headers["x-total-count"] == "0"
    reopened.close()
