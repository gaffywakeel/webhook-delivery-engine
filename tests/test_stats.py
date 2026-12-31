"""GET /stats: summary counts for endpoints, events, deliveries by
status, and attempts. Protected like every route except /health."""

from fastapi.testclient import TestClient

from app.delivery import SendResult
from app.main import create_app
from app.store import Attempt, Store, utcnow


class FakeSender:
    """Replies with queued status codes, never touches the network."""

    def __init__(self, statuses):
        self.statuses = list(statuses)

    def __call__(self, url, body, headers):
        status = self.statuses.pop(0) if self.statuses else 200
        return SendResult(status_code=status, body="ok" if status < 300 else "no")


def make_client(statuses, **kwargs):
    return TestClient(create_app(sender=FakeSender(statuses), **kwargs))


def register(client, event_types, url="https://example.com/hooks"):
    response = client.post(
        "/endpoints", json={"url": url, "event_types": event_types}
    )
    assert response.status_code == 201
    return response.json()


def test_stats_empty_store_is_all_zeros():
    client = make_client([])
    response = client.get("/stats")
    assert response.status_code == 200
    assert response.json() == {
        "endpoints": {"total": 0, "active": 0, "inactive": 0},
        "events": {"total": 0},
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
    }


def test_stats_counts_a_mixed_store():
    store = Store(db_path="")
    client = TestClient(create_app(store=store, sender=FakeSender([200, 500])))
    first = register(client, ["order.created"])
    register(client, ["order.created"], url="https://example.com/other")
    disabled = register(client, ["payment.failed"], url="https://example.com/pay")
    client.patch(f"/endpoints/{disabled['id']}", json={"active": False})

    # One delivered and one retrying delivery, one attempt each.
    published = client.post(
        "/events", json={"type": "order.created", "payload": {"order_id": 42}}
    ).json()
    assert [d["status"] for d in published["deliveries"]] == ["delivered", "retrying"]
    event_id = published["event"]["id"]

    # Publishing attempts right away, so a pending delivery and a dead
    # letter with two logged attempts are set up in the store directly.
    store.create_delivery(event_id, first["id"])
    dead = store.create_delivery(event_id, first["id"])
    dead.status = "dead_letter"
    dead.attempts = [
        Attempt(
            number=number,
            attempted_at=utcnow(),
            status_code=500,
            error=None,
            duration_ms=3,
            response_excerpt="no",
        )
        for number in (1, 2)
    ]
    store.save_delivery(dead)

    response = client.get("/stats")
    assert response.status_code == 200
    assert response.json() == {
        "endpoints": {"total": 3, "active": 2, "inactive": 1},
        "events": {"total": 1},
        "deliveries": {
            "total": 4,
            "by_status": {
                "pending": 1,
                "delivered": 1,
                "retrying": 1,
                "dead_letter": 1,
                "cancelled": 0,
            },
        },
        "attempts": {"total": 4},
    }
    # Counts only: no endpoint secret leaks into the summary.
    assert first["secret"] not in response.text
    assert "whsec_" not in response.text


def test_stats_requires_api_key_when_configured():
    client = make_client([], api_key="test-key")
    assert client.get("/stats").status_code == 401
    assert client.get("/stats", headers={"X-API-Key": "wrong"}).status_code == 401
    ok = client.get("/stats", headers={"X-API-Key": "test-key"})
    assert ok.status_code == 200
    assert ok.json()["endpoints"]["total"] == 0


def test_stats_counts_survive_a_sqlite_restart(tmp_path):
    db_path = tmp_path / "webhooks.db"
    store = Store(db_path=db_path)
    endpoint = store.create_endpoint("https://example.com/hooks", ["order.created"])
    other = store.create_endpoint("https://example.com/pay", [])
    other.active = False
    store.save_endpoint(other)
    event, _ = store.create_event("order.created", {"order_id": 1})
    delivery = store.create_delivery(event.id, endpoint.id)
    delivery.status = "delivered"
    delivery.attempts = [
        Attempt(
            number=1,
            attempted_at=utcnow(),
            status_code=200,
            error=None,
            duration_ms=2,
            response_excerpt="ok",
        )
    ]
    store.save_delivery(delivery)
    store.close()

    reopened = Store(db_path=db_path)
    client = TestClient(create_app(store=reopened, sender=FakeSender([])))
    assert client.get("/stats").json() == {
        "endpoints": {"total": 2, "active": 1, "inactive": 1},
        "events": {"total": 1},
        "deliveries": {
            "total": 1,
            "by_status": {
                "pending": 0,
                "delivered": 1,
                "retrying": 0,
                "dead_letter": 0,
                "cancelled": 0,
            },
        },
        "attempts": {"total": 1},
    }
    reopened.close()
