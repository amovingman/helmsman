# Zero-dollar deployment scope

Date: 2026-11-26. Status: accepted from the user's explicit US$0 budget.

Helmsman has native local/CI evidence for six services, GitOps delivery/rollback,
autoscaling, monitoring, five comparable rollouts and missed capacity targets.
The next proposed stage was a temporary EKS run. Its control plane and dependent
resources have positive prices, and no AWS account is configured for planning.
The user requested no AWS resources and then selected zero additional spend.

Continue using existing local hardware, the retained kind environment and saved
evidence. Record regional AWS costs only as the reason for deferring the paid
stage. Do not rely on promotional credits or create resource blueprints that
appear ready for an approved apply. No AWS apply/destroy is authorized.

GitHub-hosted execution is not assumed universally free: this repository is
private and current billing controls could not be read with the existing token.
The user explicitly chose all new verification local. Later hosted runs require verified
included usage and zero-overage stop controls. Do not change repository visibility
or broaden token scopes merely to bypass that constraint.

AWS-specific P4.6 plan/apply and P4.7–P4.10 remain deferred. Local-only portfolio
and reproducibility work may use the historical local evidence. PR #3's later
post-merge ingress recovery failure remains an unresolved release gate; a locally
tested candidate does not establish native recovery.
Claims retain their real environment, workload, timestamps, errors and limits;
local/CI evidence is not EKS evidence and overload throughput is not maximum
sustainable service capacity. See [the local setup](../runbooks/local-kubernetes.md).
