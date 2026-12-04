#!/usr/bin/env python3
"""Internal owned capacity/capture or bounded observation child; never bootstrap.

The validated parent supplies a private one-use handoff. This entry point has no
arbitrary command, target URL, Kubernetes write or deployment interface.
"""
import argparse
from datetime import datetime
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import sys
import time

ROOT = Path(__file__).resolve().parents[1]


def atomic_json(path, value):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, indent=2) + '\n')
    temporary.replace(path)


def handoff(perf, output):
    spec = json.loads((output / 'capacity/worker-spec.json').read_text())
    token = os.environ.pop('HELMSMAN_CAPACITY_TOKEN', '')
    parent = os.environ.pop('HELMSMAN_CAPACITY_PARENT', '')
    perf.require(token and parent == str(os.getppid()) and spec['parentPid'] == os.getppid() and
                 spec['tokenSha256'] == hashlib.sha256(token.encode()).hexdigest() and
                 spec['root'] == str(ROOT) and spec['output'] == str(output), 'Owned parent handoff required')
    perf.require(spec['schemaVersion'] == 1 and len(spec['revision']) == 40, 'Invalid parent handoff')
    current = json.loads((perf.RUNTIME.BOOT.LOCAL.STATE / 'owner.json').read_text())
    perf.require(all(current.get(k) and current[k] == spec['owner'][k] for k in ('runId', 'engineId', 'nodeId')) and
                 not current.get('creationPending'), 'Parent cluster ownership changed')
    perf.require(set(spec['sourceSha256']) == {'scripts/run-performance.py', 'scripts/performance-capacity-worker.py'},
                 'Complete collector source provenance required')
    for relative, expected in spec['sourceSha256'].items():
        perf.require(relative in {'scripts/run-performance.py', 'scripts/performance-capacity-worker.py'} and
                     hashlib.sha256((ROOT / relative).read_bytes()).hexdigest() == expected, 'Collector source changed')
    return spec


def collect(perf, ctx):
    directory = ctx.output / 'capacity'
    process, console, summary, entry = perf.start_load(ctx, directory, 'tests/k6/capacity.js', {})
    started, wall_started = time.monotonic(), time.time()
    result = {'status': 'failed', 'capturedDuringSteady': False, 'loadLiveAfterCapture': False,
              'loadStartedAtEpochSeconds': datetime.fromisoformat(entry['startedAt'].replace('Z', '+00:00')).timestamp(),
              'capture': {}, 'firstSuccessfulPreparationRequestAt': None}
    attempted = False;error = None
    try:
        while process.poll() is None:
            perf.require(time.monotonic() - started < 510, 'Capacity process exceeded the complete bounded schedule')
            first = result['firstSuccessfulPreparationRequestAt']
            if first is None:
                match = perf.re.search(r'HELMSMAN_TRAFFIC_STARTED ([0-9]+)', (directory / 'k6-console.txt').read_text())
                if match:
                    first = int(match[1]) / 1000
                    perf.require(result['loadStartedAtEpochSeconds'] - 1 <= first <= time.time(), 'Unexpected traffic clock marker')
                    result['firstSuccessfulPreparationRequestAt'] = first
            if not attempted and first is not None and time.time() >= first + 90 + 150:
                attempted = True
                capture = result['capture'] = {'startedAtEpochSeconds': time.time(),
                    'derivedSteadyStartEpochSeconds': first + 90,
                    'derivedSteadyEndEpochSeconds': result['loadStartedAtEpochSeconds'] + 390,
                    'endBoundOrigin': 'pre-Popen UTC timestamp plus complete scenario schedule; excludes graceful stop',
                    'clockMarginSeconds': 1}
                try:
                    perf.MON.grafana_queries(ctx, 'capacity-live')
                    at = int(time.time() * 1000)
                    perf.MON.screenshot(ctx, 'capacity-live', start=at - 900000, end=at)
                    capture['completedAtEpochSeconds'] = time.time()
                    capture['wallMinusMonotonicSeconds'] = round((capture['completedAtEpochSeconds'] - wall_started) - (time.monotonic() - started), 6)
                    # The actual k6 parent reaps/checks its own Popen: a zombie
                    # PID can never masquerade as live traffic here.
                    result['loadLiveAfterCapture'] = process.poll() is None
                    result['capturedDuringSteady'] = perf.capture_is_live(capture, result['loadLiveAfterCapture'])
                    if not result['capturedDuringSteady']:
                        capture['error'] = 'Capture did not finish inside the conservative steady bounds while traffic was live'
                except Exception as caught:capture['error'] = ctx.safe(caught)
            time.sleep(.25)
        result.update(loadExitCode=process.returncode, loadCompletedAtEpochSeconds=time.time())
        perf.require(process.returncode in {0, 99} and summary.is_file(), 'Capacity did not complete with a retained summary')
        result['status'] = 'passed'
    except BaseException as caught:
        error = caught;result.update(error=ctx.safe(caught), errorType=type(caught).__name__)
    finally:
        try:perf.stop_load(process, console, entry)
        finally:
            result.setdefault('loadExitCode', process.returncode)
            result.setdefault('loadCompletedAtEpochSeconds', time.time())
            atomic_json(directory / 'worker-commands.json', ctx.commands)
            atomic_json(directory / 'worker-result.json', result)
    if error is not None:raise error
    return result


def observe(perf, ctx, index, elapsed):
    attempt = ctx.output / 'capacity' / ('observation-' + str(index).zfill(4))
    perf.require(attempt.is_dir() and not attempt.is_symlink(), 'Parent must create the observation directory')
    ctx.output = attempt;ctx.runner = perf.RUNTIME.OBSERVE.Runner(attempt)
    result = {'status': 'failed'}
    try:
        record, _ = perf.sample(ctx, attempt, 'capacity', elapsed)
        result.update(status='passed', record=record)
    except Exception as caught:
        result.update(error=ctx.safe(caught), errorType=type(caught).__name__)
    finally:atomic_json(attempt / 'result.json', result)
    return result['status'] == 'passed'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('load-capture', 'observe'))
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--index', type=int)
    parser.add_argument('--elapsed', type=float)
    args = parser.parse_args()
    spec = importlib.util.spec_from_file_location('owned_capacity_performance', ROOT / 'scripts/run-performance.py')
    perf = importlib.util.module_from_spec(spec);spec.loader.exec_module(perf)
    output = args.output.resolve()
    perf.require(output.is_dir() and not args.output.is_symlink(), 'Existing parent evidence directory required')
    ownership = handoff(perf, output)
    password = os.environ.pop('HELMSMAN_GRAFANA_PASSWORD', '')
    ctx = perf.RUNTIME.Runtime(output);ctx.revision = ownership['revision']
    ctx.password = password
    if args.mode == 'load-capture':
        perf.require(password and ctx.env.get('DEMO_PASSWORD'), 'Private fixture/capture credentials required')
        collect(perf, ctx)
    else:
        perf.require(args.index is not None and args.index > 0 and args.elapsed is not None and args.elapsed >= 0,
                     'Bounded observation coordinates required')
        if not observe(perf, ctx, args.index, args.elapsed):raise SystemExit(1)


if __name__ == '__main__':
    def interrupted(*_):raise InterruptedError('Owned capacity worker interrupted')
    signal.signal(signal.SIGTERM, interrupted)
    try:main()
    except Exception:
        print('FAIL: owned capacity worker; inspect its sanitized evidence', file=sys.stderr)
        sys.exit(1)
