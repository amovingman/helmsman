# Local observability and evidence

The platform answers four questions: are all application pods scraped, which business requests fail or slow down, do replica counts match the autoscalers, and can each alert enter and leave firing state? Request counters and latency histograms already exist in the six Go services; monitoring consumes their bounded service/method/route/status-class labels.

Runtime acceptance is recorded in [the results](results.md). Prepared configuration and passing query tests alone do not prove a working monitoring installation.

## Service telemetry contract

### Metrics

Every running service exposes Prometheus text at `GET /metrics` without business authentication. Metrics are local to that process and reset when it restarts. Each process owns its own concurrency-safe registry.

| Metric | Purpose |
| --- | --- |
| `helmsman_service_info{service}` | Service identity |
| `http_requests_total{service,method,route,status_class}` | Completed requests, including error responses |
| `http_request_duration_seconds_bucket{service,method,route,status_class,le}` | Cumulative latency histogram buckets |
| `http_request_duration_seconds_sum` / `_count` | Duration sum and observation count for the same labels |

Finite duration buckets are 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, and 10 seconds, followed by `+Inf`. Routes are registered templates such as `/api/users/{id}`. Unrecognized paths become `unmatched`; unrecognized methods become `OTHER`. No raw user IDs, request IDs, tokens, query strings, or error messages enter labels.

Operational routes have their own labels. Exclude `/healthz`, `/readyz`, and `/metrics` when calculating business throughput or latency. Count gateway requests once rather than summing downstream work. The monitoring platform below consumes this exposition; functional tests also inspect the actual text emitted by each service.

### Logs and correlation

HTTP events are JSON objects with `event: "http_request"`, `entryPoint: "http"`, `service`, `requestId`, normalized `method` and `route`, numeric `status`, and `durationSeconds`. Request bodies, signing keys, passwords, bearer tokens, and raw URLs are excluded. Lifecycle events report startup, draining, and stop separately.

The gateway normalizes `X-Request-ID`, forwards it to auth and users, and echoes it in the response. The three-process smoke test uses a dedicated ID for one authenticated read and requires matching business events at gateway `/api/users/{id}`, auth `/verify`, and users `/users/{id}`. Probe logs cannot satisfy those checks. It also checks that the generated password, signing key, and token do not occur in captured logs.

Order creation propagates the same request ID through gateway → auth/orders → inventory/notifications. The six-process test checks the expected route, method, and status at every hop; a separate user lookup exercises users. The workload covers six services rather than claiming each order request calls all six. Captured live metrics and safe JSON logs are included in the six-service checkpoint evidence.

### Functional verification

Run `make check` for unit/integration/race coverage and all process smoke tests, `make smoke-read` for the three-service read flow, or `make smoke-six` for order scenarios across six processes. The tests exercise success, replay, changed-payload conflicts, rejected authentication, denied ownership, dependency loss, bounded labels, histogram counts, and safe log correlation. Reservation/notification attempt counts are checked across all status classes so an extra failed attempt cannot hide behind unchanged stock.

These functional checks do not establish a request-rate, p99, or zero-downtime rollout claim. Load and rollout claims require their separate Kubernetes and k6 evidence under [the test procedure](testing.md).

## Components and boundaries

