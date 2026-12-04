# Verification and measurement contract

This document defines required checks. It records no passing implementation tests or measured performance results. See [the results](results.md) for measured outcomes.

## Service contract checks

| Area | Behaviors to verify |
| --- | --- |
| Lifecycle | Invalid configuration fails before serving; health is process-local; readiness reflects startup/draining; SIGTERM makes the process unready and drains within its configured bounds. |
| HTTP boundary | Valid JSON, bad types, unknown fields, oversized body, extra JSON object, invalid identifiers, unknown routes, and unsupported methods follow the common status/error contract. |
| Request IDs | Valid IDs are echoed/forwarded; invalid/missing IDs are replaced; responses and logs share the selected ID; tokens and credentials never appear in logs. |
| Auth | Explicit fixture credentials log in; wrong password/user fails; malformed, tampered, unknown-version, and expired tokens fail; a valid token returns the expected subject/expiry. |
| Users | `user-1` is deterministic; unknown users return `404`. |
| Inventory | Stock lookup, successful decrement, insufficient-stock rejection, concurrent reservation safety, successful replay, different-payload conflict, and in-flight duplicate conflict. |
| Notifications | Acceptance is visibly simulated; replay returns the same ID; configured failure returns `503` without external delivery. |
| Orders | Successful creation/read; input validation; inventory rejection; reservation timeout/unknown-outcome retry with the same key; no second decrement; notification failure produces one created order with `FAILED`; successful replay causes no new effects. |
| Gateway | Login and protected reads/writes reach the intended downstream services; auth failure blocks calls; public `userId` and caller identity headers cannot impersonate another user; user/order ownership checks hold; dependency failures/deadlines map correctly. |
| Telemetry | Known traffic changes real counters/histograms; labels remain bounded; operational traffic can be excluded; histogram buckets support inspecting 250 ms. |

Use focused handler tests and real local HTTP servers where possible. Use controlled stubs only at a boundary where an actual downstream service must be made unavailable, slow, or malformed. Run the race detector for shared-state/concurrent handler work. Record the actual repository commands once implemented; do not mark unrun checks as passing.

## Integration flow review

### Login and read

1. Submit explicit demo credentials to gateway `/api/login`; gateway calls auth `/login`.
2. Use the returned token for gateway `/api/users/user-1`; gateway calls auth `/verify`, checks the path identity, then calls users `/users/user-1`.
3. Confirm the fixed user response and one request ID across the second request's hops. Invalid auth must not call users. A missing users service must produce the mapped gateway error.

### Order creation and replay

1. Authenticate and submit `{"sku":"widget-1","quantity":1}` to gateway `/api/orders` with one stable `Idempotency-Key`.
2. Gateway verifies the token and adds `userId: "user-1"`; orders claims the intent before inventory reservation and then simulated notification acceptance.
3. Confirm one created order, one stock decrement, and matching reservation/notification intent keys. Read that order through the gateway.
4. Replay the same key/body and confirm the same order and unchanged stock. Reuse with a changed quantity and expect conflict. Exercise an in-flight duplicate and verify it cannot perform a second reservation.
5. Restart in a fresh fixture environment with notifications configured to fail. Confirm creation still succeeds with `notificationStatus: "FAILED"`; a replay must not reserve stock again.
6. Exercise an uncertain reservation outcome: inventory accepts the request but its response is lost/delayed. Retry only with the original key and verify the reservation is replayed rather than duplicated within that inventory process lifetime.

Use one replica of each stateful fixture service for write-semantics integration checks. A multi-replica fixture deployment cannot establish shared stock/idempotency guarantees.

## Fixed read-only capacity workload

Use `GET /api/orders/order-demo` through ingress with a valid bearer token, no request body, and no write side effects. The successful response must identify `order-demo`, `user-1`, `widget-1`, quantity `1`, and status `CREATED`. This exercises gateway → auth → orders. Label it as the authenticated order-read workload, not all service capacity or order-creation throughput.

Issue the token during test setup, outside measured business requests. Choose an unexpired token for the whole test; default lifetime is 900 seconds, so keep a single run below that lifetime or document a deliberate bounded refresh outside the measured steady window. Do not place tokens or passwords in committed scripts/evidence. Keep connection reuse, response checks, endpoint, payload, authentication, and generator placement fixed across comparable trials.

For the 2,000 successful requests/second and p99 below 250 ms goal, use an arrival-rate scenario with explicit warm-up and HPA ramp-up, followed by at least five measured steady minutes. Count requests at the gateway once. Record successful achieved rate, p99 with summary output enabled, HTTP failures, failed business checks, timeouts, and dropped iterations. Start with an error threshold below 1%; publish the observed rate and errors together. A generator that cannot deliver the configured rate does not prove cluster capacity.

## Rollout checks

Run steady business traffic before, throughout, and after an actual image-reference change. Keep sufficient baseline and post-rollout samples to expose connection draining and readiness issues. Require zero failed HTTP samples, business checks, timeouts, and dropped iterations for the zero-downtime trial. Confirm the expected image digest and deployment revision became ready. Keep failures as evidence rather than discarding them.

Run at least five comparable trials for a rollout-duration claim. Measure deployment-reference commit → expected revision healthy/synced in ArgoCD and available in every targeted Deployment, with an observer started before the commit and synchronized clocks. Save each duration, median, and maximum. Measure source merge → ready separately because it includes CI builds/publication; Kubernetes rollout-only duration is a third distinct measure.

## Image measurements

For each service build naive and final images from the same source revision for the same CPU architecture/platform. Retain exact local image byte sizes, IDs, base references, source SHA, build commands, and tool versions. Calculate `(naive_bytes - final_bytes) / naive_bytes * 100` for six matched pairs. Keep registry compressed sizes separate. Verify both image variants can run the operational endpoints; check shutdown and non-root runtime behavior for final images.

Run `make container-check IMAGE_PLATFORM=linux/arm64 IMAGE_OUTPUT=.cache/container-<new-run>` on an ARM64 engine, or select `linux/amd64` on an x86-64 engine. This enforces naive measurements/tests before distroless measurements/tests and writes matched comparison reports. `make container-helper-tests` covers measurement integrity, immutable runtime references, privacy, and cleanup without Docker. See [container instructions](containers.md) for exact size-field definitions, prerequisites, runtime assertions, and CI behavior.

## Evidence directory

Use `docs/evidence/<run-id>/` for a distinct run, including unsuccessful trials. Preserve:

- UTC start/end timestamps; source SHA, deployment SHA, test revision, and image digests.
- Environment, tool versions, architecture, node/generator capacity and placement, replica/HPA settings, and resource requests/limits.
- Exact command arguments with secrets removed; scenario settings, warm-up/ramp/steady durations, and endpoint/business checks.
- Raw k6 summaries/time series, Kubernetes/ArgoCD state/events, HPA history, size inspection output, and any dashboard capture.
- A short result file naming passed, failed, and unrun checks, observed values, calculations, and limits. Link source data for every reported metric.

A fresh workspace may have no Git commit yet: record an explicit uncommitted source state and a content manifest, and do not represent it as immutable revision evidence. Screenshots illustrate a measured run; raw output supports its figures. Exclude keys, passwords, tokens, account identifiers not needed for reproduction, and personal data from committed artifacts.

## Honest completion rules

Static chart/workflow/Terraform validation does not prove a deployment, cloud apply, autoscaling event, or rollout occurred. A finite successful traffic trial demonstrates the observed test window. If hardware, a missing tool, a remote repository, or cloud authorization blocks verification, record that blocker and leave the affected task/check incomplete.
