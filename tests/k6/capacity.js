// Two scenarios make the measured window independent of preparation traffic.
// k6 v2.4 scenario startTime and tagged metric/threshold export:
// https://grafana.com/docs/k6/latest/using-k6/scenarios/advanced-examples/
// https://grafana.com/docs/k6/latest/using-k6/thresholds/#set-thresholds-for-specific-tags
// https://github.com/grafana/k6/blob/v2.4.0/internal/js/summary.go
import { commonOptions, thresholds } from './common.js';
export { setup, exercise as default, handleSummary } from './common.js';

function integerSetting(name, fallback, minimum, maximum) {
  const value = Number(__ENV[name] === undefined ? fallback : __ENV[name]);
  if (!Number.isInteger(value) || value < minimum || value > maximum) {
    throw new Error(name + ' must be an integer from ' + minimum + ' to ' + maximum);
  }
  return value;
}

const rate = integerSetting('REQUEST_RATE', 2000, 20, 2000);
const warmup = integerSetting('WARMUP_SECONDS', 30, 5, 120);
const ramp = integerSetting('RAMP_SECONDS', 60, 15, 180);
const steady = integerSetting('STEADY_SECONDS', 300, 300, 600);
if (warmup + ramp + steady > 840) {
  throw new Error('WARMUP_SECONDS + RAMP_SECONDS + STEADY_SECONDS must not exceed 840 seconds');
}

export const capacityPhases = {
  requestedSteadyRate: rate,
  warmupSeconds: warmup,
  rampSeconds: ramp,
  steadySeconds: steady,
  steadyStartsAtSeconds: warmup + ramp,
  totalSeconds: warmup + ramp + steady,
  plannedPreparationSamples: 20 * warmup + (20 + rate) * ramp / 2,
  plannedSteadySamples: rate * steady,
  configuredVUBound: 1200,
};

// Explicit tagged thresholds force legacy handleSummary to export each steady
// submetric. Counter rates in that summary still use whole-test duration; the
// Python verifier computes steady successful throughput from count / steady.
const evidenceThresholds = {};
for (const name of ['business_requests', 'business_failures', 'request_timeouts', 'iterations', 'http_reqs']) {
  evidenceThresholds[name + '{scenario:steady}'] = ['count>=0'];
}

export const options = {
  ...commonOptions,
  scenarios: {
    prepare: {
      executor: 'ramping-arrival-rate', startRate: 20, timeUnit: '1s',
      preAllocatedVUs: 600, maxVUs: 600, gracefulStop: '7s',
      stages: [{ target: 20, duration: warmup + 's' }, { target: rate, duration: ramp + 's' }],
    },
    steady: {
      executor: 'constant-arrival-rate', rate, timeUnit: '1s',
      startTime: warmup + ramp + 's', duration: steady + 's',
      preAllocatedVUs: 600, maxVUs: 600, gracefulStop: '7s',
    },
  },
  // A target miss exits nonzero at the end, preserving the entire trial. Checks
  // enforce the actual business-error fraction; zero-valued counter thresholds
  // only force evidence export. Timeout failures remain in HTTP/business errors.
  thresholds: {
    ...thresholds,
    ...evidenceThresholds,
    checks: ['rate>0.99'],
    http_req_failed: ['rate<0.01'],
    business_failures: ['count>=0'],
    request_timeouts: ['count>=0'],
    dropped_iterations: ['count==0'],
    'checks{scenario:steady}': ['rate>0.99'],
    'http_req_failed{scenario:steady}': ['rate<0.01'],
    'dropped_iterations{scenario:steady}': ['count==0'],
    'business_successes{scenario:steady}': ['count>=' + 2000 * steady],
    'http_req_duration{workload:order-read,scenario:steady}': ['p(99)<250'],
  },
};