`deploy/platform/monitoring/` contains pinned Prometheus 3.16.0, Grafana 13.3.2 and kube-state-metrics 2.20.0 images. [The image lock](../deploy/platform/monitoring/image-lock.json) records immutable multi-platform digests and official sources. Grafana uses `/api/health` for dependency readiness and `/healthz` for process liveness, with a bounded 180-second startup probe. This keeps database/internal-API readiness failures from restarting its web process; readiness still blocks unhealthy traffic. [Pinned endpoint implementation](https://github.com/grafana/grafana/blob/v13.3.2/pkg/api/http_server.go#L736-L798).

Grafana enables SQLite WAL so its main and unified-resource connection pools can read while another connection writes. The local PVC remains single-pod/Recreate; WAL still permits only one writer. The Mac collector verifies the mounted configuration hash and actual SQLite journal metadata before load. The the WAL-enabled Mac profile passed actual capture and recovery; background host activity also varied, so this does not prove WAL caused the improvement. [Pinned connection setup](https://github.com/grafana/grafana/blob/v13.3.2/pkg/services/sqlstore/database_config.go#L194), [SQLite WAL](https://sqlite.org/wal.html).

Prometheus discovers ready HTTP pods only in `helmsman`; every expected pod must have its own healthy scrape target. Service DNS load balancing is not used for application metrics. KSM reads only pods, Deployments and HPAs in that namespace.

Platform workloads live in `helmsman-monitoring`. Discovery Roles stay in `helmsman`; service accounts cannot read Secrets or mutate application resources. Grafana has no Kubernetes token. All platform containers run without root, privilege escalation or capabilities, with read-only roots and restricted Pod Security. Bootstrap owns the namespace and generates Grafana's random admin Secret privately, outside Git and evidence.

The separate monitoring Application reconciles versioned platform resources. The local test source is an owned Git mirror. The manifest also preserves the source used for the original private delivery pipeline. The existing seven application Applications and six application Deployments remain the release inventory.

The local storage profile uses kind's `standard` local-path StorageClass and two 1-GiB PVCs. Prometheus retains six hours with a 256-MB TSDB retention limit. These volumes survive platform Pod restarts, but disappear with the temporary cluster. This is local evidence storage, not durable production storage or an EKS storage configuration. The retained two-GiB ARM64 VM is not changed by the native gate; fresh AMD64 CI records its actual capacity.

All services are ClusterIP-only. Native forwards bind loopback. Grafana permits anonymous Viewer access for the owned private test environment; its admin password remains private. Analytics, plugin installation/update checks and public-key downloads are disabled. The full pinned Grafana image must supply its bundled Prometheus plugin; the runtime gate checks real data-source queries.

## Queries and dashboards

Business queries exclude `/healthz`, `/readyz` and `/metrics`. Request rate is in requests/second, server-error fraction is 5xx divided by all business responses, and latency uses `histogram_quantile` over the original cumulative histogram buckets. The 0.25-second bucket resolves the planned latency threshold. Missing 5xx series are filled with zero using the observed traffic series; absent traffic is not invented. A zero-traffic latency distribution can be undefined rather than zero milliseconds.

The provisioned [overview dashboard](../deploy/platform/monitoring/dashboards/helmsman-overview.json) shows five-minute request/error/p99 windows, namespace-wide ready Pod count, per-Deployment desired/ready replicas, and current/desired/min/max HPA counts. The Pod total deliberately ignores the service filter and excludes the platform namespace. Each runtime panel query is compared with a direct Prometheus query at the same explicit evaluation timestamp, then the real Grafana page is captured. A screenshot supplements raw values.

## Alert policy and safe verification

The [rules](../deploy/platform/monitoring/rules/helmsman.rules.yaml) initially page for gateway business 5xx fraction above 1% or histogram p99 above 0.25 seconds, each sustained for five minutes with at least one business request/second. These are initial operating goals, not demonstrated production SLOs. Each links to an actionable [error](runbooks/high-errors.md) or [latency](runbooks/high-latency.md) runbook. External notification delivery is not configured.

The native gate uses explicit temporary test thresholds of -1 and a ten-second duration while sending real correct business reads. These probes verify pending → firing → inactive state transitions; they do not simulate a real outage. The override is committed only to the owned Git mirror. Original policy bytes are restored through another Git commit. ConfigMaps mount as whole volumes; the internal Prometheus lifecycle endpoint reloads current Git-projected files without restarting Prometheus. The test checks unchanged process identity and both rules inactive under the restored production policy. The administrative TSDB API remains disabled. A local operator changing platform configuration must verify reload or restart behavior for that component rather than equating ConfigMap sync with runtime adoption.

## Verification commands

Static rendering and real PromQL behavior tests can use the existing dedicated Docker context:

```sh
PROMTOOL_DOCKER_CONTEXT=colima-helmsman make monitoring-helper-tests
make performance-helper-tests
```

The Docker test runner streams temporary public fixtures to the pinned Promtool image, without bind mounts or cluster calls. The real query cases explicitly skip when neither `PROMTOOL` nor `PROMTOOL_DOCKER_CONTEXT` is selected; CI sets the Docker runner so those checks run.

The trusted native `Monitoring gate` workflow invokes:

```sh
python3 scripts/check-monitoring.py --output .cache/monitoring
```

The historical native monitoring verifier requires the original private image packages. Use the [recorded Grafana capture](results.md#capacity-and-monitoring) to inspect the measured dashboard, or use the local tools above for the query and dashboard checks.

## Upstream references

- [Prometheus 3.16 configuration and Kubernetes discovery](https://prometheus.io/docs/prometheus/3.16/configuration/configuration/), [HTTP API](https://prometheus.io/docs/prometheus/latest/querying/api/), [rule testing](https://prometheus.io/docs/prometheus/latest/configuration/unit_testing_rules/).
- [Grafana provisioning](https://grafana.com/docs/grafana/latest/administration/provisioning/), [13.3.2 defaults](https://github.com/grafana/grafana/blob/v13.3.2/conf/defaults.ini), [data-source query API](https://grafana.com/docs/grafana/latest/developer-resources/api-reference/http-api/api-legacy/data_source/). Grafana 13 deprecates legacy API routes but explicitly retains their operation; the query adapter uses the documented supported routes and is tested against the pinned release.
- [KSM 2.20 CLI scope](https://github.com/kubernetes/kube-state-metrics/blob/v2.20.0/docs/developer/cli-arguments.md), [standard security/probes](https://github.com/kubernetes/kube-state-metrics/blob/v2.20.0/examples/standard/deployment.yaml).
