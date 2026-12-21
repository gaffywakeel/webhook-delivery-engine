import socket

import pytest
from fastapi.testclient import TestClient

from app.delivery import DeliveryEngine, _NoRedirectHandler, urllib_sender
from app.main import create_app
from app.ssrf import BlockedUrlError, check_endpoint_url, check_resolved_host
from app.store import Store

PRIVATE_URLS = [
    "http://127.0.0.1/hooks",
    "http://127.1/hooks",
    "http://10.0.0.5/hooks",
    "http://172.16.0.9/hooks",
    "http://192.168.1.10/hooks",
    "http://169.254.169.254/latest/meta-data",
    "http://[::1]/hooks",
    "http://[::ffff:127.0.0.1]/hooks",
    "http://[fe80::1]/hooks",
    "http://0.0.0.0/hooks",
    "http://2130706433/hooks",
    "http://0x7f000001/hooks",
    "http://localhost/hooks",
    "http://api.localhost/hooks",
    "http://printer.local/hooks",
    "http://db.internal/hooks",
]


@pytest.mark.parametrize("url", PRIVATE_URLS)
def test_registration_rejects_private_urls(url):
    with pytest.raises(BlockedUrlError):
        check_endpoint_url(url)


def test_registration_rejects_credentials_and_bad_schemes():
    for url in [
        "https://user:pass@example.com/hooks",
        "ftp://example.com/hooks",
        "https://example.com:99999/hooks",
        "not-a-url",
    ]:
        with pytest.raises(BlockedUrlError):
            check_endpoint_url(url)


def test_public_urls_pass_registration():
    check_endpoint_url("https://example.com/hooks")
    check_endpoint_url("https://8.8.8.8/hooks")
    check_endpoint_url("http://example.com:8080/hooks")


def test_allow_private_is_an_explicit_opt_in():
    check_endpoint_url("http://127.0.0.1:9000/hooks", allow_private=True)
    client = TestClient(create_app(allow_private_endpoints=True))
    response = client.post("/endpoints", json={"url": "http://127.0.0.1:9000/hooks"})
    assert response.status_code == 201


def test_api_rejects_private_endpoint_by_default():
    client = TestClient(create_app())
    response = client.post(
        "/endpoints", json={"url": "http://169.254.169.254/latest/meta-data"}
    )
    assert response.status_code == 422
    assert "not a public address" in response.json()["detail"]


def fake_resolver(addresses):
    def resolve(hostname, port, proto=0):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, proto, "", (address, port))
            for address in addresses
        ]

    return resolve


def test_resolved_host_check_blocks_private_answers():
    with pytest.raises(BlockedUrlError):
        check_resolved_host(
            "hooks.example.com", 443, resolver=fake_resolver(["10.0.0.5"])
        )
    # One private answer among public ones still blocks. A client
    # could be handed either answer.
    with pytest.raises(BlockedUrlError):
        check_resolved_host(
            "hooks.example.com",
            443,
            resolver=fake_resolver(["93.184.216.34", "127.0.0.1"]),
        )


def test_resolved_host_check_allows_public_answers():
    check_resolved_host(
        "hooks.example.com", 443, resolver=fake_resolver(["93.184.216.34"])
    )


def test_sender_blocks_private_url_without_network():
    result = urllib_sender("http://127.0.0.1:9/hooks", b"{}", {})
    assert result.status_code is None
    assert "not a public address" in result.error


def test_sender_never_follows_redirects():
    handler = _NoRedirectHandler()
    assert (
        handler.redirect_request(None, None, 302, "Found", {}, "http://127.0.0.1/")
        is None
    )


def test_engine_attempt_to_private_endpoint_is_blocked():
    # Even if an endpoint reaches the store without registration
    # checks, the production sender refuses to connect to it.
    store = Store()
    store.create_endpoint("http://127.0.0.1:9/hooks", [])
    engine = DeliveryEngine(store)
    _, deliveries, _ = engine.publish("order.created", {"order_id": 42})
    delivery = deliveries[0]
    assert delivery.status == "retrying"
    assert "not a public address" in delivery.attempts[0].error
