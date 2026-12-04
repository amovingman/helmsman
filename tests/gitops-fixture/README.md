# Disposable Git transport

This fixture tests real ArgoCD Git polling, automated synchronization, and self-healing before the checkpoint is pushed to GitHub. It serves an isolated code snapshot through Git's smart HTTP backend. Host Git pushes and in-cluster Git fetches reach the same bare repository; no publishing hook or forced ArgoCD sync is needed.

The parent workflow creates a clean, independent Git working tree on `main` under `.cache/helmsman-gitops/source`, with an initial commit. Then run:

```sh
python3 scripts/gitops-fixture.py start --source .cache/helmsman-gitops/source
python3 scripts/gitops-fixture.py status
python3 scripts/gitops-fixture.py stop
```

Use the same dedicated Docker engine as `scripts/local-cluster.py`. Start requires its verified cluster and an owned `helmsman` namespace. It builds the fixture for the engine's native architecture using the digest-pinned Go image in `containers/base-images.json`. The nested Go module has no external dependencies. Its build context is this folder.

State is saved to ignored `.cache/helmsman-gitops/fixture.json`. `sourcePath` is the absolute snapshot path; `hostRepoURL` is its new `origin`, a randomly allocated `http://127.0.0.1:<port>/helmsman.git`. `clusterRepoURL` is `http://helmsman-git.helmsman-git.svc.cluster.local/helmsman.git`. The record also contains the fixture UUID, local owner run ID, Docker engine/node IDs, container ID/name, named volume identity, namespace UID, and image/platform metadata. It contains no credentials. Startup failures attempt ownership-checked cleanup; a cleanup failure retains the record for `stop` and diagnosis.

The server runs as UID/GID 65532 with a read-only root filesystem, no Linux capabilities, and no new privileges. Only its dedicated repository volume is writable. The host port binds to loopback. A selectorless Kubernetes Service and EndpointSlice expose the Docker bridge address inside the cluster. Stop verifies the current cluster and all remaining resource identities before removing this fixture's namespace, container, and volume. It leaves the isolated source tree for inspection; its origin stops working after cleanup. No shared Docker prune or unrelated namespace deletion occurs.

This server has **no authentication**. Keep it restricted to localhost and the private Docker bridge. Supply code snapshots only, without credentials or sensitive data. This is disposable test infrastructure, not production Git hosting or a general-purpose Git server. The full Go base provides Git and `git-http-backend`; production application images remain distroless.

Focused checks:

```sh
python3 tests/gitops-fixture/fixture_test.py
# From this directory, using the repository's selected Go toolchain:
GOTOOLCHAIN=local ../../.tools/go/bin/go test ./...
GOTOOLCHAIN=local ../../.tools/go/bin/go vet ./...
```

Official interfaces: [Go CGI handler](https://pkg.go.dev/net/http/cgi#Handler), [Git HTTP backend and environment](https://git-scm.com/docs/git-http-backend), [Docker archive copy and ownership](https://docs.docker.com/reference/cli/docker/container/cp/), and [Kubernetes Services without selectors](https://kubernetes.io/docs/concepts/services-networking/service/#services-without-selectors).
