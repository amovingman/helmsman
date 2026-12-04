# Gateway high business error fraction

`HelmsmanGatewayHighErrors` means gateway business responses have exceeded 1%
5xx over a five-minute rate window, with at least one business request per second,
for five minutes. This is an initial operating policy, not a measured SLO.
Operational routes are excluded. A 4xx authentication or validation response does
not count as a server error. Prometheus records alert state; no external paging
receiver is configured by this rule.

1. Open **Helmsman service overview** (`helmsman-overview`), select `gateway`, and
   compare business request rate, 5xx fraction, and ready/desired replicas. Check
   Prometheus targets first if the panels have no data; absence is not zero errors.
   Break down the failing requests in Prometheus:

   ```promql
   sum by (route, status_class) (
     rate(http_requests_total{job="helmsman-services",namespace="helmsman",service="gateway",route!~"/healthz|/readyz|/metrics"}[5m])
   )
   ```

2. Inspect `kubectl -n helmsman get deploy,pods,hpa` and recent gateway logs with
   `kubectl -n helmsman logs deployment/gateway --since=10m --tail=200`.
   Follow a failing `requestId` into auth, users, or orders and, when relevant,
   inventory and notifications. Check readiness, dependency timeouts, and ArgoCD
   reconciliation against the last known good revision. Do not publish tokens,
   request bodies, or secret values in incident evidence.
3. If a recent release caused the regression, use the Git-driven rollback in the
   [GitOps runbook](gitops.md); verify its target revision before reverting. If
   replica health or a dependency is the cause, repair that owned component and
   reconcile the fix through Git. Avoid repeated blind retries of write requests.
4. Confirm that the five-minute business 5xx fraction returns below 1%, expected
   traffic succeeds, ready replicas recover, and the alert becomes inactive.
   At traffic below one request/second the alert is inhibited by policy; use a
   controlled business smoke test to distinguish recovery from traffic stopping.
   Preserve timestamps, raw queries, revisions, and sanitized logs.

Escalate to the Helmsman project owner/operator if the first checks do not identify
a recoverable cause, or failures persist after rollback. Give the affected route,
revision, first failure time, and request IDs. Confirm notification routing before
relying on this rule for unattended paging.
