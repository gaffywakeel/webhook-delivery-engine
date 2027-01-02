"""GET /endpoints/{id}/stats: delivery counts by status for one
endpoint only, its attempt total, and its last delivered and attempt
times. Protected like every route except /health, never the secret."""

from datetime import datetime, timezone

from fastapi.testclient import TestClient

from app.delivery import SendResult
from app.main import create_app
from app.store import Attempt, Store


class FakeSender:
    """Replies with queued status codes, never touches the network."""

    def __init__(self, statuses):
        self.statuses = list(statuses)

    def __call__(self, url, body, headers):
        status = self.statuses.pop(0) if self.statuses else 200
        return SendResult(status_code=status, body="ok" if status < 300 else "no")


def at(hour):
    return datetime(2027, 1, 2, hour, tzinfo=timezone.utc)


def register(client, url="https://example.com/hooks"):
    response = client.post(
        "/endpoints", json={"url": url, "event_types": ["order.created"]}
    )
    assert response.status_code == 201
    return response.json()


def add_delivery(store, event_id, endpoint_id, status, attempt_hours):
    """A delivery in a given state with attempts at fixed hours, so
    the last delivered and attempt times are exact, not wall clock."""
    delivery = store.create_delivery(event_id, endpoint_id)
    delivery.status = status
    delivery.attempts = [
        Attempt(
            number=number,
            attempted_at=at(hour),
            status_code=200 if status == "delivered" else 500,
            error=None,
            duration_ms=3,
            response_excerpt="ok" if status == "delivered" else "no",
        )
        for number, hour in enumerate(attempt_hours, start=1)
    ]
    if attempt_hours:
        delivery.updated_at = at(attempt_hours[-1])
    store.save_delivery(delivery)
    return delivery


def test_endpoint_stats_empty_endpoint_is_zero_filled_with_null_times():
    client = TestClient(create_app(sender=FakeSender([])))
    endpoint = register(client)
    response = client.get(f"/endpoints/{endpoint['id']}/stats")
    assert response.status_code == 200
    assert response.json() == {
        "endpoint_id": endpoint["id"],
        "deliveries": {
            "total": 0,
            "by_status": {
                "pending": 0,
                "delivered": 0,
                "retrying": 0,
                "dead_letter": 0,
                "cancelled": 0,
            },
        },
        "attempts": {"total": 0},
        "last_delivered_at": None,
        "last_attempt_at": None,
    }


def test_endpoint_stats_pending_only_has_null_times():
    store = Store(db_path="")
    client = TestClient(create_app(store=store, sender=FakeSender([])))
    endpoint = register(client)
    event, _ = store.create_event("order.created", {"order_id": 1})
    store.create_delivery(event.id, endpoint["id"])

    body = client.get(f"/endpoints/{endpoint['id']}/stats").json()
    assert body["deliveries"]["total"] == 1
    assert body["deliveries"]["by_status"]["pending"] == 1
    assert body["attempts"] == {"total": 0}
    assert body["last_delivered_at"] is None
    assert body["last_attempt_at"] is None


def test_endpoint_stats_counts_mixed_statuses_and_last_times():
    store = Store(db_path="")
    client = TestClient(create_app(store=store, sender=FakeSender([])))
    endpoint = register(client)
    event, _ = store.create_event("order.created", {"order_id": 42})

    add_delivery(store, event.id, endpoint["id"], "pending", [])
    # Delivered on its second try, then a later delivery succeeds.
    add_delivery(store, event.id, endpoint["id"], "delivered", [8, 9])
    add_delivery(store, event.id, endpoint["id"], "delivered", [11])
    # The newest attempt of all failed and is waiting to retry, so it
    # sets last_attempt_at but must not move last_delivered_at.
    add_delivery(store, event.id, endpoint["id"], "retrying", [12])
    add_delivery(store, event.id, endpoint["id"], "dead_letter", [6, 7])
    add_delivery(store, event.id, endpoint["id"], "cancelled", [5])

    response = client.get(f"/endpoints/{endpoint['id']}/stats")
    assert response.status_code == 200
    assert response.json() == {
        "endpoint_id": endpoint["id"],
        "deliveries": {
            "total": 6,
            "by_status": {
                "pending": 1,
                "delivered": 2,
                "retrying": 1,
                "dead_letter": 1,
                "cancelled": 1,
            },
        },
        "attempts": {"total": 7},
        "last_delivered_at": at(11).isoformat(),
        "last_attempt_at": at(12).isoformat(),
    }


