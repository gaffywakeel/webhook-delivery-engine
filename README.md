# Webhook Delivery Engine

A small service that sends webhook events to registered endpoints, signs
every request, retries failures with backoff, keeps a full delivery log,
and parks exhausted deliveries in a dead letter state where they can be
replayed by hand.

Built with Python and FastAPI. No dashboard yet. API only for now.

## How it works

1. You register an endpoint: a URL, the event types it wants, and an
   optional secret. If you do not pass a secret, one is generated and
   returned once in the create response. Later reads never show it.
   If a secret leaks or you just want a fresh one, rotate it with
   `POST /endpoints/{id}/rotate-secret`: a new secret is generated
   for you and returned once in that response, the same way.
2. You publish an event with a type and a JSON payload.
3. The engine creates one delivery per matching active endpoint and tries
   each one right away.
4. A 2xx response marks the delivery delivered. Anything else (non 2xx,
   timeout, connection error) schedules a retry.
5. Retries use exponential backoff with jitter: 30s, 60s, 120s, 240s,
   480s, capped at 1 hour, plus up to 20 percent jitter. After 6 failed
   attempts the delivery moves to dead letter and stops retrying.
   A receiver that answers 429 or 503 can ask for a longer wait with
   a `Retry-After` header, in seconds or as an HTTP date. The next
   attempt then runs at whichever is later, the normal backoff or
   the time the receiver asked for, with the receiver's ask capped
   at 1 hour from the failed attempt so it cannot park a delivery
   forever. Invalid, negative or past values are ignored, other
   status codes ignore the header, and `Retry-After` never adds
   attempts: an exhausted delivery still dead letters.
6. Any delivery can be replayed. Replay creates a fresh delivery linked
   to the original with `replay_of`, so the old log is never rewritten.
   Dead letters can also be replayed in bulk, oldest first, once the
   receiver is fixed. A delivery that is still waiting can also be
   cancelled, which stops every future attempt without touching its
   log.

Publishing accepts an `Idempotency-Key` header. Repeating the same key
returns the first event and sends nothing new, so a retried publish from
your own code cannot double deliver.

## Signing

Every request carries these headers:

- `X-Webhook-Id`: the delivery id, unique per delivery and per replay
- `X-Webhook-Event`: the event type, for example `order.created`
- `X-Webhook-Attempt`: attempt number, starting at 1
- `X-Webhook-Signature`: `t=<unix timestamp>,v1=<hex hmac>`

The signature is HMAC SHA256 over `<timestamp>.<raw request body>` using
the endpoint secret. Receivers should verify against the raw body bytes,
check the timestamp is recent (5 minutes is the default tolerance in
`app/signing.py`), and reject anything that does not match. The
`verify_signature` helper in `app/signing.py` shows the exact check.

Rotating a secret takes effect at once, with no grace period where
both secrets work. The engine signs with the endpoint's current
secret at the moment of each attempt, so every attempt after a
rotation uses the new secret, including retries and replays of
deliveries created before it. An attempt already signed and in
flight keeps the signature it was sent with. Update the receiver
with the new secret right away: attempts that reach it before the
update fail signature checks there, and if the receiver rejects
them they simply retry later, still signed with the new secret.
With SQLite persistence on, the new secret is written to the
database before the rotation response returns, so a restart keeps
it and the old secret stays gone.

The body is canonical JSON with sorted keys:

```json
{"created_at":"...","data":{"order_id":42},"id":"evt_...","type":"order.created"}
```

## API

