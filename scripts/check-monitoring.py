#!/usr/bin/env python3
"""Verify real six-service scrapes, provisioned Grafana queries and alert transitions."""
import argparse
import hashlib
import importlib.util
import json
import math
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from urllib.parse import urlparse
import uuid

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('monitoring_runtime', ROOT / 'scripts/monitoring-runtime.py')
RUNTIME = importlib.util.module_from_spec(SPEC);SPEC.loader.exec_module(RUNTIME)
require = RUNTIME.require
SERVICES = set(RUNTIME.OBSERVE.SERVICES)
BUSINESS = 'job="helmsman-services",namespace="helmsman",route!~"/healthz|/readyz|/metrics"'


def service_counts(rows):
    result = {name: 0 for name in SERVICES}
    for row in rows:
        name = row['metric']['service'];value = float(row['value'][1])
        require(name in SERVICES and math.isfinite(value) and value >= 0, 'Invalid service request counter')
        result[name] += value
    return result


def validate_targets(data, expected_pods):
    targets = [t for t in data['data']['activeTargets'] if t.get('labels', {}).get('job') == 'helmsman-services']
    require(len(targets) == len(expected_pods) and {t['labels'].get('pod') for t in targets} == set(expected_pods),
            'Scrape targets must cover every current ready application pod exactly once')
    require({t['labels'].get('service') for t in targets} == SERVICES and
            all(t['health'] == 'up' and not t.get('lastError') and t['labels'].get('namespace') == 'helmsman' for t in targets),
            'All six service scrape targets must be healthy and correctly scoped')
    for target in targets:
        pod = expected_pods[target['labels']['pod']];url = urlparse(target['scrapeUrl'])
        require(target['labels']['service'] == pod['service'] and url.hostname == pod['ip'] and
                url.port == 8080 and url.path == '/metrics' and url.scheme == 'http', 'Scrape target identity differs from its ready pod')
    return [{k: t.get(k) for k in ('labels', 'health', 'lastError', 'lastScrape', 'scrapeUrl')} for t in targets]


def rules(ctx, label):
    response = ctx.http(ctx.prom_url + '/api/v1/rules?type=alert')
    selected = [{k: rule.get(k) for k in ('name', 'query', 'duration', 'state', 'health', 'lastEvaluation', 'alerts')}
                for group in response['data']['groups'] for rule in group['rules'] if rule.get('name', '').startswith('HelmsmanGateway')]
    require({r['name'] for r in selected} == {'HelmsmanGatewayHighErrors', 'HelmsmanGatewayHighLatency'}, 'Expected both provisioned alert rules')
    with (ctx.output / 'alert-history.jsonl').open('a') as f:f.write(json.dumps({'at': RUNTIME.BOOT.now(), 'phase': label, 'rules': selected}) + '\n')
    return selected


def process_start(ctx):
    metrics = ctx.http(ctx.prom_url + '/metrics', raw=True)
    match = re.search(r'^process_start_time_seconds ([0-9.eE+\-]+)$', metrics, re.M)
    require(match is not None, 'Prometheus process identity metric missing')
    return float(match[1])


def alert_traffic_evidence(data):
    duration = data.get('state', {}).get('testRunDurationMs', 0)
    require(type(duration) in {float, int} and math.isfinite(duration) and duration >= 359750,
            'Alert probe did not complete its declared 360-second schedule')
    # Constant-arrival v2.4 can schedule its endpoint once; the canonical
    # rollout validator records that sample without relaxing failure/drop checks.
    return RUNTIME.SCALING.ROLLOUT.validate_summary(data, expected=9000, allow_boundary=True)


