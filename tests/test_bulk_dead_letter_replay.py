"""Bulk dead letter replay: POST /dead-letters/replay sends the
oldest dead letters again as fresh linked deliveries, with exactly
the single replay semantics. Originals stay dead_letter untouched,
only dead_letter rows are picked, and an empty set is not an error.
"""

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


def publish(client, order_id=1):
    response = client.post(
        "/events",
        json={"type": "order.created", "payload": {"order_id": order_id}},
    )
    assert response.status_code == 202
    return response.json()["deliveries"]


def make_dead_letters(client, count):
    """Publish count events that fail once and dead letter at once.

    The client must run with max_attempts=1 and a sender queued with
    failures, so every publish lands straight in dead_letter.
    """
    originals = []
    for order_id in range(count):
        deliveries = publish(client, order_id=order_id)
        assert len(deliveries) == 1
        assert deliveries[0]["status"] == "dead_letter"
        originals.append(deliveries[0])
    return originals


def test_bulk_replay_replays_oldest_first_and_links_fresh_deliveries():
    client, sender, _ = make_client([500, 500, 500, 200, 200, 200], max_attempts=1)
    endpoint = register(client)
    originals = make_dead_letters(client, 3)

    response = client.post("/dead-letters/replay")
    assert response.status_code == 202
    data = response.json()
    assert data["replayed"] == 3
    fresh = data["deliveries"]
    # Oldest first, each fresh delivery linked to its original.
    assert [d["replay_of"] for d in fresh] == [d["id"] for d in originals]
    assert all(d["id"] not in {o["id"] for o in originals} for d in fresh)
    assert all(d["status"] == "delivered" for d in fresh)
    assert all(d["attempt_count"] == 1 for d in fresh)
    assert all(d["endpoint_id"] == endpoint["id"] for d in fresh)
    assert endpoint["secret"] not in response.text
    assert "secret" not in response.text

    # Attempted right away, signed like any delivery, attempt reset.
    assert len(sender.calls) == 6
    for call, delivery in zip(sender.calls[3:], fresh):
        assert call["headers"]["X-Webhook-Id"] == delivery["id"]
        assert call["headers"]["X-Webhook-Attempt"] == "1"
        assert "X-Webhook-Signature" in call["headers"]

    # Originals are untouched history.
    for original in originals:
        fetched = client.get(f"/deliveries/{original['id']}").json()
        assert fetched["status"] == "dead_letter"
        assert fetched["attempt_count"] == 1
        assert fetched["replay_of"] is None


def test_bulk_replay_limit_caps_how_many_are_sent():
    client, sender, _ = make_client([500, 500, 500, 200, 200], max_attempts=1)
    register(client)
    originals = make_dead_letters(client, 3)

    data = client.post("/dead-letters/replay", params={"limit": 2}).json()
    assert data["replayed"] == 2
    assert [d["replay_of"] for d in data["deliveries"]] == [
        originals[0]["id"],
        originals[1]["id"],
    ]
    assert len(sender.calls) == 5


def test_bulk_replay_default_limit_is_50():
    client, sender, _ = make_client([500] * 55 + [200] * 50, max_attempts=1)
    register(client)
    originals = make_dead_letters(client, 55)

    data = client.post("/dead-letters/replay").json()
    assert data["replayed"] == 50
    assert [d["replay_of"] for d in data["deliveries"]] == [
        d["id"] for d in originals[:50]
    ]
    assert len(sender.calls) == 105


def test_bulk_replay_rejects_out_of_range_limit():
    client, sender, _ = make_client([500], max_attempts=1)
    register(client)
    make_dead_letters(client, 1)

    for limit in (0, 201, -1):
        response = client.post("/dead-letters/replay", params={"limit": limit})
        assert response.status_code == 422
    # Nothing was replayed by the rejected calls.
    assert len(sender.calls) == 1
    assert len(client.get("/deliveries").json()) == 1


