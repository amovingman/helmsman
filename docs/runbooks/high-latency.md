# Gateway high business latency

`HelmsmanGatewayHighLatency` means gateway business histogram p99 has exceeded
0.25 seconds over a five-minute window, with at least one business request per
second, for five minutes. This is an initial operating policy, not a measured
SLO. Histogram p99 is interpolated between bucket boundaries; it is not an exact
request duration. Operational routes are excluded. No external paging receiver is
configured by this rule.

1. Open **Helmsman service overview** (`helmsman-overview`) and compare gateway
   business p99, request rate, 5xx fraction, Deployment readiness, and HPA bounds.
   Inspect downstream service latency to locate the slow hop:

   ```promql
   histogram_quantile(0.99,
     sum by (service, le) (
       rate(http_request_duration_seconds_bucket{job="helmsman-services",namespace="helmsman",route!~"/healthz|/readyz|/metrics"}[5m])
     )
   )
   ```

   An idle histogram produces an undefined raw quantile. The dashboard displays
   zero only for an existing idle histogram; missing data remains absent. Check
   Prometheus target health and business request rate before judging recovery.
2. Inspect `kubectl -n helmsman get deploy,pods,hpa` and
   `kubectl -n helmsman top pods`. Compare desired with ready replicas, inspect
   scheduling/readiness events, and check whether an HPA is already at its maximum.
   Review gateway and affected dependency logs for timeouts using correlated
   `requestId` values. Check shared host saturation and current traffic before
   increasing capacity; desired replicas alone do not prove available capacity.
3. If a release introduced the slowdown, follow the
   [Git-driven rollback runbook](gitops.md). Keep changes in the owned Git profile;
   do not mask a slow dependency by raising thresholds or unbounded retries.
   For fixture workloads, remember that storage is in memory and replica-local;
   do not interpret a successful read as proof of durable write-path behavior.
4. Confirm successful controlled business traffic, p99 below 0.25 seconds over the
   five-minute window, healthy ready replicas, and an inactive alert. Below one
   request/second the alert is inhibited; traffic stopping alone is not recovery.
   Preserve raw bucket/count queries, workload, capacity, revision, and timestamps.

Escalate to the Helmsman project owner/operator if capacity, dependency deadlines,
or the last release cannot explain the regression, or rollback does not restore
latency. Supply affected routes/services and sanitized request IDs; omit tokens
and secret values. Verify notification routing before unattended paging.
