#!/usr/bin/env python3
"""Optional bounded read-only profiler for one owned disposable Mac recovery run.

Never bootstraps, changes desired state, sends business requests, selects a Docker
context, exports raw CRI/spec/process data, or changes application acceptance.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import time

ROOT = Path(__file__).resolve().parents[1]
APPLICATIONS = {'gateway', 'auth', 'users', 'orders', 'inventory', 'notifications'}
NAMES = {'helmsman': APPLICATIONS, 'helmsman-monitoring': {'prometheus', 'grafana', 'kube-state-metrics'}}
CRI_POD_PREFIXES = dict(NAMES, **{'argocd': {'argocd-application-controller', 'argocd-repo-server', 'argocd-redis'},
    'kube-system': {'kube-apiserver', 'kube-controller-manager', 'kube-scheduler', 'etcd', 'coredns', 'kube-proxy', 'metrics-server', 'traefik'},
    'helmsman-platform': {'traefik'},
    'local-path-storage': {'local-path-provisioner'}})
CRI_NAMES = {namespace: set(names) for namespace, names in CRI_POD_PREFIXES.items()}
CRI_NAMES['argocd'].add('redis')
RESOURCES = {'hpa', 'pods', 'pods.metrics.k8s.io', 'events', 'deployments'}
INGRESS_RESOURCES = ('pods', 'deployments', 'events', 'pods.metrics.k8s.io')
INGRESS_NAMES = {'helmsman-platform': {'traefik'}}


class ProfileError(RuntimeError):pass
class Stopped(ProfileError):pass
class OwnerReadUnavailable(ProfileError):pass


def require(condition, message):
    if not condition:raise ProfileError(message)


def now():return datetime.now(timezone.utc).isoformat()


def unlinked(path):
    return not any(parent.is_symlink() for parent in (path, *path.parents))


def validate_paths(checkout, profile, output, duration, interval):
    cache = ROOT / '.cache'
    require(checkout.is_absolute() and checkout == checkout.resolve() and unlinked(checkout) and
            checkout.name == 'checkout' and checkout.parent.parent == cache and
            re.fullmatch(r'local-reproduction-[a-f0-9]+', checkout.parent.name), 'Use an absolute owned disposable checkout')
    require(re.fullmatch(r'helmsman-repro-[a-z0-9][a-z0-9-]{0,55}', profile or ''), 'Only disposable profile names are allowed')
    require(output.is_absolute() and output == output.resolve() and unlinked(output) and output.is_relative_to(cache) and
            not output.is_relative_to(checkout) and not checkout.is_relative_to(output) and not output.exists(),
            'Use a fresh unlinked output directory outside the checkout under root .cache')
    require(type(duration) is int and 0 < duration <= 1800 and math.isfinite(interval) and interval >= 10,
            'Duration must be 1..1800 seconds and interval at least 10 seconds')


def safe_text(value, secrets):
    value = str(value)[:4096]
    for secret in sorted((v for v in secrets if isinstance(v, str) and v), key=len, reverse=True):value = value.replace(secret, '[REDACTED]')
    value = re.sub(r'v1\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+', '[REDACTED_TOKEN]', value)
    value = re.sub(r'(?i)(bearer\s+)\S+', r'\1[REDACTED]', value)
    value = re.sub(r'(?i)((?:password|token|secret|authorization|signing_key)\s*[=:]\s*)[^\s,;]+', r'\1[REDACTED]', value)
    return re.sub(r'(https?://)[^/\s@]+@', r'\1[REDACTED]@', value)


def select(value, keys, secrets=()):
    return {key: safe_text(value[key], secrets) if isinstance(value[key], str) else value[key]
            for key in keys if key in value and isinstance(value[key], (str, int, float, bool, type(None)))}


def workload(namespace, name, allowed=NAMES):
    return (namespace in allowed and isinstance(name, str) and re.fullmatch(r'[a-z0-9][a-z0-9.-]{0,252}', name) and
            any(name == item or name.startswith(item + '-') for item in allowed[namespace]))


def project_kubernetes(resource, namespace, data, secrets):
    require(resource in RESOURCES and namespace in NAMES, 'Unsupported read projection')
    return _project_workloads(resource, namespace, data, secrets, NAMES)


def project_ingress(resource, data, secrets):
    require(resource in INGRESS_RESOURCES, 'Unsupported ingress read projection')
    return _project_workloads(resource, 'helmsman-platform', data, secrets, INGRESS_NAMES)


def _project_workloads(resource, namespace, data, secrets, names):
    rows = []
    for item in data.get('items', []):
        meta, status = item.get('metadata', {}), item.get('status', {})
        name = meta.get('name', '')
        if meta.get('namespace') != namespace:continue
        if resource == 'events':
            obj = item.get('involvedObject', {})
            if obj.get('kind') not in {'HorizontalPodAutoscaler', 'Pod', 'Deployment', 'ReplicaSet'} or not workload(namespace, obj.get('name'), names):continue
            row = select(item, ['reason', 'message', 'type', 'count', 'firstTimestamp', 'lastTimestamp', 'eventTime'], secrets)
            row.update(object=select(obj, ['kind', 'name', 'uid'], secrets), namespace=namespace)
            rows.append(row);continue
        if resource == 'hpa' and (namespace != 'helmsman' or name not in {'gateway', 'orders'}):continue
        if resource != 'hpa' and not workload(namespace, name, names):continue
        row = dict(name=name, namespace=namespace)
        row.update(select(meta, ['generation', 'deletionTimestamp'], secrets))
        if resource == 'hpa':
            row.update(select(status, ['currentReplicas', 'desiredReplicas', 'lastScaleTime', 'observedGeneration'], secrets))
            row['cpuMetrics'] = [select(metric['resource'].get('current', {}), ['averageUtilization', 'averageValue'], secrets)
                for metric in (status.get('currentMetrics') or []) if metric.get('type') == 'Resource' and metric.get('resource', {}).get('name') == 'cpu']
        elif resource == 'pods.metrics.k8s.io':
            row.update(select(item, ['timestamp', 'window'], secrets))
            row['containers'] = [dict(name=container['name'], **select(container.get('usage', {}), ['cpu', 'memory'], secrets))
                for container in item.get('containers', []) if container.get('name') in names[namespace]]
        elif resource == 'pods':
            row.update(select(status, ['phase', 'startTime', 'reason'], secrets));row['containers'] = []
            for container in status.get('containerStatuses', []):
                if container.get('name') not in names[namespace]:continue
                projected = select(container, ['name', 'ready', 'restartCount', 'started'], secrets)
                projected['lastTermination'] = select(container.get('lastState', {}).get('terminated', {}),
                    ['exitCode', 'signal', 'reason', 'message', 'startedAt', 'finishedAt'], secrets)
                projected['state'] = {key: select(value, ['reason', 'message', 'startedAt', 'finishedAt', 'exitCode', 'signal'], secrets)
                    for key, value in container.get('state', {}).items() if key in {'running', 'waiting', 'terminated'}}
                row['containers'].append(projected)
        else:
            row.update(select(status, ['replicas', 'readyReplicas', 'availableReplicas', 'updatedReplicas', 'unavailableReplicas', 'observedGeneration'], secrets))
            desired = item.get('spec', {}).get('replicas', 1)
            row['desiredReplicas'] = desired if type(desired) is int else None
        if resource != 'pods.metrics.k8s.io':
            row['conditions'] = [select(condition, ['type', 'status', 'reason', 'message', 'lastTransitionTime', 'lastUpdateTime'], secrets)
                for condition in status.get('conditions', []) if resource != 'pods' or condition.get('type') in {'Ready', 'ContainersReady', 'PodScheduled', 'Initialized'}]
        rows.append(row)
    return rows


def project_cri(data):
    rows = {}
    for container in data.get('containers', []):
        labels = container.get('labels', {})
        namespace, pod = labels.get('io.kubernetes.pod.namespace'), labels.get('io.kubernetes.pod.name')
        name = labels.get('io.kubernetes.container.name') or container.get('metadata', {}).get('name')
        identity = container.get('id', '')
        if namespace not in CRI_NAMES or name not in CRI_NAMES[namespace] or not workload(namespace, pod, CRI_POD_PREFIXES) or not re.fullmatch(r'[a-f0-9]{64}', identity):continue
        rows[identity] = {'containerId': identity, 'namespace': namespace, 'pod': pod, 'container': name}
    return rows


def sqlite_header_projection(header):
    # SQLite bytes 18/19: 1=legacy rollback format, 2=WAL format.
    # https://www.sqlite.org/fileformat.html#file_format_version_numbers
    require(len(header) == 20 and header[:16] == b'SQLite format 3\x00', 'Exactly twenty SQLite header bytes required')
    page_size = int.from_bytes(header[16:18], 'big');page_size = 65536 if page_size == 1 else page_size
    require(512 <= page_size <= 65536 and page_size & (page_size - 1) == 0 and header[18] == header[19] and header[18] in {1, 2}, 'Invalid SQLite header fields')
    return {'headerBytesRead': 20, 'pageSizeBytes': page_size, 'writeVersion': header[18], 'readVersion': header[19],
            'journalMode': 'wal' if header[18] == 2 else 'rollback'}


def project_host_processes(text, checkout):
    processes = {}
    for line in text.splitlines():
        parts = line.split(None, 5)
        if len(parts) != 6:continue
        try:pid, parent, cpu, rss = int(parts[0]), int(parts[1]), float(parts[2]), int(parts[3])
        except ValueError:continue
        if not math.isfinite(cpu) or cpu < 0 or rss < 0:continue
        processes[pid] = {'pid': pid, 'parentPid': parent, 'cpuPercent': cpu, 'rssKiB': rss, 'elapsed': parts[4], '_command': parts[5]}
    anchors = {pid for pid, value in processes.items() if str(checkout / 'scripts/performance-capacity-worker.py') in value['_command'] and 'load-capture' in value['_command']}
    descendants = set(anchors)
    for _ in range(len(processes)):
        before = len(descendants);descendants.update(pid for pid, value in processes.items() if value['parentPid'] in descendants)
        if before == len(descendants):break
    rows = []
    for pid in descendants - anchors:
        row = dict(processes[pid]);command = row.pop('_command')
        try:executable = Path(shlex.split(command)[0]).name
        except (ValueError, IndexError):continue
        is_load = executable == 'k6' and 'tests/k6/capacity.js' in command
        # macOS ps does not quote executable paths containing spaces. The
        # verified ancestry + owned profile still bind these exact app suffixes.
        chrome_app = any(suffix in command for suffix in (
            '/Google Chrome.app/Contents/MacOS/Google Chrome --',
            '/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing --'))
        is_browser = (executable in {'chrome-headless-shell', 'google-chrome', 'chromium', 'Chromium', 'Google Chrome'} or chrome_app) and str(checkout / '.cache/grafana-browser-') in command
        if is_load or is_browser:row['kind'] = 'k6' if is_load else 'browser';rows.append(row)
    return rows


# One remotely bounded read-only node exec. CRI/task metadata is consumed only
# privately; all exported fields are explicitly projected on the host.
NODE_SCRIPT = r'''set -u
section() { printf '\n@@HELMSMAN_SECTION %s\n' "$1"; }
section cri
crictl ps -o json 2>/dev/null || true
section tasks
tasks=$(ctr -n k8s.io tasks list 2>/dev/null || true)
printf '%s\n' "$tasks"
for f in stat meminfo uptime pressure/cpu pressure/io pressure/memory; do
  section "node.proc.$f"; cat "/proc/$f" 2>/dev/null || true
done
section node.clock
date -u +%Y-%m-%dT%H:%M:%SZ
for f in cpu.stat cpu.max memory.current memory.max memory.stat memory.events io.stat; do
  section "node.cgroup.$f"; cat "/sys/fs/cgroup/$f" 2>/dev/null || true
done
printf '%s\n' "$tasks" | while read -r id pid state rest; do
  case "$id" in ''|*[!a-f0-9]*) continue ;; esac
  case "$pid" in ''|*[!0-9]*) continue ;; esac
  [ "$pid" -gt 0 ] || continue
  cg=$(awk -F: '$1 == "0" {print $3}' "/proc/$pid/cgroup" 2>/dev/null || true)
  case "$cg" in /*) ;; *) continue ;; esac
  case "$cg" in *..*) continue ;; esac
  section "task.$id.identity"; printf '%s\n%s\n' "$pid" "$cg"
  for f in cpu.stat cpu.max memory.current memory.max memory.stat memory.events io.stat; do
    section "task.$id.$f"; cat "/sys/fs/cgroup$cg/$f" 2>/dev/null || true
  done
done
'''


def sections(text):
    result = {};current = None
    for line in text.splitlines():
        if line.startswith('@@HELMSMAN_SECTION '):current = line.split(' ', 1)[1];result[current] = []
        elif current is not None:result[current].append(line)
    return {key: '\n'.join(value).strip() for key, value in result.items()}


def numeric_rows(text):
    result = {}
    for line in text.splitlines():
        parts = line.split()
        if not parts or not re.fullmatch(r'[A-Za-z0-9_:()]+', parts[0]):continue
        values = parts[1:]
        if values and values[-1] == 'kB':values = values[:-1]
        if values and all(re.fullmatch(r'[0-9]+', value) for value in values):result[parts[0].rstrip(':')] = [int(value) for value in values[:32]]
    return result


def counters(text):
    return {key: values[0] for key, values in numeric_rows(text).items() if len(values) == 1}


def io_counters(text):
    result = {}
    for line in text.splitlines():
        parts = line.split()
        if not parts or not re.fullmatch(r'[0-9]+:[0-9]+', parts[0]):continue
        result[parts[0]] = {key: int(value) for item in parts[1:] if '=' in item for key, value in [item.split('=', 1)]
                            if key in {'rbytes', 'wbytes', 'rios', 'wios', 'dbytes', 'dios'} and value.isdigit()}
    return result


def pressure(text):
    result = {}
    for line in text.splitlines():
        parts = line.split()
        if not parts or parts[0] not in {'some', 'full'}:continue
        result[parts[0]] = {}
        for item in parts[1:]:
            key, separator, value = item.partition('=')
            if separator and key in {'avg10', 'avg60', 'avg300', 'total'} and re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', value):result[parts[0]][key] = float(value) if '.' in value else int(value)
    return result


def cpu_max(text):
    parts=text.split()
    if len(parts) != 2 or not parts[1].isdigit() or int(parts[1]) <= 0:return None
    if parts[0] != 'max' and (not parts[0].isdigit() or int(parts[0]) <= 0):return None
    return {'quotaMicros':None if parts[0] == 'max' else int(parts[0]), 'periodMicros':int(parts[1]), 'unlimited':parts[0] == 'max'}


def memory_max(text):
    text=text.strip()
    if text != 'max' and not text.isdigit():return None
    return {'bytes':None if text == 'max' else int(text), 'unlimited':text == 'max'}


def project_node(text):
    data = sections(text)
    cri = project_cri(json.loads(data.get('cri', '{}') or '{}'))
    def cgroup(prefix):
        current = data.get(prefix + 'memory.current', '')
        quota=cpu_max(data.get(prefix + 'cpu.max', ''));limit=memory_max(data.get(prefix + 'memory.max', ''))
        memory=counters(data.get(prefix + 'memory.stat', ''))
        missing=[name for name,value in [('cpu.max',quota),('memory.max',limit),('memory.stat',memory)] if not value]
        return {'cpu': counters(data.get(prefix + 'cpu.stat', '')), 'memoryCurrentBytes': int(current) if current.isdigit() else None,
                'memoryEvents': counters(data.get(prefix + 'memory.events', '')), 'io': io_counters(data.get(prefix + 'io.stat', '')),
                'cpuMax':quota, 'memoryMax':limit, 'memoryStat':memory, 'optionalMissingData':missing}
    node = {'procStat': numeric_rows(data.get('node.proc.stat', '')), 'meminfoKiB': counters(data.get('node.proc.meminfo', '')),
            'pressure': {name: pressure(data.get('node.proc.pressure/' + name, '')) for name in ('cpu', 'io', 'memory')},
            'cgroup': cgroup('node.cgroup.')}
    uptime = data.get('node.proc.uptime', '')
    node['uptimeSeconds'] = [float(value) for value in uptime.split() if re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', value)]
    clock = data.get('node.clock', '')
    if re.fullmatch(r'[0-9]{4}-[0-9TZ:+.-]+', clock):node['clockUTC'] = clock
    containers = []
    for identity, metadata in cri.items():
        fields = data.get('task.' + identity + '.identity', '').splitlines()
        if len(fields) != 2 or not fields[0].isdigit() or not re.fullmatch(r'/[A-Za-z0-9_./:-]*', fields[1]) or '..' in fields[1]:continue
        containers.append(dict(metadata, pid=int(fields[0]), cgroupPath=fields[1], **cgroup('task.' + identity + '.')))
    return {'node': node, 'containers': containers, 'expectedRunningContainers': len(cri),
            'mappedContainers': len(containers), 'mappingComplete': len(cri) == len(containers) and bool(cri)}


def read_phase(core, at):
    result = {'phase': 'setup'}
    path = core / 'capacity/k6-console.txt'
    if path.is_file():
        with path.open(errors='replace') as stream:text=stream.read(64 * 1024)
        match = re.search(r'HELMSMAN_TRAFFIC_STARTED ([0-9]+)', text)
        if match:
            started = int(match[1]) / 1000;elapsed = at - started
            result.update(firstSuccessfulPreparationRequestAt=started, elapsedSeconds=round(elapsed, 3),
                          phase='preparation' if elapsed < 90 else 'steady' if elapsed < 390 else 'recovery')
    if (core / 'capacity/k6-summary.json').is_file() or (core / 'capacity/worker-result.json').is_file():result['phase'] = 'recovery'
    return result


class Profiler:
    def __init__(self, args):
        validate_paths(args.checkout, args.profile, args.output, args.duration, args.interval)
        self.args=args;self.checkout=args.checkout;self.output=args.output;self.commands=[];self.secrets=[]
        self.sampling={'attemptedBatches':0,'completedBatches':0,'batchesWithHoles':0,'ownershipHoleBatches':0}
        self.core=self.checkout / '.cache/mac-performance';self.owner_path=self.checkout / '.cache/helmsman-local/owner.json'
        self.socket=Path(os.environ['HOME']) / '.colima' / args.profile / 'docker.sock'
        target='unix://' + str(self.socket)
        require(not os.environ.get('DOCKER_HOST') or os.environ['DOCKER_HOST'] == target, 'Inherited Docker host differs from selected disposable profile')
        self.docker=['docker', '--host', target]
        self.env={key:value for key,value in os.environ.items() if key in {'PATH','HOME','USER','LOGNAME','TMPDIR','LANG','LC_ALL'}}
        self.env.update(DOCKER_CONFIG=str(self.checkout / '.tools/docker-config'), KUBECONFIG=str(self.checkout / '.cache/helmsman-kubeconfig'))
        self.owner=self.read_owner()
        kube=self.checkout / '.cache/helmsman-kubeconfig'
        require(kube.is_file() and not kube.is_symlink() and not kube.stat().st_mode & 0o077, 'Private clone kubeconfig required')
        require((self.checkout / '.tools/platform/bin/kubectl').is_file(), 'Clone kubectl is missing')
        credentials=self.checkout / '.cache/helmsman-local/credentials.json'
        if credentials.is_file() and not credentials.is_symlink():
            values=json.loads(credentials.read_text());self.secrets=[v for v in values.values() if isinstance(v,str)]
        self.output.mkdir(parents=True);self.deadline=time.monotonic()+args.duration
        self.result={'status':'running', 'startedAt':now(), 'profile':args.profile, 'checkout':str(self.checkout), 'durationSeconds':args.duration,
            'intervalSeconds':args.interval, 'sourceSha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            'owner':{key:self.owner[key] for key in ('runId','engineId','nodeId')}, 'readOnly':True, 'applicationAcceptanceChanged':False,
            'sampling':self.sampling,
            'sqliteJournalMode':{'status':'not-collected','reason':'Root-owned verified mount/header proof is collected by the preload WAL gate'}}
        revision=self.core / 'checkout-sha.txt'
        value=revision.read_text().strip() if revision.is_file() else ''
        self.result['checkoutGitSha']=value if re.fullmatch(r'[a-f0-9]{40}',value) else None
        (self.output / 'metadata.json').write_text(json.dumps(self.result,indent=2)+'\n')

    def read_owner(self):
        require(self.owner_path.is_file() and not self.owner_path.is_symlink(), 'Settled clone ownership file required')
        owner=json.loads(self.owner_path.read_text())
        require(owner.get('name') == 'helmsman' and owner.get('creationPending') is False and re.fullmatch(r'[a-f0-9]{64}',owner.get('nodeId','')) and
                isinstance(owner.get('engineId'),str) and bool(owner['engineId']) and re.fullmatch(r'[a-f0-9]{32}',owner.get('runId','')), 'Settled clone ownership required')
        return owner

    def core_result(self):return (self.core / 'result.json').is_file()

    def command(self, command, label, data=None):
        if hasattr(self,'core') and self.core_result():raise Stopped('core-result')
        record={'label':label,'command':command,'startedAt':now(),'hardTimeoutSeconds':3};process=None;stdout=stderr='';passed=False
        started=time.monotonic()
        try:
            remaining=getattr(self,'deadline',started+3)-started
            if remaining <= 0:record['deadlineReached']=True;return '',False
            process=subprocess.Popen(command,cwd=ROOT,env=self.env,text=True,stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
                                     stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=False)
            try:stdout,stderr=process.communicate(input=data,timeout=min(3,remaining))
            except subprocess.TimeoutExpired:
                record['timedOut']=True;process.kill();stdout,stderr=process.communicate(timeout=1)
            passed=process.returncode == 0 and not record.get('timedOut')
            record['exitCode']=process.returncode
            return stdout,passed
        except (OSError,subprocess.TimeoutExpired) as error:
            record['errorType']=type(error).__name__;return '',False
        finally:
            try:
                if process is not None and process.poll() is None:
                    process.kill();process.communicate(timeout=1)
            finally:
                record.update(completedAt=now(),elapsedSeconds=round(time.monotonic()-started,6),status='passed' if passed else 'hole',
                              stdoutBytes=len(stdout.encode()),stderrBytes=len(stderr.encode()))
                self.commands.append(record)
                with (self.output / 'commands.jsonl').open('a') as stream:stream.write(json.dumps(record)+'\n')

    def verify_owner(self):
        require(self.read_owner() == self.owner, 'Captured ownership changed; stop profiling')
        require(self.socket.is_socket(), 'Disposable Docker socket is missing; stop profiling')
        engine,passed=self.command(self.docker+['info','--format','{{.ID}}'],'owner-engine')
        if not passed:raise OwnerReadUnavailable('owner-engine')
        require(engine.strip() == self.owner['engineId'], 'Docker engine ownership mismatch')
        template='{"id":{{json .Id}},"name":{{json .Name}},"cluster":{{json (index .Config.Labels "io.x-k8s.kind.cluster")}}}'
        text,passed=self.command(self.docker+['inspect','--format',template,self.owner['nodeId']],'owner-node')
        if not passed:raise OwnerReadUnavailable('owner-node')
        node=json.loads(text)
        require(node == {'id':self.owner['nodeId'],'name':'/helmsman-control-plane','cluster':'helmsman'}, 'Docker node ownership mismatch')

    def kube_command(self, resource, namespace):
        require(resource in RESOURCES and namespace in NAMES and (resource != 'hpa' or namespace == 'helmsman'), 'Kubernetes read is outside the allowlist')
        return [str(self.checkout / '.tools/platform/bin/kubectl'),'--kubeconfig',str(self.checkout / '.cache/helmsman-kubeconfig'),
                '--context','kind-helmsman','--request-timeout=2s','-n',namespace,'get',resource,'-o','json']

    def namespace_guards(self):
        rows=[]
        for namespace in NAMES:
            command=[str(self.checkout / '.tools/platform/bin/kubectl'),'--kubeconfig',str(self.checkout / '.cache/helmsman-kubeconfig'),
                     '--context','kind-helmsman','--request-timeout=2s','get','namespace',namespace,'-o','json']
            text,passed=self.command(command,'namespace-owner-'+namespace)
            row={'namespace':namespace,'checkedAt':now(),'status':'hole'}
            if not passed:row['reason']='request-failed'
            else:
                try:
                    metadata=json.loads(text)['metadata']
                    matches=(metadata['name'] == namespace and
                             metadata.get('labels',{}).get('helmsman.dev/local-owner') == self.owner['runId'])
                    row['status']='passed' if matches else 'mismatch'
                except (ValueError,TypeError,KeyError,AttributeError):row['reason']='invalid-response'
            rows.append(row)
        return rows

    def collect_ingress(self):
        rows=[]
        for resource in INGRESS_RESOURCES:
            command=self.docker+['exec',self.owner['nodeId'],'timeout','--kill-after=1s','2s',
                'kubectl','--kubeconfig','/etc/kubernetes/admin.conf','--request-timeout=2s',
                '-n','helmsman-platform','get',resource,'-o','json']
            text,passed=self.command(command,'ingress-'+resource)
            row={'resource':resource,'namespace':'helmsman-platform','status':'hole'}
            if passed:
                try:row.update(status='passed',data=project_ingress(resource,json.loads(text),self.secrets))
                except (ValueError,TypeError,KeyError) as error:row['errorType']=type(error).__name__
            rows.append(row)
        return rows

    def collect_kubernetes(self):
        rows=[]
        queries=[('hpa','helmsman')]+[(resource,namespace) for namespace in NAMES for resource in ('pods.metrics.k8s.io','pods','deployments','events')]
        for resource,namespace in queries:
            text,passed=self.command(self.kube_command(resource,namespace),'kube-'+namespace+'-'+resource)
            record={'resource':resource,'namespace':namespace,'status':'hole'}
            if passed:
                try:record.update(status='passed',data=project_kubernetes(resource,namespace,json.loads(text),self.secrets))
                except (ValueError,TypeError,KeyError) as error:record['errorType']=type(error).__name__
            rows.append(record)
        return rows

    def collect_node(self):
        text,passed=self.command(self.docker+['exec','-i',self.owner['nodeId'],'timeout','--kill-after=1s','2s','sh','-s'],'node-proc-cgroups',NODE_SCRIPT)
        try:result=project_node(text)
        except (ValueError,TypeError,KeyError) as error:return {'status':'hole','errorType':type(error).__name__}
        node=result['node'];missing=[]
        if not node['procStat'].get('cpu') or not node['meminfoKiB']:missing.append('node-proc-counters')
        if not node['cgroup']['cpu'] or node['cgroup']['memoryCurrentBytes'] is None:missing.append('node-cgroup-counters')
        if not result['mappingComplete'] or result['mappedContainers'] == 0:missing.append('complete-nonempty-cri-mapping')
        if any(not row['cpu'] or row['memoryCurrentBytes'] is None for row in result['containers']):missing.append('container-cgroup-counters')
        complete=not missing
        status='passed' if passed and complete else 'partial' if text.strip() else 'hole'
        return dict(result,status=status,dataComplete=complete,missingData=missing,remoteTimeoutSeconds=2)

    def collect_host(self):
        result={}
        if self.args.host_metrics:
            for name,command in [('vmStat',['vm_stat']),('swapUsage',['sysctl','-n','vm.swapusage'])]:
                text,passed=self.command(command,'host-'+name)
                if name == 'vmStat':
                    value={match[1].strip().replace(' ','_'):int(match[2]) for line in text.splitlines()
                           for match in [re.fullmatch(r'([A-Za-z ]+):\s*([0-9]+)\.?',line.strip())] if match}
                    page=re.search(r'page size of ([0-9]+) bytes',text)
                    if page:value['pageSizeBytes']=int(page[1])
                else:
                    value={name+'Bytes':int(float(size) * {'K':1024,'M':1024**2,'G':1024**3}[unit])
                           for name,size,unit in re.findall(r'(total|used|free)\s*=\s*([0-9]+(?:\.[0-9]+)?)([KMG])',text)}
                result[name]={'status':'passed' if passed else 'hole','counters':value}
        if self.args.host_processes:
            text,passed=self.command(['ps','-axo','pid=,ppid=,%cpu=,rss=,etime=,command='],'host-owned-processes')
            result['processes']={'status':'passed' if passed else 'hole','rows':project_host_processes(text,self.checkout) if passed else []}
        return result

    def batch(self):
        started=now();unavailable=None
        try:self.verify_owner()  # Ownership gates precede every data query, regardless of app readiness.
        except OwnerReadUnavailable as error:unavailable=str(error)
        record={'startedAt':started,'status':'partial'}
        try:
            if unavailable:
                record.update(status='ownership-hole',dataComplete=False,
                              phase={'phase':'unknown','reason':'ownership-unverified'},
                              ownership={'status':'hole','reason':'owner-read-unavailable','check':unavailable})
                return record
            record.update(ownership={'status':'passed'},phase=read_phase(self.core,time.time()))
            record['ingress']=self.collect_ingress()
            guards=self.namespace_guards();record['namespaceOwnership']=guards
            require(not any(row['status'] == 'mismatch' for row in guards),'Kubernetes namespace ownership mismatch; stop profiling')
            if len(guards) == len(NAMES) and all(row['status'] == 'passed' for row in guards):
                record['kubernetes']=self.collect_kubernetes()
            else:
                record['kubernetes']=[{'resource':'all-allowlisted','status':'hole','reason':'namespace-ownership-unverified'}]
            record['node']=self.collect_node();record['host']=self.collect_host()
            record['status']='completed-with-holes' if any(row['status'] != 'passed' for row in record['kubernetes']+record['ingress']) or record['node']['status'] != 'passed' else 'completed'
        finally:
            record['completedAt']=now()
            with (self.output / 'samples.jsonl').open('a') as stream:stream.write(json.dumps(record)+'\n')
            counts=getattr(self,'sampling',{})
            for name,increment in [('attemptedBatches',1),('completedBatches',record['status']=='completed'),
                                   ('batchesWithHoles',record['status']!='completed'),('ownershipHoleBatches',record['status']=='ownership-hole')]:
                counts[name]=counts.get(name,0)+increment
            self.sampling=counts
        return record

    def run(self):
        try:
            while time.monotonic() < self.deadline:
                if self.core_result():self.result.update(status='stopped',stopReason='core-result');break
                started=time.monotonic();self.batch()
                remaining=min(self.args.interval-(time.monotonic()-started),self.deadline-time.monotonic())
                if remaining > 0:time.sleep(remaining)
            else:self.result.update(status='stopped',stopReason='duration')
        except Stopped as error:self.result.update(status='stopped',stopReason=str(error))
        except (InterruptedError,KeyboardInterrupt):self.result.update(status='stopped',stopReason='interrupted')
        except Exception as error:self.result.update(status='failed',stopReason='ownership-or-profiler-error',errorType=type(error).__name__)
        finally:
            self.result.update(completedAt=now(),sampling=getattr(self,'sampling',{}))
            (self.output / 'metadata.json').write_text(json.dumps(self.result,indent=2)+'\n')
            (self.output / 'result.json').write_text(json.dumps(self.result,indent=2)+'\n')
        return self.result['status'] != 'failed'


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--checkout',type=Path,required=True)
    parser.add_argument('--profile',required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--duration',type=int,default=1200)
    parser.add_argument('--interval',type=float,default=30)
    parser.add_argument('--host-metrics',action='store_true')
    parser.add_argument('--host-processes',action='store_true')
    args=parser.parse_args()
    def interrupted(*_):raise InterruptedError('Profiling interrupted')
    previous=signal.signal(signal.SIGTERM,interrupted)
    try:
        if not Profiler(args).run():raise SystemExit('FAIL: read-only profiler stopped; inspect safe profiling evidence')
    finally:signal.signal(signal.SIGTERM,previous)


if __name__ == '__main__':main()
