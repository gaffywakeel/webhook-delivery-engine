# Security

This is a small scaffold, not a hardened multi tenant service yet.
Read this before deploying it anywhere public.

## What is already handled

- Every delivery is signed with HMAC SHA256 over the timestamp and
  the raw body. Receivers should verify the signature and reject
  stale timestamps. `verify_signature` in `app/signing.py` shows how.
- Endpoint secrets are returned once at registration and never shown
  in later reads.
- Endpoint URLs pass an SSRF guard (`app/ssrf.py`). Private,
  loopback, link local and cloud metadata addresses are refused at
  registration, and the sender resolves the hostname again right
  before connecting and refuses non public answers. Redirects are
  never followed, so a public URL cannot bounce a delivery into a
  private network.
- Set `WEBHOOK_API_KEY` and the API requires an `X-API-Key` header
  on every route except `/health`.

## Known limits

- The store is in memory. Endpoint secrets sit in plain form in
  process memory, and everything is lost on restart. Move to a real
  database with encrypted secrets before real use.
- There is no per endpoint rate limiting or circuit breaker yet.
- The SSRF guard resolves and then connects in two steps, so a
  hostile DNS server could still try DNS rebinding. The check right
  before sending narrows the window. If untrusted users can register
  endpoints, also block private ranges with egress rules on the host
  or network.
- `WEBHOOK_ALLOW_PRIVATE_ENDPOINTS=1` turns the guard off for local
  development against a receiver on your own machine. Never set it
  on a public deploy.

## Deploy checklist

1. Set `WEBHOOK_API_KEY` to a long random value.
2. Leave `WEBHOOK_ALLOW_PRIVATE_ENDPOINTS` unset.
3. Serve over HTTPS, ideally behind your usual reverse proxy.
4. Add egress rules so the service cannot reach private networks.
5. Plan persistence and secret encryption before real traffic.

## Reporting

Found a security problem? Please open a GitHub issue without exploit
details that put other deployments at risk, or contact the maintainer
through GitHub. Small project, best effort response.
