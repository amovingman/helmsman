# Verified image references and architecture profiles

Date: 2026-11-25. Status: accepted for P3.3 implementation.

The laptop runs native ARM64 kind; the private GHCR publisher runs native AMD64.
Using a single deployment tag would send incompatible images to the retained
cluster. CI updates `image-<arch>.json` values and a separate `release-<arch>.json`
audit receipt per service. The root chart selects local or published images and
the architecture explicitly; its default preserves the native local workflow.

Only a complete publication with an exact matching successful fresh-pull proof
can update references. An isolated clone rebases the intended values by fetching
and reapplying them after bounded fast-forward contention. Source fingerprints
and per-service source ancestry reject delayed releases. Git policy rejection
fails without force-push or protection changes.

The update uses a temporary contents-write Actions token; the fresh deployment
job has read-only repository/package scopes. Because a job-token push suppresses
new push workflows, that same originating run verifies the exact bot commit in
native AMD64 ArgoCD. Private registry access uses an ephemeral namespace Secret.
No new long-lived account credentials are required.

This preserves existing local development and validates canonical registry
digests. It requires an explicit future delivery design if protected main later
disallows direct bot pushes. P3.4 will separately test Git-based rollback and any
delivery timing claim; this decision supplies neither a rollback result nor an SLO.
