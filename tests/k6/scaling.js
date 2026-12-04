import { commonOptions, thresholds } from './common.js';
export { setup, exercise as default, handleSummary } from './common.js';

function integerSetting(name, fallback, minimum, maximum) {
  const value = Number(__ENV[name] === undefined ? fallback : __ENV[name]);
  if (!Number.isInteger(value) || value < minimum || value > maximum) {
    throw new Error(name + ' must be an integer from ' + minimum + ' to ' + maximum);
  }
  return value;
}

const rate = integerSetting('REQUEST_RATE', 300, 20, 2000);
const warmup = integerSetting('WARMUP_SECONDS', 30, 5, 120);
const ramp = integerSetting('RAMP_SECONDS', 60, 15, 180);
const hold = integerSetting('HOLD_SECONDS', 180, 60, 600);
const recovery = integerSetting('RECOVERY_SECONDS', 180, 60, 600);
// Fixture tokens last 900s. Keep a margin for setup timing and the 1s drop;
// zero-rate recovery needs no token refresh because it schedules no requests.
if (warmup + ramp + hold > 840) {
  throw new Error('WARMUP_SECONDS + RAMP_SECONDS + HOLD_SECONDS must not exceed 840 seconds');
}

// Public configuration only: the observer can align its CPU/replica history
// with these elapsed offsets. The recovery window schedules no new reads.
// k6 may finish once it reaches zero; capture-scaling.py observes the complete
// recovery window independently after the generator exits.
export const scalingPhases = {
  requestedPeakRate: rate,
  warmupSeconds: warmup,
  rampSeconds: ramp,
  holdSeconds: hold,
  recoverySeconds: recovery,
  rampStartsAtSeconds: warmup,
  holdStartsAtSeconds: warmup + ramp,
  recoveryStartsAtSeconds: warmup + ramp + hold + 1,
  totalSeconds: warmup + ramp + hold + 1 + recovery,
};

// k6 v2.4 allows a stage target of zero (only negative targets are invalid):
// https://github.com/grafana/k6/blob/v2.4.0/lib/executor/helpers.go
// https://grafana.com/docs/k6/latest/using-k6/scenarios/executors/ramping-arrival-rate/
export const options = {
  ...commonOptions,
  scenarios: {
    order_reads: {
      executor: 'ramping-arrival-rate', startRate: 20, timeUnit: '1s',
      preAllocatedVUs: 600, maxVUs: 600, gracefulStop: '7s',
      stages: [
        { target: 20, duration: warmup + 's' },
        { target: rate, duration: ramp + 's' },
        { target: rate, duration: hold + 's' },
        { target: 0, duration: '1s' },
        { target: 0, duration: recovery + 's' },
      ],
    },
  },
  // Preserve failures/drops as failures. This scaling run makes no latency or
  // capacity claim; the inherited p99 series is retained as raw evidence only.
  thresholds: { ...thresholds, dropped_iterations: ['count==0'] },
};
