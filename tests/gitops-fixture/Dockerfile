# Pass the exact pinned `go` reference from containers/base-images.json.
ARG GO_IMAGE
FROM ${GO_IMAGE} AS build
WORKDIR /src
COPY go.mod main.go ./
RUN CGO_ENABLED=0 go build -trimpath -ldflags='-s -w' -o /git-fixture .

FROM ${GO_IMAGE}
COPY --from=build /git-fixture /usr/local/bin/git-fixture
USER 65532:65532
EXPOSE 8080
ENTRYPOINT ["/usr/local/bin/git-fixture"]
