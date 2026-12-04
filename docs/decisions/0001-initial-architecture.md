# ADR-0001: Use small HTTP services and explicit deployment fixtures

## Status

Accepted for the initial implementation. Revisit before adding real data or multi-replica write guarantees.

## Date

2026-11-24

## Context

Helmsman's purpose is to demonstrate repeatable container builds, GitOps delivery, rolling updates, CPU autoscaling, and measured operational behavior for six Go services. A database, external notification provider, and production identity system would introduce costs and failure modes beyond the first deployment exercise.

The workspace currently has no supplied remote repository identity. Shared conventions must be fixed before independent service work can proceed.

## Decision

- Use one root Go module named `helmsman` until a real remote module path is chosen. Use the Go standard library for HTTP/JSON, timeouts, logging, signals, synchronization, and the demo token primitive. Keep service handlers in their service directories and only small common infrastructure helpers under `internal/`.
- Use HTTP/JSON between gateway, auth, users, orders, inventory, and notifications. The gateway is the only public business entry point; it verifies credentials through auth and derives identity from the verified token.
- Use deterministic fixture identities/data and mutex-protected per-process state. Keep order/reservation idempotency records for the process lifetime; guard payload equality and in-flight duplicates. Preserve the initiating key when a reservation outcome is unknown.
- Use an explicitly versioned HMAC-SHA256 demo token with subject/expiry claims. Require signing material and the demo password through environment configuration. There is no committed signing key or password default.
- Send no external notifications. A notification failure leaves a successfully reserved order created with a visible failed notification status. Do not retry a completed order's side effects on a replay.
- Keep the first deployment layout in one Git repository, with a shared reusable Helm chart and per-service values. GitHub Actions publishes immutable image references and changes desired state in Git; ArgoCD reconciles releases. Terraform owns the temporary VPC/EKS environment.
- Use kind for local cluster work, distroless final images, and reproducible measurement scripts. Preserve naive images as reproducible size baselines. Tool and add-on versions are selected and recorded when installed, after checking official sources.

## Alternatives considered

| Alternative | Why defer it |
| --- | --- |
| gRPC | HTTP gives direct curl diagnostics and simple test traffic; no measured need for a second protocol exists yet. |
| Database-backed orders/inventory | Would improve shared state but expand the exercise into data migrations, credentials, and consistency design. Add it before claiming durable or globally idempotent writes. |
| Production identity provider or JWT ecosystem | Valuable for real users; this fixture identity only needs to exercise authenticated service calls. The custom demo token is intentionally narrow and is not presented as a production auth recommendation. |
| Real email/message delivery | Adds external side effects and permissions while providing little value for rollout measurement. |
| Separate source/deployment repositories | Adds coordination and write credentials. Split later if access policy or operational needs justify it. |
| Duplicated charts per service | Makes rollout settings and probes drift; values should express the service differences. |

## Consequences

Local success/failure paths are cheap to reproduce, and service workers can implement against [one API contract](../api.md). Reads of seeded fixtures are stable across replicas, which makes them suitable for controlled capacity tests.

Writes are not durable and idempotency/stock are not shared across replicas or restarts. An orders crash after inventory applied a reservation can orphan it. Notification acceptance is simulated. Tokens expire, and rotating signing material invalidates existing tokens. Internal services assume trusted private callers and require additional isolation for a real deployment.

Performance results must name the exact read or write workload and environment. They demonstrate the measured test, not production security, consistent distributed transactions, or an unlimited availability guarantee. A cloud apply remains a separate billable action requiring concrete scope and authorization.

## Follow-up triggers

Write a new ADR before introducing shared durable storage, a production authentication system, external side effects, gRPC, a split deployment repository, or new ownership boundaries between Terraform and ArgoCD.
