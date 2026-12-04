.PHONY: help tools fmt fmt-check test race vet build run run-gateway run-auth run-users run-orders run-inventory run-notifications smoke smoke-read smoke-six container-helper-tests images-naive images-distroless image-sizes test-images-naive test-images-distroless container-check platform-tools chart-check kubernetes-helper-tests rollout-summary-check cluster-up cluster-status cluster-check cluster-down gitops-helper-tests gitops-chart-check gitops-check publication-helper-tests publication-check reference-helper-tests reference-check monitoring-helper-tests performance-helper-tests reproduction-helper-tests check

SERVICES := gateway auth users orders inventory notifications
IMAGE_PLATFORM ?= linux/arm64
IMAGE_OUTPUT ?= .cache/container-checkpoint
KUBERNETES_OUTPUT ?= .cache/kubernetes-run
GITOPS_OUTPUT ?= .cache/gitops-run
PUBLICATION_OUTPUT ?= .cache/publication-run
REFERENCE_OUTPUT ?= .cache/reference-run
export PATH := $(CURDIR)/.tools/platform/bin:$(PATH)

help:
	@printf '%s\n' 'tools       Check local prerequisites' 'fmt         Format Go source' 'fmt-check   Check Go formatting' 'test        Run unit and integration tests' 'race        Run race-enabled tests' 'vet         Run Go vet' 'build       Build all six services into bin/' 'run         Start gateway (run-<service> for each service)' 'smoke       Check gateway lifecycle over HTTP' 'smoke-read  Check authenticated reads across three processes' 'smoke-six   Check all six processes, order replay, and failure paths' 'check       Format, vet, tests, race, build, and all smoke checks'
	@printf '%s\n' 'container-helper-tests  Test measurement guards and container test helpers' 'images-naive           Build and record all six naive images first' 'images-distroless      Build final images against the completed baseline' 'image-sizes            Calculate actual matched image reductions' 'container-check        Run both image phases, runtime tests, and comparison in order'
	@printf '%s\n' 'platform-tools         Install checksum-pinned project-local Kubernetes tools' 'chart-check            Lint/render six services and reject invalid configuration' 'cluster-up             Build/load images and deploy the owned kind cluster' 'cluster-status         Show six application Deployments' 'cluster-check          Verify ingress, CPU metrics, ConfigMap and loaded-image rollouts' 'cluster-down           Delete only the ownership-verified Helmsman kind cluster'
	@printf '%s\n' 'gitops-helper-tests    Test Git fixture safety and reconciliation observer guards' 'gitops-chart-check     Check scoped ArgoCD projects, root and six child Applications' 'gitops-check           Verify automatic Git sync, drift repair, scoped prune and six-service flow'
	@printf '%s\n' 'publication-helper-tests Test registry ownership, release verification and CI publication guards' 'publication-check        Build, test, publish, pull and run all six images in an owned local registry'
	@printf '%s\n' 'reference-helper-tests Test immutable reference, chart and CI guards' 'reference-check        Race real isolated Git updates; verify retries, stale guards and loop filters' 'reproduction-helper-tests Test fresh-clone, environment, local cleanup and configuration-revert guards'

tools:
	@bash scripts/check-tools.sh --foundation

fmt:
	@bash scripts/go.sh --gofmt -w internal services tests

fmt-check:
	@set -eu; output=$$(bash scripts/go.sh --gofmt -l internal services tests); if [ -n "$$output" ]; then printf '%s\n' "$$output"; exit 1; fi

test:
	@bash scripts/go.sh test ./...

race:
	@bash scripts/go.sh test -race ./...

vet:
	@bash scripts/go.sh vet ./...

build:
	@mkdir -p bin
	@set -eu; for name in $(SERVICES); do bash scripts/go.sh build -trimpath -o "bin/$$name" "./services/$$name"; done

run: run-gateway

run-gateway: build
	@exec ./bin/gateway

run-auth: build
	@exec ./bin/auth

run-users: build
	@exec ./bin/users

run-orders: build
	@exec ./bin/orders

run-inventory: build
	@exec ./bin/inventory

run-notifications: build
	@exec ./bin/notifications

smoke: build
	@python3 scripts/smoke-gateway.py

