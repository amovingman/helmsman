# Helmsman

Helmsman is a local GitOps portfolio project. Six Go services share one Helm chart. The delivery pipeline builds immutable images and commits verified deployment references, and ArgoCD reconciles releases and Git reverts. The demo runs on an ARM64 Mac with **US$0 additional spend**. [Deployment and revert evidence](docs/results.md#deployment-and-git-revert).

## Quickstart

From the repository root, use Git, make, curl, Python 3.9+ and Go 1.27.4. The process demo runs from source and needs no Docker, GHCR access, or cloud credentials.

```sh
bash scripts/check-tools.sh --foundation
# If Go 1.27.4 is missing, run: bash scripts/install-go.sh
make fmt-check test vet smoke-six
```

The smoke test starts all six services on loopback, creates and reads a fixture order, verifies idempotent replay and simulated notification failure, and stops the processes. For deployment and rollback, follow the [local Kubernetes steps](#run-on-local-kubernetes) and the [local GitOps runbook](docs/runbooks/gitops.md). [Manual service configuration](docs/development.md).

## Architecture

```mermaid
flowchart LR
    Client[Client / k6] --> Ingress[Traefik]
    Ingress --> Gateway[gateway]
    Gateway --> Auth[auth]
    Gateway --> Users[users]
    Gateway --> Orders[orders]
    Orders -->|reserve stock on writes| Inventory[inventory]
    Orders -->|simulate delivery on writes| Notifications[notifications]
    Source[Git source] --> CI[Build / test / publish]
    CI --> Registry[GHCR: immutable digests]
    CI --> Desired[Git deployment references]
    Desired --> Argo[ArgoCD]
    Argo --> Apps[Six application Deployments]
    Registry --> Apps
    Prom[Prometheus] -->|scrapes metrics| Apps
    Grafana[Grafana] -->|queries| Prom
```

Applications live in `helmsman`; ArgoCD, ingress, CPU metrics and monitoring have separate platform ownership. Gateway has two replicas in the base profile; the other five services have one each. The opt-in gateway/orders HPAs use minima 2/1 and a maximum of four each. The shared chart provides HTTP probes, resource requests/limits, non-root containers and rolling updates with `maxUnavailable: 0`. HPA-managed Deployments omit fixed replicas from Git.

All services expose `/healthz`, `/readyz` and `/metrics`. The measured read workload is authenticated `GET /api/orders/order-demo` through gateway → auth → orders. Order writes additionally reserve inventory and accept a simulated notification. [API and fixture contracts](docs/api.md), [chart](charts/helmsman-service/README.md), [architecture decisions](docs/decisions/0001-initial-architecture.md).

## Measured results

| Recorded test | Actual result | Evidence |
| --- | --- | --- |
| Six matched container pairs | Multi-stage distroless builds reduced Docker-reported image sizes by **98.84–98.89%** per service on Linux ARM64. | [Exact image sizes](docs/results.md#matched-container-measurements) |
| Five gateway GitOps image rollouts | **44.43 s maximum** from deployment-reference commit to observed readiness. All **22,505** authenticated reads succeeded, with zero timeouts or dropped iterations. Each native AMD64 trial scheduled 25 reads/s for 180 s. | [Trial timings and traffic](docs/results.md#repeated-gateway-gitops-rollouts) |
| CPU autoscaling trial | Gateway and orders scaled to four desired replicas each and recovered to baseline. **64,350** correct reads with zero failures, timeouts or drops. The native AMD64 trial held 300 scheduled reads/s for 180 s. | [HPA and load evidence](docs/results.md#autoscaling) |
| Fresh local deployment and Git revert | Six services deployed on disposable ARM64 kind. Gateway header timeout changed 5s → 6s → 5s through Git. The 90-second post-revert test recorded **2,251** correct reads with zero failures, timeouts or drops. | [Deployment and revert evidence](docs/results.md#deployment-and-git-revert) |

The capacity tests missed the **2,000 successful requests/s with p99 below 250 ms** target. The highest measured correct throughput in the five-minute capacity attempts was **870.85 reads/s at 2.91 s p99**, with **332,951 dropped arrivals**. In a separate 1,000 scheduled reads/s trial, the best valid run delivered **870.22 correct reads/s at 1.88 s p99**, with **33,450 drops** during the five-minute steady window. [Raw capacity summary](docs/evidence/2026-11-30-capacity-optimization/attempt-05-pool/performance/capacity/analysis.json), [1,000/s trials](docs/results.md#capacity-and-monitoring), [full results](docs/results.md).

### Recorded rollout replay

![Animated replay of recorded native AMD64 gateway rollout observations](docs/media/gateway-rollout.gif)

This animation replays actual sampled observations from trial 1, including its image/Git revision changes. It is a sampled-data replay. That rollout passed, and the parent workflow later failed during capacity accounting. [Raw trial](docs/evidence/2026-11-26-local-evidence/attempt-01/rollout-01/result.json), [media provenance and regeneration](docs/media/README.md).

### Grafana during the Mac capacity attempt

![Real Grafana capture during the Mac steady-load window, showing traffic, errors, latency and scaling](docs/evidence/2026-11-30-capacity-optimization/attempt-09-headroom/performance/capacity-live-grafana.png)

All six panels displayed real data during the steady window. Grafana shows five-minute server-side rates and latency. The capacity report uses client-side measurements for throughput, timeouts and p99. [Capacity and monitoring results](docs/results.md#capacity-and-monitoring).

## Run on local Kubernetes

Use an existing local Linux Docker engine with Buildx, plus Ruby and Node for chart and summary checks. The pinned platform-tool installer supports Darwin ARM64 and Linux AMD64. Select the intended engine and check capacity before creating a cluster; [the local runbook](docs/runbooks/local-kubernetes.md) documents the demonstrated Colima profile and prerequisites.

For a **fresh bootstrap before ArgoCD owns the namespace**:

```sh
make platform-tools
make chart-check
make cluster-check KUBERNETES_OUTPUT=.cache/kubernetes-demo-01
make cluster-status
```

Use a new output directory for each run. The checkpoint builds/loads native images, deploys six services, verifies ingress/CPU metrics and business behavior, and records a loaded-image rollout. It retains the cluster. Once ArgoCD owns the applications, releases change Git; manual Helm deployment is refused. The private kubeconfig, generated credentials and ownership state stay under ignored `.cache/`.

Ingress is `http://127.0.0.1:8088` with Host `helmsman.local`; no hosts-file change is needed.

To exercise ArgoCD on an owned local cluster, use the same Docker engine and work through the [local GitOps runbook](docs/runbooks/gitops.md). The checkpoint uses an isolated Git fixture and source-built images.

```sh
make gitops-check GITOPS_OUTPUT=.cache/showcase-gitops-01
```

## Delivery, rollback and operations

The demonstrated delivery flow builds/tests once, promotes those bytes to private GHCR, then commits only verified image digests and receipts. ArgoCD tracks the exact deployment Git SHA. Routine rollback restores image references **and their receipts** through Git, followed by exact-image and business checks. The owned loopback Git fixture supports isolated delivery/rollback tests without changing GitHub main. [Delivery runbook](docs/delivery.md), [GitOps bootstrap/release/rollback](docs/runbooks/gitops.md).

The original delivery workflows are preserved as [readable examples](.github/workflow-examples/README.md). This showcase has a separate read-only source check for manual dispatch.

| Need | Procedure |
| --- | --- |
| Failed sync, wrong revision or bad release | [GitOps recovery and Git rollback](docs/runbooks/gitops.md) |
| Missing CPU metrics or HPA behavior | [Autoscaling runbook](docs/runbooks/autoscaling.md) |
| Errors or latency | [High errors](docs/runbooks/high-errors.md), [high latency](docs/runbooks/high-latency.md) |
| Metrics, dashboards and tested alerts | [Observability](docs/observability.md) |
| Workload definitions and evidence rules | [Testing](docs/testing.md) |
| Remove the owned local cluster | Export evidence, stop an active owned Git fixture as the GitOps runbook requires, then `make cluster-down` |

Cleanup verifies engine/node ownership and does not prune unrelated resources. Deleting kind loses application fixture data and cluster-local monitoring storage; the owned Git fixture and its host-side state are handled separately.

## Limits and remaining work

Fixture data, stock and idempotency records are process-local, reset on restart and are not shared across replicas. Tokens expire after 15 minutes; rotating the shared signing key invalidates them. Notifications send nothing externally. HMAC fixture identity and trusted internal endpoints are not production authentication or persistence. There is no exactly-once distributed transaction guarantee.

The native AMD64 ingress-recovery replay remains open. The demo ran on local hardware at zero additional cost. [Measured results](docs/results.md).

## Third-party notices

The vendored platform manifests carry their upstream licenses. [ArgoCD](third_party/argocd/README.md), [Metrics Server](third_party/metrics-server/README.md).
