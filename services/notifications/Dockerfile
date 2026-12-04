# Keep the builder identical to the measured single-stage baseline.
ARG GO_IMAGE=golang:1.27.4-trixie@sha256:430985542100b871e108ccc00e8dcc5eef08ca14ee5825e98ebf563d8ffec4ee
ARG RUNTIME_IMAGE=gcr.io/distroless/static-debian13:nonroot@sha256:8ce6dd87e9823c5b48dcfb2c8604714ccb351ce59607327bcc4957448da279b5
FROM ${GO_IMAGE} AS build

WORKDIR /src
COPY go.mod ./
COPY internal/ ./internal/
COPY services/ ./services/
RUN mkdir -p /app && CGO_ENABLED=0 GOOS=linux go build -trimpath -ldflags="-s -w" -o /app/service ./services/notifications

# Only the binary crosses into the runtime stage.
# https://docs.docker.com/build/building/multi-stage/
FROM ${RUNTIME_IMAGE}
COPY --from=build --chown=65532:65532 /app/service /app/service
USER 65532:65532
ENV HTTP_ADDR=:8080
EXPOSE 8080
STOPSIGNAL SIGTERM
# Distroless has no shell; use an exec-form entrypoint.
# https://github.com/GoogleContainerTools/distroless#entrypoints
ENTRYPOINT ["/app/service"]
