# Security

This is a small scaffold, not a hardened multi tenant service yet.
Read this before deploying it anywhere public.

## What is already handled

- Every delivery is signed with HMAC SHA256 over the timestamp and
  the raw body. Receivers should verify the signature and reject
  stale timestamps. `verify_signature` in `app/signing.py` shows how.
- Endpoint secrets are returned once at registration and once in
  the response that rotates them (`POST /endpoints/{id}/rotate-secret`),
  and never shown in later reads. Rotation takes effect at once
  with no grace period: attempts after it, retries included, sign
  with the new secret, so update the receiver right away. Rotate
  straight away if a secret leaks.
- Endpoint URLs pass an SSRF guard (`app/ssrf.py`). Private,
  loopback, link local and cloud metadata addresses are refused at
  registration, and the sender resolves the hostname again right
  before connecting and refuses non public answers. Redirects are
  never followed, so a public URL cannot bounce a delivery into a
  private network.
- Set `WEBHOOK_API_KEY` and the API requires an `X-API-Key` header
  on every route except `/health`.
- Set `WEBHOOK_DB_PATH` and endpoints, events, deliveries, attempt
  logs and idempotency keys persist to a SQLite file and survive
  restarts. Queries are parameterized. Without it the store is in
  memory only and everything is lost when the process stops.

## Known limits

- Endpoint secrets are not encrypted. They sit in plain form in
  process memory, and in the SQLite file when `WEBHOOK_DB_PATH` is
  set. Anyone who can read that file has every endpoint secret, so
  protect it like a credential: tight file permissions, an encrypted
  disk or volume, and backups handled the same way. Encrypted
  secrets are still future work.
- Persistence is one SQLite file loaded into memory at startup.
  Run a single process per database file. Two processes sharing one
  file would not see each other's changes and could overwrite them.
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
5. Set `WEBHOOK_DB_PATH` to a file on a persistent volume, run one
   process per database file, and protect the file: it holds every
   endpoint secret in plain form.
6. Plan secret encryption before real traffic.

## Reporting

Found a security problem? Please open a GitHub issue without exploit
details that put other deployments at risk, or contact the maintainer
through GitHub. Small project, best effort response.
