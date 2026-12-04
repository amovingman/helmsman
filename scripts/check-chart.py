#!/usr/bin/env python3
"""Static Helm render assertions; requires Helm and Ruby's standard YAML/JSON libraries."""
import json
from pathlib import Path
import subprocess
import sys

helm = sys.argv[1] if len(sys.argv) > 1 else '.tools/platform/bin/helm'
chart = 'charts/helmsman-service'


def render(service, overrides=()):
    command = [helm, 'template', service, chart, '--namespace', 'helmsman', '-f', f'deploy/{service}/values.yaml', *overrides]
    result = subprocess.run(command, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert result.returncode == 0, result.stderr
    parsed = subprocess.check_output(['ruby', '-ryaml', '-rjson', '-e', 'puts JSON.generate(YAML.load_stream(STDIN.read))'], input=result.stdout, text=True)
    return {item['kind']: item for item in json.loads(parsed)}


for service in ['gateway', 'auth', 'users', 'orders', 'inventory', 'notifications']:
    lint = subprocess.run([helm, 'lint', chart, '--strict', '-f', f'deploy/{service}/values.yaml'], text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert lint.returncode == 0, lint.stdout + lint.stderr
    docs = render(service)
    deployment = docs['Deployment']
    spec = deployment['spec']
    pod = spec['template']['spec']
    container = pod['containers'][0]
    assert deployment['metadata']['name'] == service and deployment['metadata']['labels']['app.kubernetes.io/name'] == service
    assert spec['selector']['matchLabels'] == {key: spec['template']['metadata']['labels'][key] for key in ['app.kubernetes.io/name', 'app.kubernetes.io/instance']}
    assert spec['strategy']['rollingUpdate'] == {'maxUnavailable': 0, 'maxSurge': 1}
    assert pod['securityContext'] == {'runAsNonRoot': True, 'runAsUser': 65532, 'runAsGroup': 65532, 'seccompProfile': {'type': 'RuntimeDefault'}}
    assert container['securityContext'] == {'allowPrivilegeEscalation': False, 'readOnlyRootFilesystem': True, 'capabilities': {'drop': ['ALL']}}
    assert container['readinessProbe']['httpGet'] == {'path': '/readyz', 'port': 'http'} and container['livenessProbe']['httpGet'] == {'path': '/healthz', 'port': 'http'}
    assert container['ports'] == [{'name': 'http', 'containerPort': 8080, 'protocol': 'TCP'}]
    assert docs['Service']['spec']['selector'] == spec['selector']['matchLabels']
    assert docs['ConfigMap']['data']['DRAIN_DELAY'] == '5s' and pod['terminationGracePeriodSeconds'] == 25
    assert ('Ingress' in docs) == (service == 'gateway')
    if service == 'auth':
        assert container['envFrom'][-1]['secretRef']['name'] == 'helmsman-auth'
    print('PASS: strict lint and rendered workload invariants:', service)

base = render('gateway')
changed = render('gateway', ['--set-string', 'config.READ_HEADER_TIMEOUT=6s'])
repeat = render('gateway')
checksum = lambda docs: docs['Deployment']['spec']['template']['metadata']['annotations']['checksum/config']
assert checksum(base) == checksum(repeat) and checksum(base) != checksum(changed)
assert 'replicas' not in render('gateway', ['--set', 'autoscaling.enabled=true'])['Deployment']['spec']
digest = 'sha256:' + 'a' * 64
assert render('gateway', ['--set-string', 'image.digest=' + digest])['Deployment']['spec']['template']['spec']['containers'][0]['image'] == 'helmsman/gateway@' + digest
print('PASS: stable/changing ConfigMap checksum, HPA replica omission, and digest image reference')

invalid = [
    ('replicas=0', False), ('serviceName=payments', False), ('image.tag=latest', True),
    ('image.tag=', True), ('image.repository=', True), ('resources.requests.cpu=0', True),
    ('resources.limits.memory=0Mi', True), ('resources.limits=null', False),
    ('terminationGracePeriodSeconds=19', False), ('config.DRAIN_DELAY=31s', True),
    ('config.SHUTDOWN_TIMEOUT=0s', True), ('config.HTTP_ADDR=:8081', True),
    ('config.DEMO_PASSWORD=must-not-render', True), ('rollingUpdate.maxSurge=0', False),
    ('rollingUpdate.maxUnavailable=1', False), ('readinessProbe.periodSeconds=0', False),
    ('progressDeadlineSeconds=2', False), ('ingress.hostname=BAD-HOST', True), ('ingress.path=/private', True),
]
for value, string in invalid:
    result = subprocess.run([helm, 'template', 'gateway', chart, '-f', 'deploy/gateway/values.yaml', '--set-string' if string else '--set', value], text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert result.returncode != 0, value + ' unexpectedly accepted'
    print('PASS: rejected invalid value:', value)
result = subprocess.run([helm, 'template', 'auth', chart, '-f', 'deploy/auth/values.yaml', '--set', 'ingress.enabled=true'], text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
assert result.returncode != 0, 'non-gateway ingress unexpectedly accepted'
print('PASS: rejected non-gateway ingress')
print('PASS: all six service lint/renders, positive variants, and 20 invalid configuration cases')