def test_bulk_replay_endpoint_filter_narrows_the_set():
    client, sender, _ = make_client(
        [500, 500, 500, 500, 200, 200], max_attempts=1
    )
    first = register(client, url="https://example.com/hooks-a")
    second = register(client, url="https://example.com/hooks-b")
    # Each publish fans out to both endpoints and both dead letter.
    round_one = publish(client, order_id=1)
    round_two = publish(client, order_id=2)
    first_originals = [round_one[0], round_two[0]]
    assert all(d["endpoint_id"] == first["id"] for d in first_originals)
    assert round_one[1]["endpoint_id"] == second["id"]

    response = client.post(
        "/dead-letters/replay", params={"endpoint_id": first["id"]}
    )
    assert response.status_code == 202
    data = response.json()
    assert data["replayed"] == 2
    assert [d["replay_of"] for d in data["deliveries"]] == [
        d["id"] for d in first_originals
    ]
    assert all(d["endpoint_id"] == first["id"] for d in data["deliveries"])
    assert first["secret"] not in response.text
    assert second["secret"] not in response.text
    # Only the filtered endpoint was sent to again.
    assert [c["url"] for c in sender.calls[4:]] == [first["url"]] * 2

    # An unknown endpoint id matches nothing, like the list filter.
    data = client.post(
        "/dead-letters/replay", params={"endpoint_id": "ep_missing"}
    ).json()
    assert data == {"replayed": 0, "deliveries": []}
    assert len(sender.calls) == 6


def test_bulk_replay_only_sends_dead_letters():
    client, sender, app = make_client(
        [200, 500, 500, 500, 500, 200], max_attempts=2
    )
    endpoint = register(client)
    delivered = publish(client, order_id=1)[0]
    retrying = publish(client, order_id=2)[0]
    cancelled = publish(client, order_id=3)[0]
    assert client.post(f"/deliveries/{cancelled['id']}/cancel").status_code == 200
    dead = publish(client, order_id=4)[0]
    # Force only this one due so it exhausts its attempts.
    stored = app.state.store.get_delivery(dead["id"])
    stored.next_attempt_at = utcnow() - timedelta(seconds=1)
    assert client.post("/worker/run-due").json()["attempted"] == 1
    assert client.get(f"/deliveries/{dead['id']}").json()["status"] == "dead_letter"
    # A pending delivery that was never attempted.
    event, _ = app.state.store.create_event("order.created", {"order_id": 5})
    pending = app.state.store.create_delivery(event.id, endpoint["id"])
    assert pending.status == "pending"
    calls_before = len(sender.calls)

    data = client.post("/dead-letters/replay").json()
    assert data["replayed"] == 1
    assert data["deliveries"][0]["replay_of"] == dead["id"]
    assert data["deliveries"][0]["status"] == "delivered"
    assert len(sender.calls) == calls_before + 1

    # Every other status is exactly as it was.
    assert client.get(f"/deliveries/{delivered['id']}").json()["status"] == "delivered"
    assert client.get(f"/deliveries/{retrying['id']}").json()["status"] == "retrying"
    assert client.get(f"/deliveries/{cancelled['id']}").json()["status"] == "cancelled"
    assert client.get(f"/deliveries/{pending.id}").json()["status"] == "pending"
    assert client.get(f"/deliveries/{dead['id']}").json()["status"] == "dead_letter"


def test_bulk_replay_with_no_dead_letters_is_not_an_error():
    client, sender, _ = make_client([200])
    register(client)
    publish(client)

    response = client.post("/dead-letters/replay")
    assert response.status_code == 202
    assert response.json() == {"replayed": 0, "deliveries": []}
    assert len(sender.calls) == 1


def test_bulk_replay_requires_api_key_when_configured():
    client, sender, _ = make_client([500, 200], max_attempts=1, api_key="test-key")
    headers = {"X-API-Key": "test-key"}
    client.post(
        "/endpoints", json={"url": "https://example.com/hooks"}, headers=headers
    )
    client.post(
        "/events",
        json={"type": "order.created", "payload": {"order_id": 1}},
        headers=headers,
    )
    assert len(sender.calls) == 1

    assert client.post("/dead-letters/replay").status_code == 401
    assert (
        client.post(
            "/dead-letters/replay", headers={"X-API-Key": "wrong"}
        ).status_code
        == 401
    )
    # The rejected calls sent nothing.
    assert len(sender.calls) == 1

    response = client.post("/dead-letters/replay", headers=headers)
    assert response.status_code == 202
    assert response.json()["replayed"] == 1
    assert len(sender.calls) == 2