| Method | Path | What it does |
| --- | --- | --- |
| GET | `/health` | Liveness check, no auth |
| POST | `/endpoints` | Register an endpoint, returns the secret once |
| GET | `/endpoints` | List endpoints, no secrets, filter with `?active=true` or `?active=false`, paged with `?limit=` and `?offset=` |
| GET | `/endpoints/{id}` | One endpoint |
| GET | `/endpoints/{id}/stats` | Delivery counts by status for this endpoint only, attempt total, last delivered and attempt times |
| PATCH | `/endpoints/{id}` | Enable, disable, or change event types |
| POST | `/endpoints/{id}/rotate-secret` | Replace the signing secret, returns the new one once with the endpoint id |
| POST | `/endpoints/{id}/test` | Send one signed test delivery to this endpoint only |
| DELETE | `/endpoints/{id}` | Remove an endpoint |
| POST | `/events` | Publish an event, fan out and attempt delivery |
| GET | `/events` | Event list, filter with `?type=`, paged with `?limit=` and `?offset=` |
| GET | `/events/{id}` | Event plus its deliveries |
| GET | `/deliveries` | Delivery log, filter with `?status=`, `?event_id=` or `?endpoint_id=`, paged with `?limit=` and `?offset=` |
| GET | `/deliveries/{id}` | One delivery with its full attempt log |
| POST | `/deliveries/{id}/cancel` | Stop a pending or retrying delivery for good |
| POST | `/deliveries/{id}/replay` | Replay as a fresh linked delivery |
| GET | `/dead-letters` | Deliveries that ran out of retries, filter with `?endpoint_id=`, paged with `?limit=` and `?offset=` |
| POST | `/dead-letters/replay` | Replay dead letters in bulk, oldest first, capped with `?limit=`, narrowed with `?endpoint_id=` |
| GET | `/stats` | Summary counts: endpoints, events, deliveries by status, attempts |
| POST | `/worker/run-due` | Attempt every retry that is due now |

`POST /endpoints/{id}/test` sends one signed test delivery to that
endpoint alone, so you can check a receiver is up and verifying
signatures before real events flow. The event type is
`endpoint.test` and the payload says it is a test. It ignores the
endpoint's event type subscriptions and never reaches other
endpoints, even ones that take every type. A disabled endpoint
returns 409 and nothing is sent, so a test cannot wake an endpoint
that was switched off; enable it first. An unknown id is a 404.
The response carries the event and delivery with their ids and
status, and never the secret. The test delivery is a normal
delivery in every other way: signed the same, logged the same, and
retried with backoff if the receiver fails, so it shows up in the
delivery log and dead letters like any other. Each call sends a
fresh ping, like a replay, so there is no idempotency key to pass.

The endpoint list, event list, delivery log and dead letters are
paged so one response never grows without bound. All accept
`limit` (default 50, min 1, max 200) and `offset` (default 0,
min 0); out of range values get a 422. Rows stay oldest first,
and the filters (`active` for endpoints, `type` for events,
`status`, `event_id` and `endpoint_id` for deliveries, and
`endpoint_id` for dead letters) apply before paging, so
`X-Total-Count` counts only matching rows. Delivery filters
intersect: a row must match every filter given, so
`?endpoint_id=...&status=delivered` shows one endpoint's delivered
rows only. An unknown `endpoint_id` is an empty page with a total
of 0, not a 404. The `type` filter is an exact match, and `active`
takes `true` or `false`. The body is a bare list, exactly as before
pagination, so existing clients keep working unchanged, and endpoint secrets
are never in it. The page facts come back in
headers instead:
`X-Total-Count` (rows matching the filters), `X-Limit` and
`X-Offset`. There is a next page when `offset + limit` is below
`X-Total-Count`.

`POST /deliveries/{id}/cancel` stops a delivery that has not
finished yet, for example when a receiver is broken and the retries
are just noise, or an event should never have gone out. Only
`pending` and `retrying` deliveries can be cancelled: the status
becomes `cancelled`, the retry schedule is cleared, the worker
never picks it up again, and the attempts already made stay in
the log. Cancelling a delivered, dead letter or already cancelled
delivery is a 409, since there is nothing left to stop, and an
unknown id is a 404. If a cancel lands while an attempt is in
flight, that attempt is still logged when it returns, but the
cancel stands and no retry is scheduled. A cancelled delivery can
still be replayed if you change your mind, which sends a fresh
linked delivery and leaves the cancelled one as it was.

