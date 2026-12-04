# Local Kubernetes checkpoint

This checkpoint uses one reusable chart for six application releases in the `helmsman` namespace. Gateway has two replicas for the rollout trial. Auth, users, orders, inventory, and notifications each have one; fixture writes and idempotency records are process-local. Traefik runs separately in `helmsman-platform`, and metrics-server runs in `kube-system`. Platform Deployments are excluded from the six-service count.

## Prerequisites and commands

Use a Linux Docker engine with Buildx, Git, Make, Python 3.9+, curl, Ruby 2.6+ (standard YAML/JSON libraries for render assertions), and Node 18+ (the k6 summary privacy regression). The checksum-pinned installer supports Darwin ARM64 and Linux AMD64. Tooling is local to `.tools/platform/bin`; it does not replace system binaries.

```sh
make platform-tools
make chart-check
make cluster-up
make cluster-status
# Use a fresh output directory for every checkpoint trial.
make cluster-check KUBERNETES_OUTPUT=.cache/kubernetes-my-run
```

`cluster-check` ensures the owned cluster is deployed, changes a gateway ConfigMap value and proves a new ready revision, verifies the complete business flow through ingress, checks live CPU metrics, builds and loads a distinct gateway image, then runs authenticated k6 traffic throughout its Helm rollout. Failed evidence is preserved; rerun with a different output directory after correcting the problem.

The local run used the dedicated Colima `helmsman` engine, with 4 CPUs, 2 GiB assigned RAM in the passing trial, and a 30 GiB disk on an 8 GiB ARM64 host. Earlier 4 GiB runs and their failures are preserved in the [measured results](../results.md). To select that existing engine without changing the global context:

```sh
export DOCKER_HOST="unix://${HOME}/.colima/helmsman/docker.sock"
export DOCKER_CONFIG="$PWD/.tools/docker-config"
```

The Docker config above contains the project-local Buildx plugin from the container checkpoint. A different working Docker/Buildx installation also works. If host DNS cannot resolve the official tool download sites, `python3 scripts/install-platform-tools.py --via-docker` downloads the same checksum-pinned files using curl in the pinned Go image, without host mounts.

kind uses `.cache/helmsman-kubeconfig`, context `kind-helmsman`, and cluster name `helmsman`. Commands pass that private kubeconfig explicitly. The scripts do not select or modify a global Kubernetes context. Bootstrap tracks the owning engine/node, refuses unrelated clusters/namespaces, and serializes provisioning operations. Build inputs are fingerprinted so a changed source tree cannot silently reuse an older application tag.

## Ingress, configuration, and credentials

Gateway ingress listens at `http://127.0.0.1:8088` with Host `helmsman.local`. kind maps host loopback port 8088 to Traefik NodePort 30080; only gateway receives an application Ingress. Tests set the Host header explicitly, so no hosts-file edit is required.

Auth credentials are generated locally, stored with mode 0600 in `.cache/helmsman-local/credentials.json`, and sent to Kubernetes over stdin. Auth's `existingSecret: helmsman-auth` references them; Helm values and ConfigMaps contain no credential material. The kubeconfig is also mode 0600. Neither private file belongs in Git, evidence, or a CI artifact. The complete-checkpoint helper inherits credentials into its child tests without including them in command arguments or saved login responses.

Per-service values live under `deploy/<service>/values.yaml`. The bootstrap overrides the placeholder image tag with its recorded local build reference and loads those images into kind. Kubernetes resources, probe/security settings, ConfigMap checksums, duration/grace constraints, and image options are described in [the chart guide](../../charts/helmsman-service/README.md).

Before functional request/log correlation, the verifier waits up to 45 seconds for terminating predecessors to disappear and a settled seven-pod baseline.

Readiness fails immediately when the Go process receives SIGTERM, while the five-second drain interval lets existing routing updates finish. The ten-second shutdown budget plus drain and margin fits the 25-second Kubernetes grace period. The chart uses HTTP probes, `maxUnavailable: 0`, `maxSurge: 1`, and two seconds of minimum readiness. Distroless images need no shell or exec-based hook. A ConfigMap change updates the pod-template checksum and triggers a rollout.

## What the checks establish