def grafana_queries(ctx, label):
    dashboard = ctx.http(ctx.grafana_url + '/api/dashboards/uid/helmsman-overview', grafana=True)
    require(dashboard['dashboard']['uid'] == 'helmsman-overview' and dashboard['meta'].get('provisioned'), 'Dashboard must be file-provisioned')
    expected = json.loads((ROOT / 'deploy/platform/monitoring/dashboards/helmsman-overview.json').read_text())
    def definition(panels):
        return [(p['id'], p['fieldConfig']['defaults']['unit'], [(t['refId'], t['expr']) for t in p['targets']]) for p in panels]
    require(definition(dashboard['dashboard']['panels']) == definition(expected['panels']), 'Grafana did not load the committed panel definitions')
    source = ctx.http(ctx.grafana_url + '/api/datasources/uid/helmsman-prometheus', grafana=True)
    require(source['type'] == 'prometheus' and source['url'] == 'http://prometheus:9090' and source['readOnly'], 'Expected provisioned internal Prometheus data source')
    results = []
    for panel in dashboard['dashboard']['panels']:
        evaluation_ms = int(time.time() * 1000)
        queries = []
        for target in panel['targets']:
            expression = target['expr'].replace('$service', '|'.join(sorted(SERVICES)))
            queries.append({'refId': target['refId'], 'datasource': {'uid': 'helmsman-prometheus', 'type': 'prometheus'},
                            'expr': expression, 'instant': True, 'range': False, 'format': 'time_series', 'intervalMs': 5000, 'maxDataPoints': 100})
        response = ctx.http(ctx.grafana_url + '/api/ds/query', data={'queries': queries, 'from': str(evaluation_ms - 300000), 'to': str(evaluation_ms)}, grafana=True)
        ctx.write(label + '-grafana-panel-' + str(panel['id']) + '.json', {'queries': queries, 'response': response, 'evaluationTimeMs': evaluation_ms})
        raw_by_ref = {}
        for ref, result in response.get('results', {}).items():
            require(not result.get('error') and result.get('status', 200) == 200, 'Grafana data-source query failed')
            frames = result.get('frames', [])
            values = [v for frame in frames for field, column in zip(frame.get('schema', {}).get('fields', []), frame.get('data', {}).get('values', []))
                      if field.get('type') == 'number' for v in column if type(v) in {int, float} and math.isfinite(v)]
            require(values, 'Dashboard panel has no numeric runtime data: ' + str(panel['id']))
            query = next(q for q in queries if q['refId'] == ref)
            raw = ctx.query(query['expr'], at=evaluation_ms / 1000)
            def labels(metric):return tuple(sorted((k, v) for k, v in metric.items() if k != '__name__'))
            numeric = sorted((labels(r['metric']), float(r['value'][1])) for r in raw if math.isfinite(float(r['value'][1])))
            points = sorted((labels(field.get('labels', {})), v) for frame in frames
                            for field, column in zip(frame.get('schema', {}).get('fields', []), frame.get('data', {}).get('values', []))
                            if field.get('type') == 'number' for v in column if type(v) in {int, float} and math.isfinite(v))
            require(len(points) == len(numeric) and all(a[0] == b[0] and math.isclose(a[1], b[1], rel_tol=1e-6, abs_tol=1e-9)
                    for a, b in zip(points, numeric)), 'Grafana panel labels/values differ from the raw Prometheus query')
            raw_by_ref[ref] = raw
        require(set(response.get('results', {})) == {q['refId'] for q in queries}, 'Missing Grafana panel query results')
        results.append({'panelId': panel['id'], 'title': panel['title'], 'evaluationTimeMs': evaluation_ms,
                        'queries': queries, 'response': response, 'rawPrometheusByRef': raw_by_ref})
    ctx.write(label + '-grafana-queries.json', results)
    ctx.write(label + '-grafana-provisioning.json', {'dashboardUid': dashboard['dashboard']['uid'], 'provisioned': dashboard['meta']['provisioned'],
              'dataSource': {k: source.get(k) for k in ('uid', 'type', 'url', 'access', 'readOnly', 'isDefault')}})
    return results


def screenshot(ctx, label, start=None, end=None):
    # Chrome's real Grafana rendering is evidence; no generated/mock chart image.
    binary = next((shutil.which(n) for n in ('google-chrome', 'chromium', 'chromium-browser') if shutil.which(n)), None)
    require(binary, 'A native headless Chrome binary is required for the Grafana capture')
    ctx.run([binary, '--version'], 'version-chrome')
    url = ctx.grafana_url + '/d/helmsman-overview?orgId=1&kiosk&from=' + str(start or 'now-15m') + '&to=' + str(end or 'now')
    path = ctx.output / (label + '-grafana.png')
    profile = ROOT / '.cache' / ('grafana-browser-' + uuid.uuid4().hex)
    ctx.run([binary, '--headless', '--no-sandbox', '--disable-gpu', '--disable-dev-shm-usage', '--no-first-run',
             '--disable-background-networking', '--hide-scrollbars', '--user-data-dir=' + str(profile), '--window-size=1600,1200',
             '--virtual-time-budget=15000', '--timeout=30000', '--screenshot=' + str(path), url], label + '-browser', 90)
    require(path.is_file() and path.stat().st_size > 20000 and path.read_bytes().startswith(b'\x89PNG\r\n\x1a\n'), 'Grafana screenshot is missing or invalid')
    ctx.write(label + '-capture.json', {'at': RUNTIME.BOOT.now(), 'url': url, 'file': path.name, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
                                     'placement': 'Chrome shares the native runner with kind and k6; browser profile excluded from artifact'})


