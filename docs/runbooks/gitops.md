# Local GitOps checkpoint

This runbook uses a disposable Git fixture so ArgoCD can reconcile the six local applications. See [the recorded deployment and revert](../results.md#deployment-and-git-revert) for the earlier ARM64 trial.

## Prerequisites and ownership

Start with the owned kind cluster from the [Kubernetes runbook](local-kubernetes.md),
including Traefik ingress, metrics-server, and the six available services. Use the
same Docker engine and project-local tools throughout. Helpers use the private
`.cache/helmsman-kubeconfig`, context `kind-helmsman`, and the cluster's recorded
engine/node ownership. They serialize cluster operations; do not run deployment,
load, or cleanup commands in parallel.

```sh
make platform-tools
make chart-check
make cluster-status
```

The headless control plane uses pinned ArgoCD **v3.6.3 Core**, with controller,
repository server, and Redis. The upstream ApplicationSet controller is scaled to
zero; no UI, API server, or Dex is required. Vendored upstream bytes, SHA256, and
multi-platform image digests live under `deploy/argocd/core/`. The local resource
bounds target the dedicated 2 GiB VM and must be checked against actual usage.

`helmsman-root` renders six `helmsman-<service>` child Applications. There are
**seven ArgoCD Applications and six application Deployments**. The child chart
uses each service's existing release name and committed values through the shared
Helm chart. Annotation tracking preserves the existing Helm instance labels and
selectors. Once activated, change application desired state in Git; the local
Helm deployment path must not overwrite ArgoCD-owned resources.

Bootstrap separately owns `argocd`, its control plane, AppProjects, and the root
Application. The root project allows only Applications in `argocd`; the service
project allows only Deployments, Services, ConfigMaps, and Ingresses in `helmsman`.
Both use exact source repository allowlists and prohibit cluster-scoped resources.
Bootstrap credentials, `helmsman-auth`, namespaces, Traefik, metrics-server, and
untracked resources are outside application pruning. AppProject policy does not
reduce the upstream controller's broad Kubernetes RBAC. Trusted repository write
access is required, especially for the root chart.

## Install and prepare source-versioned images

```sh
bash scripts/bootstrap-argocd.sh install
bash scripts/bootstrap-argocd.sh images
```

`install` checks ownership, applies the large CRDs with server-side apply, waits
for the three active control-plane workloads, updates Traefik's local ingress
status configuration, and creates an untracked pruning guard. `images` verifies
that current application build inputs match the full committed fingerprint in
`deploy/argocd/apps/values.yaml`, builds or verifies native ARM64/AMD64 images, and
loads them onto kind. It records architecture, source fingerprint, image tags,
Docker image/manifest IDs, and image configuration digests under ignored
`.cache/helmsman-gitops/`. Before activation it verifies the recorded Docker
identity again and checks the loaded kind image against its configuration digest.
Docker with the containerd image store can expose a manifest ID while CRI returns
a configuration digest; those distinct identities must not be compared as equals.

Each image uses `gitops-<architecture>-<fingerprint first 12 characters>`. A matching
full source label and architecture are required before reuse; changed build inputs
must not silently reuse an older tag. This local preload proves neither registry
publication nor CI delivery. P3.2 will publish tested immutable image references.

The root chart's committed values are `repoURL`, `targetRevision`,
`imageArchitecture`, `sourceFingerprint`, and `gatewayReadHeaderTimeout`. Bootstrap
passes the same repository/revision into both its root source and child-chart
parameters; native architecture comes from the verified images record.

Bootstrap commands accept `--output .cache/<fresh-directory>` to retain safe
per-step evidence. Failed installs record the blocked step and bounded
pod/event/CRD projections after rechecking ownership; they do not read Secrets,
container environments, or logs. The CI orchestrator includes these reports in
its safe output artifact.

## Exercise automatic reconciliation against real Git

Before publishing new checkpoint code, test an isolated committed snapshot under
`.cache/helmsman-gitops/`. It must be its own clean repository on `main`, with
private Git metadata rather than a linked worktree. Do not use the project checkout
as the test source. The checkpoint orchestrator prepares that snapshot and runs
the following stages; use a fresh evidence directory for every attempt.

```sh
make gitops-check GITOPS_OUTPUT=.cache/gitops-my-run
```

If GitHub is already active, the fixture gate refuses to redirect that running
installation into destructive drift/deletion tests. Use a fresh owned cluster for
a new fixture gate rather than bypassing the guard or reusing a retained release.

The orchestrator gives each snapshot a unique `source-<run-id>` directory and
retains its recorded path in `.cache/helmsman-gitops/fixture.json`. It also runs
the full six-service ingress/business verification after reconciliation. It
leaves the fixture running for inspection; stop it explicitly before kind.

The underlying commands, for an already prepared snapshot at the example path
below, are:

```sh
python3 scripts/gitops-fixture.py start --source .cache/helmsman-gitops/source
bash scripts/bootstrap-argocd.sh activate \
  --repo-url http://helmsman-git.helmsman-git.svc.cluster.local/helmsman.git \
  --revision main
python3 scripts/test-gitops.py \
  --repo .cache/helmsman-gitops/source --output .cache/gitops-manual-run
python3 scripts/gitops-fixture.py status
```

The fixture runs Git's smart-HTTP backend in a dedicated non-root container. Its
host endpoint binds an ephemeral loopback port; an owned Service/EndpointSlice in
`helmsman-git` provides the private in-cluster endpoint. The ignored fixture owns
its bare repository, container, volume, source clone, and identity record. Test
commits push only to that recorded loopback origin, never to the GitHub remote.
HTTP here is limited to this disposable local test environment.

Both root and children enable automated sync, self-healing, and pruning, with
`allowEmpty: false`, `PruneLast=true`, shared-resource checks, and bounded retries.
The local poll interval is 15 seconds without jitter, and the self-heal timeout is
5 seconds. The test performs no manual sync or refresh. It records these stages:

1. All seven Applications are Synced/Healthy on the intended SHA, and all six
   expected Deployments are available.
2. A fixture Git commit changes the gateway header timeout from 5s to 6s and adds
   a tracked probe ConfigMap. Polling must discover that commit and complete the
   checksum-triggered rollout.
3. A live gateway replica drift from two to one is corrected automatically.
4. A live child Application parameter drift from 6s to 7s is corrected by root,
   with the gateway configuration restored to the Git value.
5. The deleted, tracked users Deployment is recreated with a new UID.
6. A second Git commit removes the tracked probe; automated pruning deletes it
   while preserving the untracked guard's UID.
7. A final Git commit restores the 5s baseline, with all seven Applications and
   six Deployments healthy on that revision.

Inspect every child's revision and health; root health alone does not prove
workload health. These deliberate drift/deletion tests do not establish zero
request loss, a rollout duration SLO, or production capacity. Preserve snapshots,
Git commit records, mutations, result/stage files, versions, image identities,
and every failed attempt before selecting safe evidence for Git.

## Cleanup and recovery

Export the requested evidence directory. Stop the owned Git fixture before deleting its cluster.

```sh
python3 scripts/gitops-fixture.py stop
make cluster-down
```

The fixture and cluster helpers verify ownership before cleanup. Use the same engine and source checkout used for the trial. When the fixture is active, use Git for desired-state changes. For ordinary cluster setup, see the [local Kubernetes runbook](local-kubernetes.md).
