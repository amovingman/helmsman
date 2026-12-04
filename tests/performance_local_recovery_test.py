"""Local rehearsal must fail closed and keep all credential-bearing traffic local."""
import copy
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import Mock

from performance_runtime_test import summary

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('local_recovery_rehearsal_test', ROOT / 'scripts/check-local-ingress-recovery.py')
LOCAL = importlib.util.module_from_spec(SPEC);SPEC.loader.exec_module(LOCAL)


class LocalRecoveryTests(unittest.TestCase):
    def test_failed_short_dropped_or_inconsistent_load_cannot_pass(self):
        good = summary();good['state']['testRunDurationMs'] = 45000
        self.assertEqual(LOCAL.validate_load(good, 0)['successfulRequests'], 4500)
        for code, change in [(99, lambda d: None), (0, lambda d: d['state'].update(testRunDurationMs=1000)),
                             (0, lambda d: d['state'].update(testRunDurationMs=float('nan'))),
                             (0, lambda d: d['state'].update(testRunDurationMs=float('inf'))),
                             (0, lambda d: d['metrics']['dropped_iterations']['values'].update(count=1)),
                             (0, lambda d: d['metrics']['business_requests']['values'].update(count=1)),
                             (0, lambda d: d['metrics']['business_failures']['values'].update(count=1))]:
            data = copy.deepcopy(good);change(data)
            with self.subTest(code=code, data=data), self.assertRaises((RuntimeError, LOCAL.TRAFFIC.RolloutError)):LOCAL.validate_load(data, code)

    def test_inherited_external_target_proxy_and_cloud_environment_are_not_used(self):
        environment = LOCAL.load_environment({'PATH':'/tools', 'DEMO_PASSWORD':'private-password',
            'BASE_URL':'https://external.invalid', 'INGRESS_HOST':'external.invalid',
            'HTTP_PROXY':'http://external.invalid', 'K6_CLOUD_TOKEN':'private-token', 'K6_VUS':'9000'}, Path('/private/output'))
        self.assertEqual(environment['BASE_URL'], 'http://127.0.0.1:8088')
        self.assertEqual(environment['INGRESS_HOST'], 'helmsman.local')
        self.assertEqual(environment['DEMO_PASSWORD'], 'private-password')
        self.assertEqual((environment['REQUEST_RATE'], environment['DURATION_SECONDS']), ('100','45'))
        self.assertFalse({'HTTP_PROXY','K6_CLOUD_TOKEN','K6_VUS'}.intersection(environment))

    def test_permanent_outage_requires_real_503_with_a_ready_platform(self):
        failed = {'status':'failed','attempts':[{'success':False,'httpStatus':503,'probePhase':'login','platform':{'ready':True}}]}
        LOCAL.validate_outage(failed)
        for change in [lambda d: d['attempts'][0].pop('httpStatus'), lambda d: d['attempts'][0]['platform'].update(ready=False),
                       lambda d: d.update(status='passed'), lambda d: d['attempts'][0].update(httpStatus=401)]:
            data=copy.deepcopy(failed);change(data)
            with self.assertRaises(RuntimeError):LOCAL.validate_outage(data)

    def test_header_stall_accepts_bounded_socket_timeouts_but_not_unrelated_failures(self):
        witness={'success':False,'errorType':'timeout','probePhase':'login','platform':{'ready':True}}
        result={'status':'passed','attempts':[witness]}
        LOCAL.validate_transient(result)
        for kind, reason in [('TimeoutError',None), ('URLError','TimeoutError'), ('ProbeDeadlineExceeded',None)]:
            data=copy.deepcopy(result);data['attempts'][0].update(errorType=kind,transportReasonType=reason)
            LOCAL.validate_transient(data)
        for change in [lambda d:d['attempts'][0].update(errorType='LoginContractMismatch'),
                       lambda d:d['attempts'][0].update(probePhase='read'),
                       lambda d:d['attempts'][0]['platform'].update(ready=False), lambda d:d.update(status='failed')]:
            data=copy.deepcopy(result);change(data)
            with self.assertRaises(RuntimeError):LOCAL.validate_transient(data)

    def test_cleanup_still_records_failed_result_when_proxy_close_or_event_write_fails(self):
        for broken in ('close','events'):
            ctx=Mock();proxy=Mock();proxy.events=[];result={'status':'passed'}
            ctx.write.side_effect=lambda name, data: (_ for _ in ()).throw(OSError('not saved')) if broken=='events' and name=='proxy-events.json' else None
            if broken=='close':proxy.close.side_effect=RuntimeError('not closed')
            LOCAL.finish(ctx,proxy,result)
            proxy.close.assert_called_once()
            self.assertEqual(result['status'],'failed')
            self.assertEqual(ctx.write.call_args.args[0],'result.json')
            self.assertIn('completedAt',result)


if __name__ == '__main__':unittest.main()
