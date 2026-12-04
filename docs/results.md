# Measured results

These records come from earlier development revisions, on the environments listed with each test. The public source snapshot has its own Git revision. Selected run data and summaries accompany the reported measurements.

## Matched container measurements

Each pair uses the same production source, compiler/build flags and platform; both Dockerfiles pin their selected base images. The following values are **Docker Engine image-list `.Size` bytes**, including that engine's storage accounting, not compressed registry transfer sizes or unique disk consumption. Reduction is `(naive − distroless) / naive × 100`. Shared layers prevent summing these differences into unique disk savings. [Measurement definition and pair identities](evidence/2026-11-24-container-checkpoint/verified-arm64/image-sizes.json).

| Service | Naive bytes, raw image-list response | Distroless bytes, raw image-list response | Reduction |
| --- | ---: | ---: | ---: |
| gateway | [1,444,725,972](evidence/2026-11-24-container-checkpoint/verified-arm64/image-list/naive-gateway.json) | [16,713,084](evidence/2026-11-24-container-checkpoint/verified-arm64/image-list/distroless-gateway.json) | 98.843166% |
| auth | [1,443,758,847](evidence/2026-11-24-container-checkpoint/verified-arm64/image-list/naive-auth.json) | [15,974,973](evidence/2026-11-24-container-checkpoint/verified-arm64/image-list/distroless-auth.json) | 98.893515% |
| users | [1,443,686,192](evidence/2026-11-24-container-checkpoint/verified-arm64/image-list/naive-users.json) | [15,956,386](evidence/2026-11-24-container-checkpoint/verified-arm64/image-list/distroless-users.json) | 98.894747% |
| orders | [1,444,582,422](evidence/2026-11-24-container-checkpoint/verified-arm64/image-list/naive-orders.json) | [16,643,475](evidence/2026-11-24-container-checkpoint/verified-arm64/image-list/distroless-orders.json) | 98.847869% |
| inventory | [1,443,737,114](evidence/2026-11-24-container-checkpoint/verified-arm64/image-list/naive-inventory.json) | [15,973,637](evidence/2026-11-24-container-checkpoint/verified-arm64/image-list/distroless-inventory.json) | 98.893591% |
| notifications | [1,443,722,726](evidence/2026-11-24-container-checkpoint/verified-arm64/image-list/naive-notifications.json) | [15,973,209](evidence/2026-11-24-container-checkpoint/verified-arm64/image-list/distroless-notifications.json) | 98.893610% |

## Repeated gateway GitOps rollouts

Five native Linux AMD64 trials switched the gateway between two cached immutable image digests. Each scheduled 25 authenticated seeded-order reads/s for 180 seconds, with 120 allocated virtual users. Timing starts at the deployment-reference commit and ends at the first observation of the intended ArgoCD revision and ready workloads.

| Trial | Commit to observed readiness (s) | Correct reads | Evidence |
| --- | ---: | ---: | --- |
| 1 | 28.347101 | 4,501 | [Result](evidence/2026-11-26-local-evidence/attempt-01/rollout-01/result.json), [k6 summary](evidence/2026-11-26-local-evidence/attempt-01/rollout-01/k6-summary.json) |
| 2 | 44.005090 | 4,501 | [Result](evidence/2026-11-26-local-evidence/attempt-01/rollout-02/result.json), [k6 summary](evidence/2026-11-26-local-evidence/attempt-01/rollout-02/k6-summary.json) |
| 3 | 44.430448 | 4,501 | [Result](evidence/2026-11-26-local-evidence/attempt-01/rollout-03/result.json), [k6 summary](evidence/2026-11-26-local-evidence/attempt-01/rollout-03/k6-summary.json) |
| 4 | 34.334231 | 4,501 | [Result](evidence/2026-11-26-local-evidence/attempt-01/rollout-04/result.json), [k6 summary](evidence/2026-11-26-local-evidence/attempt-01/rollout-04/k6-summary.json) |
| 5 | 17.480525 | 4,501 | [Result](evidence/2026-11-26-local-evidence/attempt-01/rollout-05/result.json), [k6 summary](evidence/2026-11-26-local-evidence/attempt-01/rollout-05/k6-summary.json) |