`POST /dead-letters/replay` replays dead letters in bulk after a
receiver is fixed, so you do not have to replay them one by one.
It takes the oldest dead letters first, up to `limit` of them
(default 50, min 1, max 200, out of range is a 422), and
`endpoint_id` narrows the set to one endpoint, intersecting with
the dead letter state exactly like `GET /dead-letters`. An unknown
`endpoint_id`, or no dead letters at all, is a 202 with
`{"replayed": 0, "deliveries": []}`, not an error. Only
`dead_letter` deliveries are picked: pending, retrying, delivered
and cancelled ones are never sent by this route.

Each replay is exactly a single replay. The original stays
`dead_letter` with its log untouched, a fresh delivery linked by
`replay_of` is attempted right away, and signing, the SSRF guard
and the retry rules are unchanged, so a fresh delivery that fails
retries or dead letters again on its own schedule. The set is read
once when the call starts, so a fresh delivery that fails straight
back into dead letter is not picked up again by the same call.
The response is `{"replayed": <count>, "deliveries": [...]}` with
the fresh public deliveries in the order they were replayed, and
never a secret. Like every route except `/health`, it needs the
API key when one is set.

Two things follow from the originals staying in dead letter.
Calling it again replays the same oldest originals again, so check
the dead letter list before a second call and use `limit` and
`endpoint_id` to scope each call. And the endpoint state is
handled the way a single replay handles it today: a disabled
endpoint still gets the replay, since replay is a manual action
and does not check the active flag, while a deleted endpoint
cannot be sent to, so its fresh delivery dead letters at once with
no attempt logged and nothing sent. That fresh row then sits in
the dead letter list next to its original.

`GET /stats` returns one summary of the whole store, counts only,
no secrets or payloads:

```json
{
  "endpoints": {"total": 3, "active": 2, "inactive": 1},
  "events": {"total": 12},
  "deliveries": {
    "total": 20,
    "by_status": {"pending": 1, "delivered": 15, "retrying": 3, "dead_letter": 1, "cancelled": 0}
  },
  "attempts": {"total": 27}
}
```

All five delivery statuses are always present, zero filled when
nothing is in that state, so a client never has to guess whether a
missing key means zero. Like every route except `/health`, it
needs the API key when one is set.

`GET /endpoints/{id}/stats` is the same idea narrowed to one
endpoint, for checking whether one receiver is healthy without
reading its whole delivery log. Only that endpoint's deliveries are
counted, all five statuses zero filled, with its attempt total and
the times of its last successful delivery and its last attempt of
any kind:

```json
{
  "endpoint_id": "ep_...",
  "deliveries": {
    "total": 6,
    "by_status": {"pending": 1, "delivered": 2, "retrying": 1, "dead_letter": 1, "cancelled": 1}
  },
  "attempts": {"total": 7},
  "last_delivered_at": "2027-01-02T11:00:00+00:00",
  "last_attempt_at": "2027-01-02T12:00:00+00:00"
}
```

`last_delivered_at` is when the most recent delivered delivery
succeeded and `last_attempt_at` is the newest attempt time, so a
later failed attempt moves only the second one. Each is `null`
when there is nothing of that kind yet, for example on a fresh
endpoint. An unknown or deleted endpoint id is a 404. Counts and
times only, never the secret, and like `/stats` it needs the API
key when one is set. With SQLite persistence on, the counts and
times are the same after a restart, since they are read from the
persisted deliveries and attempt logs.

Set `WEBHOOK_API_KEY` in the environment to require an `X-API-Key`
header on every route except `/health`. Leave it unset only for local
development.

## Persistence

By default the store is in memory and everything is lost when the
process stops. Set `WEBHOOK_DB_PATH` to a SQLite file path and
endpoints, events, deliveries with their full attempt logs, retry
schedules, dead letters, replays and idempotency keys all survive a
restart:

