"""Evaluate the scaling workload's real JS configuration without HTTP or k6 load."""
import json
from pathlib import Path
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
WORKLOAD = ROOT / 'tests/k6/scaling.js'

CONFIG_RUNNER = r'''
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[1], 'utf8');
const env = JSON.parse(process.argv[2]);
const commonOptions = {
  maxRedirects: 0,
  summaryTrendStats: ['avg', 'min', 'med', 'max', 'p(90)', 'p(95)', 'p(99)'],
  systemTags: ['status', 'method', 'name', 'error_code', 'expected_response', 'scenario'],
};
const thresholds = {
  http_req_failed: ['rate==0'], checks: ['rate==1'], business_failures: ['count==0'],
  request_timeouts: ['count==0'], business_requests: ['count>0'],
  'http_req_duration{workload:order-read}': ['p(99)>=0'],
};
const code = source.replace(/^import .*;\s*$/gm, '')
  .replace(/^export \{.*\} from .*;\s*$/gm, '').replace(/\bexport /g, '');
try {
  const result = vm.runInNewContext(code + '\n({ options, scalingPhases })', {
    __ENV: env, commonOptions, thresholds,
  });
  process.stdout.write(JSON.stringify(result));
} catch (error) {
  process.stdout.write(JSON.stringify({ error: error.message }));
  process.exitCode = 2;
}
'''


def configuration(environment=None, succeeds=True):
    result = subprocess.run(['node', '-e', CONFIG_RUNNER, str(WORKLOAD), json.dumps(environment or {})],
                            capture_output=True, text=True)
    if succeeds and result.returncode != 0:
        raise AssertionError(result.stdout + result.stderr)
    if not succeeds and result.returncode == 0:
        raise AssertionError('Invalid scaling configuration was accepted')
    return json.loads(result.stdout)


class ScalingLoadTests(unittest.TestCase):
    def test_default_schedule_separates_warmup_ramp_hold_and_idle_recovery(self):
        value = configuration()
        scenario = value['options']['scenarios']['order_reads']
        self.assertEqual(scenario['executor'], 'ramping-arrival-rate')
        self.assertEqual(scenario['startRate'], 20)
        self.assertEqual(scenario['timeUnit'], '1s')
        self.assertEqual(scenario['stages'], [
            {'target': 20, 'duration': '30s'}, {'target': 300, 'duration': '60s'},
            {'target': 300, 'duration': '180s'}, {'target': 0, 'duration': '1s'},
            {'target': 0, 'duration': '180s'}])
        self.assertEqual(value['scalingPhases']['recoveryStartsAtSeconds'], 271)
        self.assertEqual(value['scalingPhases']['totalSeconds'], 451)

    def test_vus_are_preallocated_and_common_safety_thresholds_remain_strict(self):
        options = configuration()['options']
        scenario = options['scenarios']['order_reads']
        self.assertEqual(scenario['preAllocatedVUs'], 600)
        self.assertEqual(scenario['maxVUs'], 600)
        self.assertEqual(scenario['gracefulStop'], '7s')
        self.assertEqual(options['maxRedirects'], 0)
        self.assertIn('p(99)', options['summaryTrendStats'])
        for metric, expected in [('dropped_iterations', 'count==0'), ('business_failures', 'count==0'),
                                 ('request_timeouts', 'count==0'), ('checks', 'rate==1'), ('http_req_failed', 'rate==0')]:
            self.assertEqual(options['thresholds'][metric], [expected])
        self.assertEqual(options['thresholds']['http_req_duration{workload:order-read}'], ['p(99)>=0'])

    def test_explicit_boundaries_generate_the_corresponding_phase_offsets(self):
        for rate, warmup, ramp, hold, recovery in [(20, 5, 15, 60, 60), (2000, 120, 180, 540, 600), (2000, 5, 15, 600, 600)]:
            value = configuration(dict(REQUEST_RATE=str(rate), WARMUP_SECONDS=str(warmup),
                                       RAMP_SECONDS=str(ramp), HOLD_SECONDS=str(hold), RECOVERY_SECONDS=str(recovery)))
            self.assertEqual(value['options']['scenarios']['order_reads']['stages'][2],
                             {'target': rate, 'duration': str(hold) + 's'})
            phases = value['scalingPhases']
            self.assertEqual(phases['rampStartsAtSeconds'], warmup)
            self.assertEqual(phases['holdStartsAtSeconds'], warmup + ramp)
            self.assertEqual(phases['recoveryStartsAtSeconds'], warmup + ramp + hold + 1)
            self.assertEqual(phases['totalSeconds'], warmup + ramp + hold + 1 + recovery)

    def test_out_of_range_nonfinite_and_fractional_settings_are_rejected(self):
        bounds = {'REQUEST_RATE': (20, 2000), 'WARMUP_SECONDS': (5, 120),
                  'RAMP_SECONDS': (15, 180), 'HOLD_SECONDS': (60, 600), 'RECOVERY_SECONDS': (60, 600)}
        for name, (minimum, maximum) in bounds.items():
            for value in [str(minimum - 1), str(maximum + 1), str(minimum + .5), 'NaN', 'Infinity', '', 'not-a-number']:
                with self.subTest(name=name, value=value):
                    self.assertIn(name, configuration({name: value}, succeeds=False)['error'])

    def test_combined_active_phases_preserve_fixture_token_lifetime_margin(self):
        for environment in [dict(WARMUP_SECONDS='120', RAMP_SECONDS='180', HOLD_SECONDS='541'),
                            dict(WARMUP_SECONDS='120', RAMP_SECONDS='180', HOLD_SECONDS='600')]:
            with self.subTest(environment=environment):
                self.assertIn('840', configuration(environment, succeeds=False)['error'])
        accepted = configuration(dict(WARMUP_SECONDS='120', RAMP_SECONDS='180', HOLD_SECONDS='540', RECOVERY_SECONDS='600'))
        self.assertEqual(accepted['scalingPhases']['recoveryStartsAtSeconds'], 841)

    def test_runtime_business_and_safe_summary_functions_are_shared(self):
        source = WORKLOAD.read_text()
        self.assertIn("export { setup, exercise as default, handleSummary } from './common.js';", source)
        self.assertNotIn('http.get(', source)
        self.assertNotIn('setup_data', source)
        # Execute the actual common summary implementation with sentinel secrets.
        process = subprocess.run(['node', str(ROOT / 'tests/k6/summary_guard_test.js')], capture_output=True, text=True)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertIn('omits setup data', process.stdout)


if __name__ == '__main__':
    unittest.main()