smoke-read: build
	@python3 scripts/smoke-read-flow.py

smoke-six: build
	@python3 scripts/smoke-six-flow.py

container-helper-tests:
	@python3 -m unittest discover -s tests -p 'container_*_test.py'

images-naive:
	@bash scripts/measure-images.sh naive --output "$(IMAGE_OUTPUT)" --platform "$(IMAGE_PLATFORM)"

images-distroless:
	@bash scripts/measure-images.sh distroless --output "$(IMAGE_OUTPUT)" --platform "$(IMAGE_PLATFORM)"

image-sizes:
	@bash scripts/measure-images.sh compare --output "$(IMAGE_OUTPUT)" --platform "$(IMAGE_PLATFORM)"

test-images-naive:
	@python3 scripts/test-containers.py --mode naive --measurements "$(IMAGE_OUTPUT)" --output "$(IMAGE_OUTPUT)/tests-naive"

test-images-distroless:
	@python3 scripts/test-containers.py --mode distroless --measurements "$(IMAGE_OUTPUT)" --output "$(IMAGE_OUTPUT)/tests-distroless"

# Recipe order is deliberate, including when the caller uses make -j.
container-check: container-helper-tests
	@$(MAKE) images-naive
	@$(MAKE) test-images-naive
	@$(MAKE) images-distroless
	@$(MAKE) test-images-distroless
	@$(MAKE) image-sizes

platform-tools:
	@python3 scripts/install-platform-tools.py

chart-check:
	@python3 scripts/check-chart.py

kubernetes-helper-tests:
	@python3 -m unittest discover -s tests -p '*cluster*_test.py'
	@python3 -m unittest discover -s tests/k6 -p '*_test.py'

rollout-summary-check:
	@node tests/k6/summary_guard_test.js

cluster-up:
	@bash scripts/local-cluster.sh up

cluster-status:
	@bash scripts/local-cluster.sh status

cluster-check: chart-check kubernetes-helper-tests rollout-summary-check
	@python3 scripts/check-local-kubernetes.py --output "$(KUBERNETES_OUTPUT)"

cluster-down:
	@bash scripts/local-cluster.sh down

gitops-helper-tests:
	@python3 -m unittest discover -s tests -p '*gitops*_test.py'
	@python3 -m unittest discover -s tests/gitops-fixture -p '*_test.py'
	@bash scripts/go.sh -C tests/gitops-fixture test ./...
	@bash scripts/go.sh -C tests/gitops-fixture vet ./...

gitops-chart-check: chart-check
	@python3 scripts/check-argocd.py

gitops-check: gitops-chart-check gitops-helper-tests
	@python3 scripts/check-gitops.py --output "$(GITOPS_OUTPUT)"

publication-helper-tests:
	@python3 -m unittest discover -s tests -p 'publication_*_test.py'

publication-check: publication-helper-tests
	@python3 scripts/publish-images.py local-check --output "$(PUBLICATION_OUTPUT)" --platform "$(IMAGE_PLATFORM)"

reference-helper-tests:
	@python3 -m unittest discover -s tests -p 'reference_*_test.py'
	@python3 -m unittest discover -s tests -p 'release_*_test.py'
	@python3 -m unittest discover -s tests -p 'hpa_*_test.py'

reference-check: reference-helper-tests
	@python3 scripts/test-reference-updates.py --output "$(REFERENCE_OUTPUT)"

monitoring-helper-tests:
	@python3 -m unittest discover -s tests -p 'monitoring_*_test.py'

performance-helper-tests:
	@python3 -m unittest discover -s tests -p 'performance_*_test.py'

reproduction-helper-tests:
	@python3 -m unittest discover -s tests -p 'local_reproduction_test.py'
	@python3 -m unittest discover -s tests -p 'local_rollback_test.py'
	@python3 -m unittest discover -s tests -p 'mac_recovery_test.py'
	@python3 -m unittest discover -s tests -p 'mac_recovery_profile_test.py'
	@python3 -m unittest discover -s tests -p 'local_process_group_test.py'

check: fmt-check vet test race smoke smoke-read smoke-six container-helper-tests kubernetes-helper-tests gitops-helper-tests publication-helper-tests reference-helper-tests monitoring-helper-tests performance-helper-tests reproduction-helper-tests
