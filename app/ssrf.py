"""SSRF guard for webhook endpoint URLs.

A webhook engine makes requests to URLs other people choose, so those
URLs must never reach private networks, loopback, or cloud metadata
services. This module is the check that runs before any request.

Two layers:
- check_endpoint_url runs when an endpoint is registered. It rejects
  non http(s) schemes, URLs with embedded credentials, localhost style
  hostnames, and IP literals that are not public addresses. It does
  no DNS lookup, so registration stays fast and offline friendly.
- check_resolved_host runs in the production sender right before the
  request. It resolves the hostname and rejects it if any answer is
  not a public address, which catches names that point at private
  space even though they look harmless.

Known limit: resolving and then connecting is two steps, so a hostile
DNS server could answer differently the second time (DNS rebinding).
The check right before sending narrows that window but cannot close
it with urllib. If untrusted users can register endpoints, also put
egress rules on the host or network so private ranges are unreachable
no matter what DNS says.

Local development against a receiver on your own machine is possible
with allow_private=True, wired to the WEBHOOK_ALLOW_PRIVATE_ENDPOINTS
environment variable in app.main. Never enable it on a public deploy.
"""

import ipaddress
import re
import socket
from urllib.parse import urlparse

# Hostname suffixes that mean "inside my network" by convention.
PRIVATE_SUFFIXES = (".localhost", ".local", ".internal", ".intranet", ".home", ".corp")

# Hostnames written as a bare number or hex, like 2130706433 or
# 0x7f000001, which inet_aton happily reads as 127.0.0.1.
NUMERIC_HOST_RE = re.compile(r"^[0-9a-fx.]+$", re.IGNORECASE)


class BlockedUrlError(ValueError):
    """The endpoint URL is not allowed to receive webhook requests."""


def _unwrap(ip: ipaddress.IPv4Address | ipaddress.IPv6Address):
    """Turn ::ffff:127.0.0.1 into 127.0.0.1 so the checks see through it."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _is_public(ip) -> bool:
    return _unwrap(ip).is_global


def _parse_ip_literal(hostname: str):
    """Return the IP if the hostname is an IP literal, else None.

    Covers normal dotted and colon forms plus the numeric spellings
    inet_aton accepts, since the HTTP client would accept them too.
    """
    try:
        return ipaddress.ip_address(hostname)
    except ValueError:
        pass
    if NUMERIC_HOST_RE.match(hostname):
        try:
            packed = socket.inet_aton(hostname)
        except OSError:
            return None
        return ipaddress.IPv4Address(packed)
    return None


def check_endpoint_url(url: str, allow_private: bool = False) -> None:
    """Validate an endpoint URL at registration time.

    Raises BlockedUrlError with a plain reason when the URL is not
    allowed. Does no DNS lookup.
    """
    if len(url) > 2048:
        raise BlockedUrlError("url is too long")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise BlockedUrlError("url must be a valid http or https URL")
    if not parsed.hostname:
        raise BlockedUrlError("url must be a valid http or https URL")
    if parsed.username or parsed.password:
        raise BlockedUrlError("url must not contain a username or password")
    try:
        parsed.port
    except ValueError:
        raise BlockedUrlError("url has an invalid port") from None

    if allow_private:
        return

    hostname = parsed.hostname.rstrip(".").lower()
    if hostname == "localhost" or hostname.endswith(PRIVATE_SUFFIXES):
        raise BlockedUrlError("url host is not a public address")
    ip = _parse_ip_literal(hostname)
    if ip is not None and not _is_public(ip):
        raise BlockedUrlError("url host is not a public address")


def check_resolved_host(
    hostname: str,
    port: int,
    allow_private: bool = False,
    resolver=None,
) -> None:
    """Resolve a hostname and reject non public answers.

    Called by the production sender just before connecting. The
    resolver is injectable so tests never touch real DNS.
    """
    if allow_private:
        return
    hostname = hostname.rstrip(".").lower()
    if hostname == "localhost" or hostname.endswith(PRIVATE_SUFFIXES):
        raise BlockedUrlError("url host is not a public address")
    ip = _parse_ip_literal(hostname)
    if ip is not None:
        if not _is_public(ip):
            raise BlockedUrlError("url host is not a public address")
        return

    resolve = resolver or socket.getaddrinfo
    try:
        answers = resolve(hostname, port, proto=socket.IPPROTO_TCP)
    except OSError as exc:
        raise BlockedUrlError(f"could not resolve url host: {exc}") from None
    if not answers:
        raise BlockedUrlError("could not resolve url host")
    for answer in answers:
        sockaddr = answer[4]
        try:
            resolved_ip = ipaddress.ip_address(sockaddr[0])
        except ValueError:
            raise BlockedUrlError("url host is not a public address") from None
        if not _is_public(resolved_ip):
            raise BlockedUrlError("url host is not a public address")