Median **34.334231 s**, maximum **44.430448 s**. All **22,505** reads were correct, with zero HTTP or business failures, failed checks, timeouts or drops. The parent run later failed its capacity accounting gate. These timings cover the gateway rollout window and exclude build and publication. [Rollout aggregate](evidence/2026-11-26-local-evidence/attempt-01/rollout-summary.json), [parent run](evidence/2026-11-26-local-evidence/attempt-01/result.json), [recorded replay](media/README.md).

## Autoscaling

One native AMD64 CPU scaling trial held 300 scheduled reads/s for 180 seconds and completed **64,350** correct reads across the full workload, with zero failures, timeouts or drops. Gateway and orders scaled to four desired replicas and recovered to baseline with Git ownership intact. [Scaling and recovery result](evidence/2026-11-26-autoscaling/attempt-05/result.json), [k6 summary](evidence/2026-11-26-autoscaling/attempt-05/k6-summary.json).

## Deployment and Git revert

A disposable ARM64 kind environment ran six services and seven ArgoCD Applications. Three verified states show the gateway header timeout changing from 5s to 6s and returning to 5s after an actual Git revert. The baseline tree was restored exactly. The separate 90-second authenticated read check after the revert completed **2,251** correct reads with zero failures, timeouts or drops. [Selected fields from the Git revert receipt](evidence/2026-11-27-local-reproduction/attempt-05-verified/git-revert-summary.json), [post-revert k6 summary](evidence/2026-11-27-local-reproduction/attempt-05-verified/load-summary.json).

## Capacity and monitoring

The capacity tests targeted 2,000 correct reads/s with p99 below 250 ms. The highest measured correct throughput across the five-minute attempts was **870.85 reads/s**, **2.91 s p99** and **332,951 dropped arrivals**. The Grafana image in the README comes from a separate run on the ARM64 Mac and shows server-side traffic, latency, and scaling. [Capacity analysis](evidence/2026-11-30-capacity-optimization/attempt-05-pool/performance/capacity/analysis.json), [k6 summary](evidence/2026-11-30-capacity-optimization/attempt-05-pool/performance/capacity/k6-summary.json), [Grafana capture](evidence/2026-11-30-capacity-optimization/attempt-09-headroom/performance/capacity-live-grafana.png).

A separate ARM64 kind campaign targeted 1,000 correct reads/s. It used Mac-hosted k6 with four or six guest CPUs, plus one guest-side k6 trial. The five-minute steady window followed 30 seconds of warmup and 60 seconds of ramp. Both valid attempts missed the numerical gate.

| Trial | Correct reads/s | p99 | Steady drops | Evidence |
| --- | ---: | ---: | ---: | --- |
| Host k6, four guest CPUs | 870.22 | 1.88 s | 33,450 | [Analysis](evidence/2026-12-03-local-1k-capacity/attempt-02/performance/analysis.json), [k6](evidence/2026-12-03-local-1k-capacity/attempt-02/performance/k6-summary.json) |
| Guest k6 | Unqualified | 4.21 s | 99,630 | The validator counted 300,010 arrivals against 300,000 expected. [k6](evidence/2026-12-03-local-1k-capacity/attempt-03-guest/performance/k6-summary.json) |
| Host k6, six guest CPUs | 822.30 | 2.72 s | 47,207 | [Analysis](evidence/2026-12-03-local-1k-capacity/attempt-04/performance/analysis.json), [k6](evidence/2026-12-03-local-1k-capacity/attempt-04/performance/k6-summary.json) |

The hosted native recovery replay remains open. The project exercised local Kubernetes and did not provision AWS resources.
