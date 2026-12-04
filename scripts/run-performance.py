#!/usr/bin/env python3
"""Collect five comparable GitOps image trials and a truthful local capacity attempt.

Successful execution certifies complete evidence, not that numerical goals were
met. Goal booleans, failures, drops and every duration stay visible in results.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import math
import os
import secrets
import signal
from pathlib import Path
import re
import statistics
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]


def module(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'scripts' / filename)
    value = importlib.util.module_from_spec(spec);spec.loader.exec_module(value);return value


MON = module('performance_monitoring', 'check-monitoring.py')
RUNTIME = MON.RUNTIME
SUMMARY = module('capacity_evidence', 'performance-summary.py')
INGRESS = module('ingress_recovery', 'check-ingress-recovery.py')
require = RUNTIME.require
RATE, DURATION, BEFORE_COMMIT = 25, 180, 30
IMAGE_PATHS = ['deploy/gateway/image-amd64.json', 'deploy/gateway/release-amd64.json']


def timing_summary(trials):
    require(len(trials) == 5 and all(t.get('evidenceComplete') and t.get('readyObservedAt') and t.get('deploymentCommitAt') for t in trials),
            'Exactly five complete comparable rollout trials are required')
    durations = []
    for trial in trials:
        commit, ready = [datetime.fromisoformat(trial[k].replace('Z', '+00:00')) for k in ('deploymentCommitAt', 'readyObservedAt')]
        require(commit.tzinfo is not None and ready.tzinfo is not None and ready >= commit, 'Invalid rollout UTC clocks')
        observer = datetime.fromisoformat(trial['observerStartedAt'].replace('Z', '+00:00'))
        require(observer.tzinfo is not None and observer < commit, 'Observer must start before the deployment-reference commit')
        duration = (ready - commit).total_seconds()
        require(math.isclose(duration, trial['deploymentCommitToObservedReadySeconds'], abs_tol=1e-6), 'Timing does not match raw UTC observations')
        require(abs(trial['wallMinusMonotonicSeconds']) < 1, 'Runner wall clock stepped during a timing trial')
        durations.append(duration)
    return {'trialCount': 5, 'everyDurationSeconds': durations, 'medianSeconds': statistics.median(durations), 'maxSeconds': max(durations),
            'allUnder90Seconds': all(d < 90 for d in durations), 'allAvailabilityGoalsMet': all(t['traffic']['availabilityGoalMet'] for t in trials),
            'clock': 'same runner UTC and monotonic; Git committer timestamps have one-second resolution; first complete readiness observation is an upper bound'}


def rollout_summary(data, rate=RATE, duration=DURATION):
    def metric(name, kind):
        value = data.get('metrics', {}).get(name, {})
        require(value.get('type') == kind and isinstance(value.get('values'), dict), 'Missing rollout metric: ' + name)
        return value['values']
    def number(value, name, integer=False):
        require(type(value) in {float, int} and math.isfinite(value) and value >= 0 and (not integer or value == int(value)), 'Invalid rollout metric: ' + name)
        return int(value) if integer else value
    def count(name):return number(metric(name, 'counter').get('count'), name, True)
    requests, successes, failures, drops = [count(n) for n in ('business_requests', 'business_successes', 'business_failures', 'dropped_iterations')]
    timeouts, iterations, http = [count(n) for n in ('request_timeouts', 'iterations', 'http_reqs')]
    require(requests > 0 and iterations == requests == successes + failures and requests + drops in {rate * duration, rate * duration + 1}, 'Incomplete rollout arrival/business accounting')
    checks, failed_http = metric('checks', 'rate'), metric('http_req_failed', 'rate')
    require(checks.get('passes') == successes and checks.get('fails') == failures and
            math.isclose(checks.get('rate', -1), successes / requests, abs_tol=1e-12), 'Rollout checks disagree with business outcomes')
    require(http == requests + 1 and failed_http.get('passes', -1) + failed_http.get('fails', -1) == http and
            0 <= timeouts <= failed_http.get('passes', -1) <= failures and
            math.isclose(failed_http.get('rate', -1), failed_http.get('passes', -1) / http, abs_tol=1e-12), 'Rollout HTTP outcomes are inconsistent')
    elapsed = number(data.get('state', {}).get('testRunDurationMs'), 'duration')
    require(elapsed >= duration * 1000 - 250, 'Rollout traffic ended early')
    p99 = number(metric('http_req_duration{workload:order-read}', 'trend').get('p(99)'), 'p99')
    return {'evidenceComplete': True, 'businessRequests': requests, 'successfulRequests': successes, 'businessFailures': failures,
            'httpFailureRate': failed_http['rate'], 'failedChecks': failures, 'requestTimeouts': timeouts, 'droppedIterations': drops,
            'scheduledRequests': rate * duration, 'scheduledRate': rate, 'durationSeconds': duration, 'testRunDurationMs': elapsed,
            'boundaryExtraIteration': requests + drops - rate * duration,
            'p99Milliseconds': p99, 'availabilityGoalMet': failures == timeouts == drops == 0}


def sample(ctx, directory, phase, elapsed):
    state = ctx.observe(directory)
    apps, deployments, pods = state
    by_name = {d['metadata']['name']: d for d in deployments};by_app = {a['metadata']['name']: a for a in apps}
    hpas = RUNTIME.SCALING.list_items(ctx.runner, 'hpa')
    require({h['metadata']['name'] for h in hpas} == set(RUNTIME.SCALING.MINIMA), 'Expected the two Git-owned HPAs')
    record = {'at': RUNTIME.BOOT.now(), 'phase': phase, 'elapsedSeconds': round(elapsed, 3), 'desiredGitSha': ctx.revision,
              'appsReady': RUNTIME.OBSERVE.apps_ready(apps, ctx.revision, RUNTIME.OBSERVE.CLUSTER_REPO),
              'hpas': [RUNTIME.SCALING.project_hpa(h, by_name[h['metadata']['name']], by_app['helmsman-' + h['metadata']['name']]) for h in hpas],
              'generatorHostLoadAverage': list(__import__('os').getloadavg())}
    try:
        metrics = RUNTIME.SCALING.list_items(ctx.runner, 'pods.metrics.k8s.io')
        record['podCPU'] = [{'pod': m['metadata']['name'], 'containers': [{'name': c['name'], 'cpu': c['usage']['cpu'], 'memory': c['usage']['memory']} for c in m['containers']]} for m in metrics]
    except RuntimeError as error:record['resourceMetricReadError'] = ctx.safe(error)
    events = RUNTIME.SCALING.list_items(ctx.runner, 'events')
    record['hpaEvents'] = [{'name': e['involvedObject']['name'], 'reason': e.get('reason'), 'message': ctx.safe(e.get('message', '')),
                            'at': e.get('lastTimestamp') or e.get('eventTime') or e['metadata'].get('creationTimestamp'), 'uid': e['metadata'].get('uid')}
                           for e in events if e.get('involvedObject', {}).get('kind') == 'HorizontalPodAutoscaler' and e['involvedObject']['name'] in RUNTIME.SCALING.MINIMA]
    with (ctx.output / 'replica-history.jsonl').open('a') as f:f.write(json.dumps(record) + '\n')
    return record, state


def start_load(ctx, directory, script, settings):
    directory.mkdir(parents=True, exist_ok=True)
    summary = directory / 'k6-summary.json';console = (directory / 'k6-console.txt').open('w')
    command = ['k6', 'run', '--env', 'BASE_URL=http://127.0.0.1:8088', '--env', 'INGRESS_HOST=helmsman.local', '--env', 'SUMMARY_PATH=' + str(summary)]
    for key, value in settings.items():command += ['--env', key + '=' + str(value)]
    command.append(script)
    entry = {'command': command, 'startedAt': RUNTIME.BOOT.now()};ctx.commands.append(entry)
    process = subprocess.Popen(command, cwd=ROOT, env=ctx.env, stdout=console, stderr=subprocess.STDOUT, text=True)
    return process, console, summary, entry


def stop_load(process, console, entry):
    if process.poll() is None:
        process.terminate()
        try:process.wait(timeout=15)
        except subprocess.TimeoutExpired:process.kill();process.wait(timeout=10)
    entry.update(exitCode=process.returncode, completedAt=RUNTIME.BOOT.now());console.close()


def capture_is_live(capture, process_live):
    return (process_live and abs(capture['wallMinusMonotonicSeconds']) < 1 and
            capture['startedAtEpochSeconds'] > capture['derivedSteadyStartEpochSeconds'] + 1 and
            capture['startedAtEpochSeconds'] <= capture['completedAtEpochSeconds'] < capture['derivedSteadyEndEpochSeconds'] - 1)


def rollout(ctx, index, baseline, release):
    directory = ctx.output / ('rollout-' + str(index).zfill(2));directory.mkdir()
    result = {'index': index, 'evidenceComplete': False, 'startedAt': RUNTIME.BOOT.now(), 'workload': {'rate': RATE, 'durationSeconds': DURATION, 'preAllocatedVUs': 120}}
    for path, data in baseline.items():(ctx.repo / path).write_bytes(data)
    result['baselineGitSha'] = ctx.commit('test: establish identical image A baseline ' + str(index), IMAGE_PATHS)
    ctx.wait_apps('baseline-' + str(index), idle=True)
    result['baselineImages'] = ctx.images
    result['baselineHPAs'] = ctx.last_idle_hpas
    process, console, summary, entry = start_load(ctx, directory, 'tests/k6/gitops-rollout.js', {'REQUEST_RATE': RATE, 'DURATION_SECONDS': DURATION})
    started = time.monotonic();wall_started = datetime.now(timezone.utc);first_request = None
    try:
        while first_request is None or time.time() < first_request + BEFORE_COMMIT:
            require(process.poll() is None, 'Traffic exited before the deployment commit')
            require(time.monotonic() - started < BEFORE_COMMIT + 90, 'Business traffic did not start before the commit bound')
            if first_request is None:
                match = re.search(r'HELMSMAN_TRAFFIC_STARTED ([0-9]+)', (directory / 'k6-console.txt').read_text())
                if match:
                    first_request = int(match[1]) / 1000
                    require(wall_started.timestamp() - 1 <= first_request <= time.time(), 'Unexpected business traffic clock marker')
                    result['firstBusinessRequestStartedAt'] = datetime.fromtimestamp(first_request, timezone.utc).isoformat()
            record, _ = sample(ctx, directory, 'rollout-before-commit', time.monotonic() - started)
            result.setdefault('observerStartedAt', record['at']);time.sleep(5)
        for path, data in release.items():(ctx.repo / path).write_bytes(data)
        result['deploymentGitSha'] = ctx.commit('test: identical gateway image A to B trial ' + str(index), IMAGE_PATHS)
        result['deploymentCommitAt'] = ctx.git('show', '-s', '--format=%cI', ctx.revision)
        result['releasedImages'] = ctx.images
        while True:
            require(process.poll() is None and time.time() < first_request + DURATION - 21, 'Release did not become ready with a post-ready traffic window')
            _, state = sample(ctx, directory, 'rollout-after-commit', time.monotonic() - started)
            try:
                identities = RUNTIME.VERIFY.validate_snapshot(*state, ctx.images, ctx.revision, RUNTIME.OBSERVE.CLUSTER_REPO)
                break
            except RuntimeError:time.sleep(5)
        ready = datetime.now(timezone.utc);mono_ready = time.monotonic()
        result.update(readyObservedAt=ready.isoformat(), runtimeImages=identities,
                      deploymentCommitToObservedReadySeconds=(ready - datetime.fromisoformat(result['deploymentCommitAt'])).total_seconds(),
                      wallMinusMonotonicSeconds=round((ready - wall_started).total_seconds() - (mono_ready - started), 6),
                      postReadyScheduledTrafficSecondsLowerBound=round(first_request + DURATION - 1 - ready.timestamp(), 3))
        while process.poll() is None:
            require(time.time() < first_request + DURATION + 45, 'Rollout load exceeded its bound')
            sample(ctx, directory, 'rollout-post-ready', time.monotonic() - started);time.sleep(5)
        require(process.returncode in {0, 99} and summary.is_file(), 'Rollout did not produce a completed k6 summary')
        result['traffic'] = rollout_summary(json.loads(summary.read_text()))
        require(result['postReadyScheduledTrafficSecondsLowerBound'] >= 20, 'Insufficient post-ready traffic')
        result.update(evidenceComplete=True, under90Seconds=result['deploymentCommitToObservedReadySeconds'] < 90)
    except Exception as error:result['error'] = ctx.safe(error);raise
    finally:
        stop_load(process, console, entry);result['completedAt'] = RUNTIME.BOOT.now()
        RUNTIME.OBSERVE.write_json(directory / 'result.json', result)
    return result


OBSERVATION_BUDGET_SECONDS = 15
OBSERVATION_DRAIN_RESERVE_SECONDS = 6
CAPACITY_WORKER_TIMEOUT_SECONDS = 540
WORKER = ROOT / 'scripts/performance-capacity-worker.py'
_OWNED_CHILDREN = {}


def start_owned(command, environment, console):
    # No fork callbacks: supported on macOS and Linux with Python 3.9+.
    # https://docs.python.org/3.9/library/subprocess.html#popen-constructor
    pending = False
    previous = signal.getsignal(signal.SIGTERM)
    def defer_term(*_):
        nonlocal pending
        pending = True
    # Defer only Python's handler, never mask a signal inherited by children.
    # Once Popen returns its group must be registered before an interrupt runs.
    signal.signal(signal.SIGTERM, defer_term)
    try:
        process = subprocess.Popen(command, cwd=ROOT, env=environment, text=True,
                                   stdout=console, stderr=subprocess.STDOUT, start_new_session=True)
        _OWNED_CHILDREN[process.pid] = process
    finally:
        signal.signal(signal.SIGTERM, previous)
        if pending:
            try:
                if callable(previous):previous(signal.SIGTERM, None)
                elif previous != signal.SIG_IGN:signal.raise_signal(signal.SIGTERM)
            except BaseException:
                if 'process' in locals():stop_owned(process, console)
                raise
    return process


def capacity_interrupted(*_):
    # The outer disposable runner can kill this core after a short grace.
    # Stop all our separately owned groups before any potentially slow drain.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in tuple(_OWNED_CHILDREN):
            try:os.killpg(pid, sig)
            except ProcessLookupError:pass
    raise InterruptedError('Owned capacity collection interrupted')


def stop_owned(process, console):
    """Stop and reap this newly created session before outer runtime cleanup."""
    def stop(sig):
        try:os.killpg(process.pid, sig)
        except ProcessLookupError:pass
    try:
        try:
            stop(signal.SIGTERM)
            try:process.communicate(timeout=3)
            except subprocess.TimeoutExpired:pass
        finally:
            # A reaped leader does not prove its browser/kubectl descendants exited.
            stop(signal.SIGKILL)
            process.communicate(timeout=3)
    finally:
        _OWNED_CHILDREN.pop(process.pid, None)
        console.close()


def worker_environment(ctx, token, capture=False):
    allowed = {'PATH', 'HOME', 'USER', 'LOGNAME', 'TMPDIR', 'LANG', 'LC_ALL', 'SYSTEMROOT',
               'KUBECONFIG', 'DOCKER_HOST', 'DOCKER_CONFIG', 'DOCKER_TLS_VERIFY', 'DOCKER_CERT_PATH',
               'PYTHONDONTWRITEBYTECODE'}
    environment = {k: v for k, v in ctx.env.items() if k in allowed}
    environment.update(HELMSMAN_CAPACITY_TOKEN=token, HELMSMAN_CAPACITY_PARENT=str(os.getpid()))
    if capture:
        environment['HELMSMAN_GRAFANA_PASSWORD'] = ctx.password
        environment['DEMO_PASSWORD'] = ctx.env['DEMO_PASSWORD']
    return environment


def launch_capacity_worker(ctx, directory):
    token = secrets.token_hex(32)
    provenance = {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
                  for path in (Path(__file__).resolve(), WORKER)}
    ctx.meta['capacityCollectorSha256'] = provenance
    spec = {'schemaVersion': 1, 'root': str(ROOT), 'output': str(ctx.output.resolve()),
            'revision': ctx.revision, 'parentPid': os.getpid(),
            'owner': {k: ctx.owner[k] for k in ('runId', 'engineId', 'nodeId')},
            'tokenSha256': hashlib.sha256(token.encode()).hexdigest(), 'sourceSha256': provenance}
    RUNTIME.OBSERVE.write_json(directory / 'worker-spec.json', spec)
    environment = worker_environment(ctx, token, capture=True)
    ctx._capacity_worker_token = token
    command = [sys.executable, str(WORKER), 'load-capture', '--output', str(ctx.output.resolve())]
    entry = {'command': command, 'startedAt': RUNTIME.BOOT.now(), 'isolatedProcessGroup': True,
             'timeoutSeconds': CAPACITY_WORKER_TIMEOUT_SECONDS}
    ctx.commands.append(entry)
    console = (directory / 'worker-console.txt').open('w')
    try:return start_owned(command, environment, console), console, entry
    except BaseException:
        console.close();raise


def observe_capacity(ctx, directory, index, started):
    attempt = directory / ('observation-' + str(index).zfill(4));attempt.mkdir()
    command = [sys.executable, str(WORKER), 'observe', '--output', str(ctx.output.resolve()),
               '--index', str(index), '--elapsed', str(time.monotonic() - started)]
    entry = {'command': command, 'startedAt': RUNTIME.BOOT.now(), 'startedAtEpochSeconds': time.time(),
             'timeoutSeconds': OBSERVATION_BUDGET_SECONDS, 'isolatedProcessGroup': True}
    ctx.commands.append(entry)
    console = (attempt / 'worker-console.txt').open('w');process = None
    deadline = time.monotonic() + OBSERVATION_BUDGET_SECONDS
    try:
        process = start_owned(command, worker_environment(ctx, ctx._capacity_worker_token), console)
        # Reserve both bounded group drains inside the total snapshot budget.
        try:process.communicate(timeout=max(0, deadline - time.monotonic() - OBSERVATION_DRAIN_RESERVE_SECONDS))
        except subprocess.TimeoutExpired:entry['timedOut'] = True
    finally:
        if process is not None:
            try:stop_owned(process, console)
            finally:entry['exitCode'] = process.returncode
        else:console.close()
        entry.update(completedAt=RUNTIME.BOOT.now(), completedAtEpochSeconds=time.time())
        RUNTIME.OBSERVE.write_json(attempt / 'parent-result.json', entry)
    path = attempt / 'result.json'
    result = json.loads(path.read_text()) if path.is_file() else {}
    if entry.get('timedOut') or entry.get('exitCode') != 0 or result.get('status') != 'passed':
        return {'status': 'hole', 'startedAtEpochSeconds': entry['startedAtEpochSeconds'],
                'completedAtEpochSeconds': entry['completedAtEpochSeconds'], 'attempt': attempt.name,
                'reason': 'snapshot-timeout' if entry.get('timedOut') else 'snapshot-failed',
                'error': result.get('error', 'Incomplete observation; see retained partial output')}
    return dict(result['record'], status='complete', startedAtEpochSeconds=entry['startedAtEpochSeconds'],
                completedAtEpochSeconds=entry['completedAtEpochSeconds'], attempt=attempt.name)


def capacity(ctx):
    directory = ctx.output / 'capacity';directory.mkdir()
    ctx.wait_apps('capacity-baseline', idle=True);ctx.wait_platform()
    previous = signal.signal(signal.SIGTERM, capacity_interrupted)
    try:return collect_capacity(ctx, directory)
    finally:signal.signal(signal.SIGTERM, previous)


def collect_capacity(ctx, directory):
    process, console, entry = launch_capacity_worker(ctx, directory)
    started = time.monotonic();history = [];error = None
    try:
        while process.poll() is None:
            if time.monotonic() - started >= CAPACITY_WORKER_TIMEOUT_SECONDS:
                entry['timedOut'] = True;error = RuntimeError('Owned capacity worker exceeded its deadline');break
            before = time.time()
            try:record = observe_capacity(ctx, directory, len(history) + 1, started)
            except Exception as caught:
                record = {'status': 'hole', 'startedAtEpochSeconds': before, 'completedAtEpochSeconds': time.time(),
                          'reason': 'observation-error', 'error': ctx.safe(caught)}
            history.append(record)
            time.sleep(5)
    except BaseException as caught:
        error = caught
    finally:
        try:stop_owned(process, console)
        except BaseException as cleanup_error:
            entry['cleanupErrorType'] = type(cleanup_error).__name__
            if error is None:error = cleanup_error
        entry.update(exitCode=process.returncode, completedAt=RUNTIME.BOOT.now())
        RUNTIME.OBSERVE.write_json(directory / 'worker-parent-result.json', entry)
    worker_path = directory / 'worker-result.json'
    worker = json.loads(worker_path.read_text()) if worker_path.is_file() else {}
    capture = worker.get('capture', {})
    captured = (worker.get('status') == 'passed' and worker.get('capturedDuringSteady') is True and
                capture_is_live(capture, worker.get('loadLiveAfterCapture') is True))
    ctx.write('capacity/capture.json', dict(capture, capturedDuringSteady=captured))
    load_start, load_end = worker.get('loadStartedAtEpochSeconds'), worker.get('loadCompletedAtEpochSeconds')
    # A browser call can delay observation of k6 exit. Exclude graceful stop
    # and all records outside the conservative scheduled traffic window.
    first_request = worker.get('firstSuccessfulPreparationRequestAt')
    if type(load_start) in {int, float} and type(load_end) in {int, float}:
        load_end = min(load_end, load_start + 390)
    valid = []
    for record in history:
        in_load = (worker.get('status') == 'passed' and record.get('status') == 'complete' and
                   type(first_request) in {int, float} and type(load_end) in {int, float} and
                   first_request <= record['startedAtEpochSeconds'] <= record['completedAtEpochSeconds'] <= load_end)
        record['withinLoadLifetime'] = in_load
        if in_load:valid.append(record)
    with (ctx.output / 'replica-history.jsonl').open('a') as stream:
        for record in history:stream.write(json.dumps(record) + '\n')
    observations = {'budgetSeconds': OBSERVATION_BUDGET_SECONDS, 'attempted': len(history), 'validDuringLoad': len(valid),
                    'holes': sum(r.get('status') != 'complete' for r in history),
                    'outsideLoadLifetime': sum(r.get('status') == 'complete' and not r['withinLoadLifetime'] for r in history),
                    'observationComplete': bool(history) and len(valid) == len(history)}
    RUNTIME.OBSERVE.write_json(directory / 'observations-summary.json', observations)
    summary = directory / 'k6-summary.json'
    if summary.is_file():
        try:result = SUMMARY.analyze_summary(json.loads(summary.read_text()))
        except Exception as analysis_error:
            RUNTIME.OBSERVE.write_json(directory / 'analysis-error.json',
                {'status': 'rejected', 'errorType': type(analysis_error).__name__, 'error': ctx.safe(analysis_error)})
            if error is not None:raise error from analysis_error
            raise
        # Numerical evidence survives missing observations or collector failure.
        RUNTIME.OBSERVE.write_json(directory / 'analysis.json', result)
        scaling = {}
        for name in RUNTIME.SCALING.MINIMA:
            rows = [next(h for h in record['hpas'] if h['name'] == name) for record in valid]
            scaling[name] = {'readyScaleOutObserved': any(h['fullyReady'] and h['readyReplicas'] > RUNTIME.SCALING.MINIMA[name] for h in rows),
                             'aboveTargetCPUObserved': any(h['metricsValid'] and type(h['cpuUtilization']) is int and h['cpuUtilization'] > 60 for h in rows),
                             'peakReadyReplicas': max((h['readyReplicas'] for h in rows), default=None),
                             'peakDesiredReplicas': max((h['desiredReplicas'] for h in rows), default=None)}
        result.update(firstSuccessfulPreparationRequestAt=worker.get('firstSuccessfulPreparationRequestAt'),
                      screenshotCapturedDuringSteady=captured, capture=capture, scaling=scaling, observations=observations,
                      collectorSourceSha256=ctx.meta.get('capacityCollectorSha256', {}),
                      executionEnvironment='same native host for kind, k6, monitoring and one browser capture; measured CPU/memory capacity is in result.json')
        RUNTIME.OBSERVE.write_json(directory / 'analysis.json', result)
    else:result = None
    if error is not None:raise error
    require(process.returncode == 0 and worker.get('status') == 'passed' and worker.get('loadExitCode') in {0, 99} and result is not None,
            'Capacity worker did not complete; inspect retained worker and numerical evidence')
    return result


def check_inputs(checkout):
    """Compare a clean candidate's production inputs with its six AMD64 receipts."""
    checkout = checkout.resolve(strict=True)

    def git(*args):
        result = subprocess.run(['git', '--no-optional-locks', '-C', str(checkout), *args],
                                capture_output=True, text=True, timeout=15)
        require(result.returncode == 0, 'Cannot inspect candidate Git checkout: ' + args[0])
        return result.stdout.strip()

    require(Path(git('rev-parse', '--show-toplevel')) == checkout, 'Select the candidate Git checkout root')
    revision = git('rev-parse', 'HEAD')
    require(not git('status', '--porcelain', '--untracked-files=all'), 'Clean candidate checkout required')
    fingerprint = RUNTIME.UPDATE.build_inputs(checkout)['fingerprint']
    images = RUNTIME.VERIFY.expected_images(checkout, revision, 'amd64')
    require(git('rev-parse', 'HEAD') == revision and not git('status', '--porcelain', '--untracked-files=all'),
            'Candidate checkout changed during inspection')
    stale = sorted(name for name, image in images.items() if image['sourceFingerprint'] != fingerprint)
    return {'status': 'failed' if stale else 'passed', 'checkoutGitSha': revision,
            'platform': 'linux/amd64', 'expectedSourceFingerprint': fingerprint,
            'staleServices': stale, 'images': images}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--output', type=Path, help='Collect live evidence in a fresh output directory')
    mode.add_argument('--check-inputs', type=Path, metavar='CHECKOUT', help='Check AMD64 image receipts offline against a clean checkout')
    parser.add_argument('--phase', choices=('all', 'capacity'))
    args = parser.parse_args()
    if args.check_inputs is not None:
        if args.phase is not None:
            parser.error('--phase requires --output')
        report = check_inputs(args.check_inputs)
        print(json.dumps(report, indent=2, sort_keys=True))
        return int(report['status'] != 'passed')
    args.phase = args.phase or 'all'
    output = RUNTIME.UPDATE.fresh_output(args.output);ctx = RUNTIME.Runtime(output);error = None
    try:
        ctx.meta['phase'] = args.phase
        ctx.open();MON.verify_monitoring(ctx)
        ctx.meta.update(scope=('Five identical GitOps image A-to-B trials plus complete local capacity attempt' if args.phase == 'all' else 'Capacity-only; rollout timings are not measured in this run') + '; numerical misses remain misses',
                        observerSampling='5 seconds plus Kubernetes query latency; readiness durations are observed upper bounds')
        ctx.meta['testScriptSha256'] = {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in
                                      ('tests/k6/common.js', 'tests/k6/gitops-rollout.js', 'tests/k6/capacity.js', 'scripts/performance-summary.py', 'scripts/check-ingress-recovery.py')}
        if args.phase == 'all':
            baseline = {path: (ctx.git('show', RUNTIME.LIVE.BASELINE + ':' + path) + '\n').encode() for path in IMAGE_PATHS}
            release = {path: (ctx.repo / path).read_bytes() for path in IMAGE_PATHS}
            require(baseline[IMAGE_PATHS[0]] != release[IMAGE_PATHS[0]], 'Measured image A and B must differ')
            ctx.meta['matchedInputs'] = {'baselineReferenceGitSha': RUNTIME.LIVE.BASELINE, 'releaseReferenceGitSha': ctx.checkout,
                       'changedPaths': IMAGE_PATHS, 'baselineFileSha256': {p: hashlib.sha256(d).hexdigest() for p, d in baseline.items()},
                       'releaseFileSha256': {p: hashlib.sha256(d).hexdigest() for p, d in release.items()}, 'cache': 'B is loaded at initial bootstrap; A is loaded before each measured trial'}
            trials = [rollout(ctx, i, baseline, release) for i in range(1, 6)]
            ctx.meta['rollouts'] = timing_summary(trials);ctx.write('rollout-summary.json', ctx.meta['rollouts'])
        ctx.meta['capacity'] = capacity(ctx)
        ctx.wait_apps('recovered-apps', idle=True, timeout=480)
        ctx.meta['ingressRecovery'] = INGRESS.wait_for_ingress(ctx)
        ctx.wait_apps('recovered-after-ingress', idle=True, timeout=120)
        ctx.run(['python3', 'scripts/verify-cluster.py', '--output', str(output / 'recovered-functional')], 'recovered-business', 300)
        require(ctx.meta['capacity']['screenshotCapturedDuringSteady'], 'Capacity data is complete, but measured-window dashboard verification failed; see capacity/analysis.json')
        require(ctx.run(['git', 'rev-parse', 'HEAD'], 'final-source-sha') == ctx.checkout and not ctx.run(['git', 'status', '--porcelain'], 'final-source-status'), 'Source checkout changed')
        ctx.meta.update(status='passed', finalGitSha=ctx.revision)
    except Exception as caught:error = caught
    finally:ctx.finish(error)
    require(ctx.meta['status'] == 'passed', ctx.meta.get('error', 'Local evidence gate failed'))
    print('PASS: complete ' + args.phase + ' local evidence; inspect recorded goal booleans')


if __name__ == '__main__':
    try:sys.exit(main())
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:print('FAIL: ' + RUNTIME.OBSERVE.safe_text(error), file=sys.stderr);sys.exit(1)
