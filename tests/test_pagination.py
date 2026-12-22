import pytest
from fastapi.testclient import TestClient

from app.delivery import SendResult
from app.main import create_app


class FakeSender:
    def __init__(self, statuses):
        self.statuses = list(statuses)

    def __call__(self, url, body, headers):
        status = self.statuses.pop(0) if self.statuses else 200
        return SendResult(status_code=status, body="ok" if status < 300 else "err")


def make_client(statuses, **kwargs):
    app = create_app(sender=FakeSender(statuses), **kwargs)
    return TestClient(app)


def register(client, url="https://example.com/hooks"):
    response = client.post("/endpoints", json={"url": url})
    assert response.status_code == 201
    return response.json()


def publish(client):
    data = client.post(
        "/events", json={"type": "order.created", "payload": {"order_id": 1}}
    ).json()
    return data


def publish_many(client, count):
    """Publish count events to the one registered endpoint.

    Returns the delivery ids in publish order, which is the order
    the log lists them in (oldest first).
    """
    return [publish(client)["deliveries"][0]["id"] for _ in range(count)]


def ids(response):
    assert response.status_code == 200
    return [d["id"] for d in response.json()]


def test_deliveries_default_page_is_first_50():
    client = make_client([200] * 55)
    register(client)
    expected = publish_many(client, 55)

    response = client.get("/deliveries")
    assert ids(response) == expected[:50]
    assert response.headers["x-total-count"] == "55"
    assert response.headers["x-limit"] == "50"
    assert response.headers["x-offset"] == "0"


def test_deliveries_limit_offset_pages_have_no_overlap_or_gap():
    client = make_client([200] * 7)
    register(client)
    expected = publish_many(client, 7)

    pages = [
        ids(client.get("/deliveries", params={"limit": 3, "offset": offset}))
        for offset in (0, 3, 6)
    ]
    assert [len(page) for page in pages] == [3, 3, 1]
    assert [delivery_id for page in pages for delivery_id in page] == expected

    # Past the end is an empty page, not an error.
    response = client.get("/deliveries", params={"limit": 3, "offset": 7})
    assert ids(response) == []
    assert response.headers["x-total-count"] == "7"


def test_deliveries_status_filter_with_pagination():
    # Alternating success and failure: delivered, retrying, delivered...
    client = make_client([200, 500] * 3)
    register(client)
    published = publish_many(client, 6)
    delivered = published[::2]

    first = client.get(
        "/deliveries", params={"status": "delivered", "limit": 2, "offset": 0}
    )
    assert ids(first) == delivered[:2]
    assert first.headers["x-total-count"] == "3"

    second = client.get(
        "/deliveries", params={"status": "delivered", "limit": 2, "offset": 2}
    )
    assert ids(second) == delivered[2:]


def test_deliveries_event_id_filter_with_pagination():
    client = make_client([200] * 3)
    for index in range(3):
        register(client, url=f"https://example.com/hooks-{index}")
    data = publish(client)
    expected = [d["id"] for d in data["deliveries"]]
    assert len(expected) == 3

    first = client.get(
        "/deliveries",
        params={"event_id": data["event"]["id"], "limit": 2, "offset": 0},
    )
    assert ids(first) == expected[:2]
    assert first.headers["x-total-count"] == "3"

    second = client.get(
        "/deliveries",
        params={"event_id": data["event"]["id"], "limit": 2, "offset": 2},
    )
    assert ids(second) == expected[2:]


@pytest.mark.parametrize(
    "params",
    [
        {"limit": 0},
        {"limit": 201},
        {"limit": -1},
        {"offset": -1},
        {"limit": "abc"},
        {"offset": "xyz"},
    ],
)
@pytest.mark.parametrize("path", ["/deliveries", "/dead-letters"])
def test_invalid_pagination_params_are_rejected(path, params):
    client = make_client([200])
    assert client.get(path, params=params).status_code == 422


def test_dead_letters_pagination():
    # One attempt each, all fail, so all three dead letter at once.
    client = make_client([500] * 3, max_attempts=1)
    register(client)
    expected = publish_many(client, 3)

    first = client.get("/dead-letters", params={"limit": 2, "offset": 0})
    assert ids(first) == expected[:2]
    assert first.headers["x-total-count"] == "3"
    assert all(d["status"] == "dead_letter" for d in first.json())

    second = client.get("/dead-letters", params={"limit": 2, "offset": 2})
    assert ids(second) == expected[2:]

    # No params still returns the bare list existing clients expect.
    assert ids(client.get("/dead-letters")) == expected