- Exactly six named application Deployments, seven ready application pods, expected actual image IDs, and the rendered lifecycle/security/resource settings.
- Health/readiness/metrics on every service; login, user/seeded-order reads, order creation/read/replay, conflicts and auth rejection through real gateway ingress; one stock decrement per accepted intent.
- Correlated request IDs and business metrics across the actual pods, including both gateway replicas. Port-forwards are loopback-only and cleaned up on success or failure.
- Valid CPU/memory quantities for the application pods from the Kubernetes resource metrics API. This prepares for HPA work; it does not prove autoscaling.
- A real gateway image-reference and runtime image-ID change while k6 repeatedly reads the seeded authenticated order. The candidate rebuild keeps the same application source and changes an OCI rollout label to produce a different immutable image identity. It exercises replacement and draining without changing fixture behavior.

The rollout workload is a modest 25 requests/second for 90 seconds, with at least ten seconds before the mutation and ten seconds after the expected revision becomes ready. It checks the full business response, HTTP failures, failed checks, timeouts, dropped iterations, exact completed-request count, and actual ready image identities. Raw summaries, timeline, events, versions, command times, and failures are retained. One successful local trial supports its observed window; it establishes neither a capacity result nor the five comparable GitOps trials required for a rollout-duration résumé claim.

The generator allocates all 30 workers before the measured window. A preserved earlier trial exhausted ten preallocated workers during a latency spike and dropped scheduled iterations; dynamic allocation did not rescue those samples. k6 can schedule one iteration at the duration boundary, so the verifier accepts 2250 or 2251 reads only when completed iterations, successful requests, and passed checks agree exactly, with zero failures or drops. The separate smoke run requires exactly ten. Summary export includes raw metrics, state, and check groups; it omits k6 setup data containing the login token. See [arrival-rate worker allocation](https://grafana.com/docs/k6/latest/using-k6/scenarios/concepts/arrival-rate-vu-allocation/) and [the pinned executor implementation](https://github.com/grafana/k6/blob/v2.4.0/lib/executor/constant_arrival_rate.go).

## Local-only platform configuration

The selected versions are kind 0.33.0, Kubernetes 1.36.4, Helm 4.3.2, kubectl 1.36.4, k6 2.4.0, Traefik 3.8.0, and metrics-server 0.9.1. kind's node and both controller images are digest-pinned. The exact upstream metrics-server manifest and its source checksum are preserved next to the local overlay.

The metrics-server overlay disables kubelet certificate verification for kind's local serving certificates. It belongs only to this disposable local environment. EKS needs its own verified configuration. Traefik watches application resources only in `helmsman`; its cluster permissions read Nodes and IngressClasses. The Ingress NGINX controller was retired in 2026, so this checkpoint uses Traefik.

Sources: [kind release and node digests](https://github.com/kubernetes-sigs/kind/releases/tag/v0.33.0), [kind port mappings](https://kind.sigs.k8s.io/docs/user/configuration/#extra-port-mappings), [Helm schema files](https://helm.sh/docs/topics/charts/#schema-files), [Kubernetes rolling updates](https://kubernetes.io/docs/concepts/workloads/controllers/deployment/#rolling-update-deployment), [Traefik 3.8 ingress provider](https://github.com/traefik/traefik/blob/v3.8.0/docs/content/reference/install-configuration/providers/kubernetes/kubernetes-ingress.md), [metrics-server 0.9.1 compatibility and requirements](https://github.com/kubernetes-sigs/metrics-server/blob/v0.9.1/README.md), [Ingress NGINX retirement](https://kubernetes.io/blog/2025/11/11/ingress-nginx-retirement/), and [k6 arrival-rate executor](https://grafana.com/docs/k6/latest/using-k6/scenarios/executors/constant-arrival-rate/).

## Evidence, CI, and cleanup

The checkpoint helper writes safe results only to the requested output directory. Private state stays under `.cache/helmsman-local` and `.cache/helmsman-kubeconfig`. The historical CI workflow ran the checkpoint on Linux AMD64 and deleted its owned temporary cluster after capture. Local ARM64 and CI AMD64 results remain separate.

To remove the local cluster explicitly:

```sh
make cluster-down
```

Deletion verifies the original Docker engine and node ownership first. It does not prune Docker images, stop other profiles, or remove unrelated clusters. Keep evidence before deleting the cluster. A later `make cluster-up` rebuilds/reloads the desired images and starts fresh process-local fixtures. GitOps reconciliation, image publication, HPAs and monitoring have separate [recorded results](../results.md). This manual Helm checkpoint precedes ArgoCD ownership; once ArgoCD owns the applications, change Git for routine releases. The showcase uses local hardware.
