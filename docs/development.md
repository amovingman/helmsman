# Development

See the [quickstart](../README.md#quickstart) for the checked-in Go version and automated smoke tests.

## Running six services

Run `make build`, then use separate terminals. Each service uses port 8080 by default, so assign distinct addresses for manual local use.

Auth terminal (the password is a placeholder to replace locally):

```sh
export AUTH_SIGNING_KEY="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
export DEMO_PASSWORD='<your-local-demo-password>'
HTTP_ADDR=127.0.0.1:8081 make run-auth
```

Users terminal:

```sh
HTTP_ADDR=127.0.0.1:8082 make run-users
```

Inventory terminal:

```sh
HTTP_ADDR=127.0.0.1:8084 make run-inventory
```

Notifications terminal:

```sh
HTTP_ADDR=127.0.0.1:8085 make run-notifications
```

Orders terminal:

```sh
HTTP_ADDR=127.0.0.1:8083 INVENTORY_URL=http://127.0.0.1:8084 NOTIFICATIONS_URL=http://127.0.0.1:8085 make run-orders
```

Gateway terminal:

```sh
HTTP_ADDR=127.0.0.1:8080 AUTH_URL=http://127.0.0.1:8081 USERS_URL=http://127.0.0.1:8082 ORDERS_URL=http://127.0.0.1:8083 make run
```

All dependency URLs default to the addresses above. Gateway and orders accept `DOWNSTREAM_TIMEOUT` to change the per-hop timeout (default `2s`, positive and at most `5s`). Each has a five-second request deadline. Slow/oversized/invalid bodies, redirects, malformed downstream JSON, and invalid token framing are rejected. The gateway forwards the normalized request ID and derives identity through auth rather than caller identity headers.

Login with `POST /api/login` and JSON `{"username":"demo","password":"<your-local-demo-password>"}`. Use the returned token in `Authorization: Bearer <token>` for `GET /api/users/user-1`. Unknown user ownership returns `403`; a missing/invalid token returns `401`. Direct users lookup of an unknown valid identifier returns `404`.

Auth requires `AUTH_SIGNING_KEY` containing at least 32 bytes and nonempty `DEMO_PASSWORD`; missing configuration fails startup. The custom token format and fixture user are for this deployment exercise. Stop services with Ctrl-C. Keep local keys, passwords, and tokens out of Git and captured evidence.

## Creating and replaying an order

Send `POST /api/orders` with bearer authentication, `Content-Type: application/json`, one `Idempotency-Key` such as `local-order-1`, and body `{"sku":"widget-1","quantity":1}`. The gateway adds the verified user ID. Read the returned ID through `GET /api/orders/<id>`.

Repeat the same key and decoded payload to retrieve the same created order without another reservation/notification. Reusing the key with a changed quantity conflicts. A concurrent duplicate returns `409 IN_PROGRESS` while the original order is waiting on its dependencies. After a timeout or unknown reservation outcome, retry only the original key/payload; the original reservation is resolved rather than replaced by a new intent.

Start notifications with `NOTIFICATIONS_FAIL=true` to exercise failure: a confirmed reservation still produces an order with `notificationStatus: "FAILED"`. Replaying that completed order does not send a notification again. Use a new key for a new intent. No email or external message is sent.

Inventory starts with 1,000 units of `widget-1`; order quantities are 1–100. `order-demo` is a static read fixture and does not reserve stock. Stock, orders, and idempotency records are not durable or shared across replicas; a restart resets that process's state. Do not use these fixtures to claim globally consistent multi-replica writes or exactly-once delivery.
