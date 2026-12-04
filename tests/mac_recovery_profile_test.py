"""Read-only profiling boundaries and safe projections; no live infrastructure."""
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('mac_profile', ROOT / 'scripts/profile-mac-recovery.py')
PROFILE = importlib.util.module_from_spec(SPEC);SPEC.loader.exec_module(PROFILE)


class MacProfileTests(unittest.TestCase):
    def test_only_absolute_disposable_checkout_profile_and_fresh_external_cache_output_are_allowed(self):
        checkout = ROOT / '.cache/local-reproduction-abc123/checkout'
        output = ROOT / '.cache/profile-test-fresh'
        PROFILE.validate_paths(checkout, 'helmsman-repro-profile-01', output, 600, 15)
        for changed in [('checkout', ROOT), ('checkout', Path('relative/checkout')), ('profile', 'helmsman'),
                        ('output', ROOT / 'docs/evidence/unsafe'), ('output', checkout / '.cache/profile'),
                        ('duration', 1801), ('interval', 9)]:
            values = dict(checkout=checkout, profile='helmsman-repro-profile-01', output=output, duration=600, interval=15)
            values[changed[0]] = changed[1]
            with self.subTest(changed=changed), self.assertRaises(RuntimeError):PROFILE.validate_paths(**values)

    def test_owner_mismatch_stops_before_kubernetes_or_proc_queries(self):
        runner = object.__new__(PROFILE.Profiler)
        runner.owner = {'name': 'helmsman', 'runId': 'a' * 32, 'engineId': 'engine-one', 'nodeId': 'b' * 64, 'creationPending': False}
        runner.read_owner = Mock(return_value=dict(runner.owner, engineId='different'))
        runner.socket = Mock();runner.socket.is_socket.return_value = True
        runner.command = Mock();runner.collect_kubernetes = Mock();runner.collect_node = Mock()
        runner.core_result = Mock(return_value=False)
        with self.assertRaisesRegex(RuntimeError, 'ownership'):
            runner.batch()
        runner.command.assert_not_called();runner.collect_kubernetes.assert_not_called();runner.collect_node.assert_not_called()

    def test_engine_and_node_are_verified_explicitly_before_each_read_batch(self):
        runner = object.__new__(PROFILE.Profiler)
        runner.owner = {'name': 'helmsman', 'runId': 'a' * 32, 'engineId': 'engine-one', 'nodeId': 'b' * 64, 'creationPending': False}
        runner.read_owner = Mock(return_value=dict(runner.owner));runner.socket = Mock();runner.socket.is_socket.return_value = True
        runner.docker = ['docker', '--host', 'unix:///owned/socket']
        runner.command = Mock(side_effect=[('engine-one\n', True), (json.dumps({'id': 'b' * 64, 'name': '/helmsman-control-plane', 'cluster': 'helmsman'}), True)])
        runner.verify_owner()
        commands = [call.args[0] for call in runner.command.call_args_list]
        self.assertTrue(all(command[:3] == runner.docker for command in commands))
        self.assertIn('info', commands[0]);self.assertIn('inspect', commands[1]);self.assertEqual(commands[1][-1], 'b' * 64)

    def test_hpa_projection_keeps_cpu_conditions_and_times_without_specs_or_unknown_fields(self):
        source = {'metadata': {'name': 'gateway', 'namespace': 'helmsman', 'annotations': {'secret': 'sensitive'}},
                  'spec': {'secret': 'sensitive'}, 'status': {'currentReplicas': 2, 'desiredReplicas': 4, 'lastScaleTime': '2026-11-30T00:00:00Z',
                  'currentMetrics': [{'type': 'Resource', 'resource': {'name': 'cpu', 'current': {'averageUtilization': 89, 'averageValue': '35m', 'secret': 'sensitive'}}}],
                  'conditions': [{'type': 'ScalingLimited', 'status': 'True', 'reason': 'TooManyReplicas',
                                  'message': 'token=fixture-secret', 'lastTransitionTime': '2026-11-30T00:00:00Z', 'secret': 'sensitive'}]}}
        row = PROFILE.project_kubernetes('hpa', 'helmsman', {'items': [source]}, ['fixture-secret'])[0]
        self.assertEqual(row['currentReplicas'], 2);self.assertEqual(row['desiredReplicas'], 4)
        self.assertEqual(row['cpuMetrics'][0]['averageUtilization'], 89);self.assertIn('lastScaleTime', row)
        encoded = json.dumps(row);self.assertNotIn('sensitive', encoded);self.assertNotIn('fixture-secret', encoded);self.assertNotIn('spec', row)

    def test_missing_hpa_metrics_preserve_replica_counts_conditions_and_scale_clock(self):
        hpa={'metadata':{'name':'gateway','namespace':'helmsman'},'status':{'currentReplicas':2,'desiredReplicas':4,
             'currentMetrics':None,'lastScaleTime':'2026-11-30T00:00:00Z',
             'conditions':[{'type':'ScalingActive','status':'False','reason':'FailedGetResourceMetric','message':'CPU metrics unavailable'}]}}
        result=PROFILE.project_kubernetes('hpa','helmsman',{'items':[hpa]},[])[0]
        self.assertEqual(result['cpuMetrics'],[]);self.assertEqual(result['currentReplicas'],2);self.assertEqual(result['desiredReplicas'],4)
        self.assertEqual(result['conditions'][0]['reason'],'FailedGetResourceMetric');self.assertEqual(result['lastScaleTime'],hpa['status']['lastScaleTime'])

    def guarded_batch_fixture(self, folder):
        runner=object.__new__(PROFILE.Profiler);runner.output=Path(folder);runner.core=Path(folder)/'core'
        runner.verify_owner=Mock();runner.collect_kubernetes=Mock(return_value=[])
        runner.collect_ingress=Mock(return_value=[{'status':'passed'}])
        runner.collect_node=Mock(return_value={'status':'passed'});runner.collect_host=Mock(return_value={})
        return runner

    def owner_checked_batch_fixture(self, folder):
        runner=self.guarded_batch_fixture(folder)
        runner.owner={'name':'helmsman','runId':'a'*32,'engineId':'engine-one','nodeId':'b'*64,'creationPending':False}
        runner.read_owner=Mock(return_value=dict(runner.owner));runner.socket=Mock();runner.socket.is_socket.return_value=True
        runner.docker=['docker','--host','unix:///owned/socket']
        runner.verify_owner=PROFILE.Profiler.verify_owner.__get__(runner)
        runner.namespace_guards=Mock(return_value=[{'namespace':namespace,'status':'passed'} for namespace in PROFILE.NAMES])
        return runner

    def test_unavailable_owner_read_skips_all_queries_then_reattests_next_batch(self):
        node=json.dumps({'id':'b'*64,'name':'/helmsman-control-plane','cluster':'helmsman'})
        for stage, first in [('owner-engine',[('',False)]),('owner-node',[('engine-one',True),('',False)])]:
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as folder:
                runner=self.owner_checked_batch_fixture(folder)
                runner.command=Mock(side_effect=first+[('engine-one',True),(node,True)])
                first_record=runner.batch()
                for query in [runner.collect_ingress,runner.namespace_guards,runner.collect_kubernetes,runner.collect_node,runner.collect_host]:
                    query.assert_not_called()
                self.assertEqual(first_record['status'],'ownership-hole');self.assertFalse(first_record['dataComplete'])
                self.assertEqual(first_record['phase'],{'phase':'unknown','reason':'ownership-unverified'})
                self.assertEqual(first_record['ownership'],{'status':'hole','reason':'owner-read-unavailable','check':stage})
                self.assertFalse(any(key in first_record for key in ['ingress','kubernetes','node','host']))
                second=runner.batch();self.assertEqual(second['status'],'completed')
                runner.collect_ingress.assert_called_once();runner.namespace_guards.assert_called_once()
                runner.collect_kubernetes.assert_called_once();runner.collect_node.assert_called_once();runner.collect_host.assert_called_once()
                self.assertEqual(runner.command.call_count,len(first)+2)
                records=[json.loads(line) for line in (Path(folder)/'samples.jsonl').read_text().splitlines()]
                self.assertEqual([row['status'] for row in records],['ownership-hole','completed'])
                self.assertTrue(all('startedAt' in row and 'completedAt' in row for row in records))

    def test_owner_hole_run_retains_counts_and_original_retry_interval(self):
        with tempfile.TemporaryDirectory() as folder:
            runner=self.owner_checked_batch_fixture(folder)
            node=json.dumps({'id':'b'*64,'name':'/helmsman-control-plane','cluster':'helmsman'})
            runner.command=Mock(side_effect=[('',False),('engine-one',True),(node,True)])
            runner.result={'status':'running'};runner.args=SimpleNamespace(interval=10);runner.deadline=PROFILE.time.monotonic()+100
            runner.core_result=Mock(side_effect=[False,False,True])
            with patch.object(PROFILE.time,'sleep') as sleep:self.assertTrue(runner.run())
            self.assertEqual(sleep.call_count,2)
            self.assertTrue(all(9 < call.args[0] <= 10 for call in sleep.call_args_list))
            expected={'attemptedBatches':2,'completedBatches':1,'batchesWithHoles':1,'ownershipHoleBatches':1}
            self.assertEqual(runner.result['sampling'],expected)
            self.assertEqual(json.loads((Path(folder)/'metadata.json').read_text())['sampling'],expected)
            self.assertEqual(json.loads((Path(folder)/'result.json').read_text())['stopReason'],'core-result')

    def test_successful_engine_or_node_mismatch_still_stops_without_data_queries(self):
        for commands in [[('different-engine',True)], [('engine-one',True),(json.dumps({'id':'c'*64,'name':'/helmsman-control-plane','cluster':'helmsman'}),True)]]:
            with self.subTest(commands=commands), tempfile.TemporaryDirectory() as folder:
                runner=self.owner_checked_batch_fixture(folder);runner.command=Mock(side_effect=commands)
                with self.assertRaisesRegex(RuntimeError,'ownership mismatch'):runner.batch()
                for query in [runner.collect_ingress,runner.namespace_guards,runner.collect_kubernetes,runner.collect_node,runner.collect_host]:
                    query.assert_not_called()

    def test_deployment_conditions_keep_only_safe_health_fields_and_redact_messages(self):
        conditions=[{'type':kind,'status':'False','reason':'NotReady','message':'token=fixture-secret',
                     'lastTransitionTime':'2026-11-30T07:48:18Z','lastUpdateTime':'2026-11-30T07:48:19Z',
                     'env':{'PASSWORD':'private'},'unknown':'sensitive'}
                    for kind in ['Available','Progressing','ReplicaFailure']]
        deployment={'metadata':{'name':'orders','namespace':'helmsman'},'status':{'conditions':conditions}}
        row=PROFILE.project_kubernetes('deployments','helmsman',{'items':[deployment]},['fixture-secret'])[0]
        self.assertEqual({condition['type'] for condition in row['conditions']},{'Available','Progressing','ReplicaFailure'})
        self.assertEqual(set(row['conditions'][0]),{'type','status','reason','message','lastTransitionTime','lastUpdateTime'})
        encoded=json.dumps(row);self.assertNotIn('fixture-secret',encoded);self.assertNotIn('sensitive',encoded);self.assertNotIn('PASSWORD',encoded)

    def test_failed_namespace_guard_blocks_kubernetes_but_retains_node_diagnostics_and_retries_next_batch(self):
        with tempfile.TemporaryDirectory() as folder:
            runner=self.guarded_batch_fixture(folder)
            runner.namespace_guards=Mock(side_effect=[
                [{'namespace':'helmsman','status':'hole','reason':'request-failed'},{'namespace':'helmsman-monitoring','status':'passed'}],
                [{'namespace':namespace,'status':'passed'} for namespace in PROFILE.NAMES]])
            first=runner.batch()
            runner.collect_kubernetes.assert_not_called();runner.collect_node.assert_called_once();runner.collect_host.assert_called_once()
            self.assertEqual(first['status'],'completed-with-holes');self.assertEqual(first['kubernetes'][0]['status'],'hole')
            second=runner.batch();runner.collect_kubernetes.assert_called_once();self.assertEqual(second['status'],'completed')

    def test_mismatched_namespace_owner_stops_before_all_data_collection(self):
        with tempfile.TemporaryDirectory() as folder:
            runner=self.guarded_batch_fixture(folder)
            runner.namespace_guards=Mock(return_value=[{'namespace':'helmsman','status':'passed'},
                                                      {'namespace':'helmsman-monitoring','status':'mismatch'}])
            with self.assertRaisesRegex(RuntimeError,'namespace ownership'):runner.batch()
            runner.collect_kubernetes.assert_not_called();runner.collect_node.assert_not_called();runner.collect_host.assert_not_called()

    def test_namespace_guards_require_both_expected_owner_labels_using_short_scoped_reads(self):
        runner=object.__new__(PROFILE.Profiler);runner.checkout=ROOT / '.cache/local-reproduction-abc123/checkout';runner.owner={'runId':'a'*32}
        def response(command,label):
            namespace=command[-3]
            self.assertIn('--request-timeout=2s',command);self.assertIn('kind-helmsman',command)
            self.assertEqual(command[-5:-3],['get','namespace']);self.assertIn(namespace,PROFILE.NAMES)
            return json.dumps({'metadata':{'name':namespace,'labels':{'helmsman.dev/local-owner':'a'*32}}}),True
        runner.command=Mock(side_effect=response)
        self.assertTrue(all(row['status']=='passed' for row in runner.namespace_guards()))
        self.assertEqual(runner.command.call_count,2)
        runner.command=Mock(side_effect=[('',False),(json.dumps({'metadata':{'name':'helmsman-monitoring','labels':{}}}),True)])
        rows=runner.namespace_guards();self.assertEqual(rows[0]['status'],'hole');self.assertEqual(rows[1]['status'],'mismatch')

    def test_pod_metrics_transitions_restarts_and_termination_are_safe_even_when_unready(self):
        pod = {'metadata': {'namespace': 'helmsman-monitoring', 'name': 'grafana-abc-123', 'labels': {'app.kubernetes.io/name': 'grafana'}},
               'spec': {'containers': [{'env': [{'value': 'sensitive'}]}]}, 'status': {'phase': 'Running',
               'conditions': [{'type': 'Ready', 'status': 'False', 'lastTransitionTime': 'now', 'reason': 'ContainersNotReady'}],
               'containerStatuses': [{'name': 'grafana', 'ready': False, 'restartCount': 7,
                   'lastState': {'terminated': {'exitCode': 137, 'reason': 'OOMKilled', 'finishedAt': 'now', 'message': 'password=fixture-secret', 'env': 'sensitive'}}}]}}
        row = PROFILE.project_kubernetes('pods', 'helmsman-monitoring', {'items': [pod]}, ['fixture-secret'])[0]
        self.assertFalse(row['containers'][0]['ready']);self.assertEqual(row['containers'][0]['restartCount'], 7)
        self.assertEqual(row['containers'][0]['lastTermination']['reason'], 'OOMKilled')
        self.assertNotIn('sensitive', json.dumps(row));self.assertNotIn('fixture-secret', json.dumps(row))
        metrics = {'items': [{'metadata': pod['metadata'], 'timestamp': 'now', 'window': '30s',
                    'containers': [{'name': 'grafana', 'usage': {'cpu': '45m', 'memory': '123Ki', 'secret': 'sensitive'}}]}]}
        result = PROFILE.project_kubernetes('pods.metrics.k8s.io', 'helmsman-monitoring', metrics, [])
        self.assertEqual(result[0]['timestamp'], 'now');self.assertEqual(result[0]['window'], '30s')
        self.assertNotIn('sensitive', json.dumps(result))

    def test_cri_projection_never_exports_inspect_info_runtime_specs_or_unexpected_containers(self):
        good = {'id': 'a' * 64, 'metadata': {'name': 'gateway'}, 'labels': {'io.kubernetes.pod.namespace': 'helmsman',
                    'io.kubernetes.pod.name': 'gateway-abc-123', 'io.kubernetes.container.name': 'gateway'},
                    'info': {'pid': 42, 'runtimeSpec': {'process': {'env': ['SECRET=sensitive']}}}}
        bad = dict(good, id='b' * 64, metadata={'name': 'unrelated'}, labels={'io.kubernetes.pod.namespace': 'personal'})
        result = PROFILE.project_cri({'containers': [good, bad]})
        self.assertEqual(set(result), {'a' * 64});self.assertNotIn('sensitive', json.dumps(result));self.assertNotIn('info', json.dumps(result))

    def test_cri_container_aliases_are_bound_to_expected_pod_prefixes_and_namespace(self):
        def row(identity, namespace, pod, container):
            return {'id': identity * 64, 'labels': {'io.kubernetes.pod.namespace': namespace,
                    'io.kubernetes.pod.name': pod, 'io.kubernetes.container.name': container}}
        result=PROFILE.project_cri({'containers':[
            row('a','argocd','argocd-redis-abc-123','redis'), row('b','helmsman-platform','traefik-abc-123','traefik'),
            row('c','argocd','unrelated-pod-123','redis'), row('d','helmsman','traefik-abc-123','traefik')]})
        self.assertEqual(set(result), {'a'*64,'b'*64})

    def test_safe_lifecycle_and_replica_fields_distinguish_controller_lag_and_termination(self):
        deployment={'metadata':{'name':'gateway','namespace':'helmsman','generation':5},'spec':{'replicas':4,'env':'sensitive'},
                    'status':{'observedGeneration':4,'readyReplicas':2}}
        row=PROFILE.project_kubernetes('deployments','helmsman',{'items':[deployment]},[])[0]
        self.assertEqual(row['generation'],5);self.assertEqual(row['observedGeneration'],4);self.assertEqual(row['desiredReplicas'],4)
        self.assertNotIn('sensitive',json.dumps(row))
        pod={'metadata':{'name':'gateway-abc-123','namespace':'helmsman','deletionTimestamp':'2026-11-30T00:00:00Z'},'status':{}}
        self.assertEqual(PROFILE.project_kubernetes('pods','helmsman',{'items':[pod]},[])[0]['deletionTimestamp'],pod['metadata']['deletionTimestamp'])

    def test_sqlite_proof_uses_exactly_twenty_header_bytes_and_never_database_content(self):
        for version, mode in [(1, 'rollback'), (2, 'wal')]:
            header = b'SQLite format 3\x00' + b'\x10\x00' + bytes([version, version])
            result = PROFILE.sqlite_header_projection(header)
            self.assertEqual(result['journalMode'], mode);self.assertEqual(result['headerBytesRead'], 20)
            self.assertEqual(result['pageSizeBytes'], 4096)
            self.assertNotIn('header', result)
        for invalid in [b'private-database', b'not sqlite' * 2, header + b'sensitive-data']:
            with self.assertRaises(RuntimeError):PROFILE.sqlite_header_projection(invalid)

    def test_command_timeout_records_hole_and_public_arguments_but_not_raw_output(self):
        with tempfile.TemporaryDirectory() as folder:
            runner = object.__new__(PROFILE.Profiler);runner.output = Path(folder);runner.env = {};runner.commands = [];runner.secrets = ['private-value']
            process = Mock();process.communicate.side_effect = [subprocess.TimeoutExpired(['safe'], 3, output='private-value', stderr='ENV=sensitive'), ('private-value', 'ENV=sensitive')]
            process.returncode = -9;process.poll.return_value = -9
            with patch.object(PROFILE.subprocess, 'Popen', return_value=process) as spawn:
                output, passed = runner.command(['safe', 'public-argument'], 'test')
            self.assertFalse(passed);self.assertEqual(output, 'private-value');process.kill.assert_called_once()
            self.assertFalse(spawn.call_args.kwargs.get('start_new_session', False))
            self.assertEqual(process.communicate.call_args_list[0].kwargs['timeout'], 3)
            record = json.loads((Path(folder) / 'commands.jsonl').read_text())
            self.assertTrue(record['timedOut']);self.assertIn('startedAt', record);self.assertIn('completedAt', record)
            self.assertNotIn('private-value', json.dumps(record));self.assertNotIn('sensitive', json.dumps(record))

    def test_kubernetes_queries_use_only_scoped_read_methods_and_short_timeouts(self):
        runner = object.__new__(PROFILE.Profiler);runner.checkout = ROOT / '.cache/local-reproduction-abc123/checkout'
        args = runner.kube_command('hpa', 'helmsman')
        self.assertIn('--request-timeout=2s', args);self.assertIn('kind-helmsman', args);self.assertIn('get', args)
        self.assertIn(str(runner.checkout / '.cache/helmsman-kubeconfig'), args)
        for resource, namespace in [('secrets', 'helmsman'), ('pods', 'personal'), ('exec', 'helmsman')]:
            with self.assertRaises(RuntimeError):runner.kube_command(resource, namespace)

    def test_private_ps_projection_filters_by_owned_checkout_ancestry_without_exporting_argv(self):
        checkout = ROOT / '.cache/local-reproduction-abc123/checkout'
        lines = '\n'.join(['10 1 2.0 100 01:00 python3 ' + str(checkout / 'scripts/performance-capacity-worker.py') + ' load-capture',
                            '11 10 25.0 4096 00:20 /usr/local/bin/k6 run tests/k6/capacity.js password=private',
                            '12 1 50.0 9000 10:00 /Applications/UnrelatedBrowser secret=private',
                            '13 10 5.0 2048 00:10 /browser/chrome-headless-shell --user-data-dir=' + str(checkout / '.cache/grafana-browser-abc')])
        result = PROFILE.project_host_processes(lines, checkout)
        self.assertEqual({row['pid'] for row in result}, {11, 13});self.assertNotIn('private', json.dumps(result));self.assertNotIn('argv', json.dumps(result))

    def test_node_batch_exports_only_allowlisted_identity_and_numeric_proc_cgroup_fields(self):
        identity='a' * 64
        cri={'containers':[{'id':identity,'metadata':{'name':'grafana'},'labels':{'io.kubernetes.pod.namespace':'helmsman-monitoring',
              'io.kubernetes.pod.name':'grafana-abc-123','io.kubernetes.container.name':'grafana'},
              'info':{'runtimeSpec':{'process':{'env':['PASSWORD=sensitive']}}}}]}
        text='\n'.join(['@@HELMSMAN_SECTION cri',json.dumps(cri),'@@HELMSMAN_SECTION node.proc.stat','cpu 1 2 3 4',
             '@@HELMSMAN_SECTION node.proc.meminfo','MemAvailable: 1234 kB',
             '@@HELMSMAN_SECTION node.proc.pressure/io','some avg10=1.25 avg60=0.00 avg300=0.01 total=42',
             '@@HELMSMAN_SECTION node.cgroup.cpu.stat','nr_throttled 9',
             '@@HELMSMAN_SECTION node.cgroup.memory.current','12345',
             '@@HELMSMAN_SECTION task.'+identity+'.identity','42','/kubepods.slice/pod-safe/container-safe',
             '@@HELMSMAN_SECTION task.'+identity+'.cpu.stat','usage_usec 1000\nnr_throttled 5',
             '@@HELMSMAN_SECTION task.'+identity+'.cpu.max','200000 100000',
             '@@HELMSMAN_SECTION task.'+identity+'.memory.events','oom_kill 2',
             '@@HELMSMAN_SECTION task.'+identity+'.memory.current','4096',
             '@@HELMSMAN_SECTION task.'+identity+'.memory.max','max',
             '@@HELMSMAN_SECTION task.'+identity+'.memory.stat','anon 4096\nfile_dirty 512',
             '@@HELMSMAN_SECTION task.'+identity+'.io.stat','8:1 rbytes=4096 wbytes=8192 rios=2 wios=3'])
        result=PROFILE.project_node(text)
        self.assertEqual(result['node']['procStat']['cpu'],[1,2,3,4])
        self.assertEqual(result['node']['cgroup']['cpu']['nr_throttled'],9)
        self.assertEqual(result['containers'][0]['memoryEvents']['oom_kill'],2)
        self.assertEqual(result['containers'][0]['io']['8:1']['wbytes'],8192)
        self.assertEqual(result['containers'][0]['cpuMax']['quotaMicros'],200000)
        self.assertTrue(result['containers'][0]['memoryMax']['unlimited'])
        self.assertEqual(result['containers'][0]['memoryStat']['file_dirty'],512)
        self.assertTrue(result['mappingComplete']);self.assertNotIn('sensitive',json.dumps(result));self.assertNotIn('runtimeSpec',json.dumps(result))
        runner=object.__new__(PROFILE.Profiler);runner.owner={'nodeId':'b'*64};runner.docker=['docker','--host','unix:///owned/socket']
        runner.command=Mock(return_value=(text,True));self.assertEqual(runner.collect_node()['status'],'passed')

    def test_node_exec_forwards_script_stdin_and_empty_success_is_never_complete(self):
        runner=object.__new__(PROFILE.Profiler);runner.owner={'nodeId':'a'*64};runner.docker=['docker','--host','unix:///owned/socket']
        runner.command=Mock(return_value=('',True))
        result=runner.collect_node()
        arguments=runner.command.call_args.args
        self.assertEqual(arguments[0][3:6],['exec','-i','a'*64]);self.assertEqual(arguments[2],PROFILE.NODE_SCRIPT)
        self.assertIn('--kill-after=1s',arguments[0]);self.assertIn('2s',arguments[0])
        self.assertEqual(result['status'],'hole');self.assertFalse(result['dataComplete']);self.assertEqual(result['mappedContainers'],0)

    def test_node_partial_mapping_or_missing_counters_is_not_reported_passed(self):
        runner=object.__new__(PROFILE.Profiler);runner.owner={'nodeId':'a'*64};runner.docker=['docker','--host','unix:///owned/socket']
        runner.command=Mock(return_value=('@@HELMSMAN_SECTION node.proc.stat\ncpu 1 2 3 4\n',True))
        result=runner.collect_node()
        self.assertEqual(result['status'],'partial');self.assertFalse(result['dataComplete'])

    def test_ingress_projection_is_only_traefik_and_host_namespace_allowlist_is_unchanged(self):
        row={'metadata':{'name':'traefik-abc-123','namespace':'helmsman-platform'},
             'spec':{'containers':[{'env':[{'value':'sensitive'}]}]},
             'status':{'phase':'Running','containerStatuses':[{'name':'traefik','ready':False,'restartCount':3,
                'lastState':{'terminated':{'reason':'OOMKilled','exitCode':137,'message':'token=fixture-secret'}}}]}}
        wrong_name=dict(row,metadata={'name':'unrelated-abc','namespace':'helmsman-platform'})
        wrong_namespace=dict(row,metadata={'name':'traefik-abc','namespace':'personal'})
        projected=PROFILE.project_ingress('pods',{'items':[row,wrong_name,wrong_namespace]},['fixture-secret'])
        self.assertEqual(len(projected),1);self.assertEqual(projected[0]['containers'][0]['restartCount'],3)
        self.assertNotIn('sensitive',json.dumps(projected));self.assertNotIn('fixture-secret',json.dumps(projected))
        self.assertNotIn('helmsman-platform',PROFILE.NAMES)
        runner=object.__new__(PROFILE.Profiler);runner.checkout=ROOT/'.cache/local-reproduction-abc123/checkout'
        with self.assertRaises(RuntimeError):runner.kube_command('pods','helmsman-platform')
        with self.assertRaises(RuntimeError):PROFILE.project_ingress('secrets',{'items':[]},[])

    def test_ingress_queries_bind_to_attested_node_and_admin_config_with_fixed_namespace_and_bounds(self):
        runner=object.__new__(PROFILE.Profiler);runner.docker=['docker','--host','unix:///owned/socket'];runner.owner={'nodeId':'a'*64};runner.secrets=[]
        runner.command=Mock(return_value=('{"items":[]}',True))
        rows=runner.collect_ingress();self.assertEqual(len(rows),4)
        for item in runner.command.call_args_list:
            command=item.args[0]
            self.assertEqual(command[:5],runner.docker+['exec','a'*64])
            self.assertIn('/etc/kubernetes/admin.conf',command);self.assertIn('--request-timeout=2s',command)
            self.assertIn('--kill-after=1s',command);self.assertEqual(command[command.index('-n')+1],'helmsman-platform')
            self.assertIn(command[command.index('get')+1],{'pods','deployments','events','pods.metrics.k8s.io'})
        runner.command=Mock(return_value=('',False));self.assertTrue(all(row['status']=='hole' for row in runner.collect_ingress()))

    def test_batch_attests_node_then_collects_ingress_before_guarded_application_reads(self):
        with tempfile.TemporaryDirectory() as folder:
            runner=self.guarded_batch_fixture(folder);events=[]
            runner.verify_owner.side_effect=lambda:events.append('owned-node')
            runner.collect_ingress.side_effect=lambda:events.append('ingress') or [{'status':'passed'}]
            runner.namespace_guards=Mock(side_effect=lambda:events.append('namespace-guards') or
                                        [{'namespace':namespace,'status':'passed'} for namespace in PROFILE.NAMES])
            runner.collect_kubernetes.side_effect=lambda:events.append('application-monitoring') or []
            runner.batch();self.assertEqual(events,['owned-node','ingress','namespace-guards','application-monitoring'])

    def test_cpu_quota_and_memory_limits_stats_are_safe_optional_node_fields(self):
        text='\n'.join(['@@HELMSMAN_SECTION node.cgroup.cpu.max','50000 100000',
             '@@HELMSMAN_SECTION node.cgroup.memory.max','100663296',
             '@@HELMSMAN_SECTION node.cgroup.memory.stat','anon 4096\nfile_dirty 512\npgmajfault 7\nsecret=private',
             '@@HELMSMAN_SECTION node.proc.stat','cpu 1 2 3 4'])
        group=PROFILE.project_node(text)['node']['cgroup']
        self.assertEqual(group['cpuMax'],{'quotaMicros':50000,'periodMicros':100000,'unlimited':False})
        self.assertEqual(group['memoryMax'],{'bytes':100663296,'unlimited':False});self.assertEqual(group['memoryStat']['pgmajfault'],7)
        self.assertNotIn('private',json.dumps(group));self.assertEqual(group['optionalMissingData'],[])
        unlimited=PROFILE.project_node(text.replace('50000 100000','max 100000').replace('100663296','max'))['node']['cgroup']
        self.assertTrue(unlimited['cpuMax']['unlimited']);self.assertTrue(unlimited['memoryMax']['unlimited'])
        missing=PROFILE.project_node('')['node']['cgroup']
        self.assertEqual(set(missing['optionalMissingData']),{'cpu.max','memory.max','memory.stat'})

    def test_native_chrome_path_with_unquoted_spaces_requires_owned_ancestry_and_profile(self):
        checkout=ROOT / '.cache/local-reproduction-abc123/checkout'
        browser='/Users/user/Downloads/Work Projects/Google Chrome.app/Contents/MacOS/Google Chrome --headless --user-data-dir='+str(checkout / '.cache/grafana-browser-owned')
        text='\n'.join(['10 1 1.0 100 00:10 python3 '+str(checkout / 'scripts/performance-capacity-worker.py')+' load-capture',
                        '11 10 5.0 4096 00:02 '+browser,
                        '12 1 5.0 4096 00:02 '+browser,
                        '13 10 5.0 4096 00:02 '+browser.replace('grafana-browser-owned','unrelated-profile')])
        rows=PROFILE.project_host_processes(text,checkout)
        self.assertEqual([row['pid'] for row in rows],[11]);self.assertEqual(rows[0]['kind'],'browser')

    def test_deleted_socket_or_core_completion_stops_before_more_queries(self):
        runner=object.__new__(PROFILE.Profiler);runner.owner={'captured':'value'};runner.read_owner=Mock(return_value=runner.owner)
        runner.socket=Mock();runner.socket.is_socket.return_value=False;runner.command=Mock()
        with self.assertRaisesRegex(RuntimeError,'socket'):runner.verify_owner()
        runner.command.assert_not_called()
        with tempfile.TemporaryDirectory() as folder:
            runner.output=Path(folder);runner.result={'status':'running'};runner.deadline=PROFILE.time.monotonic()+5
            runner.core_result=Mock(return_value=True);runner.batch=Mock()
            self.assertTrue(runner.run());self.assertEqual(runner.result['stopReason'],'core-result');runner.batch.assert_not_called()

    def test_interrupted_command_kills_and_reaps_direct_child_without_detached_sessions(self):
        with tempfile.TemporaryDirectory() as folder:
            runner=object.__new__(PROFILE.Profiler);runner.output=Path(folder);runner.env={};runner.commands=[]
            process=Mock();process.communicate.side_effect=[KeyboardInterrupt(),('','')];process.poll.return_value=None
            with patch.object(PROFILE.subprocess,'Popen',return_value=process):
                with self.assertRaises(KeyboardInterrupt):runner.command(['safe'],'interrupt')
            process.kill.assert_called_once();self.assertEqual(process.communicate.call_args.kwargs['timeout'],1)
            self.assertEqual(json.loads((Path(folder)/'commands.jsonl').read_text())['status'],'hole')


if __name__ == '__main__':unittest.main()
