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


def publish(client, event_type="order.created"):
    data = client.post(
        "/events", json={"type": event_type, "payload": {"order_id": 1}}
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


def test_endpoints_list_is_empty_before_any_registration():
    client = make_client([])

    response = client.get("/endpoints")
    assert ids(response) == []
    assert response.headers["x-total-count"] == "0"
    assert response.headers["x-limit"] == "50"
    assert response.headers["x-offset"] == "0"


def test_endpoints_default_page_is_first_50():
    client = make_client([])
    expected = [
        register(client, url=f"https://example.com/hooks-{index}")["id"]
        for index in range(55)
    ]

    response = client.get("/endpoints")
    assert ids(response) == expected[:50]
    assert response.headers["x-total-count"] == "55"
    assert response.headers["x-limit"] == "50"
    assert response.headers["x-offset"] == "0"


def test_endpoints_limit_offset_pages_have_no_overlap_or_gap():
    client = make_client([])
    expected = [
        register(client, url=f"https://example.com/hooks-{index}")["id"]
        for index in range(7)
    ]

    responses = [
        client.get("/endpoints", params={"limit": 3, "offset": offset})
        for offset in (0, 3, 6)
    ]
    pages = [ids(response) for response in responses]
    assert [len(page) for page in pages] == [3, 3, 1]
    assert [endpoint_id for page in pages for endpoint_id in page] == expected
    assert responses[0].headers["x-total-count"] == "7"
    assert responses[0].headers["x-limit"] == "3"
    assert responses[0].headers["x-offset"] == "0"

    # Bare list of public endpoints, secrets never shown.
    assert all(
        set(endpoint) == {"id", "url", "event_types", "active", "created_at"}
        for response in responses
        for endpoint in response.json()
    )

    # Past the end is an empty page, not an error.
    response = client.get("/endpoints", params={"limit": 3, "offset": 7})
    assert ids(response) == []
    assert response.headers["x-total-count"] == "7"


def test_endpoints_active_filter_with_pagination():
    client = make_client([])
    registered = [
        register(client, url=f"https://example.com/hooks-{index}")["id"]
        for index in range(6)
    ]
    # Disable every second endpoint: active, inactive, active...
    for endpoint_id in registered[1::2]:
        response = client.patch(f"/endpoints/{endpoint_id}", json={"active": False})
        assert response.status_code == 200
    active = registered[::2]
    inactive = registered[1::2]

    first = client.get(
        "/endpoints", params={"active": "true", "limit": 2, "offset": 0}
    )
    assert ids(first) == active[:2]
    assert first.headers["x-total-count"] == "3"
    assert all(endpoint["active"] is True for endpoint in first.json())

    second = client.get(
        "/endpoints", params={"active": "true", "limit": 2, "offset": 2}
    )
    assert ids(second) == active[2:]

    response = client.get("/endpoints", params={"active": "false"})
    assert ids(response) == inactive
    assert response.headers["x-total-count"] == "3"
    assert all(endpoint["active"] is False for endpoint in response.json())
    assert all("secret" not in endpoint for endpoint in response.json())


def test_endpoints_invalid_active_filter_is_rejected():
    client = make_client([])
    assert client.get("/endpoints", params={"active": "maybe"}).status_code == 422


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


def test_events_list_is_empty_before_any_publish():
    client = make_client([])

    response = client.get("/events")
    assert ids(response) == []
    assert response.headers["x-total-count"] == "0"
    assert response.headers["x-limit"] == "50"
    assert response.headers["x-offset"] == "0"


def test_events_limit_offset_pages_have_no_overlap_or_gap():
    client = make_client([200] * 7)
    register(client)
    expected = [publish(client)["event"]["id"] for _ in range(7)]

    responses = [
        client.get("/events", params={"limit": 3, "offset": offset})
        for offset in (0, 3, 6)
    ]
    pages = [ids(response) for response in responses]
    assert [len(page) for page in pages] == [3, 3, 1]
    assert [event_id for page in pages for event_id in page] == expected
    assert responses[0].headers["x-total-count"] == "7"
    assert responses[0].headers["x-limit"] == "3"
    assert responses[0].headers["x-offset"] == "0"

    # Same shape as the event in publish and get one responses,
    # with no secret or idempotency key.
    assert set(responses[0].json()[0]) == {"id", "type", "payload", "created_at"}

    # Past the end is an empty page, not an error.
    response = client.get("/events", params={"limit": 3, "offset": 7})
    assert ids(response) == []
    assert response.headers["x-total-count"] == "7"


def test_events_type_filter_with_pagination():
    client = make_client([200] * 6)
    register(client)
    published = [
        publish(client, event_type)["event"]["id"]
        for event_type in ["order.created", "user.deleted"] * 3
    ]
    created = published[::2]

    first = client.get(
        "/events", params={"type": "order.created", "limit": 2, "offset": 0}
    )
    assert ids(first) == created[:2]
    assert first.headers["x-total-count"] == "3"
    assert all(event["type"] == "order.created" for event in first.json())

    second = client.get(
        "/events", params={"type": "order.created", "limit": 2, "offset": 2}
    )
    assert ids(second) == created[2:]

    # The filter is exact, not a prefix match.
    response = client.get("/events", params={"type": "order"})
    assert ids(response) == []
    assert response.headers["x-total-count"] == "0"


def test_events_list_requires_api_key_when_configured():
    client = make_client([], api_key="test-key")

    assert client.get("/events").status_code == 401
    assert client.get("/events", headers={"X-API-Key": "wrong"}).status_code == 401
    response = client.get("/events", headers={"X-API-Key": "test-key"})
    assert ids(response) == []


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
@pytest.mark.parametrize(
    "path", ["/endpoints", "/events", "/deliveries", "/dead-letters"]
)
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


def register_two(client):
    first = register(client, url="https://example.com/hooks-a")
    second = register(client, url="https://example.com/hooks-b")
    return first, second


def test_deliveries_endpoint_id_filter_alone():
    client = make_client([200] * 6)
    first, second = register_two(client)
    published = [publish(client) for _ in range(3)]
    expected_first = [data["deliveries"][0]["id"] for data in published]
    expected_second = [data["deliveries"][1]["id"] for data in published]

    response = client.get("/deliveries", params={"endpoint_id": first["id"]})
    assert ids(response) == expected_first
    assert response.headers["x-total-count"] == "3"
    assert all(d["endpoint_id"] == first["id"] for d in response.json())
    # Bare list, and the endpoint secret is never in it.
    assert isinstance(response.json(), list)
    assert first["secret"] not in response.text
    assert all("secret" not in d for d in response.json())

    response = client.get("/deliveries", params={"endpoint_id": second["id"]})
    assert ids(response) == expected_second
    assert response.headers["x-total-count"] == "3"

    # No filter still returns everything, as before.
    assert client.get("/deliveries").headers["x-total-count"] == "6"


def test_deliveries_endpoint_id_filter_intersects_status_and_event():
    # Event one: first endpoint delivered, second retrying.
    # Event two: first endpoint retrying, second delivered.
    client = make_client([200, 500, 500, 200])
    first, second = register_two(client)
    event_one = publish(client)
    event_two = publish(client)
    first_one, second_one = [d["id"] for d in event_one["deliveries"]]
    first_two, second_two = [d["id"] for d in event_two["deliveries"]]

    response = client.get(
        "/deliveries",
        params={"endpoint_id": first["id"], "status": "delivered"},
    )
    assert ids(response) == [first_one]
    assert response.headers["x-total-count"] == "1"

    response = client.get(
        "/deliveries",
        params={"endpoint_id": second["id"], "status": "delivered"},
    )
    assert ids(response) == [second_two]

    response = client.get(
        "/deliveries",
        params={
            "endpoint_id": first["id"],
            "event_id": event_two["event"]["id"],
        },
    )
    assert ids(response) == [first_two]
    assert response.headers["x-total-count"] == "1"

    # All three filters together: only the row matching every one.
    response = client.get(
        "/deliveries",
        params={
            "endpoint_id": first["id"],
            "event_id": event_two["event"]["id"],
            "status": "retrying",
        },
    )
    assert ids(response) == [first_two]

    response = client.get(
        "/deliveries",
        params={
            "endpoint_id": first["id"],
            "event_id": event_two["event"]["id"],
            "status": "delivered",
        },
    )
    assert ids(response) == []
    assert response.headers["x-total-count"] == "0"
    only_first = client.get("/deliveries", params={"endpoint_id": first["id"]})
    assert second_one not in ids(only_first)


def test_deliveries_endpoint_id_filter_applies_before_pagination():
    client = make_client([200] * 6)
    first, second = register_two(client)
    published = [publish(client) for _ in range(3)]
    expected = [data["deliveries"][1]["id"] for data in published]

    first_page = client.get(
        "/deliveries",
        params={"endpoint_id": second["id"], "limit": 2, "offset": 0},
    )
    assert ids(first_page) == expected[:2]
    # Total counts only the filtered rows, not all six deliveries.
    assert first_page.headers["x-total-count"] == "3"
    assert first_page.headers["x-limit"] == "2"
    assert first_page.headers["x-offset"] == "0"

    second_page = client.get(
        "/deliveries",
        params={"endpoint_id": second["id"], "limit": 2, "offset": 2},
    )
    assert ids(second_page) == expected[2:]
    assert second_page.headers["x-total-count"] == "3"
    assert first["id"] != second["id"]


def test_deliveries_unknown_endpoint_id_is_empty_page_not_404():
    client = make_client([200] * 2)
    register_two(client)
    publish(client)

    response = client.get("/deliveries", params={"endpoint_id": "ep_nope"})
    assert response.status_code == 200
    assert response.json() == []
    assert response.headers["x-total-count"] == "0"
    assert response.headers["x-limit"] == "50"
    assert response.headers["x-offset"] == "0"

    response = client.get("/dead-letters", params={"endpoint_id": "ep_nope"})
    assert response.status_code == 200
    assert response.json() == []
    assert response.headers["x-total-count"] == "0"


def test_dead_letters_endpoint_id_filter_with_pagination():
    # One attempt each. Event one: first dead letters, second
    # delivered. Event two: both dead letter.
    client = make_client([500, 200, 500, 500], max_attempts=1)
    first, second = register_two(client)
    event_one = publish(client)
    event_two = publish(client)
    first_dead = [event_one["deliveries"][0]["id"], event_two["deliveries"][0]["id"]]
    second_dead = [event_two["deliveries"][1]["id"]]

    first_page = client.get(
        "/dead-letters",
        params={"endpoint_id": first["id"], "limit": 1, "offset": 0},
    )
    assert ids(first_page) == first_dead[:1]
    assert first_page.headers["x-total-count"] == "2"
    assert all(d["status"] == "dead_letter" for d in first_page.json())
    assert all(d["endpoint_id"] == first["id"] for d in first_page.json())
    assert first["secret"] not in first_page.text

    second_page = client.get(
        "/dead-letters",
        params={"endpoint_id": first["id"], "limit": 1, "offset": 1},
    )
    assert ids(second_page) == first_dead[1:]

    response = client.get("/dead-letters", params={"endpoint_id": second["id"]})
    assert ids(response) == second_dead
    assert response.headers["x-total-count"] == "1"

    # No filter still returns every dead letter, as before.
    assert client.get("/dead-letters").headers["x-total-count"] == "3"


def test_deliveries_endpoint_id_filter_still_requires_api_key():
    client = make_client([200, 200], api_key="test-key")
    headers = {"X-API-Key": "test-key"}
    endpoint = client.post(
        "/endpoints",
        json={"url": "https://example.com/hooks"},
        headers=headers,
    ).json()
    client.post(
        "/events",
        json={"type": "order.created", "payload": {"order_id": 1}},
        headers=headers,
    )

    params = {"endpoint_id": endpoint["id"]}
    assert client.get("/deliveries", params=params).status_code == 401
    assert client.get("/dead-letters", params=params).status_code == 401
    response = client.get("/deliveries", params=params, headers=headers)
    assert len(ids(response)) == 1
    assert endpoint["secret"] not in response.text
