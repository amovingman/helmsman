# ArgoCD ownership bootstrap

This local checkpoint uses the official non-HA ArgoCD **v3.6.3** core manifest,
vendored unchanged under `core/upstream/`. `source.json` records its SHA256.
`core/image-lock.json` records the official multi-platform manifest digests;
Kustomize pins every ArgoCD and Redis image to those digests. Both ARM64 and AMD64
are available. Core omits the API server, Dex, and UI. The upstream ApplicationSet
controller is scaled to zero because this checkpoint creates explicit Applications.
Its unused upstream CRD, RBAC, and service remain installed.

Redis is fetched from the [Docker Official Image](https://hub.docker.com/_/redis)
registry at the same version and verified multi-platform digest as the upstream
ECR mirror. The live rollback trial preserved an ECR `429 Data limit exceeded`
failure; using `docker.io/library/redis` avoids that mirror's exhausted quota
without changing image bytes. The upstream vendored manifest remains unchanged.

The local overlay requests 256 MiB for the two ArgoCD processes and 32 MiB for
Redis, with bounded CPU/memory and serialized repository rendering. These settings
are a starting point for the dedicated 2 GiB VM; runtime evidence determines
whether they are sufficient. They are not an EKS capacity recommendation.

## Ownership boundaries

Apply `namespace.yaml`, `core/`, `projects.yaml`, and `root.yaml` through the
ownership-checking bootstrap helper. They remain bootstrap resources outside the
root Application. Never put repository credentials or the `helmsman-auth` Secret
in the chart. The helper supplies the exact source repository to both AppProjects
and to the root/child chart parameters for an isolated Git fixture or private GitHub.

`helmsman-root` renders exactly six `helmsman-<service>` Applications. Every child
uses `charts/helmsman-service`, its committed `deploy/<service>/values.yaml`, and
`helm.releaseName: <service>` to adopt the existing resource names. Annotation
tracking preserves Helm's instance labels and selectors. Once adopted, use Git
rather than `helm upgrade` for routine changes.

The root project can manage only Applications in `argocd`. The service project can
manage only Deployments, Services, ConfigMaps, and Ingresses in `helmsman`, from the
exact configured repository. Neither can manage cluster resources or Secrets.
Namespaces, authentication/repository Secrets, Traefik, metrics-server, ArgoCD,
and untracked resources are outside application pruning. These AppProject policies
constrain application reconciliation; upstream ArgoCD's controller itself retains
broad Kubernetes RBAC. This trusted, local administrator bootstrap is not a
multi-tenant security boundary. Only trusted writers may change the root chart.

Both levels enable automated sync, self-healing, and pruning, with `allowEmpty:
false`, `PruneLast=true`, shared-resource detection, and three bounded retries.
The local Git poll is 15 seconds without jitter; the self-heal timeout is 5 seconds.
Observe every child's intended Git revision and health: root health alone does not
prove that all workloads are healthy. A child Application's finalizer cascades
its tracked workloads when that child is explicitly removed. Root intentionally
has no deletion finalizer, so deleting the bootstrap root alone does not cascade
all service Applications. Teardown is a separate, ownership-checked operation.

## Image and repository interface

`apps/values.yaml` commits `repoURL`, `targetRevision`, `imageArchitecture`,
`sourceFingerprint`, and `gatewayReadHeaderTimeout`. The helper overrides the
repository/revision and architecture explicitly for its environment. The same
values must reach both the bootstrap root source and its child-chart parameters.
The schema accepts the project's SSH-over-port-443 GitHub URL or a local HTTP Git
fixture URL, ARM64/AMD64, and a complete SHA256 source fingerprint. Each child gets
`image.tag=gitops-<architecture>-<first12 fingerprint characters>`, referring to
source-verified local images loaded on the kind node. The gateway alone receives
the optional request-header timeout override used by the Git-change test.

The default `imageMode: local` uses those verified native images. Bootstrap supplies
the verified current source fingerprint explicitly. `imageMode: published` instead
appends `deploy/<service>/image-<architecture>.json` as the final value file and
omits the local tag parameter. Missing architecture overlays fail. An optional
`imagePullSecret` supplies only an existing namespace Secret name to each child;
the chart never creates registry credentials. Separate `release-<architecture>.json`
receipts record provenance and are not Helm values. See the
[delivery contract](../../docs/delivery.md#deployment-reference-automation).

The local source fingerprint must match the builder's inputs; record loaded image IDs before
claiming reconciliation used the intended image. For private GitHub, use a
repository-scoped read-only deploy key in an ignored local file/Kubernetes Secret,
with host verification enabled. Never commit keys or print Secret values.

## Official sources

- [Pinned release](https://github.com/argoproj/argo-cd/releases/tag/v3.6.3)
- [Core installation](https://argo-cd.readthedocs.io/en/stable/operator-manual/core/)
- [Application-of-Applications and its administrator trust requirement](https://argo-cd.readthedocs.io/en/stable/operator-manual/cluster-bootstrapping/)
- [Automated sync, pruning, and self-healing](https://argo-cd.readthedocs.io/en/stable/user-guide/auto_sync/)
- [Project resource allowlists](https://argo-cd.readthedocs.io/en/stable/operator-manual/project-specification/)
- [Helm release names and value files](https://argo-cd.readthedocs.io/en/stable/user-guide/helm/)
- [Annotation resource tracking](https://argo-cd.readthedocs.io/en/stable/user-guide/resource_tracking/)
- [Sync options](https://argo-cd.readthedocs.io/en/stable/user-guide/sync-options/)
- [Application health propagation](https://argo-cd.readthedocs.io/en/stable/operator-manual/health/)
- [Private repository authentication](https://argo-cd.readthedocs.io/en/stable/user-guide/private-repositories/)