```bash
WEBHOOK_DB_PATH=/var/lib/webhook-engine/webhooks.db \
  .venv/bin/uvicorn app.main:app
```

The file and its tables are created on first start, and the parent
folder too if it does not exist. Every change is written to SQLite
before the request that made it returns, so a retry that was
scheduled before a restart is still due after it, and a repeated
`Idempotency-Key` still returns the first event.

Two things to know. Run one process per database file: rows are
loaded into memory at startup, so two processes sharing one file
would not see each other's changes. And endpoint secrets are stored
in the database file in plain form, not encrypted, so protect the
file like a credential (tight file permissions, encrypted disk or
volume, careful backups). See `SECURITY.md`.

## Safety

A webhook engine sends requests to URLs other people choose, so
endpoint URLs pass an SSRF guard in `app/ssrf.py`:

- Registration refuses private, loopback, link local and cloud
  metadata addresses, localhost style hostnames, numeric spellings
  of private IPs, and URLs with embedded credentials.
- The sender resolves the hostname again right before connecting and
  refuses if any answer is not a public address.
- Redirects are never followed. A 3xx counts as a failed attempt, so
  a public URL cannot bounce a delivery into a private network.
- A receiver's `Retry-After` ask is capped at 1 hour, so a hostile
  or broken receiver cannot park a delivery in the retry queue
  forever, and it only ever delays the next attempt. It never adds
  attempts and never changes where the request goes.

For local development against a receiver on your own machine, set
`WEBHOOK_ALLOW_PRIVATE_ENDPOINTS=1`. Never set it on a public
deploy. The guard resolves and then connects in two steps, so if
untrusted users can register endpoints, also block private ranges
with egress rules on the host. Endpoint secrets are held in plain
form in process memory, and in the database file when persistence
is on. They are not encrypted. A secret is shown only twice in its
life: once when the endpoint is registered, and once in the
response that rotates it. If one leaks, rotate it and update the
receiver straight away, since the old secret stops signing from
the next attempt on. See `SECURITY.md` for the full list
and a deploy checklist.

## Delivery states

- `pending`: created, first attempt not made yet
- `delivered`: receiver returned 2xx
- `retrying`: failed, next attempt scheduled in `next_attempt_at`
- `dead_letter`: out of attempts, needs a fix and a replay
- `cancelled`: stopped by hand while pending or retrying, never retried

Each attempt is logged with its number, time, status code or error,
duration, and a short response excerpt, so you can see exactly what the
receiver said on every try.

## Design notes

- `app/signing.py`: signing and verification, pure functions, no I/O.
- `app/retry.py`: backoff schedule and `Retry-After` parsing, pure
  functions. Attempt numbers are 1 based. Jitter takes an injectable
  random source so tests are exact.
- `app/store.py`: endpoints, events, deliveries, idempotency keys.
  In memory by default, or persisted to SQLite when `WEBHOOK_DB_PATH`
  is set, behind the same small class either way so the API and the
  engine do not change. Uses only `sqlite3` from the standard
  library, parameterized queries, one lock around every write.
- `app/ssrf.py`: the endpoint URL guard. Registration checks are
  offline, the sender checks resolved addresses before connecting.
- `app/delivery.py`: the engine. Builds the canonical body, signs it,
  sends it, logs the attempt, sets the next state. The sender is
  injectable: production uses urllib from the standard library, tests
  use a fake and never touch the network.
- `app/main.py`: FastAPI routes and validation. `create_app()` takes a
  store, sender, API key and max attempts, which is how tests wire in
  fakes.

Retries run when something calls `POST /worker/run-due` or
`DeliveryEngine.run_due()`. In production that is a scheduler or a
background worker on a short interval. Keeping it as an explicit call
makes the schedule easy to test and easy to reason about.

Known limits of this scaffold, on purpose:

