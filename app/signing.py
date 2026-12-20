"""HMAC signing for outgoing webhook deliveries.

Scheme (same shape as Stripe style signing):
  signed payload = "<unix timestamp>.<raw request body>"
  signature      = hex HMAC SHA256(secret, signed payload)
  header         = "t=<timestamp>,v1=<signature>"

The timestamp is inside the signed payload so a receiver can reject
old replays. Receivers must verify against the raw body bytes, not a
re-serialised JSON object, or the signature will not match.
"""

import hashlib
import hmac
import time

SIGNATURE_HEADER = "X-Webhook-Signature"
DEFAULT_TOLERANCE_SECONDS = 300


def sign_payload(secret: str, body: bytes, timestamp: int | None = None) -> str:
    """Return the full signature header value for a raw body."""
    ts = int(time.time()) if timestamp is None else int(timestamp)
    signed = f"{ts}.".encode() + body
    digest = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return f"t={ts},v1={digest}"


def parse_signature_header(header: str) -> tuple[int, str] | None:
    """Parse "t=...,v1=..." into (timestamp, signature). None if malformed."""
    parts = {}
    for chunk in header.split(","):
        if "=" not in chunk:
            return None
        key, value = chunk.split("=", 1)
        parts[key.strip()] = value.strip()
    try:
        return int(parts["t"]), parts["v1"]
    except (KeyError, ValueError):
        return None


def verify_signature(
    secret: str,
    body: bytes,
    header: str,
    tolerance_seconds: int = DEFAULT_TOLERANCE_SECONDS,
    now: int | None = None,
) -> bool:
    """Check a signature header against a raw body.

    Fails closed: malformed header, wrong secret, tampered body, or a
    timestamp outside the tolerance window all return False.
    """
    parsed = parse_signature_header(header)
    if parsed is None:
        return False
    ts, given = parsed
    current = int(time.time()) if now is None else int(now)
    if abs(current - ts) > tolerance_seconds:
        return False
    signed = f"{ts}.".encode() + body
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, given)
