from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app.delivery import SendResult
from app.main import create_app


class FakeSender:
    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.calls = []

    def __call__(self, url, body, headers):
        self.calls.append(headers)
        status = self.statuses.pop(0) if self.statuses else 200
        return SendResult(status_code=status, body="ok" if status < 300 else "err")


def make_client(statuses, **kwargs):
    sender = FakeSender(statuses)
    app = create_app(sender=sender, **kwargs)
    return TestClient(app), sender, app


def publish_one(client):
    client.post("/endpoints", json={"url": "https://example.com/hooks"})
    data = client.post(
        "/events", json={"type": "order.created", "payload": {"order_id": 1}}
    ).json()
    return data["deliveries"][0]


def run_all_retries(client, app):
    """Force every scheduled retry due and run the worker, repeat."""
    for _ in range(20):
        pending = [
            d for d in app.state.store.list_deliveries() if d.status == "retrying"
        ]
        if not pending:
            return
        for delivery in pending:
            delivery.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        client.post("/worker/run-due")


def test_delivery_dead_letters_after_max_attempts():
    client, sender, app = make_client([500] * 10, max_attempts=3)
    delivery = publish_one(client)
    assert delivery["status"] == "retrying"

    run_all_retries(client, app)

    final = client.get(f"/deliveries/{delivery['id']}").json()
    assert final["status"] == "dead_letter"
    assert final["attempt_count"] == 3
    assert final["next_attempt_at"] is None
    assert len(sender.calls) == 3

    dead = client.get("/dead-letters").json()
    assert [d["id"] for d in dead] == [delivery["id"]]

    # Dead letters do not retry on their own.
    assert client.post("/worker/run-due").json()["attempted"] == 0


def test_replay_dead_letter_creates_fresh_linked_delivery():
    client, sender, app = make_client([500, 500, 200], max_attempts=2)
    delivery = publish_one(client)
    run_all_retries(client, app)
    assert client.get(f"/deliveries/{delivery['id']}").json()["status"] == "dead_letter"

    replay = client.post(f"/deliveries/{delivery['id']}/replay")
    assert replay.status_code == 202
    fresh = replay.json()
    assert fresh["id"] != delivery["id"]
    assert fresh["replay_of"] == delivery["id"]
    assert fresh["status"] == "delivered"
    assert fresh["attempt_count"] == 1

    # Original history is untouched.
    original = client.get(f"/deliveries/{delivery['id']}").json()
    assert original["status"] == "dead_letter"
    assert original["attempt_count"] == 2


def test_replay_delivered_delivery_sends_again():
    client, sender, _ = make_client([200, 200])
    delivery = publish_one(client)
    assert delivery["status"] == "delivered"

    fresh = client.post(f"/deliveries/{delivery['id']}/replay").json()
    assert fresh["status"] == "delivered"
    assert fresh["replay_of"] == delivery["id"]
    assert len(sender.calls) == 2
    # Each replay gets its own delivery id header, attempt resets to 1.
    assert sender.calls[1]["X-Webhook-Id"] == fresh["id"]
    assert sender.calls[1]["X-Webhook-Attempt"] == "1"


def test_replay_that_fails_again_gets_its_own_retry_schedule():
    client, _, app = make_client([500, 500, 200], max_attempts=1)
    delivery = publish_one(client)
    assert delivery["status"] == "dead_letter"

    fresh = client.post(f"/deliveries/{delivery['id']}/replay").json()
    assert fresh["status"] == "dead_letter"
    assert fresh["attempt_count"] == 1
    assert len(client.get("/dead-letters").json()) == 2
