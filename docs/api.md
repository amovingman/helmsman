# Service contracts

This is the implementation contract for Helmsman's six HTTP/JSON services. All endpoints below are implemented and tested locally, including gateway order routes, inventory reservations, and simulated notifications. The services use deterministic fixtures and process-local state for deployment exercises.

## Common HTTP behavior

- Business requests and responses use `application/json`. JSON request bodies contain exactly one object, reject unknown fields, and are limited to 1 MiB. Invalid JSON, missing fields, invalid values, and unsupported content types return `400 INVALID_REQUEST`; a body exceeding the limit returns `413 BODY_TOO_LARGE`.
- Public identifiers and idempotency keys use 1–128 ASCII letters, digits, dots, underscores, or hyphens; do not silently trim them. Requested order/reservation quantities are integers from 1 through 100; available stock is a nonnegative integer. Passwords are compared as supplied, without trimming.
- Every response echoes `X-Request-ID`. Accept an incoming ID only if it follows the same 1–128 character rule; otherwise generate a random ID. Forward the resulting ID on downstream calls. Never use it as a metric label.
- Errors have the shape `{"error":{"code":"NOT_FOUND","message":"Resource not found"},"requestId":"<id>"}`. Messages may become clearer without changing the machine-readable code. Do not expose secrets, tokens, downstream bodies, or internal errors.
- Error responses to body-bearing requests close the connection and stop further reads so early auth/key rejection cannot block while draining an incomplete body.
- Unknown routes return `404 NOT_FOUND`; a supported route with an unsupported method returns `405 METHOD_NOT_ALLOWED` and an `Allow` header. No business endpoint supports streaming.
- `401 UNAUTHORIZED` means credentials or a token are absent, invalid, or expired; `403 FORBIDDEN` means a valid identity cannot access the resource. `404 NOT_FOUND` means a fixture/resource is absent. `409 CONFLICT` means an idempotency key was reused with different input or stock is insufficient; `409 IN_PROGRESS` means the same intent is already running. Unexpected local failures return `500 INTERNAL_ERROR`.
- A failed connection or invalid downstream response returns `502 BAD_GATEWAY`; an exhausted downstream deadline returns `504 GATEWAY_TIMEOUT`. During the drain interval, readiness returns `503 NOT_READY` while business traffic continues so callers with stale routing can finish. A response must not imply that a timed-out write did not take effect.

The gateway accepts a bearer token in `Authorization: Bearer <token>` for every public business endpoint except login. Internal business endpoints assume a trusted caller on the private service network; they are not a public security boundary. Keep them off ingress. Production isolation and identity require additional controls.

## Fixtures and identity

| Fixture | Value |
| --- | --- |
| Login username | `demo` |
| Login password | Required `DEMO_PASSWORD` environment value; no committed default |
| User | `{"id":"user-1","name":"Demo User"}` |
| Initial inventory | `{"sku":"widget-1","quantity":1000}` |
| Seeded read order | `{"id":"order-demo","userId":"user-1","sku":"widget-1","quantity":1,"status":"CREATED","notificationStatus":"SENT"}` |

The seeded order is a static read fixture, not a startup stock reservation. New order/reservation IDs are generated once per accepted intent and remain stable on replay. No real user data, payments, or messages are involved.

## Operational endpoints — every service

| Endpoint | Ready response | Other behavior |
| --- | --- | --- |
| `GET /healthz` | `200 {"status":"ok"}` | Reports process health without probing downstream services. |
| `GET /readyz` | `200 {"status":"ready"}` | `503` with the common `NOT_READY` error during startup/draining. |
| `GET /metrics` | `200` Prometheus text exposition | Available without business authentication while the HTTP listener is open. |

Readiness turns true only after configuration and handlers are initialized and the listener is bound. On SIGTERM/SIGINT, turn readiness false, wait the configured drain interval while keeping health/metrics available, then stop accepting connections and allow active requests to finish within the configured shutdown timeout. A downstream outage does not by itself make every caller unready or unhealthy.

The shared runtime starts with `HTTP_ADDR=:8080`, `READ_HEADER_TIMEOUT=5s`, `SHUTDOWN_TIMEOUT=10s`, and `DRAIN_DELAY=0s` for direct local execution. Durations use Go duration syntax; reject invalid/nonpositive timeouts and negative drain intervals at startup. Cluster values must deliberately set draining and termination grace periods together. It exposes `helmsman_service_info{service="<service>"} 1` and the request counters/histograms defined below.