def test_endpoint_stats_counts_only_that_endpoint():
    store = Store(db_path="")
    client = TestClient(create_app(store=store, sender=FakeSender([])))
    first = register(client)
    second = register(client, url="https://example.com/other")
    event, _ = store.create_event("order.created", {"order_id": 42})

    add_delivery(store, event.id, first["id"], "delivered", [9])
    # Later and busier history on the other endpoint must not leak in.
    add_delivery(store, event.id, second["id"], "delivered", [20])
    add_delivery(store, event.id, second["id"], "dead_letter", [21, 22])
    add_delivery(store, event.id, second["id"], "retrying", [23])

    body = client.get(f"/endpoints/{first['id']}/stats").json()
    assert body["deliveries"] == {
        "total": 1,
        "by_status": {
            "pending": 0,
            "delivered": 1,
            "retrying": 0,
            "dead_letter": 0,
            "cancelled": 0,
        },
    }
    assert body["attempts"] == {"total": 1}
    assert body["last_delivered_at"] == at(9).isoformat()
    assert body["last_attempt_at"] == at(9).isoformat()

    other = client.get(f"/endpoints/{second['id']}/stats").json()
    assert other["deliveries"]["total"] == 3
    assert other["attempts"] == {"total": 4}
    assert other["last_delivered_at"] == at(20).isoformat()
    assert other["last_attempt_at"] == at(23).isoformat()


def test_endpoint_stats_unknown_or_deleted_endpoint_is_404():
    client = TestClient(create_app(sender=FakeSender([])))
    assert client.get("/endpoints/ep_missing/stats").status_code == 404

    endpoint = register(client)
    assert client.delete(f"/endpoints/{endpoint['id']}").status_code == 204
    assert client.get(f"/endpoints/{endpoint['id']}/stats").status_code == 404


def test_endpoint_stats_requires_api_key_when_configured():
    client = TestClient(create_app(sender=FakeSender([]), api_key="test-key"))
    endpoint = client.post(
        "/endpoints",
        json={"url": "https://example.com/hooks", "event_types": []},
        headers={"X-API-Key": "test-key"},
    ).json()
    path = f"/endpoints/{endpoint['id']}/stats"
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"X-API-Key": "wrong"}).status_code == 401
    # Auth runs first, so an unknown id without a key is still a 401.
    assert client.get("/endpoints/ep_missing/stats").status_code == 401
    ok = client.get(path, headers={"X-API-Key": "test-key"})
    assert ok.status_code == 200
    assert ok.json()["endpoint_id"] == endpoint["id"]


def test_endpoint_stats_never_shows_the_secret():
    store = Store(db_path="")
    client = TestClient(create_app(store=store, sender=FakeSender([200])))
    endpoint = register(client)
    client.post("/events", json={"type": "order.created", "payload": {"order_id": 42}})

    response = client.get(f"/endpoints/{endpoint['id']}/stats")
    assert response.status_code == 200
    assert response.json()["deliveries"]["by_status"]["delivered"] == 1
    assert "secret" not in response.json()
    assert endpoint["secret"] not in response.text
    assert "whsec_" not in response.text


def test_endpoint_stats_survive_a_sqlite_restart(tmp_path):
    db_path = tmp_path / "webhooks.db"
    store = Store(db_path=db_path)
    endpoint = store.create_endpoint("https://example.com/hooks", ["order.created"])
    other = store.create_endpoint("https://example.com/other", [])
    event, _ = store.create_event("order.created", {"order_id": 1})
    add_delivery(store, event.id, endpoint.id, "delivered", [8, 9])
    add_delivery(store, event.id, endpoint.id, "retrying", [10])
    add_delivery(store, event.id, endpoint.id, "cancelled", [])
    add_delivery(store, event.id, other.id, "delivered", [20])
    secret = endpoint.secret
    store.close()

    reopened = Store(db_path=db_path)
    client = TestClient(create_app(store=reopened, sender=FakeSender([])))
    response = client.get(f"/endpoints/{endpoint.id}/stats")
    assert response.status_code == 200
    assert response.json() == {
        "endpoint_id": endpoint.id,
        "deliveries": {
            "total": 3,
            "by_status": {
                "pending": 0,
                "delivered": 1,
                "retrying": 1,
                "dead_letter": 0,
                "cancelled": 1,
            },
        },
        "attempts": {"total": 3},
        "last_delivered_at": at(9).isoformat(),
        "last_attempt_at": at(10).isoformat(),
    }
    assert secret not in response.text
    reopened.close()
