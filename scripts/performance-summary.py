#!/usr/bin/env python3
"""Validate complete capacity evidence and report measured goals without rounding.

A valid missed goal returns targetMet=False. Missing, short, nonfinite, or
inconsistent evidence raises ValueError. Tagged counter rates in k6's legacy
summary use the entire test duration, so steady throughput is computed from
actual steady successes divided by the declared steady arrival window. Stretched
execution clocks are rejected before calculating those declared-window rates.
"""
import argparse
import json
import math
from pathlib import Path
import sys


def require(condition, message):
    if not condition:
        raise ValueError(message)


def analyze_summary(data, rate=2000, warmup=30, ramp=60, steady=300):
    for name, value, minimum, maximum in [('rate', rate, 20, 2000), ('warmup', warmup, 5, 120),
                                         ('ramp', ramp, 15, 180), ('steady', steady, 300, 600)]:
        require(type(value) is int and minimum <= value <= maximum, 'Invalid capacity setting: ' + name)
    active = warmup + ramp + steady
    require(active <= 840, 'Active phases must fit the fixture token lifetime margin (840 seconds)')
    require(isinstance(data, dict) and isinstance(data.get('metrics'), dict) and isinstance(data.get('state'), dict),
            'Expected a k6 metrics/state summary')
    metrics = data['metrics']

    def number(value, label, *, integer=False, upper=None):
        try:
            finite = type(value) in {int, float} and math.isfinite(value)
        except OverflowError:
            finite = False
        require(finite and value >= 0 and
                (not integer or int(value) == value) and (upper is None or value <= upper),
                'Missing, nonfinite, or invalid k6 value: ' + label)
        return int(value) if integer else value

    def metric(base, tags=None, kind=None):
        tags = tags or {}
        matches = []
        for key, value in metrics.items():
            if key == base and not tags:
                matches.append(value)
            elif tags and key.startswith(base + '{') and key.endswith('}'):
                parts = [part.strip().split(':', 1) for part in key[len(base) + 1:-1].split(',')]
                if all(len(part) == 2 for part in parts) and len({part[0] for part in parts}) == len(parts) and dict(parts) == tags:
                    matches.append(value)
        require(len(matches) == 1 and isinstance(matches[0], dict), 'Missing or ambiguous metric: ' + base + ' ' + str(tags))
        found = matches[0]
        require(found.get('type') == kind and isinstance(found.get('values'), dict), 'Unexpected metric type/shape: ' + base)
        for field, value in found['values'].items():
            number(value, base + '.' + field)
        return found['values']

    def count(base, tags=None):
        return number(metric(base, tags, 'counter').get('count'), base, integer=True)

    def ratio(base, tags=None):
        value = metric(base, tags, 'rate')
        true = number(value.get('passes'), base + '.passes', integer=True)
        false = number(value.get('fails'), base + '.fails', integer=True)
        observed = number(value.get('rate'), base + '.rate', upper=1)
        total = true + false
        require(total > 0 and math.isclose(observed, true / total, rel_tol=1e-9, abs_tol=1e-12),
                'Rate disagrees with its samples: ' + base)
        return true, false, observed

    duration_ms = number(data['state'].get('testRunDurationMs'), 'testRunDurationMs')
    require(duration_ms >= active * 1000 - 250, 'k6 did not complete the declared preparation and steady windows')
    # The pinned legacy summary exports ExecutionState's elapsed run clock.
    # The observed Mac suspension stretched that clock; such counts cannot
    # establish a declared-window rate. Allow 7s gracefulStop plus 8s for the
    # bounded fixture setup and completion, not an arbitrarily stretched run.
    # https://github.com/grafana/k6/blob/v2.4.0/internal/js/summary.go#L128-L132
    # https://github.com/grafana/k6/blob/v2.4.0/lib/execution.go#L352-L379
    # https://github.com/grafana/k6/blob/v2.4.0/internal/execution/scheduler.go#L424-L478
    require(duration_ms <= (active + 15) * 1000, 'k6 exceeded the declared schedule and bounded completion allowance')
    preparation_nominal = 20 * warmup + (20 + rate) * ramp / 2
    steady_nominal = rate * steady
    total_nominal = preparation_nominal + steady_nominal

    def window(tags, duration, nominal, login, strict_schedule=True):
        requests = count('business_requests', tags)
        successes = count('business_successes', tags)
        failures = count('business_failures', tags)
        completed = count('iterations', tags)
        drops = count('dropped_iterations', tags)
        timeouts = count('request_timeouts', tags)
        http_requests = count('http_reqs', tags)
        check_passes, check_fails, check_rate = ratio('checks', tags)
        http_failures, http_successes, http_rate = ratio('http_req_failed', tags)
        require(requests > 0 and completed == requests == successes + failures,
                'Business/iteration counters are incomplete or inconsistent')
        require(check_passes == successes and check_fails == failures and check_passes + check_fails == requests,
                'Business checks disagree with completed request outcomes')
        require(http_requests == requests + login and http_failures + http_successes == http_requests and
                timeouts <= http_failures <= failures, 'HTTP/timeout outcomes disagree with the declared request flow')
        require((abs(completed + drops - nominal) <= 2) if strict_schedule else (completed + drops <= nominal + 2),
                'Completed iterations plus drops do not match the scheduled arrival integral')
        latency_tags = dict(tags or {}, workload='order-read')
        p99 = number(metric('http_req_duration', latency_tags, 'trend').get('p(99)'), 'business p(99)')
        return {'businessRequests': requests, 'successfulRequests': successes, 'businessFailures': failures,
                'completedIterations': completed, 'droppedIterations': drops, 'requestTimeouts': timeouts,
                'httpRequests': http_requests, 'httpFailures': http_failures, 'httpFailureRate': http_rate,
                'failedChecks': check_fails, 'checkFailureRate': check_fails / requests,
                'businessFailureRate': failures / requests, 'requestTimeoutRate': timeouts / requests,
                'p99Milliseconds': p99, 'durationSeconds': duration, 'nominalScheduledRequests': nominal,
                'actualScheduledRequests': completed + drops, 'businessRequestsPerSecond': requests / duration,
                'successfulRequestsPerSecond': successes / duration}

    # k6 v2.4 ramping starts its scheduling timer after planned-VU activation,
    # but its cancellation deadline was created before activation. A ramp can
    # omit tail offsets without emitting dropped_iterations for those offsets.
    # Preserve that deficit explicitly; the constant steady schedule stays strict.
    # https://github.com/grafana/k6/blob/v2.4.0/lib/executor/ramping_arrival_rate.go#L315-L468
    overall = window(None, duration_ms / 1000, total_nominal, login=1, strict_schedule=False)
    measured = window({'scenario': 'steady'}, steady, steady_nominal, login=0)
    for field in ('businessRequests', 'successfulRequests', 'businessFailures', 'completedIterations',
                  'droppedIterations', 'requestTimeouts', 'httpRequests', 'httpFailures', 'failedChecks'):
        require(measured[field] <= overall[field], 'Steady submetric exceeds the whole test: ' + field)
    preparation_actual = overall['actualScheduledRequests'] - measured['actualScheduledRequests']
    require(0 < preparation_actual <= preparation_nominal + 2, 'Invalid preparation schedule accounting')
    preparation = {'durationSeconds': warmup + ramp, 'nominalScheduledRequests': preparation_nominal,
                   'accountedArrivals': preparation_actual,
                   'scheduleDifference': preparation_actual - preparation_nominal,
                   'unaccountedScheduledArrivals': max(0, preparation_nominal - preparation_actual),
                   'completedIterations': overall['completedIterations'] - measured['completedIterations'],
                   'reportedDroppedIterations': overall['droppedIterations'] - measured['droppedIterations'],
                   'scheduleFullyAccounted': abs(preparation_actual - preparation_nominal) <= 2,
                   'interpretation': 'Preparation scheduling deficit is retained separately; it is not relabeled as a k6 dropped iteration or excluded from goal evaluation'}
    for field in ('successfulRequests', 'businessFailures', 'httpFailures', 'requestTimeouts'):
        preparation[field] = overall[field] - measured[field]
    require(preparation['requestTimeouts'] <= preparation['httpFailures'] <= preparation['businessFailures'],
            'Preparation HTTP/timeout outcomes disagree with its business failures')
    active_vus = number(metric('vus', kind='gauge').get('max'), 'vus.max', integer=True)
    initialized_vus = number(metric('vus_max', kind='gauge').get('max'), 'vus_max.max', integer=True)
    require(0 < active_vus <= initialized_vus <= 1200, 'Missing or inconsistent generator VU capacity')
    goals = {'preparationScheduleAccounting': preparation['scheduleFullyAccounted'],
             'steadySuccessfulThroughput': measured['successfulRequestsPerSecond'] >= 2000,
             'steadyP99Latency': measured['p99Milliseconds'] < 250,
             'steadyBusinessErrorRate': measured['businessFailureRate'] < .01,
             'steadyHTTPErrorRate': measured['httpFailureRate'] < .01,
             'steadyCheckFailureRate': measured['checkFailureRate'] < .01,
             'overallBusinessErrorRate': overall['businessFailureRate'] < .01,
             'overallHTTPErrorRate': overall['httpFailureRate'] < .01,
             'overallCheckFailureRate': overall['checkFailureRate'] < .01,
             'zeroDroppedIterations': overall['droppedIterations'] == 0}
    return {'schemaVersion': 1, 'evidenceComplete': True, 'targetMet': all(goals.values()), 'goals': goals,
            'requested': {'arrivalRatePerSecond': rate, 'warmupSeconds': warmup, 'rampSeconds': ramp,
                          'steadySeconds': steady, 'steadyStartsAtSeconds': warmup + ramp,
                          'targetSuccessfulRequestsPerSecond': 2000, 'targetP99Milliseconds': 250},
            'testRunDurationMs': duration_ms, 'overall': overall, 'steady': measured, 'preparation': preparation,
            'generator': {'peakActiveVUs': active_vus, 'maxInitializedVUs': initialized_vus, 'configuredVUBound': 1200}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('summary', type=Path)
    for name, default in [('rate', 2000), ('warmup', 30), ('ramp', 60), ('steady', 300)]:
        parser.add_argument('--' + name, type=int, default=default)
    args = parser.parse_args()
    result = analyze_summary(json.loads(args.summary.read_text()), rate=args.rate, warmup=args.warmup, ramp=args.ramp, steady=args.steady)
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError) as error:
        print('FAIL: ' + str(error), file=sys.stderr)
        sys.exit(1)