## Auth

Auth requires `AUTH_SIGNING_KEY` containing at least 32 bytes and a nonempty `DEMO_PASSWORD`. Fail startup if either is missing or invalid. Do not log either value. Keep the key stable across auth replicas if they must validate each other's tokens.

### `POST /login`

Request: `{"username":"demo","password":"<DEMO_PASSWORD>"}`.

Success: `200 {"token":"<token>","tokenType":"Bearer","expiresIn":900}`. A structurally valid but incorrect username/password returns `401 UNAUTHORIZED`. Empty/non-string fields return `400 INVALID_REQUEST`.

Tokens use exactly `v1.<payload>.<signature>`. Payload is unpadded base64url of JSON `{"sub":"user-1","exp":<Unix-seconds>}`; signature is unpadded base64url of HMAC-SHA256 over the literal bytes `v1.<payload>`. Reject unknown versions, malformed tokens, invalid signatures, invalid claims, and `exp <= now`. Use constant-time signature comparison. This is a deliberately small demo token format, not JWT or a production identity provider.

### `POST /verify`

Request: `{"token":"<token>"}`.

Success: `200 {"userId":"user-1","expiresAt":<Unix-seconds>}`. Invalid or expired token returns `401 UNAUTHORIZED`; a missing/empty token field returns `400 INVALID_REQUEST`. The gateway maps a missing or malformed public bearer header to `401` before calling auth.

## Users

### `GET /users/{id}`

Success: `200 {"id":"user-1","name":"Demo User"}` for `user-1`. An unknown well-formed identifier returns `404 NOT_FOUND`.

## Inventory

### `GET /inventory/{sku}`

Success: `200 {"sku":"widget-1","quantity":1000}` initially; `quantity` decreases after successful reservations. An unknown SKU returns `404 NOT_FOUND`.

### `POST /reservations`

Required header: `Idempotency-Key: <intent-key>`.

Request: `{"sku":"widget-1","quantity":1}`.

Success: `201 {"id":"<reservation-id>","sku":"widget-1","quantity":1}`. An unknown SKU returns `404 NOT_FOUND`; insufficient stock returns `409 CONFLICT`. The stock check, decrement, and successful result registration are atomic within one process. A successful duplicate returns the original status/body without a second decrement.

## Notifications

### `POST /notifications`

Required header: `Idempotency-Key: <intent-key>`.

Request: `{"orderId":"<order-id>","userId":"user-1"}`.

Success: `202 {"id":"<notification-id>","orderId":"<order-id>","status":"ACCEPTED","simulated":true}`. This accepts a simulated notification and sends nothing externally. A duplicate successful intent returns the same response and ID.

`NOTIFICATIONS_FAIL=true` is an explicit local test configuration that returns `503 NOTIFICATION_UNAVAILABLE` instead of accepting a notification. Absent/`false` uses normal simulated acceptance; other values fail startup. Rejected failure-mode intents retain their payload/key guard, so reuse with changed input conflicts. Do not expose a public request field/header that arbitrary callers can use to trigger failure.

## Orders

### `POST /orders`

Required header: `Idempotency-Key: <intent-key>`.

Internal request: `{"userId":"user-1","sku":"widget-1","quantity":1}`.

Success: `201 {"id":"<order-id>","userId":"user-1","sku":"widget-1","quantity":1,"status":"CREATED","notificationStatus":"SENT"}`.

1. Atomically claim the intent and allocate its stable order ID before making an external call. Keep one in-flight execution per intent.
2. Reserve stock using exactly the incoming idempotency key, SKU, and quantity. Preserve that key on a safe same-intent retry; never generate a replacement key after a timeout.
3. Only after a confirmed reservation, send the simulated notification using the same key and stable order ID. If notification acceptance fails or times out, still return/store the created order with `notificationStatus: "FAILED"`. A successful replay returns that same order; it does not reserve stock or notify again.

Unknown SKU and insufficient stock map to the inventory status/code. Reservation connection failures/timeouts return the common `502`/`504`, retaining the key, payload, and stable order ID so a later same-key request can resolve the outcome through inventory's replay. Do not report an order as created until reservation is confirmed. A same-key retry after an uncertain outcome may run again, but only one execution at a time and only with the original reservation key. A different body for that key always conflicts.

