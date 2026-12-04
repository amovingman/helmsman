# Helmsman service chart

Install this chart once for each service, using its service name as the release name. The release name is the Deployment, Service, ConfigMap, and optional Ingress name. `serviceName` chooses the container name and application label; `app.kubernetes.io/instance` separates releases. Image repository and tag are required overrides. A SHA-256 digest, when supplied, takes precedence over the tag.

```sh
helm lint charts/helmsman-service --strict \
  --set image.repository=helmsman/gateway --set image.tag=local-example
helm template gateway charts/helmsman-service --namespace helmsman \
  --set image.repository=helmsman/gateway --set image.tag=local-example
```

Use an actual build tag in place of `local-example`; the example does not identify a published image. The defaults do not install an image implicitly. Supported service names are gateway, auth, users, orders, inventory, and notifications. Per-service values set their repository, environment URLs, and optional existing Secret name. Only gateway may enable ingress; it routes `/` on `helmsman.local` to the release's ClusterIP Service at port 8080 through the `traefik` ingress class by default.

`config` contains string environment variables for the ConfigMap. HTTP must listen on `:8080`. Chart duration values use whole seconds: `DRAIN_DELAY` allows 0–30 seconds, `SHUTDOWN_TIMEOUT` allows 1–120 seconds, and `READ_HEADER_TIMEOUT` allows 1–30 seconds. Termination grace must cover drain plus shutdown plus at least five seconds; the defaults are 5, 10, and 25 seconds respectively. The application handles SIGTERM and readiness withdrawal, so no shell `preStop` hook is required.

The pod runs as UID/GID 65532, with a read-only root filesystem, all capabilities dropped, no privilege escalation, runtime-default seccomp, and no service account token. HTTP readiness/liveness paths stay `/readyz` and `/healthz`; their delays, intervals, timeouts, and failure thresholds are configurable. Rolling updates always use `maxUnavailable: 0`, with at least one surge pod. ConfigMap changes alter a pod-template checksum and trigger a rollout. This configuration must still be tested under traffic before claiming an uninterrupted rollout.

Resources require positive CPU and memory requests and limits. CPU accepts positive decimal cores or integer millicores. Memory accepts positive integer bytes or standard integer unit quantities such as `32Mi`; decimal memory quantities are intentionally outside this chart's schema. Kubernetes admission additionally validates quantity relationships.

Secret values are not rendered by the chart. `existingSecret` optionally references a separately managed Secret through `envFrom`. Known fixture credentials (`AUTH_SIGNING_KEY`, `DEMO_PASSWORD`) are rejected from `config`. Changing external Secret contents does not change the ConfigMap checksum; coordinate a controlled rollout when rotating credentials.

Autoscaling stays disabled by default. Enabling `autoscaling.enabled` for gateway or orders renders an `autoscaling/v2` HorizontalPodAutoscaler and omits Deployment `replicas`, leaving the HPA controller to manage that field. The other four fixture services reject HPA enablement. Their process-local data and token/notification roles require separate scaling decisions; the chart does not imply distributed persistence.

The HPA uses CPU utilization relative to the pod's CPU request. Configure `minReplicas` and `maxReplicas` (1–20, minimum at most maximum), `targetCPUUtilizationPercentage` (1–100, default 60), and `scaleDownStabilizationWindowSeconds` (0–3600, default 60). Scale-up has no stabilization delay and permits one additional pod per 15 seconds. Scale-down uses the configured stabilization window and permits one pod removal per 30 seconds. These are controller policies, not promised convergence times. Positive resource requests remain required; the metrics API must provide actual CPU samples.

For example, render a gateway HPA with bounds 2–4 using its service values:

```sh
helm template gateway charts/helmsman-service --namespace helmsman \
  -f deploy/gateway/values.yaml --set autoscaling.enabled=true \
  --set autoscaling.minReplicas=2 --set autoscaling.maxReplicas=4
```

ArgoCD-managed HPAs also need replica diff/sync ownership configured on their service Applications. Rendering an HPA alone proves neither controller health nor scale-out under business traffic. The task ledger and runtime evidence determine whether those gates pass. See the [Kubernetes 1.36 HPA behavior and CPU documentation](https://v1-36.docs.kubernetes.io/docs/concepts/workloads/autoscaling/horizontal-pod-autoscale/) and [HPA walkthrough](https://v1-36.docs.kubernetes.io/docs/tasks/run-application/horizontal-pod-autoscale-walkthrough/).

Schema validation applies to the merged values for lint, template, install, and upgrade. Invalid ports, quantities, service names, ingress ownership, probe bounds, and lifecycle budgets fail before installation. Do not bypass schema validation.

References: [Helm schema files](https://helm.sh/docs/topics/charts/#schema-files), [Helm ConfigMap checksums](https://helm.sh/docs/howto/charts_tips_and_tricks/#automatically-roll-deployments), [Kubernetes rolling updates](https://kubernetes.io/docs/concepts/workloads/controllers/deployment/#rolling-update-deployment), [HTTP probes](https://kubernetes.io/docs/tasks/configure-pod-container/configure-liveness-readiness-startup-probes/), [pod termination](https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/#pod-termination-flow), and [security contexts](https://kubernetes.io/docs/tasks/configure-pod-container/security-context/).
