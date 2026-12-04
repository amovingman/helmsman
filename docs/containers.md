# Container builds and measurements

Every service has two root-context Dockerfiles. `Dockerfile.naive` is a runnable, single-stage full Go image containing the compiler, build cache, production source, and executable. `Dockerfile` uses the identical builder and copies only the executable into `gcr.io/distroless/static-debian13:nonroot`. Neither baseline adds artificial files to increase its size.

The [base lock](../containers/base-images.json) pins Go 1.27.4 on Debian trixie and the distroless runtime by multi-platform index digest. Both builds use `CGO_ENABLED=0 GOOS=linux go build -trimpath -ldflags="-s -w"`. Build each architecture natively where practical. The final stage has an exec-form entrypoint, explicit `USER 65532:65532`, port 8080, and SIGTERM. Use HTTP probes: the runtime has no shell or curl.

The root `.dockerignore` admits only `go.mod` and production Go files under `internal/` and `services/`. Tests, reference folders, Git metadata, local tools, evidence, and credentials are excluded. There are currently no external Go modules or `go.sum`; extend the allowlist deliberately if dependencies are introduced.

## Reproduce the checkpoint

Requirements: a running Linux Docker engine and Buildx, Python 3, Git, and Make. Go is required separately for `make check`. A Docker CLI without a daemon cannot run this checkpoint.

```sh
docker version
docker buildx version
make check
# Choose a fresh output directory; completed and failed runs are preserved.
make container-check IMAGE_PLATFORM=linux/arm64 IMAGE_OUTPUT=.cache/container-my-run
# On an x86-64 host, use IMAGE_PLATFORM=linux/amd64 instead.
```

`container-check` runs the helper regression tests, builds and records **all six naive images**, tests them, builds all six distroless images, tests those, and finally compares the matched pairs. Its recipe keeps that order even with `make -j`. To inspect each stage separately:

```sh
make images-naive IMAGE_PLATFORM=linux/arm64 IMAGE_OUTPUT=.cache/container-staged
make test-images-naive IMAGE_PLATFORM=linux/arm64 IMAGE_OUTPUT=.cache/container-staged
make images-distroless IMAGE_PLATFORM=linux/arm64 IMAGE_OUTPUT=.cache/container-staged
make test-images-distroless IMAGE_PLATFORM=linux/arm64 IMAGE_OUTPUT=.cache/container-staged
make image-sizes IMAGE_PLATFORM=linux/arm64 IMAGE_OUTPUT=.cache/container-staged
```

Do not edit production source, Dockerfiles, `.dockerignore`, or Git HEAD during a run. The scripts record source hashes and revision, build commands, base digests, image IDs, platform, timestamps, build logs, raw inspections, and engine versions. Changed build inputs, platform, base lock, or daemon/storage semantics invalidate the comparison. A failed phase needs a fresh directory rather than overwriting the failure.

The local checkpoint used a dedicated Colima `helmsman` VM with 4 CPUs, 4 GiB assigned memory, and a 30 GiB disk; it did not switch the global Docker context. Start an equivalent profile if using Colima:

```sh
colima start --profile helmsman --cpus 4 --memory 4 --disk 30 \
  --vm-type vz --mount none --activate=false --ssh-config=false
export DOCKER_HOST="unix://${HOME}/.colima/helmsman/docker.sock"
# The checkpoint used an isolated DOCKER_CONFIG containing Buildx v0.39.1.
```

Docker environment variables must refer to the same engine for both measurement phases and their tests. The scripts do not change contexts, publish to a registry, or prune images. Test containers and networks have a unique ownership label and are removed on completion, including failures. Built image tags remain available for inspection. Stop only this dedicated profile with `colima stop --profile helmsman` when finished, if desired.

## Interpret the sizes

The calculation is `(naiveBytes - distrolessBytes) / naiveBytes * 100`, separately for each service and size field. The committed [checkpoint report](results.md#matched-container-measurements) links exact byte values and raw outputs.

Docker 29's containerd-backed store returned different values for platform-specific inspect `.Size` and the image-list `.Size`. The report preserves three independent families:

| Recorded field | Source | Interpretation |
| --- | --- | --- |
| `sizeBytes` | `docker image inspect --platform …` → `.Size` | Exact Docker-reported inspect bytes; no claim about transfer or unique disk usage |
| `dockerImagesBytes` | Filtered Engine `/images/json?manifests=true` → `.Size` | Exact image-list total corresponding to `docker image ls` on this engine |
| `unpackedBytes` | Matching platform manifest → `.ImageData.Size.Unpacked` | Available platform's unpacked bytes, when the engine provides it |

Compare a field only with the same field on the same engine and architecture. The API capture is scoped to the built tag and preserves exact integers instead of parsing rounded CLI units. Optional image-list fields remain unavailable on unsupported endpoints; no values are inferred. Shared layers mean that adding image sizes does not measure unique disk savings. Registry transfer size is a separate measurement. BuildKit caches and provenance metadata can affect stored totals.

## Runtime verification and CI

The scripts use platform-specific inspection where supported. On Docker clients without `image inspect --platform`, they retry inspection without that flag only for the precise unsupported-flag error, then require the returned OS and architecture to match the requested platform. Other failures remain failures.

The harness resolves each measured image to an immutable runnable reference and verifies it selects the measured platform ID before starting containers. This handles containerd image stores where a platform child manifest ID is inspectable but is not itself a runnable image reference.

Each variant gets six independent lifecycle tests plus fresh success and simulated-notification-failure six-container scenarios. The harness reuses the process smoke test's business assertions: authentication, order creation/read/replay, stock effects, unchanged keys, rejection paths, dependency loss, cached replay, request IDs, and live telemetry. Lifecycle tests require readiness withdrawal during drain, continuing health/metrics responses, and exit code zero after SIGTERM.

Every naive image's `/src` regular-file list must exactly match the measured production source manifest. This catches missing nested Go files and accidental inclusion of Dockerfiles, tests, or other files. Docker directory exceptions also admit descendants; the strict allowlist therefore uses file exceptions without directory exceptions.

Final images also run with a read-only root filesystem, all capabilities dropped, and `no-new-privileges`. Checks inspect the effective process UID, verify a static ELF executable, load the included CA bundle, and check common shell paths are absent. Certificate loading verifies available trust roots; the application uses HTTP between these local fixtures, so this does not claim an external HTTPS transaction was tested. Evidence includes safe logs and selected container fields; runtime environment variables containing temporary credentials are excluded.

GitHub Actions runs host Go checks first, then independently repeats the entire container checkpoint on `linux/amd64`. The read-only workflow uses commit-pinned actions and retains its container evidence artifact for 14 days, even on failure. Local `linux/arm64` figures and CI `linux/amd64` figures are separate measurements. Registry publication belongs to P3.2.

Upstream references: [Docker multi-stage builds](https://docs.docker.com/build/building/multi-stage/), [Docker image inspection](https://docs.docker.com/reference/cli/docker/image/inspect/), [Docker build contexts](https://docs.docker.com/build/concepts/context/), and [distroless runtime and entrypoints](https://github.com/GoogleContainerTools/distroless).