There is no cancellation, compensation, or background notification retry in this version. A process crash after a reservation can leave an orphan reservation; this limitation is explicit rather than an exactly-once guarantee.

### `GET /orders/{id}`

Success: `200` with the same order shape as creation. The static `order-demo` always exists for read-only load tests. Unknown or not-yet-confirmed order IDs return `404 NOT_FOUND`.

## Gateway — the only public business API

| Public endpoint | Request / behavior | Success |
| --- | --- | --- |
| `POST /api/login` | Same JSON as auth login; forward to auth. | Same `200` login body |
| `GET /api/users/{id}` | Verify bearer token through auth; require the path ID to match its user ID, then call users. | Same `200` user body |
| `POST /api/orders` | Verify token; accept only `{"sku":"widget-1","quantity":1}` and a required idempotency key; add authenticated `userId` before calling orders. | Same `201` order body |
| `GET /api/orders/{id}` | Verify token; read the order, then require its `userId` to match the authenticated identity. | Same `200` order body |

Both public read routes also support `HEAD`, with the same status and headers as `GET` and no response body. These GET/HEAD requests must be bodyless: a nonzero `Content-Length` or any chunked transfer framing returns `400 INVALID_REQUEST` before authentication or downstream calls, even if the body is complete or the chunked payload is empty. The response closes the HTTP/1.x connection and stops reading the unused body so an unfinished upload cannot delay the rejection. An absent body or explicit `Content-Length: 0` is allowed.

The public order request rejects a supplied `userId` as an unknown field. The gateway never trusts incoming identity headers. Missing/invalid bearer credentials return `401`; an authenticated identity mismatch returns `403 FORBIDDEN`. Unknown orders return `404` after authentication. Downstream domain errors preserve their status/code but use the gateway's current request ID.

## Deadlines and idempotency boundaries

- The gateway gives each business request a total deadline of 5 seconds. Outbound calls have a default timeout of 2 seconds, bounded further by the remaining request deadline. Context cancellation propagates to downstream calls.
- Services do not automatically retry writes. A caller may retry an uncertain order/reservation only with the same key and the same payload. GET retries, if introduced, must remain bounded by the original deadline.
- Gateway and orders disable replayable POST bodies when forwarding idempotency keys, preventing Go's HTTP transport from automatically repeating a write exchange.
- Idempotency keys are required for order creation, reservations, and simulated notification acceptance. Missing/invalid keys return `400 INVALID_REQUEST`. Scope keys per service for the lifetime of that process; include `userId` in an order's compared payload.
- Claim and state changes are protected by a mutex or equivalent atomic mechanism. Concurrent same-key requests return `409 IN_PROGRESS`; reuse with a different decoded payload returns `409 CONFLICT`. JSON whitespace/order alone does not change the payload identity.
- An order waiting on a downstream exchange is in flight. Inventory and notifications complete local effects/result registration in one atomic transaction; a duplicate observed after that transaction receives the cached result.
- Successful results are retained until process exit. There is no TTL eviction in this fixture implementation. Retain uncertain reservation outcomes so a later retry cannot accidentally become a fresh intent. After a definitively rejected reservation, replay that rejection for the same key.
- Stores, inventory, and idempotency records are not shared across replicas and are lost on restart. These write semantics apply only within one process lifetime. Do not use multi-replica writes to claim globally consistent inventory or exactly-once delivery. Read-only capacity tests use fixed fixtures and avoid this limitation.

## Telemetry contract

- Structured JSON logs include stable event names, service name, request ID, method, normalized route, status, and duration. Log request bodies, credentials, and bearer tokens nowhere.
- `http_requests_total{service,method,route,status_class}` counts requests; `http_request_duration_seconds{service,method,route,status_class}` is a histogram. Counter failures can be queried by status class. Histogram buckets include 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, and 10 seconds.
- Route labels are templates such as `/orders/{id}`, never raw IDs/URLs. Unknown routes use `unmatched`; method labels use a fixed known set plus `OTHER`. Status classes range from `1xx` through `5xx`.
- Operational routes remain distinguishable from business traffic in queries. Exclude `/healthz`, `/readyz`, and `/metrics` from business request-rate and latency results. Request IDs, tokens, error strings, SKUs, and user IDs are not metric labels.

See [testing.md](testing.md) for contract checks and measurement rules, and [the initial ADR](decisions/0001-initial-architecture.md) for the design's limits.