def verify_monitoring(ctx):
    state = ctx.wait_apps('scrape-ready', idle=True)
    expected = {p['metadata']['name']: {'service': p['metadata']['labels']['app.kubernetes.io/name'], 'ip': p['status']['podIP']} for p in state[2]}
    def healthy():
        data = ctx.http(ctx.prom_url + '/api/v1/targets?state=active')
        result = validate_targets(data, expected)
        ksm = ctx.query('up{job="kube-state-metrics"}')
        require(ksm and ksm[0]['value'][1] == '1', 'Kube-state-metrics scrape is not healthy')
        return result
    ctx.write('targets.json', ctx.poll(healthy, 'all pod scrape targets'))
    before = service_counts(ctx.query('sum by (service) (http_requests_total{' + BUSINESS + '})'))
    ctx.run(['python3', 'scripts/verify-cluster.py', '--output', str(ctx.output / 'known-traffic')], 'business-smoke', 300)
    request = Request('http://127.0.0.1:8088/api/login', data=b'{"username":"demo","password":"invalid-monitoring-probe"}',
                      headers={'Host': 'helmsman.local', 'Content-Type': 'application/json', 'X-Request-ID': 'monitoring-auth-rejection'})
    try:
        with urlopen(request, timeout=7) as response:status = response.status
    except HTTPError as error:status = error.code;error.close()
    require(status == 401, 'Known invalid login must produce a 4xx metric')
    def observed():
        counts = service_counts(ctx.query('sum by (service) (http_requests_total{' + BUSINESS + '})'))
        require(all(counts[n] >= before[n] + 1 for n in SERVICES), 'Known business requests not yet scraped for every service')
        errors = ctx.query('http_requests_total{' + BUSINESS + ',service="gateway",status_class="4xx"}')
        require(errors and any(float(r['value'][1]) > 0 for r in errors), 'Actual rejected-request series missing')
        buckets = ctx.query('sum by (service,le) (http_request_duration_seconds_bucket{' + BUSINESS + '})')
        require({r['metric']['service'] for r in buckets} == SERVICES and any(r['metric']['le'] == '0.25' for r in buckets), 'Actual latency buckets missing')
        raw = ctx.query('http_requests_total{job="helmsman-services"}')
        allowed = {'__name__', 'service', 'method', 'route', 'status_class', 'job', 'instance', 'namespace', 'pod'}
        require(all(set(r['metric']) <= allowed for r in raw), 'Unexpected/unbounded request metric labels')
        return {'before': before, 'after': counts, 'rejectedRequestSeries': errors, 'latencyBuckets': buckets, 'requestSeries': raw}
    ctx.write('known-series.json', ctx.poll(observed, 'known request/error/latency series'))


