import { commonOptions, thresholds } from './common.js';
export { setup, exercise as default, handleSummary } from './common.js';

const rate = Number(__ENV.REQUEST_RATE || 25);
const duration = Number(__ENV.DURATION_SECONDS || 90);
if (!Number.isInteger(rate) || rate < 1 || rate > 100 || !Number.isInteger(duration) || duration < 45 || duration > 600) {
  throw new Error('Rollout rate must be 1–100 and duration 45–600 seconds');
}

// https://grafana.com/docs/k6/latest/using-k6/scenarios/executors/constant-arrival-rate/
export const options = {
  ...commonOptions,
  scenarios: {
    order_reads: { executor: 'constant-arrival-rate', rate, timeUnit: '1s', duration: duration + 's', preAllocatedVUs: 30, maxVUs: 30, gracefulStop: '7s' },
  },
  thresholds: { ...thresholds, dropped_iterations: ['count==0'] },
};
