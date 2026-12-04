// Run with node; no k6 engine, HTTP traffic, or cluster access is involved.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const common = fs.readFileSync(path.join(__dirname, 'common.js'), 'utf8');
const marker = 'export function handleSummary(data) {';
assert.ok(common.includes(marker));
const source = common.slice(common.indexOf(marker)).replace('export ', '');
const input = {
  metrics: { business_requests: { values: { count: 2250 }, thresholds: { 'count>0': { ok: true } } } },
  state: { testRunDurationMs: 90000 },
  root_group: { name: '', checks: [{ name: 'seeded order matches', passes: 2250, fails: 0 }] },
  setup_data: { token: 'v1.fixturePayload.fixtureSignature', password: 'fixture-password' },
  options: { anotherCredential: 'fixture-password' },
};
const output = vm.runInNewContext(source + '\nhandleSummary(input)', { input, __ENV: { SUMMARY_PATH: 'summary.json' } });
const summary = JSON.parse(output['summary.json']);
assert.deepEqual(Object.keys(summary).sort(), ['metrics', 'root_group', 'state']);
assert.deepEqual(summary.metrics, input.metrics);
assert.deepEqual(summary.state, input.state);
assert.deepEqual(summary.root_group, input.root_group);
assert.ok(!JSON.stringify(output).includes('fixturePayload'));
assert.ok(!JSON.stringify(output).includes('fixture-password'));
assert.equal(input.setup_data.token, 'v1.fixturePayload.fixtureSignature');
console.log('PASS: real handleSummary omits setup data and retains safe raw metric evidence');
