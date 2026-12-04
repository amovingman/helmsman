"""Capacity evidence validation distinguishes a missed goal from incomplete data."""
import copy
import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('performance_summary', ROOT / 'scripts/performance-summary.py')
PERFORMANCE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PERFORMANCE)


def fixture(*, rate=2000, warmup=30, ramp=60, steady=300, dropped=0, failed=0, http_failed=0, timeouts=0, p99=100):
    preparation = int(20 * warmup + (20 + rate) * ramp / 2)
    planned = rate * steady
    completed = planned - dropped
    total = preparation + completed
    metrics = {}
    def counter(name, count):
        # k6 counter rates use whole-test duration, including tagged counters.
        metrics[name] = {'type': 'counter', 'values': {'count': count, 'rate': count / (warmup + ramp + steady)}}
    def ratio(name, passed, failed_count):
        metrics[name] = {'type': 'rate', 'values': {'passes': passed, 'fails': failed_count,
            'rate': passed / (passed + failed_count) if passed + failed_count else 0}}
    for suffix, requests, drops in [('', total, dropped), ('{scenario:steady}', completed, dropped)]:
        for name, count in [('business_requests', requests), ('business_successes', requests - failed),
                            ('business_failures', failed), ('request_timeouts', timeouts),
                            ('iterations', requests), ('dropped_iterations', drops),
                            ('http_reqs', requests + (0 if suffix else 1))]:
            counter(name + suffix, count)
        ratio('checks' + suffix, requests - failed, failed)
        # A true http_req_failed sample is a failed HTTP request.
        ratio('http_req_failed' + suffix, http_failed, requests + (0 if suffix else 1) - http_failed)
    for name in ['http_req_duration{workload:order-read}', 'http_req_duration{workload:order-read,scenario:steady}']:
        metrics[name] = {'type': 'trend', 'values': {'p(99)': p99}}
    metrics['vus'] = {'type': 'gauge', 'values': {'max': 150}}
    metrics['vus_max'] = {'type': 'gauge', 'values': {'max': 1200}}
    return {'metrics': metrics, 'state': {'testRunDurationMs': (warmup + ramp + steady) * 1000}}


