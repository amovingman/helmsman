#!/usr/bin/env python3
"""Render a labelled sampled-data replay; no cluster access or inferred states.

Optional media tooling: Python >=3.11 and Pillow 13.0.0. The base project can
still use Python 3.9. Source snapshots are immutable inputs, not screenshots.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import sys

from PIL import Image, ImageDraw, ImageFont, ImageSequence
import PIL

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SOURCE = ROOT / 'docs/evidence/2026-11-26-local-evidence/attempt-01'
SERVICES = {'gateway', 'auth', 'users', 'orders', 'inventory', 'notifications'}
APPLICATIONS = {'helmsman-' + name for name in SERVICES | {'root'}}
SIZE = (1280, 1000)
COLORS = {'paper': '#f4f6f8', 'ink': '#15283e', 'muted': '#55677a', 'line': '#d6dfe8',
          'blue': '#1759bc', 'green': '#17664b', 'amber': '#8b5300', 'white': '#ffffff'}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def utc(value):
    instant = datetime.fromisoformat(value.replace('Z', '+00:00'))
    require(instant.tzinfo is not None and instant.utcoffset().total_seconds() == 0, 'Expected an explicit UTC timestamp')
    return instant


def read_evidence(source):
    paths = [source / 'rollout-01/observations.jsonl', source / 'rollout-01/result.json', source / 'result.json']
    raw = [path.read_bytes() for path in paths]
    lines = raw[0].splitlines(keepends=True)
    rows = [json.loads(line) for line in lines]
    trial, parent = [json.loads(value) for value in raw[1:]]
    require(trial['index'] == 1 and trial['evidenceComplete'] is True, 'Rollout 01 must have complete evidence')
    for key in ('baselineGitSha', 'deploymentGitSha'):
        require(re.fullmatch('[0-9a-f]{40}', trial[key]) is not None, 'Expected a full immutable Git SHA')
    require(trial['baselineGitSha'] != trial['deploymentGitSha'], 'Baseline and deployment commits must differ')
    commit, ready = utc(trial['deploymentCommitAt']), utc(trial['readyObservedAt'])
    require(utc(trial['observerStartedAt']) < commit < ready <= utc(trial['completedAt']), 'Invalid observer/commit/readiness clocks')
    measured = trial['deploymentCommitToObservedReadySeconds']
    require(type(measured) in (int, float) and math.isfinite(measured) and
            abs((ready - commit).total_seconds() - measured) < 0.000001, 'Recorded rollout duration disagrees with UTC clocks')
    require(abs(trial['wallMinusMonotonicSeconds']) <= 1, 'Wall/monotonic clock discrepancy')
    traffic = trial['traffic']
    require(trial['workload']['rate'] == traffic['scheduledRate'] == 25 and
            trial['workload']['durationSeconds'] == traffic['durationSeconds'] == 180, 'Expected the recorded 25/s, 180s workload')
    require(traffic['evidenceComplete'] is True and traffic['availabilityGoalMet'] is True and
            traffic['successfulRequests'] == traffic['businessRequests'] == 4501 and
            traffic['scheduledRequests'] == 4500 and traffic['boundaryExtraIteration'] == 1 and
            traffic['testRunDurationMs'] >= 180000, 'Incomplete whole-trial traffic evidence')
    require(all(traffic[key] == 0 for key in ('businessFailures', 'failedChecks', 'requestTimeouts', 'droppedIterations', 'httpFailureRate')),
            'This replay requires the recorded zero-failure trial')
    generator = parent['generator']
    require(generator['architecture'] in {'x86_64', 'amd64'} and generator['logicalCPUs'] == 2, 'Expected the recorded shared native AMD64 host')
    require(parent['rollouts']['everyDurationSeconds'][0] == measured and
            utc(parent['completedAt']) >= utc(trial['completedAt']), 'Parent result does not contain this completed trial')
    for group in ('baselineImages', 'releasedImages'):
        require(set(trial[group]) == SERVICES, 'Expected six canonical image records')
        for name, image in trial[group].items():
            require(image['service'] == name and image['platform'] == 'linux/amd64' and
                    re.fullmatch(r'ghcr\.io/amovingman/helmsman-' + name + r'@sha256:[0-9a-f]{64}', image['reference']),
                    'Invalid canonical AMD64 image reference')
    baseline_image, release_image = [trial[group]['gateway']['reference'] for group in ('baselineImages', 'releasedImages')]
    require(baseline_image != release_image, 'Gateway images A and B must differ')
    require(len(rows) >= 2, 'At least two recorded observations are required')
    previous = None
    complete = []
    for row in rows:
        at = utc(row['at'])
        require(previous is None or at > previous, 'Observation clocks must increase strictly')
        previous = at
        apps = row['applications'];deployments = row['deployments']
        require(len(apps) == 7 and {app['name'] for app in apps} == APPLICATIONS, 'Expected exactly seven ArgoCD applications')
        require(len(deployments) == 6 and {d['metadata']['name'] for d in deployments} == SERVICES, 'Expected six application Deployments')
        for app in apps:
            require(app['sync']['revision'] in {trial['baselineGitSha'], trial['deploymentGitSha']} and
                    isinstance(app['sync']['status'], str) and isinstance(app['health'], str), 'Unexpected ArgoCD revision or status')
        for deployment in deployments:
            counts = [deployment['replicas'], *[deployment['status'].get(key) for key in
                      ('replicas', 'updatedReplicas', 'readyReplicas', 'availableReplicas')]]
            require(all(value is None or type(value) is int and value >= 0 for value in counts), 'Invalid replica count')
        gateway = next(d for d in deployments if d['metadata']['name'] == 'gateway')
        require(gateway['containers'][0]['image'] in {baseline_image, release_image}, 'Unexpected gateway template image')
        reconciled = all(app['sourceMatchesExpected'] is True and app['sync']['status'] == 'Synced' and
                         app['sync']['revision'] == trial['deploymentGitSha'] and app['health'] == 'Healthy' for app in apps)
        fully_ready = all(d['status']['observedGeneration'] >= d['metadata']['generation'] and
                          all(d['status'].get(key) == d['replicas'] for key in ('replicas', 'updatedReplicas', 'readyReplicas', 'availableReplicas')) and
                          d['containers'][0]['image'] == trial['releasedImages'][d['metadata']['name']]['reference'] for d in deployments)
        if reconciled and fully_ready:
            complete.append(at)
    require(utc(rows[0]['at']) < commit and utc(rows[-1]['at']) >= ready, 'Samples must bracket the commit and readiness observation')
    require(complete and 0 <= (ready - complete[0]).total_seconds() <= 1, 'Recorded first readiness verification must follow its complete snapshot')
    sources = [{'path': path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else str(path),
                'bytes': len(value), 'sha256': sha(value)} for path, value in zip(paths, raw)]
    return trial, parent, rows, lines, sources


def project_frames(trial, rows, lines, speed):
    commit = utc(trial['deploymentCommitAt'])
    frames = []
    for index, (row, line) in enumerate(zip(rows, lines)):
        gap = (utc(rows[index + 1]['at']) - utc(row['at'])).total_seconds() if index + 1 < len(rows) else None
        # GIF durations have 10ms precision. Hold the final recorded sample for
        # one presentation second; this is not an extra observation or state.
        duration = max(10, round(gap / speed * 100) * 10) if gap is not None else 1000
        gateway = next(d for d in row['deployments'] if d['metadata']['name'] == 'gateway')
        frames.append({'index': index, 'sourceLine': index + 1, 'sourceLineSha256': sha(line), 'at': row['at'],
                       'secondsFromDeploymentCommit': round((utc(row['at']) - commit).total_seconds(), 6),
                       'durationMilliseconds': duration, 'nextRecordedSampleGapSeconds': gap,
                       'gateway': gateway, 'applications': row['applications'],
                       'gatewayPods': [pod for pod in row['pods'] if pod['service'] == 'gateway']})
    return frames


def font(size):
    # Pillow's bundled Aileron default keeps regeneration independent of OS fonts.
    return ImageFont.load_default(size=size)


def render(frame, trial, parent, total, speed, times):
    image = Image.new('RGB', SIZE, COLORS['paper']);draw = ImageDraw.Draw(image)
    def text(x, y, value, size=18, color='ink'):
        draw.text((x, y), str(value), font=font(size), fill=COLORS[color])
    def panel(box):draw.rounded_rectangle(box, radius=10, fill=COLORS['white'], outline=COLORS['line'])
    text(48, 27, 'HELMSMAN / RECORDED EVIDENCE', 17, 'blue')
    text(48, 59, 'Gateway GitOps rollout', 42)
    text(48, 114, f'SAMPLED DATA REPLAY  /  {speed:g}x time acceleration  /  no interpolated states', 19, 'blue')
    text(48, 151, 'Recorded UTC  ' + frame['at'].replace('+00:00', 'Z'), 22)
    text(48, 183, f"Sample {frame['index'] + 1:02d}/{total}   |   {frame['secondsFromDeploymentCommit']:+.6f}s from Git commit", 18, 'muted')
    gateway = frame['gateway'];status = gateway['status']
    for x, name, value in [(48, 'DESIRED', gateway['replicas']), (295, 'READY', status.get('readyReplicas')),
                           (542, 'UPDATED: CURRENT TEMPLATE', status.get('updatedReplicas'))]:
        panel((x, 225, x + 228, 316));text(x + 18, 239, name, 13, 'muted');text(x + 18, 265, value if value is not None else 'not recorded', 32)
    panel((790, 225, 1232, 316))
    text(810, 239, 'RECORDED COMMIT TO FIRST COMPLETE VERIFICATION', 13, 'muted')
    text(810, 265, f"{trial['deploymentCommitToObservedReadySeconds']:.6f}s", 32)
    text(810, 303, 'Observed upper bound; not source-merge-to-ready time', 13, 'muted')
    template_image = gateway['containers'][0]['image']
    text(48, 338, f"Gateway generation {gateway['metadata']['generation']} / observed {status['observedGeneration']}  |  template image " +
         ('A' if template_image == trial['baselineImages']['gateway']['reference'] else 'B'), 17)
    text(48, 366, template_image, 15, 'muted')
    text(48, 407, 'ARGOCD APPLICATION', 14, 'muted');text(330, 407, 'SYNC / HEALTH', 14, 'muted')
    text(590, 407, 'RECORDED REVISION (FULL SHA)', 14, 'muted')
    for index, app in enumerate(sorted(frame['applications'], key=lambda item: item['name'])):
        y = 435 + index * 39
        if index % 2 == 0:draw.rectangle((48, y - 4, 1232, y + 32), fill=COLORS['white'])
        intended = app['sync']['revision'] == trial['deploymentGitSha']
        text(62, y, app['name'], 18)
        text(330, y, app['sync']['status'] + ' / ' + app['health'], 17, 'green' if app['sync']['status'] == 'Synced' else 'amber')
        text(590, y, app['sync']['revision'], 17, 'blue' if intended else 'muted')
        text(1158, y + 2, 'target' if intended else 'prior', 13, 'blue' if intended else 'muted')
    text(48, 724, 'Intended deployment SHA  ' + trial['deploymentGitSha'], 17, 'blue')
    draw.line((48, 759, 1232, 759), fill=COLORS['line'], width=2)
    text(48, 776, 'WHOLE 180s TRIAL TOTALS  /  not per-frame counters', 15, 'muted')
    text(48, 802, '25 scheduled reads/s  |  4,501 correct reads  |  0 failures, timeouts or drops', 23)
    text(48, 839, 'Native Linux AMD64  |  shared 2-CPU host for kind, k6 and monitoring', 17, 'muted')
    text(48, 865, 'Parent attempt failed later at capacity accounting; this completed rollout passed.', 16, 'amber')
    first, last = times[0], times[-1];span = (last - first).total_seconds()
    def position(at):return 48 + (at - first).total_seconds() / span * 1184
    draw.line((48, 913, 1232, 913), fill=COLORS['line'], width=3)
    for at in times:
        x = position(at);draw.ellipse((x - 3, 910, x + 3, 916), fill=COLORS['muted'])
    x = position(utc(frame['at']));draw.ellipse((x - 7, 906, x + 7, 920), fill=COLORS['blue'])
    text(48, 940, 'Each dot is one recorded snapshot. Last sample held 1s. Loops repeat the same evidence.', 16, 'muted')
    return image


def inspect_gif(path, frames):
    with Image.open(path) as gif:
        require(gif.n_frames == len(frames) and gif.size == SIZE, 'GIF frame count or size disagrees with source')
        for actual, expected in zip(ImageSequence.Iterator(gif), frames):
            require(actual.info['duration'] == expected['durationMilliseconds'], 'GIF timing differs from frame metadata')
            digest = sha(actual.convert('RGB').tobytes())
            if 'decodedRgbSha256' in expected:require(expected['decodedRgbSha256'] == digest, 'GIF frame pixels differ from metadata')
            expected['decodedRgbSha256'] = digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-dir', type=Path, default=DEFAULT_SOURCE)
    parser.add_argument('--output-dir', type=Path, default=ROOT / 'docs/media')
    parser.add_argument('--qa-dir', type=Path)
    parser.add_argument('--speed', type=float, default=12)
    parser.add_argument('--check', action='store_true', help='Validate saved provenance, source samples, GIF timing and decoded pixels without writing')
    args = parser.parse_args()
    require(math.isfinite(args.speed) and 1 <= args.speed <= 60, 'Replay speed must be finite and between 1x and 60x')
    source, output = args.source_dir.resolve(), args.output_dir.resolve()
    require(not output.is_relative_to(source), 'Output must not overwrite the source evidence tree')
    require(args.qa_dir is None or not args.qa_dir.resolve().is_relative_to(source), 'QA output must not overwrite source evidence')
    trial, parent, rows, lines, sources = read_evidence(source)
    require(parent['status'] == 'failed' and 'scheduled arrival integral' in parent['error'], 'Expected the preserved later capacity-accounting failure')
    frames = project_frames(trial, rows, lines, args.speed)
    manifest_path = output / 'rollout-replay.json'
    gif_path, poster_path = output / 'gateway-rollout.gif', output / 'gateway-rollout-poster.png'
    generator_hash = sha(Path(__file__).read_bytes())
    if args.check:
        saved = json.loads(manifest_path.read_text())
        require(saved['sources'] == sources and saved['generator']['sha256'] == generator_hash, 'Source or generator hashes changed')
        require(saved['timeAcceleration'] == args.speed, 'Replay speed differs from manifest')
        expected_summary = {'kind': 'sampled-data-animation', 'notLiveRecording': True, 'interpolatedStates': False,
                            'frameCount': len(frames), 'wholeTrialTraffic': trial['traffic'], 'generatorEnvironment': parent['generator'],
                            'deploymentCommitAt': trial['deploymentCommitAt'], 'readyObservedAt': trial['readyObservedAt'],
                            'deploymentCommitToObservedReadySeconds': trial['deploymentCommitToObservedReadySeconds'],
                            'baselineGitSha': trial['baselineGitSha'], 'deploymentGitSha': trial['deploymentGitSha'],
                            'gatewayImageA': trial['baselineImages']['gateway']['reference'],
                            'gatewayImageB': trial['releasedImages']['gateway']['reference'],
                            'playbackDurationMilliseconds': sum(frame['durationMilliseconds'] for frame in frames)}
        require(all(saved[key] == value for key, value in expected_summary.items()), 'Replay summary differs from recorded evidence')
        for actual, expected in zip(saved['frames'], frames):
            require({key: value for key, value in actual.items() if key != 'decodedRgbSha256'} == expected, 'Frame does not exactly project its source observation')
        require(len(saved['frames']) == len(frames), 'Metadata frame count differs from source')
        for name, value in saved['outputs'].items():require(sha((output / name).read_bytes()) == value['sha256'], 'Output hash mismatch: ' + name)
        inspect_gif(gif_path, saved['frames'])
        print('PASS: source/generator/output hashes, exact sample projections and GIF frames/timing')
        return
    output.mkdir(parents=True, exist_ok=True)
    times = [utc(row['at']) for row in rows]
    images = [render(frame, trial, parent, len(frames), args.speed, times) for frame in frames]
    images[0].save(gif_path, save_all=True, append_images=images[1:], loop=0, optimize=False, disposal=2,
                   duration=[frame['durationMilliseconds'] for frame in frames])
    images[-1].save(poster_path)
    inspect_gif(gif_path, frames)
    manifest = {'schemaVersion': 1, 'kind': 'sampled-data-animation', 'notLiveRecording': True, 'interpolatedStates': False,
                'sources': sources, 'generator': {'path': 'scripts/render-rollout-replay.py', 'sha256': generator_hash,
                'python': sys.version.split()[0], 'pillow': PIL.__version__, 'font': font(18).getname()},
                'timeAcceleration': args.speed, 'gifTimingPrecisionMilliseconds': 10, 'finalPresentationHoldMilliseconds': 1000,
                'recordedObservationRange': [rows[0]['at'], rows[-1]['at']], 'frameCount': len(frames),
                'playbackDurationMilliseconds': sum(frame['durationMilliseconds'] for frame in frames),
                'deploymentCommitAt': trial['deploymentCommitAt'], 'readyObservedAt': trial['readyObservedAt'],
                'deploymentCommitToObservedReadySeconds': trial['deploymentCommitToObservedReadySeconds'],
                'readinessQualifier': 'First complete verification is an observed upper bound; snapshots are sampled and not simultaneous queries',
                'gatewayImageA': trial['baselineImages']['gateway']['reference'], 'gatewayImageB': trial['releasedImages']['gateway']['reference'],
                'baselineGitSha': trial['baselineGitSha'], 'deploymentGitSha': trial['deploymentGitSha'],
                'sourceCheckoutGitSha': parent['checkoutGitSha'], 'wholeTrialTraffic': trial['traffic'], 'generatorEnvironment': parent['generator'],
                'parentAttempt': {'status': parent['status'], 'error': parent['error'], 'scope': 'Later capacity accounting failed; this completed rollout is retained'},
                'frames': frames, 'outputs': {path.name: {'sha256': sha(path.read_bytes()), 'bytes': path.stat().st_size}
                                            for path in (gif_path, poster_path)}}
    manifest_path.write_text(json.dumps(manifest, indent=2) + '\n')
    if args.qa_dir:
        args.qa_dir.mkdir(parents=True, exist_ok=True)
        for index in (0, len(images) // 2, len(images) - 1):images[index].save(args.qa_dir / ('frame-' + str(index + 1).zfill(2) + '.png'))
    print(f'PASS: rendered {len(frames)} source snapshots; {manifest["playbackDurationMilliseconds"] / 1000:g}s loop at {args.speed:g}x')


if __name__ == '__main__':
    try:main()
    except (OSError, ValueError, KeyError, TypeError) as error:
        print('FAIL: ' + str(error), file=sys.stderr);sys.exit(1)
