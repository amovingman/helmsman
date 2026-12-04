"""Independent category arithmetic and CLI guards for the provisional cloud lab."""
from decimal import Decimal as D
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts/estimate-cloud-cost.py'
SPEC = importlib.util.spec_from_file_location('estimate_cloud_cost', SCRIPT)
COST = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(COST)


class CloudCostTests(unittest.TestCase):
    def test_canada_four_hours_recalculates_every_cost_category(self):
        result = COST.estimate('ca-central-1', '4')
        expected = {
            'workers': D('2') * D('.3906') * 4,
            'generator': D('.3906') * 4,
            'eks': D('.10') * 4,
            'gp3': D('100') * D('.088') * 4 / 730,
            'natGateways': D('2') * D('.050') * 4,
            'publicIpv4': D('2') * D('.005') * 4,
            'nlb': D('.02475') * 4,
            'nlcu': D('.0066') * 4,
            'natData': D('5') * D('.050'),
            'logIngestion': D('5') * D('.55'),
            'logRetention': D('5') * D('.033') * 7 / 30,
            'crossAzData': D('10') * D('.02'),
            'internetData': D('1') * D('.09'),
            'stateS3': D('.01'),
        }
        self.assertEqual(result['costsUsd'], expected)
        self.assertEqual(result['baseUsd'], sum(expected.values()))
        self.assertEqual(result['contingencyUsd'], result['baseUsd'] * D('.20'))
        self.assertEqual(result['totalUsd'], result['baseUsd'] * D('1.20'))
        self.assertEqual(result['displayUsd']['total'], '10.85')

    def test_virginia_uses_its_own_regional_rates(self):
        result = COST.estimate('us-east-1', '2')
        costs = result['costsUsd']
        self.assertEqual(costs['workers'], D('2') * D('.357') * 2)
        self.assertEqual(costs['generator'], D('.357') * 2)
        self.assertEqual(costs['gp3'], D('100') * D('.080') * 2 / 730)
        self.assertEqual(costs['logIngestion'], D('2.50'))
        self.assertEqual(costs['logRetention'], D('.035'))
        self.assertEqual(costs['natGateways'], D('.180'))
        self.assertEqual(costs['natData'], D('.225'))
        self.assertEqual(costs['publicIpv4'], D('.020'))
        self.assertEqual(costs['nlb'], D('.0450'))
        self.assertEqual(costs['nlcu'], D('.012'))
        self.assertEqual(result['displayUsd']['total'], '6.82')

    def test_switching_worker_type_preserves_the_separate_generator_and_other_costs(self):
        large = COST.estimate('ca-central-1', '4')
        small = COST.estimate('ca-central-1', '4', 'm7i.xlarge')
        self.assertEqual(small['costsUsd']['workers'], D('2') * D('.2247') * 4)
        self.assertEqual(large['costsUsd']['workers'] - small['costsUsd']['workers'], D('2') * 4 * D('.1659'))
        for key in large['costsUsd']:
            if key != 'workers':
                self.assertEqual(large['costsUsd'][key], small['costsUsd'][key], key)
        self.assertEqual(large['generatorInstanceType'], 'c7i.2xlarge')
        self.assertEqual(small['displayUsd']['total'], '9.25')

    def test_standard_duration_totals_match_the_independent_proposal(self):
        cases = [
            ('us-east-1', 'm7i.xlarge', ['6.07', '8.47', '32.46']),
            ('ca-central-1', 'm7i.xlarge', ['6.63', '9.25', '35.50']),
            ('us-east-1', 'c7i.2xlarge', ['6.82', '9.96', '41.41']),
            ('ca-central-1', 'c7i.2xlarge', ['7.43', '10.85', '45.05']),
        ]
        for region, worker, totals in cases:
            for hours, total in zip(['2', '4', '24'], totals):
                with self.subTest(region=region, worker=worker, hours=hours):
                    self.assertEqual(COST.estimate(region, hours, worker)['displayUsd']['total'], total)

    def test_budget_comparison_uses_unrounded_total_and_never_grants_authorization(self):
        exact = COST.estimate('ca-central-1', '4')['totalUsd']
        self.assertTrue(COST.estimate('ca-central-1', '4', budget_usd=exact)['withinBudget'])
        below = COST.estimate('ca-central-1', '4', budget_usd=exact - D('.000001'))
        self.assertFalse(below['withinBudget'])
        self.assertEqual(below['displayUsd']['total'], '10.85')
        self.assertFalse(COST.estimate('ca-central-1', '4', budget_usd='0')['withinBudget'])
        self.assertIsNone(COST.estimate('ca-central-1', '4')['withinBudget'])
        self.assertTrue(below['estimateOnly'])

    def test_zero_dollar_project_policy_rejects_every_paid_scenario_without_using_credits(self):
        policy = json.loads((ROOT / 'infra/spend-policy.json').read_text())
        self.assertEqual(policy['maxAdditionalSpendUsd'], '0')
        self.assertFalse(policy['awsResourceCreationAllowed'])
        self.assertFalse(policy['terraformApplyOrDestroyAllowed'])
        self.assertFalse(policy['awsPromotionalCreditsAssumed'])
        for region in ['ca-central-1', 'us-east-1']:
            for worker in ['c7i.2xlarge', 'm7i.xlarge']:
                for hours in ['2', '4', '24']:
                    result = COST.estimate(region, hours, worker, budget_usd='100')
                    self.assertGreater(result['totalUsd'], 0)
                    self.assertTrue(result['withinBudget'])
                    self.assertFalse(result['withinProjectBudget'])
                    self.assertFalse(result['awsProvisioningAllowed'])
                    self.assertEqual(result['projectBudgetUsd'], 0)

    def test_fractional_duration_rounds_only_hourly_nat_and_nlb_billing(self):
        result = COST.estimate('us-east-1', '2.5')
        self.assertEqual(result['networkBilledHours'], D('3'))
        self.assertEqual(result['costsUsd']['natGateways'], D('2') * D('.045') * 3)
        self.assertEqual(result['costsUsd']['nlb'], D('.0225') * 3)
        self.assertEqual(result['costsUsd']['workers'], D('2') * D('.357') * D('2.5'))
        self.assertEqual(result['costsUsd']['logIngestion'], D('2.5'))

    def test_invalid_region_instance_hours_and_budget_are_rejected(self):
        for region in ['eu-west-1', '', None]:
            with self.subTest(region=region), self.assertRaises(ValueError):
                COST.estimate(region, '2')
        for worker in ['c7g.2xlarge', 'm7i-flex.xlarge', '', None]:
            with self.subTest(worker=worker), self.assertRaises(ValueError):
                COST.estimate('ca-central-1', '2', worker)
        for hours in ['0', '-1', 'NaN', 'Infinity', '-Infinity', 'invalid', None, True, 2.5]:
            with self.subTest(hours=hours), self.assertRaises(ValueError):
                COST.estimate('ca-central-1', hours)
        for budget in ['-1', 'NaN', 'Infinity', 'invalid', True, 3.2]:
            with self.subTest(budget=budget), self.assertRaises(ValueError):
                COST.estimate('ca-central-1', '2', budget_usd=budget)

    def test_cli_requires_region_hours_and_rejects_bad_input_without_tracebacks(self):
        for args in [[], ['--region', 'ca-central-1'], ['--hours', '4'],
                     ['--region', 'eu-west-1', '--hours', '4'],
                     ['--region', 'ca-central-1', '--hours', '-4'],
                     ['--region', 'ca-central-1', '--hours', '4', '--budget-usd', 'NaN']]:
            result = subprocess.run([sys.executable, str(SCRIPT)] + args, capture_output=True, text=True)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertNotIn('Traceback', result.stderr)

    def test_cli_emits_decimal_strings_and_all_three_comparisons(self):
        result = subprocess.run([sys.executable, str(SCRIPT), '--region', 'ca-central-1', '--hours', '4',
                                 '--budget-usd', '10.84'], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report['currency'], 'USD')
        self.assertEqual(report['selected']['workerInstanceType'], 'c7i.2xlarge')
        self.assertFalse(report['selected']['withinBudget'])
        self.assertEqual(report['selected']['displayUsd']['total'], '10.85')
        self.assertIsInstance(report['selected']['totalUsd'], str)
        self.assertEqual(set(report['standardRuns']), {'2', '4', '24'})
        self.assertIn('not a quote', report['notice'])
        self.assertIn('hard cap', report['notice'])
        self.assertIn('throughput', report['notice'])

    def test_price_snapshot_has_public_sources_and_decimal_rate_strings(self):
        pricing = json.loads((ROOT / 'infra/pricing.json').read_text())
        self.assertEqual(pricing['currency'], 'USD')
        self.assertEqual(pricing['retrievedOnUtc'], '2026-11-27')
        for region in ['ca-central-1', 'us-east-1']:
            record = pricing['regions'][region]
            for value in record['rates'].values():
                self.assertIsInstance(value, str)
                self.assertGreater(D(value), 0)
            self.assertTrue(record['sources'])
            self.assertTrue(all(url.startswith('https://') for url in record['sources'].values()))


if __name__ == '__main__':
    unittest.main()
