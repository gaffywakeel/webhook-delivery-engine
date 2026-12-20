from app.signing import parse_signature_header, sign_payload, verify_signature

SECRET = "whsec_test_secret_value"
BODY = b'{"data":{"order_id":42},"id":"evt_1","type":"order.created"}'
NOW = 1_800_000_000


def test_sign_and_verify_round_trip():
    header = sign_payload(SECRET, BODY, timestamp=NOW)
    assert header.startswith(f"t={NOW},v1=")
    assert verify_signature(SECRET, BODY, header, now=NOW)


def test_tampered_body_fails():
    header = sign_payload(SECRET, BODY, timestamp=NOW)
    assert not verify_signature(SECRET, BODY + b" ", header, now=NOW)


def test_wrong_secret_fails():
    header = sign_payload(SECRET, BODY, timestamp=NOW)
    assert not verify_signature("whsec_other_secret", BODY, header, now=NOW)


def test_old_timestamp_fails_outside_tolerance():
    header = sign_payload(SECRET, BODY, timestamp=NOW)
    assert verify_signature(SECRET, BODY, header, now=NOW + 299)
    assert not verify_signature(SECRET, BODY, header, now=NOW + 301)


def test_malformed_header_fails_closed():
    for bad in ["", "garbage", "t=abc,v1=xyz", "v1=abc", "t=123"]:
        assert not verify_signature(SECRET, BODY, bad, now=NOW)
        assert parse_signature_header(bad) is None
