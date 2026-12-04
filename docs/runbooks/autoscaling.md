# Gateway and orders autoscaling

P3.5/P3.6 use an explicit Git profile. The fixed idle profile remains the default
for earlier release/rollback checks. Runtime success is determined by the
[measured results](../results.md) and recorded evidence, not by chart rendering.

The [native gate passed](../results.md#autoscaling) on November 26, 2026: all 64,350 fixture reads were correct, with zero failures/drops, both HPAs scaled and recovered, and Git reconciliation preserved replica ownership. Every failed trial is retained.

Set `autoscalingEnabled: true` in committed `deploy/argocd/apps/values.yaml` to
include gateway/orders `autoscaling.yaml` overlays. Change that Git source before
activation or commit it to the already active source. The other four services
retain fixed replicas. In the measurement profile, gateway scales from two to
four pods and orders from one to four, with 20m CPU requests and a 60% utilization
target. Limits remain 500m per container. Scale-up permits one pod per 15 seconds;
scale-down uses a 60-second stabilization window and one pod per 30 seconds.
These small requests support a local fixture experiment; they are not production
capacity recommendations.

The shared chart omits Deployment `spec.replicas` whenever HPA is enabled.
Gateway/orders Applications ignore only that named Deployment field and set
`RespectIgnoreDifferences=true`, so apply preserves HPA ownership as well as
diff. AppProject permission adds only namespaced `autoscaling` HPAs. See official
[Kubernetes 1.36 HPA behavior](https://v1-36.docs.kubernetes.io/docs/concepts/workloads/autoscaling/horizontal-pod-autoscale/)
and [ArgoCD respect-ignore behavior](https://argo-cd.readthedocs.io/en/release-3.6/user-guide/sync-options/#respect-ignore-differences-configs).

## Native scaling gate

The `Autoscaling gate` workflow runs on trusted main or the exact
`codex/autoscaling-gate` review branch. A fresh native AMD64 runner gets temporary
read-only package access and full Git history. It creates its own kind cluster,
pulls the six committed immutable images, and activates an owned smart-HTTP Git
source with the HPA flag committed. It leaves the retained laptop environment
and GitHub main untouched. The underlying CI command is:

```sh
python3 scripts/capture-scaling.py --output .cache/autoscaling
```

The gate waits for seven Synced/Healthy Applications, six ready Deployments,
both HPAs at their minima with valid CPU metrics, and the full business smoke
test. It then schedules authenticated seeded-order reads through gateway → auth
→ orders: 30 seconds at 20 reads/s, a 60-second ramp toward 300/s, a 180-second
hold, and a one-second drop to zero. The generator preallocates 600 VUs (two seconds of in-flight work at 300/s); failures,
timeouts and dropped iterations fail the test. This attempts a declared workload,
not the roadmap's 2,000/s capacity target or latency SLO.

Trailing zero-rate k6 stages can finish without waiting for their duration. A
separate observer clock therefore captures at least 180 seconds after the
generator exits, with up to 120 additional seconds for predecessor draining and
recovery. The test validates the actual active duration and planned arrival
integral before accepting the traffic result. Tokens are never exported; active
durations stay below the fixture token lifetime.

The observer records HPA current/desired/ready counts, actual CPU utilization,
per-pod resource metrics, controller events, host load and ArgoCD state every few
seconds. After both services have ready replicas above their minima, it commits
a gateway header-timeout change to the owned Git remote. Both Applications must
reconcile that new SHA while still scaled, without repeated replica resets.
CPU demand and new controller upsize events must occur during business load.
Finally both HPAs must recover to minima, terminating pods must disappear, exact
image identities must remain correct, and a fresh full business smoke test must
pass. GitHub main is never pushed by this trial.

The workload uses only deterministic read fixtures while orders has multiple
replicas. Fixture writes are process-local, are not replicated or durable, and
must not be treated as globally consistent. Write-path smoke tests run only at
the one-order-pod idle baseline before and after load.

## Evidence and failure diagnosis

Keep every fresh output directory. `result.json`, `scaling-history.jsonl`,
`history/observations.jsonl`, `k6-summary.json`, console output, committed image
receipts, tool versions and node/generator capacity describe the actual trial.
Raw schema-v1 event field `duringLoad` records timestamps at/after load start; combine it with sample phase and event timestamps. Scale-out acceptance selects upsize events sampled during ramp/hold. Check CPU validity before interpreting replica counts. A desired count alone is
not successful scaling: ready pods, controller upsize events, load-time CPU
demand and Git ownership witnesses are required for each service.

If a service does not scale, inspect its CPU usage relative to the recorded
request and target, dropped iterations, generator capacity, HPA conditions and
events. Diagnose and retain the failed trial before changing one variable and
repeating. If reconciliation resets replicas, verify both the omitted manifest
field and scoped diff/apply exclusions. If downscale appears incomplete, inspect
the stabilization window and terminating predecessors before changing policy.

The workflow stops the owned Git fixture before deleting kind, records both
cleanup exit codes, then uploads only `.cache/autoscaling` as the safe artifact.
Export that artifact under `docs/evidence/<run-id>/` before marking the gate
complete. No cloud resources or long-lived registry credential are required.
