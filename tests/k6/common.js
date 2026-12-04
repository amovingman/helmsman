// k6 v2.4 APIs: https://grafana.com/docs/k6/latest/using-k6/thresholds/
import http from 'k6/http';
import { check, fail } from 'k6';
import { Counter } from 'k6/metrics';

const requests = new Counter('business_requests');
const successes = new Counter('business_successes');
const failures = new Counter('business_failures');
const timeouts = new Counter('request_timeouts');
const baseURL = (__ENV.BASE_URL || 'http://127.0.0.1:8088').replace(/\/$/, '');
const host = __ENV.INGRESS_HOST || 'helmsman.local';

export const thresholds = {
  http_req_failed: ['rate==0'],
  checks: ['rate==1'],
  business_failures: ['count==0'],
  request_timeouts: ['count==0'],
  business_requests: ['count>0'],
  // Create a business-only latency series; no capacity/latency SLO is claimed.
  'http_req_duration{workload:order-read}': ['p(99)>=0'],
};

export const commonOptions = {
  maxRedirects: 0,
  summaryTrendStats: ['avg', 'min', 'med', 'max', 'p(90)', 'p(95)', 'p(99)'],
  systemTags: ['status', 'method', 'name', 'error_code', 'expected_response', 'scenario'],
};

export function setup() {
  if (!__ENV.DEMO_PASSWORD) fail('DEMO_PASSWORD is required');
  const response = http.post(baseURL + '/api/login', JSON.stringify({ username: 'demo', password: __ENV.DEMO_PASSWORD }), {
    headers: { Host: host, 'Content-Type': 'application/json', 'X-Request-ID': 'k6-setup' },
    timeout: '6s', tags: { workload: 'login-setup', name: 'POST /api/login' },
  });
  let body;
  try { body = response.json(); } catch (_) { fail('Login did not return JSON'); }
  if (response.status !== 200 || !body || body.tokenType !== 'Bearer' || body.expiresIn !== 900 || typeof body.token !== 'string' || !body.token.startsWith('v1.')) {
    fail('Fixture login failed');
  }
  // setup data stays in k6 memory. Never log or include this token in evidence.
  return { token: body.token };
}

export function exercise(data) {
  const startedAt = Date.now();
  const response = http.get(baseURL + '/api/orders/order-demo', {
    headers: { Host: host, Authorization: 'Bearer ' + data.token, 'X-Request-ID': 'k6-order-read' },
    timeout: '6s', tags: { workload: 'order-read', name: 'GET /api/orders/order-demo' },
  });
  let body;
  try { body = response.json(); } catch (_) { body = null; }
  const valid = check(response, {
    'seeded order matches': () => response.status === 200 && body !== null && body.id === 'order-demo' && body.userId === 'user-1' && body.sku === 'widget-1' && body.quantity === 1 && body.status === 'CREATED' && body.notificationStatus === 'SENT',
  });
  requests.add(1);
  successes.add(valid ? 1 : 0);
  failures.add(valid ? 0 : 1);
  // Defined k6 timeout codes: https://grafana.com/docs/k6/latest/javascript-api/error-codes/
  timeouts.add(response.error_code === 1050 || response.error_code === 1211 ? 1 : 0);
  if (valid && __ITER === 0) console.log('HELMSMAN_TRAFFIC_STARTED ' + startedAt);
}

// https://grafana.com/docs/k6/latest/results-output/end-of-test/custom-summary/
export function handleSummary(data) {
  if (!__ENV.SUMMARY_PATH) throw new Error('SUMMARY_PATH is required');
  // k6 also supplies setup_data, which contains the bearer token. Export only
  // the measurement fields; never serialize the complete summary argument.
  const evidence = { metrics: data.metrics, state: data.state, root_group: data.root_group };
  return { [__ENV.SUMMARY_PATH]: JSON.stringify(evidence, null, 2), stdout: 'Helmsman k6 summary saved; credentials omitted.\n' };
}