def test_bulk_replay_of_deleted_endpoint_dead_letters_without_sending():
    # Same as a single replay today: the fresh delivery is created
    # linked to the original, then dead letters at once because
    # there is no endpoint left to send to. Nothing is sent.
    client, sender, _ = make_client([500], max_attempts=1)
    endpoint = register(client)
    original = make_dead_letters(client, 1)[0]
    assert client.delete(f"/endpoints/{endpoint['id']}").status_code == 204

    response = client.post("/dead-letters/replay")
    assert response.status_code == 202
    data = response.json()
    assert data["replayed"] == 1
    fresh = data["deliveries"][0]
    assert fresh["replay_of"] == original["id"]
    assert fresh["status"] == "dead_letter"
    assert fresh["attempt_count"] == 0
    assert fresh["next_attempt_at"] is None
    assert len(sender.calls) == 1
    assert endpoint["secret"] not in response.text

    fetched = client.get(f"/deliveries/{original['id']}").json()
    assert fetched["status"] == "dead_letter"
    assert fetched["attempt_count"] == 1


def test_bulk_replay_of_inactive_endpoint_still_sends():
    # Same as a single replay today: replay is a manual operator
    # action and does not check the active flag, unlike publishing
    # or the endpoint test ping. A disabled endpoint still gets it.
    client, sender, _ = make_client([500, 200], max_attempts=1)
    endpoint = register(client)
    original = make_dead_letters(client, 1)[0]
    patched = client.patch(f"/endpoints/{endpoint['id']}", json={"active": False})
    assert patched.json()["active"] is False

    data = client.post("/dead-letters/replay").json()
    assert data["replayed"] == 1
    fresh = data["deliveries"][0]
    assert fresh["replay_of"] == original["id"]
    assert fresh["status"] == "delivered"
    assert len(sender.calls) == 2
    assert sender.calls[1]["url"] == endpoint["url"]


def test_bulk_replay_fresh_failure_dead_letters_without_looping():
    # The fresh delivery fails straight back into dead letter. The
    # same call must not pick it up again: the set is read once.
    client, sender, _ = make_client([500, 500], max_attempts=1)
    register(client)
    original = make_dead_letters(client, 1)[0]

    data = client.post("/dead-letters/replay").json()
    assert data["replayed"] == 1
    fresh = data["deliveries"][0]
    assert fresh["replay_of"] == original["id"]
    assert fresh["status"] == "dead_letter"
    assert fresh["attempt_count"] == 1
    assert len(sender.calls) == 2
    assert len(client.get("/dead-letters").json()) == 2
    fetched = client.get(f"/deliveries/{original['id']}").json()
    assert fetched["status"] == "dead_letter"
    assert fetched["attempt_count"] == 1


def test_bulk_replay_survives_sqlite_restart(tmp_path):
    db_path = tmp_path / "webhooks.db"
    store = Store(db_path=db_path)
    client, _, _ = make_client(
        [500, 500, 200, 200], store=store, max_attempts=1
    )
    register(client)
    originals = make_dead_letters(client, 2)
    data = client.post("/dead-letters/replay").json()
    assert data["replayed"] == 2
    fresh_ids = [d["id"] for d in data["deliveries"]]
    store.close()

    reopened = Store(db_path=db_path)
    for original, fresh_id in zip(originals, fresh_ids):
        loaded_original = reopened.get_delivery(original["id"])
        assert loaded_original.status == "dead_letter"
        assert loaded_original.replay_of is None
        loaded_fresh = reopened.get_delivery(fresh_id)
        assert loaded_fresh.status == "delivered"
        assert loaded_fresh.replay_of == original["id"]
        assert len(loaded_fresh.attempts) == 1
    reopened.close()
