#!/usr/bin/env python3
"""Offline estimate for the fixed, provisional two-AZ Helmsman EKS lab."""
import argparse
from decimal import Decimal, DecimalException, ROUND_CEILING, ROUND_HALF_UP
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PRICING = ROOT / 'infra/pricing.json'
POLICY = ROOT / 'infra/spend-policy.json'
REGIONS = ('ca-central-1', 'us-east-1')
WORKERS = ('c7i.2xlarge', 'm7i.xlarge')
NOTICE = ('Provisional estimate, not a quote or hard cap; it is not spending authorization '
          'or a throughput guarantee. Recheck prices and review a concrete Terraform plan before provisioning.')


def number(value, name, *, zero_allowed=False):
    # Reject binary floats rather than converting an already rounded currency input.
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise ValueError(name + ' must be a finite decimal number')
    try:
        result = Decimal(value)
    except DecimalException as exc:
        raise ValueError(name + ' must be a finite decimal number') from exc
    if not result.is_finite() or result < 0 or (result == 0 and not zero_allowed):
        raise ValueError(name + (' must be finite and nonnegative' if zero_allowed else ' must be finite and positive'))
    return result


def estimate(region, hours, worker_instance_type='c7i.2xlarge', budget_usd=None):
    if region not in REGIONS:
        raise ValueError('region must be ca-central-1 or us-east-1')
    if worker_instance_type not in WORKERS:
        raise ValueError('worker instance type must be c7i.2xlarge or m7i.xlarge')
    duration = number(hours, 'hours')
    budget = None if budget_usd is None else number(budget_usd, 'budget USD', zero_allowed=True)
    pricing = json.loads(PRICING.read_text())
    policy = json.loads(POLICY.read_text())
    project_budget = number(policy['maxAdditionalSpendUsd'], 'project budget', zero_allowed=True)
    a = pricing['assumptions']
    rates = {key: Decimal(value) for key, value in pricing['regions'][region]['rates'].items()}
    network_hours = duration.to_integral_value(rounding=ROUND_CEILING)
    costs = {
        'workers': a['workers'] * rates[worker_instance_type] * duration,
        'generator': a['generators'] * rates[a['generatorInstanceType']] * duration,
        'eks': a['eksClusters'] * rates['eksStandardPerHour'] * duration,
        'gp3': a['gp3GiB'] * rates['gp3PerGiBMonth'] * duration / a['storageHoursPerMonth'],
        'natGateways': a['natGateways'] * rates['natPerGatewayHour'] * network_hours,
        'publicIpv4': a['publicIpv4Addresses'] * rates['ipv4PerAddressHour'] * duration,
        'nlb': a['internalNetworkLoadBalancers'] * rates['nlbPerHour'] * network_hours,
        'nlcu': a['averageNlcu'] * rates['nlcuPerHour'] * duration,
        'natData': a['natProcessedGB'] * rates['natPerGB'],
        'logIngestion': a['logIngestedGB'] * rates['logIngestionPerGB'],
        'logRetention': a['logRetainedGB'] * rates['logStoragePerGBMonth'] * a['logRetentionDays'] / a['logStorageDaysPerMonth'],
        'crossAzData': a['crossAzGB'] * rates['crossAzPerGBBothEnds'],
        'internetData': a['paidInternetEgressGB'] * rates['paidInternetEgressPerGB'],
        'stateS3': Decimal(a['stateS3AllowanceUsd']),
    }
    base = sum(costs.values(), Decimal('0'))
    contingency_rate = Decimal(a['contingencyRate'])
    contingency = base * contingency_rate
    total = base + contingency
    return {
        'estimateOnly': True,
        'projectBudgetUsd': project_budget,
        'withinProjectBudget': total <= project_budget,
        'awsProvisioningAllowed': policy['awsResourceCreationAllowed'],
        'region': region,
        'hours': duration,
        'networkBilledHours': network_hours,
        'workerInstanceType': worker_instance_type,
        'generatorInstanceType': a['generatorInstanceType'],
        'costsUsd': costs,
        'baseUsd': base,
        'contingencyRate': contingency_rate,
        'contingencyUsd': contingency,
        'totalUsd': total,
        'displayUsd': {key: format(value.quantize(Decimal('.01'), rounding=ROUND_HALF_UP), '.2f')
                       for key, value in [('base', base), ('contingency', contingency), ('total', total)]},
        'budgetUsd': budget,
        'withinBudget': None if budget is None else total <= budget,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog=NOTICE)
    parser.add_argument('--region', required=True, choices=REGIONS)
    parser.add_argument('--hours', required=True, help='Total infrastructure lifetime, including setup and cleanup')
    parser.add_argument('--worker-instance-type', choices=WORKERS, default='c7i.2xlarge')
    parser.add_argument('--budget-usd', help='Compare unrounded total against this amount; grants no authorization')
    args = parser.parse_args()
    try:
        selected = estimate(args.region, args.hours, args.worker_instance_type, args.budget_usd)
        pricing = json.loads(PRICING.read_text())
        report = {
            'currency': pricing['currency'],
            'projectPolicy': json.loads(POLICY.read_text()),
            'pricingRetrievedOnUtc': pricing['retrievedOnUtc'],
            'pricingFile': 'infra/pricing.json',
            'notice': NOTICE,
            'assumptions': pricing['assumptions'],
            'selected': selected,
            'standardRuns': {hours: estimate(args.region, hours, args.worker_instance_type, args.budget_usd)
                             for hours in ('2', '4', '24')},
        }
        print(json.dumps(report, default=str, indent=2))
    except (ValueError, DecimalException) as exc:
        parser.error(str(exc))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