- Persistence is one SQLite file and one process. No multi process
  or multi host sharing yet, and endpoint secrets in the file are
  not encrypted.
- First attempt happens inside the publish request. Fine at small
  scale, should move to a queue when volume grows.
- No per endpoint rate limiting or circuit breaker yet.
- No dashboard. API only until the design is approved.

## Run it

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --reload
```

Then register an endpoint and publish an event:

```bash
curl -X POST localhost:8000/endpoints \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com/hooks", "event_types": ["order.created"]}'

curl -X POST localhost:8000/events \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: order-42-created' \
  -d '{"type": "order.created", "payload": {"order_id": 42}}'
```

## Tests

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

159 tests cover signing (round trip, tampered body, wrong secret, stale
timestamp, malformed header), the retry schedule (doubling, cap,
jitter bounds, exhaustion), `Retry-After` handling (a 429 or 503 ask
later than backoff winning in seconds and HTTP date form, a smaller
ask keeping backoff, invalid, negative and past values ignored, the
1 hour cap, a 500 ignoring the header, no extra attempts before dead
letter, success unaffected, and the production sender capturing
response headers on both success and error replies without following
redirects), the API (registration, fan out to matching
endpoints only, idempotency, retry then success, disabled endpoints,
API key), endpoint test ping (signed delivery to the target only even when
another endpoint takes every type, inactive endpoint 409 with
nothing sent, unknown endpoint 404, API key, no secret in the
response, a failed ping retrying through the normal worker, each
ping fresh), secret rotation (fresh secret returned once, later
deliveries and waiting retries signing with the new secret and not
the old, persistence across a SQLite restart, API key, unknown
endpoint, list and get never exposing it), the stats summary (empty
store all zeros, a mixed store counted exactly with no secret in
the response, API key, counts
surviving a SQLite restart), per endpoint stats (empty and pending
only endpoints zero filled with null times, mixed statuses counted
exactly with the last delivered time unmoved by a later failed
attempt, isolation from other endpoints, unknown and deleted ids
404, API key, no secret in the response, counts and times
surviving a SQLite restart), endpoint list pagination (empty list,
default page, paging with no overlap or gap and no secrets, active
filter combined with paging, invalid limit, offset and active
values), event list
pagination (empty list, paging with no overlap
or gap, exact type filter combined with paging, invalid limit and
offset, API key), delivery log pagination (default page, paging with
no overlap or gap, filters combined with paging, invalid limit and
offset, dead letter paging), the `endpoint_id` filter on deliveries
and dead letters (alone, intersected with `status` and `event_id`,
applied before paging so the total is the filtered count, unknown id
as an empty page, API key still required, no secret in the body),
delivery cancel (a retrying delivery stopped with its log kept and
the worker sending nothing more, a pending delivery never sent,
unknown id 404, delivered, dead letter and already cancelled 409,
API key, no secret in the response, the cancel surviving a SQLite
restart, a cancel landing mid attempt still standing, and replay
of a cancelled delivery sending a fresh linked one), bulk dead
letter replay (oldest first with fresh linked deliveries and
originals untouched, the limit cap, the default limit of 50 and
out of range limits, the `endpoint_id` filter and an unknown id
as an empty result, only dead letters sent with every other
status left alone, an empty set as replayed 0, API key, a deleted
endpoint dead lettering its fresh delivery without sending, an
inactive endpoint still receiving the replay, a fresh failure
dead lettering again without the same call looping, and the bulk
replay surviving a SQLite restart), replay plus
dead letter behaviour,
SQLite persistence
across restarts (endpoints, events, attempt logs, retry schedules,
dead letters, replays, idempotency keys and the `endpoint_id`
filter, plus the in memory
default), and the SSRF guard
(private and metadata addresses, numeric IP spellings, credentials in
URLs, resolved private answers, no redirect following, and the local
development opt in).

## License

MIT. See `LICENSE`.
