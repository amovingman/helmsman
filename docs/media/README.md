# Recorded rollout replay

[`gateway-rollout.gif`](gateway-rollout.gif) is an exported **sampled-data
animation**, not a live screen recording or a terminal/Grafana screenshot.
[`gateway-rollout-poster.png`](gateway-rollout-poster.png) is its final recorded
sample. No cluster, hosted runner or cloud environment was started to create
these files.

The replay uses all 35 observations from the native Linux AMD64 gateway image
A→B GitOps rollout in
[`attempt-01/rollout-01/observations.jsonl`](../evidence/2026-11-26-local-evidence/attempt-01/rollout-01/observations.jsonl),
its [trial result](../evidence/2026-11-26-local-evidence/attempt-01/rollout-01/result.json)
and the [parent result](../evidence/2026-11-26-local-evidence/attempt-01/result.json).
The parent attempt failed later during capacity accounting; this completed
rollout remains valid evidence. The replay does not turn that parent run into a
passing release or establish the 2,000/s capacity target.

Every frame shows its actual UTC observation timestamp, desired/ready/updated
gateway counts, template image reference, and all seven ArgoCD application
statuses with full recorded revisions. The intended deployment SHA is shown
separately. Gateway counts remain 2/2/2 in these samples: the animation does not
invent surge counts, pod replacements or unobserved sync transitions. One
recorded `OutOfSync` sample is preserved.

Playback is **12× accelerated**, holding each observation until the next
recorded sample. GIF delays round to 10 ms; the last sample has an explicit
one-second presentation hold. The 15.97-second loop repeats the same evidence.
States are never interpolated. Kubernetes queries within a snapshot are not
simultaneous, and polling can miss intermediate states.

The **whole trial**, not each animation frame, scheduled 25 authenticated seeded
reads/s for 180 seconds: 4,501 correct reads, zero HTTP/business/check failures,
zero timeouts and zero drops. This includes one permitted endpoint boundary
iteration beyond 4,500 nominal arrivals. The recorded commit-to-first-complete
verification was **28.347101 seconds**, an observed upper bound with
one-second Git committer timestamp precision. Its completion timestamp is
separate from the underlying snapshot timestamp. These are finite observations
on a shared two-CPU native host, not production availability guarantees or
source-merge-to-ready timing.

## Regenerate locally

The base project's Python 3.9 requirement is unchanged. **Optional media
generation needs Python ≥3.11 and Pillow 13.0.0**; Pillow's installed metadata
declares `Requires-Python: >=3.11`. The checked-in media was generated with
Python **3.12.14** and Pillow **13.0.0**, using Pillow's bundled default Aileron
font. No OS font or network/package installation is required when those tools
are already available.

From the repository root, select an existing interpreter with those optional
dependencies (shown here as `python3.12`):

```sh
python3.12 scripts/render-rollout-replay.py --qa-dir .cache/replay-review
python3.12 scripts/render-rollout-replay.py --check
```

The generator validates UTC ordering, Git/image identities, recorded readiness
clocks, seven application identities, replica counts, parent/trial consistency
and traffic outcomes before rendering. `--check` verifies source/generator/output
hashes, exact per-frame projections, GIF timings and decoded frame pixels.
It does not contact a cluster or network.

[`rollout-replay.json`](rollout-replay.json) records the three source hashes,
generator hash and versions, output hashes, exact source-line hashes, UTC
timestamps, full gateway image/pod references, seven application records and
timing for every frame. Regeneration intentionally updates this manifest;
original evidence files are read-only inputs. Different Pillow/font versions
may change output bytes and must be disclosed in regenerated provenance.
