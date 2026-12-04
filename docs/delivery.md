# Delivery and rollback

The original GitHub pipeline built each image once, tested the candidate bytes, promoted them to private GHCR, then verified pulls of the same immutable digests on a fresh native runner. Test and publication receipts preceded a deployment-reference commit. [Historical workflows](../.github/workflow-examples/README.md), [publication manifest](evidence/2026-11-25-image-publishing/ghcr/publish/release.json), [fresh-pull receipt with the local file path removed](evidence/2026-11-25-image-publishing/ghcr/pull/verification/result.json).

## Deployment-reference automation

The update job validates all six publication receipts, applies reviewed changes to deployment values and their receipts in an isolated clone, and retries only bounded fast-forward races. ArgoCD observes the explicit Git revision. A Git revert restores both the desired references and receipts. [ArgoCD configuration](../deploy/argocd/README.md), [local GitOps runbook](runbooks/gitops.md), [verified rollout and rollback results](results.md).

The local demo builds and loads images directly from the source checkout. The historical GHCR image receipts document previous runs and require access to the original packages to pull those images.
