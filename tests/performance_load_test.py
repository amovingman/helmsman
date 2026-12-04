"""Exercise the real capacity JavaScript configuration without sending traffic."""
import json
from pathlib import Path
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
WORKLOAD = ROOT / 'tests/k6/capacity.js'
RUNNER = r'''
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[1], 'utf8');
const common = fs.readFileSync(process.argv[2], 'utf8');
const env = JSON.parse(process.argv[3]);
const thresholdBlock = common.match(/export const thresholds = (\{[\s\S]*?\n\});/)[1];
const optionsBlock = common.match(/export const commonOptions = (\{[\s\S]*?\n\});/)[1];
const code = source.replace(/^import .*;\s*$/gm, '')
  .replace(/^export \{.*\} from .*;\s*$/gm, '').replace(/\bexport /g, '');
try {
  const result = vm.runInNewContext('const thresholds = ' + thresholdBlock + ';\nconst commonOptions = ' + optionsBlock + ';\n' + code + '\n({options,capacityPhases})', {__ENV:env});
  process.stdout.write(JSON.stringify(result));
} catch (error) {
  process.stdout.write(JSON.stringify({error:error.message})); process.exitCode = 2;
}
'''


def configuration(environment=None, succeeds=True):
    result = subprocess.run(['node', '-e', RUNNER, str(WORKLOAD), str(ROOT / 'tests/k6/common.js'), json.dumps(environment or {})],
                            capture_output=True, text=True)
    if (result.returncode == 0) != succeeds:
        raise AssertionError(result.stdout + result.stderr)
    return json.loads(result.stdout)


class CapacityLoadTests(unittest.TestCase):
    def test_preparation_and_five_minute_steady_window_are_separate_scenarios(self):
        value = configuration()
        prepare, steady = value['options']['scenarios']['prepare'], value['options']['scenarios']['steady']
        self.assertEqual(prepare['executor'], 'ramping-arrival-rate')
        self.assertEqual(prepare['startRate'], 20)
        self.assertEqual(prepare['stages'], [{'target': 20, 'duration': '30s'}, {'target': 2000, 'duration': '60s'}])
        self.assertEqual(steady['executor'], 'constant-arrival-rate')
        self.assertEqual((steady['rate'], steady['startTime'], steady['duration']), (2000, '90s', '300s'))
        self.assertEqual(value['capacityPhases']['plannedPreparationSamples'], 61200)
        self.assertEqual(value['capacityPhases']['plannedSteadySamples'], 600000)
        self.assertEqual(value['capacityPhases']['totalSeconds'], 390)

    def test_pool_bounds_and_non_aborting_steady_thresholds_keep_goal_misses(self):
        options = configuration()['options']
        for scenario in options['scenarios'].values():
            self.assertEqual((scenario['preAllocatedVUs'], scenario['maxVUs'], scenario['gracefulStop']), (600, 600, '7s'))
        self.assertIn('scenario', options['systemTags'])
        self.assertIn('p(99)', options['summaryTrendStats'])
        for name in ['business_requests', 'business_successes', 'business_failures', 'checks', 'request_timeouts',
                     'http_reqs', 'http_req_failed', 'iterations', 'dropped_iterations']:
            self.assertIn(name + '{scenario:steady}', options['thresholds'])
        self.assertEqual(options['thresholds']['http_req_duration{workload:order-read,scenario:steady}'], ['p(99)<250'])
        for name in ['dropped_iterations', 'dropped_iterations{scenario:steady}']:
            self.assertEqual(options['thresholds'][name], ['count==0'])
        self.assertEqual(options['thresholds']['checks{scenario:steady}'], ['rate>0.99'])
        self.assertEqual(options['thresholds']['http_req_failed{scenario:steady}'], ['rate<0.01'])
        self.assertEqual(options['thresholds']['business_successes{scenario:steady}'], ['count>=600000'])
        self.assertNotIn('abortOnFail', json.dumps(options))

    def test_bounded_overrides_keep_requested_rate_distinct_from_the_2000_goal(self):
        value = configuration({'REQUEST_RATE': '300', 'WARMUP_SECONDS': '20', 'RAMP_SECONDS': '30', 'STEADY_SECONDS': '400'})
        self.assertEqual(value['options']['scenarios']['steady']['startTime'], '50s')
        self.assertEqual(value['options']['scenarios']['steady']['rate'], 300)
        self.assertEqual(value['capacityPhases']['plannedSteadySamples'], 120000)
        self.assertEqual(value['options']['thresholds']['business_successes{scenario:steady}'], ['count>=800000'])

    def test_invalid_or_expiring_configurations_are_rejected(self):
        for name, low, high in [('REQUEST_RATE', 20, 2000), ('WARMUP_SECONDS', 5, 120),
                                ('RAMP_SECONDS', 15, 180), ('STEADY_SECONDS', 300, 600)]:
            for value in [str(low - 1), str(high + 1), str(low + .5), 'NaN', 'Infinity', 'bad', '']:
                with self.subTest(name=name, value=value):
                    self.assertIn(name, configuration({name: value}, succeeds=False)['error'])
        self.assertIn('840', configuration({'WARMUP_SECONDS': '120', 'RAMP_SECONDS': '180', 'STEADY_SECONDS': '541'}, succeeds=False)['error'])

    def test_runtime_functions_and_summary_privacy_are_shared_without_changes(self):
        source = WORKLOAD.read_text()
        self.assertIn("export { setup, exercise as default, handleSummary } from './common.js';", source)
        result = subprocess.run(['node', str(ROOT / 'tests/k6/summary_guard_test.js')], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn('setup_data', source)


if __name__ == '__main__':
    unittest.main()