class PerformanceSummaryTests(unittest.TestCase):
    def test_complete_target_run_reports_steady_rates_using_steady_duration(self):
        data = fixture()
        result = PERFORMANCE.analyze_summary(data)
        self.assertTrue(result['targetMet'])
        self.assertTrue(all(result['goals'].values()))
        self.assertEqual(result['overall']['businessRequests'], 661200)
        self.assertEqual(result['steady']['businessRequests'], 600000)
        self.assertEqual(result['steady']['successfulRequestsPerSecond'], 2000)
        self.assertNotEqual(data['metrics']['business_successes{scenario:steady}']['values']['rate'], 2000)
        self.assertEqual(result['generator']['peakActiveVUs'], 150)

    def test_drops_errors_latency_and_low_rate_are_valid_missed_targets(self):
        for arguments in [{'dropped': 20000}, {'failed': 7000}, {'failed': 7000, 'http_failed': 6500, 'timeouts': 100},
                          {'p99': 250}, {'rate': 300}]:
            with self.subTest(arguments=arguments):
                result = PERFORMANCE.analyze_summary(fixture(**arguments), rate=arguments.get('rate', 2000))
                self.assertFalse(result['targetMet'])
                self.assertEqual(result['steady']['droppedIterations'], arguments.get('dropped', 0))
                self.assertEqual(result['steady']['businessFailures'], arguments.get('failed', 0))

    def test_ramp_schedule_deficit_is_explicit_and_cannot_be_a_success(self):
        data = fixture()
        deficit = 85
        for name in ['business_requests', 'business_successes', 'iterations', 'http_reqs']:
            data['metrics'][name]['values']['count'] -= deficit
        data['metrics']['checks']['values']['passes'] -= deficit
        data['metrics']['http_req_failed']['values']['fails'] -= deficit
        result = PERFORMANCE.analyze_summary(data)
        self.assertTrue(result['evidenceComplete'])
        self.assertFalse(result['targetMet'])
        self.assertEqual(result['preparation']['unaccountedScheduledArrivals'], deficit)
        self.assertEqual(result['overall']['droppedIterations'], 0)
        self.assertEqual(result['steady']['successfulRequestsPerSecond'], 2000)
        self.assertFalse(result['goals']['preparationScheduleAccounting'])
        # The measured steady window still rejects the same deficit even when
        # every metric is otherwise internally consistent.
        data = fixture(dropped=85)
        data['metrics']['dropped_iterations']['values']['count'] = 0
        data['metrics']['dropped_iterations{scenario:steady}']['values']['count'] = 0
        with self.assertRaises(ValueError):PERFORMANCE.analyze_summary(data)

    def test_derived_preparation_outcomes_cannot_contradict_the_request_flow(self):
        data = fixture(failed=10, http_failed=10)
        metrics = data['metrics']
        metrics['business_successes{scenario:steady}']['values']['count'] = 599991
        metrics['business_failures{scenario:steady}']['values']['count'] = 9
        metrics['checks{scenario:steady}']['values'].update(passes=599991, fails=9, rate=599991 / 600000)
        metrics['http_req_failed{scenario:steady}']['values'].update(passes=0, fails=600000, rate=0)
        # Each window is internally consistent, but subtraction would imply
        # ten preparation HTTP failures and only one preparation business failure.
        with self.assertRaises(ValueError):PERFORMANCE.analyze_summary(data)

    def test_nearly_target_success_rate_is_never_rounded_up(self):
        result = PERFORMANCE.analyze_summary(fixture(failed=1))
        self.assertFalse(result['goals']['steadySuccessfulThroughput'])
        self.assertLess(result['steady']['successfulRequestsPerSecond'], 2000)

    def test_exact_one_percent_errors_and_250ms_fail_strict_goals(self):
        result = PERFORMANCE.analyze_summary(fixture(failed=6000, http_failed=6000, p99=250))
        self.assertFalse(result['goals']['steadyBusinessErrorRate'])
        self.assertFalse(result['goals']['steadyHTTPErrorRate'])
        self.assertFalse(result['goals']['steadyCheckFailureRate'])
        self.assertFalse(result['goals']['steadyP99Latency'])

    def test_missing_steady_submetric_or_tail_duration_is_incomplete(self):
        data = fixture()
        for key in [k for k in data['metrics'] if 'scenario:steady' in k]:
            changed = copy.deepcopy(data)
            del changed['metrics'][key]
            with self.subTest(key=key), self.assertRaises(ValueError):
                PERFORMANCE.analyze_summary(changed)
        for duration in [0, 89999, 389749]:
            changed = copy.deepcopy(data)
            changed['state']['testRunDurationMs'] = duration
            with self.subTest(duration=duration), self.assertRaises(ValueError):
                PERFORMANCE.analyze_summary(changed)

    def test_stretched_or_suspended_capacity_schedule_is_rejected_before_rate_calculation(self):
        for duration in [405000.001, 406000, 2267841.567]:
            data=fixture();data['state']['testRunDurationMs']=duration
            with self.subTest(duration=duration),self.assertRaisesRegex(ValueError,'exceeded'):
                PERFORMANCE.analyze_summary(data)

    def test_nominal_graceful_stop_and_upper_boundary_preserve_valid_summary_values(self):
        baseline=PERFORMANCE.analyze_summary(fixture())
        for duration in [390000,396000,397000,405000]:
            data=fixture();data['state']['testRunDurationMs']=duration
            result=PERFORMANCE.analyze_summary(data)
            self.assertTrue(result['evidenceComplete']);self.assertEqual(result['steady'],baseline['steady'])
            self.assertEqual(result['goals'],baseline['goals']);self.assertEqual(set(result),set(baseline))

    def test_upper_duration_guard_tracks_custom_active_phases_without_relaxing_minimum(self):
        settings={'rate':300,'warmup':10,'ramp':30,'steady':400}
        active=sum(settings[key] for key in ('warmup','ramp','steady'))
        for elapsed in [active*1000, (active+6)*1000, (active+15)*1000]:
            data=fixture(**settings);data['state']['testRunDurationMs']=elapsed
            self.assertTrue(PERFORMANCE.analyze_summary(data,**settings)['evidenceComplete'])
        for elapsed in [active*1000-251,(active+15)*1000+.001,2267841.567]:
            data=fixture(**settings);data['state']['testRunDurationMs']=elapsed
            with self.subTest(elapsed=elapsed),self.assertRaises(ValueError):
                PERFORMANCE.analyze_summary(data,**settings)

    def test_inconsistent_counts_rates_and_schedule_are_rejected(self):
        changes = [('business_requests', 'count', 661195), ('iterations', 'count', 661199),
                   ('business_successes', 'count', 661201), ('business_failures', 'count', 1),
                   ('http_reqs', 'count', 661200), ('checks', 'fails', 1), ('checks', 'rate', .5),
                   ('http_req_failed', 'passes', 1), ('http_req_failed{scenario:steady}', 'rate', .5),
                   ('business_requests{scenario:steady}', 'count', 599997),
                   ('request_timeouts{scenario:steady}', 'count', 1)]
        for metric, field, value in changes:
            data = fixture()
            data['metrics'][metric]['values'][field] = value
            with self.subTest(metric=metric, field=field), self.assertRaises(ValueError):
                PERFORMANCE.analyze_summary(data)

    def test_nonfinite_negative_fractional_and_boolean_metrics_are_rejected(self):
        for value in [float('nan'), float('inf'), -1, True, '600000', 600000.5]:
            data = fixture()
            data['metrics']['business_requests{scenario:steady}']['values']['count'] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                PERFORMANCE.analyze_summary(data)
        for value in [float('nan'), -1, True]:
            data = fixture()
            data['metrics']['http_req_duration{workload:order-read,scenario:steady}']['values']['p(99)'] = value
            with self.subTest(p99=value), self.assertRaises(ValueError):
                PERFORMANCE.analyze_summary(data)

    def test_zero_steady_evidence_and_bad_configuration_are_rejected(self):
        with self.assertRaises(ValueError):
            PERFORMANCE.analyze_summary(fixture(dropped=600000))
        for args in [{'rate': 0}, {'rate': 2001}, {'rate': True}, {'warmup': 4}, {'ramp': 14},
                     {'steady': 299}, {'steady': 601}, {'warmup': 120, 'ramp': 180, 'steady': 541}]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                PERFORMANCE.analyze_summary(fixture(), **args)

    def test_reordered_tag_keys_are_supported_without_duplicate_aliases(self):
        data = fixture()
        original = 'http_req_duration{workload:order-read,scenario:steady}'
        data['metrics']['http_req_duration{scenario:steady,workload:order-read}'] = data['metrics'].pop(original)
        self.assertTrue(PERFORMANCE.analyze_summary(data)['targetMet'])
        data['metrics'][original] = {'values': {'p(99)': 1}}
        with self.assertRaises(ValueError):
            PERFORMANCE.analyze_summary(data)

    def test_boundary_samples_are_accounted_for_without_claiming_missing_work(self):
        for delta in [-2, 2]:
            data = fixture()
            for suffix in ['', '{scenario:steady}']:
                for name in ['business_requests', 'business_successes', 'iterations', 'http_reqs']:
                    data['metrics'][name + suffix]['values']['count'] += delta
                data['metrics']['checks' + suffix]['values']['passes'] += delta
                data['metrics']['http_req_failed' + suffix]['values']['fails'] += delta
            result = PERFORMANCE.analyze_summary(data)
            self.assertEqual(result['steady']['businessRequests'], 600000 + delta)
            self.assertEqual(result['targetMet'], delta > 0)

    def test_nonfinite_rates_vu_capacity_and_huge_integer_values_are_rejected(self):
        for metric, field, value in [('checks{scenario:steady}', 'rate', float('nan')),
                                     ('http_req_failed', 'rate', float('inf')),
                                     ('business_requests{scenario:steady}', 'rate', float('nan')),
                                     ('http_req_duration{workload:order-read}', 'p(95)', float('inf')),
                                     ('business_requests', 'count', 10 ** 1000),
                                     ('vus', 'max', 0), ('vus_max', 'max', 1201)]:
            data = fixture()
            data['metrics'][metric]['values'][field] = value
            with self.subTest(metric=metric, field=field), self.assertRaises(ValueError):
                PERFORMANCE.analyze_summary(data)


if __name__ == '__main__':
    unittest.main()