def verify_alerts(ctx):
    path = ctx.repo / 'deploy/platform/monitoring/rules/helmsman.rules.yaml'
    original = path.read_bytes();original_hash = hashlib.sha256(original).hexdigest()
    text = original.decode();require(text.count('for: 5m') == 2 and '> 0.01 and' in text and '> 0.25 and' in text, 'Unexpected production alert policy')
    forced = text.replace('for: 5m', 'for: 10s').replace('> 0.01 and', '> -1 and').replace('> 0.25 and', '> -1 and')
    started = process_start(ctx);rules(ctx, 'production-before')
    result = {'probe': 'Temporary Git-committed thresholds -1 and duration 10s; no real outage or external notification',
              'productionSha256': original_hash, 'processStartBefore': started, 'status': 'failed'}
    console = (ctx.output / 'alert-traffic-console.txt').open('w')
    summary = ctx.output / 'alert-traffic-summary.json'
    process = subprocess.Popen(['k6', 'run', '--env', 'BASE_URL=http://127.0.0.1:8088', '--env', 'INGRESS_HOST=helmsman.local',
                 '--env', 'SUMMARY_PATH=' + str(summary), '--env', 'REQUEST_RATE=25', '--env', 'DURATION_SECONDS=360', 'tests/k6/gitops-rollout.js'],
                 cwd=ROOT, env=ctx.env, stdout=console, stderr=subprocess.STDOUT, text=True)
    changed = False
    try:
        def traffic_ready():
            rows = ctx.query('sum(rate(http_requests_total{' + BUSINESS + ',service="gateway"}[5m]))')
            require(rows and float(rows[0]['value'][1]) >= 1, 'Waiting for real business traffic');return rows
        ctx.poll(traffic_ready, 'alert test business rate')
        ctx.poll(lambda: grafana_queries(ctx, 'active'), 'Grafana panel provisioning and values')
        path.write_text(forced);changed = True
        result['probeGitSha'] = ctx.commit('test: exercise alert state with explicit temporary thresholds', ['deploy/platform/monitoring/rules/helmsman.rules.yaml'])
        ctx.wait_platform();ctx.wait_apps('alert-profile')
        seen = {name: set() for name in ('HelmsmanGatewayHighErrors', 'HelmsmanGatewayHighLatency')}
        def loaded_probe():
            ctx.reload();current = rules(ctx, 'probe-loading')
            require(all(r['duration'] == 10 and '> -1' in r['query'] for r in current), 'Waiting for mounted probe policy');return current
        ctx.poll(loaded_probe, 'temporary policy reload', 180)
        def firing():
            current = rules(ctx, 'probe-evaluation')
            for r in current:seen[r['name']].add(r['state'])
            require(all(r['state'] == 'firing' for r in current), 'Waiting for both alerts firing');return current
        ctx.poll(firing, 'pending and firing alerts', 120)
        require(all({'pending', 'firing'} <= states for states in seen.values()), 'Pending-to-firing transition was not observed')
        result['observedProbeStates'] = {k: sorted(v) for k, v in seen.items()}
    except Exception as error:
        result['probeError'] = ctx.safe(error)
        raise
    finally:
        try:
            if changed:
                path.write_bytes(original)
                result['restoredGitSha'] = ctx.commit('test: restore production alert thresholds exactly', ['deploy/platform/monitoring/rules/helmsman.rules.yaml'])
                ctx.wait_platform();ctx.wait_apps('alert-restored')
                def recovered():
                    ctx.reload();current = rules(ctx, 'restored-evaluation')
                    require(all(r['duration'] == 300 and '> -1' not in r['query'] and r['state'] == 'inactive' for r in current), 'Waiting for restored policy and recovery');return current
                ctx.poll(recovered, 'alert recovery under restored production rules', 360)
                require(path.read_bytes() == original and process_start(ctx) == started, 'Rules or Prometheus process changed unexpectedly')
                result.update(restoredSha256=hashlib.sha256(path.read_bytes()).hexdigest(), processStartAfter=process_start(ctx), productionRestored=True)
            code = process.wait(timeout=420)
            require(code == 0 and summary.is_file(), 'Alert traffic failed its strict zero-failure/drop checks')
            result['traffic'] = alert_traffic_evidence(json.loads(summary.read_text()))
        except Exception as error:
            result['restorationOrTrafficError'] = ctx.safe(error)
            raise
        finally:
            if process.poll() is None:process.terminate();process.wait(timeout=15)
            console.close();ctx.write('alert-verification.json', result)
    result['status'] = 'passed';ctx.write('alert-verification.json', result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__);parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args();output = RUNTIME.UPDATE.fresh_output(args.output);ctx = RUNTIME.Runtime(output);error = None
    try:
        ctx.open();verify_monitoring(ctx)
        ctx.meta['alerts'] = verify_alerts(ctx)
        ctx.poll(lambda: grafana_queries(ctx, 'final'), 'final Grafana panel values');screenshot(ctx, 'monitoring')
        ctx.wait_apps('final-apps', idle=True)
        ctx.run(['python3', 'scripts/verify-cluster.py', '--output', str(output / 'final-functional')], 'final-business', 300)
        require(ctx.run(['git', 'rev-parse', 'HEAD'], 'final-source-sha') == ctx.checkout and not ctx.run(['git', 'status', '--porcelain'], 'final-source-status'), 'Source checkout changed')
        ctx.meta.update(status='passed', finalGitSha=ctx.revision, scope='Actual pod scrapes, Grafana query/render and temporary-policy alert transitions; no performance SLO')
    except Exception as caught:error = caught
    finally:ctx.finish(error)
    require(ctx.meta['status'] == 'passed', ctx.meta.get('error', 'Monitoring gate failed'))
    print('PASS: six-service monitoring, Grafana queries and alert firing/recovery')


if __name__ == '__main__':
    try:main()
    except (OSError, ValueError, RuntimeError) as error:print('FAIL: ' + RUNTIME.OBSERVE.safe_text(error), file=sys.stderr);sys.exit(1)
