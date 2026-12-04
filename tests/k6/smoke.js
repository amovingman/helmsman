import { commonOptions, thresholds } from './common.js';
export { setup, exercise as default, handleSummary } from './common.js';

export const options = {
  ...commonOptions,
  vus: 1,
  iterations: 10,
  thresholds,
};
