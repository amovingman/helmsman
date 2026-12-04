"""Disposable Mac replay lifecycle and evidence acceptance; no live commands."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('mac_recovery', ROOT / 'scripts/check-mac-recovery.py')
MAC = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MAC)


def complete_result():
    return {'status': 'passed', 'nativeAmd64GateClosed': False,
            'hostedExecution': False, 'finalBusinessSuiteInvocations': 1,
            'capacity': {'evidenceComplete': True, 'targetMet': False},
            'ingressRecovery': {'status': 'passed'},
            'grafanaSqlite': {'journalMode': 'wal', 'writeVersion': 2, 'readVersion': 2}}


class MacRecoveryTests(unittest.TestCase):
    def setUp(self):
        # Host capacity must not make these no-live-command tests depend on the
        # developer's current free space.
        space=patch.object(MAC.shutil,'disk_usage',return_value=SimpleNamespace(free=32*(1<<30)))
        space.start();self.addCleanup(space.stop)

    def test_host_space_boundary_is_recorded_and_checked_before_browser_or_repository(self):
        required=16*(1<<30)
        for available in [required-1,required,required+1]:
            with self.subTest(available=available),tempfile.TemporaryDirectory() as folder:
                root=Path(folder).resolve();output=root/'.cache/mac-recovery/attempt-space'
                arguments=self.early_arguments(root,output);events=[]
                def disk_usage(path):events.append('space');return SimpleNamespace(free=available)
                def browser(*args,**kwargs):events.append('browser');return {'captureProbe':'passed'}
                def shared_prepare(runner):
                    events.append('repository');output.mkdir(parents=True);runner.output_created=True
                def execute(runner):events.append('execute');runner.result['status']='passed'
                with patch.object(MAC,'ROOT',root),patch.object(sys,'argv',arguments), \
                     patch.object(MAC.shutil,'disk_usage',side_effect=disk_usage) as usage, \
                     patch.object(MAC,'validate_browser',side_effect=browser) as probe, \
                     patch.object(MAC.REPRO.Reproduction,'prepare',autospec=True,side_effect=shared_prepare) as prepare, \
                     patch.object(MAC.MacRecovery,'execute',autospec=True,side_effect=execute) as run:
                    if available<required:
                        with self.assertRaises(SystemExit):MAC.main()
                    else:MAC.main()
                usage.assert_called_once_with(root)
                result=json.loads((output/'result.json').read_text())
                self.assertEqual(result['requiredFreeBytes'],required)
                self.assertEqual(result['availableFreeBytes'],available)
                stages=json.loads((output/'preflight-stages.json').read_text())
                if available<required:
                    self.assertEqual(events,['space']);probe.assert_not_called();prepare.assert_not_called();run.assert_not_called()
                    self.assertEqual(result['status'],'failed');self.assertEqual(result['failedStage'],'host-free-space')
                    self.assertEqual([stage['stage'] for stage in stages],['request-guards','host-free-space'])
                    self.assertIn(str(available),result['error']);self.assertIn(str(required),result['error'])
                    self.assertIn('VM/image/swap headroom',result['error'])
                else:
                    self.assertEqual(events,['space','browser','repository','execute'])
                    self.assertEqual(result['status'],'passed')
                    self.assertLess([stage['stage'] for stage in stages].index('host-free-space'),
                                    [stage['stage'] for stage in stages].index('browser-executable'))

    def test_vm_cpu_cli_defaults_to_four_and_records_explicit_six_before_setup(self):
        for requested in [None, 6]:
            with self.subTest(requested=requested), tempfile.TemporaryDirectory() as folder:
                root=Path(folder).resolve();output=root/'.cache/mac-recovery/attempt-cpus'
                arguments=self.early_arguments(root,output)
                if requested is not None:arguments += ['--vm-cpus',str(requested)]
                with patch.object(MAC,'ROOT',root),patch.object(sys,'argv',arguments), \
                     patch.object(MAC,'validate_browser',side_effect=RuntimeError('controlled preflight failure')), \
                     patch.object(MAC.MacRecovery,'execute') as execute:
                    with self.assertRaises(SystemExit):MAC.main()
                result=json.loads((output/'result.json').read_text())
                self.assertEqual(result['requestedVMCPUs'],4 if requested is None else requested)
                self.assertEqual(result['status'],'failed');execute.assert_not_called()

    def test_vm_cpu_cli_rejects_unsupported_values_before_runner_creation(self):
        for value in ['0','3','5','8','-1','true','4.0']:
            with self.subTest(value=value), tempfile.TemporaryDirectory() as folder:
                root=Path(folder).resolve();arguments=self.early_arguments(root,root/'.cache/mac-recovery/attempt-cpus')
                with patch.object(sys,'argv',arguments+['--vm-cpus',value]),patch.object(MAC,'MacRecovery') as runner:
                    with self.assertRaises(SystemExit) as caught:MAC.main()
                self.assertEqual(caught.exception.code,2);runner.assert_not_called()

    def test_vm_memory_cli_defaults_to_four_and_records_explicit_three_before_setup(self):
        for requested in [None,3]:
            with self.subTest(requested=requested),tempfile.TemporaryDirectory() as folder:
                root=Path(folder).resolve();output=root/'.cache/mac-recovery/attempt-memory'
                arguments=self.early_arguments(root,output)
                if requested is not None:arguments+=['--vm-memory-gib',str(requested)]
                with patch.object(MAC,'ROOT',root),patch.object(sys,'argv',arguments), \
                     patch.object(MAC,'validate_browser',side_effect=RuntimeError('controlled preflight failure')), \
                     patch.object(MAC.MacRecovery,'execute') as execute:
                    with self.assertRaises(SystemExit):MAC.main()
                result=json.loads((output/'result.json').read_text())
                self.assertEqual(result['requestedVMMemoryGiB'],4 if requested is None else requested)
                self.assertEqual(result['requestedVMCPUs'],4);execute.assert_not_called()

    def test_vm_memory_cli_rejects_unsupported_values_before_runner_creation(self):
        for value in ['0','2','5','-1','true','3.0']:
            with self.subTest(value=value),tempfile.TemporaryDirectory() as folder:
                root=Path(folder).resolve();arguments=self.early_arguments(root,root/'.cache/mac-recovery/attempt-memory')
                with patch.object(sys,'argv',arguments+['--vm-memory-gib',value]),patch.object(MAC,'MacRecovery') as runner:
                    with self.assertRaises(SystemExit) as caught:MAC.main()
                self.assertEqual(caught.exception.code,2);runner.assert_not_called()

    def test_three_gib_mac_experiment_forwards_memory_and_keeps_four_cpus(self):
        with tempfile.TemporaryDirectory() as folder:
            runner,_=self.fixture(Path(folder));runner.args.vm_memory_gib=3
            runner.execute()
            runner.start_environment.assert_called_once_with(memory_gib=3,cpu_count=4)
            self.assertEqual(runner.result['requestedVMMemoryGiB'],3)
            self.assertEqual(runner.result['status'],'passed')

    def test_programmatic_vm_memory_values_fail_before_browser_or_environment_start(self):
        for value in [True,False,3.0,4.0,'3',None,2,5]:
            with self.subTest(value=value),tempfile.TemporaryDirectory() as folder:
                runner,_=self.fixture(Path(folder));runner.args.vm_memory_gib=value
                with patch.object(MAC,'validate_browser') as browser,patch.object(MAC.shutil,'disk_usage') as usage, \
                     patch.object(MAC.REPRO.Reproduction,'prepare') as prepare:
                    with self.assertRaises(RuntimeError):runner.prepare()
                    with self.assertRaises(RuntimeError):runner.execute()
                    with self.assertRaises(RuntimeError):runner.validate_preflight_request()
                browser.assert_not_called();usage.assert_not_called();prepare.assert_not_called()
                runner.start_environment.assert_not_called();runner.command.assert_not_called()

    def test_six_cpu_mac_experiment_forwards_only_cpu_count_and_keeps_four_gib(self):
        with tempfile.TemporaryDirectory() as folder:
            runner,_=self.fixture(Path(folder));runner.args.vm_cpus=6
            runner.execute()
            runner.start_environment.assert_called_once_with(memory_gib=4,cpu_count=6)
            self.assertEqual(runner.result['requestedVMCPUs'],6)
            self.assertEqual(runner.result['status'],'passed')

    def test_programmatic_vm_cpu_values_fail_before_environment_start(self):
        for value in [True,False,4.0,'6',None,2,5,8]:
            with self.subTest(value=value), tempfile.TemporaryDirectory() as folder:
                runner,_=self.fixture(Path(folder));runner.args.vm_cpus=value
                with self.assertRaises(RuntimeError):runner.execute()
                runner.start_environment.assert_not_called();runner.command.assert_not_called()
                with self.assertRaises(RuntimeError):runner.validate_preflight_request()

    def early_arguments(self, root, output):
        browser=root/'native-browser';browser.write_bytes(b'fixture-only');browser.chmod(0o700)
        return ['check-mac-recovery.py','--output',str(output),'--profile','helmsman-repro-preflight',
                '--cache-dir',str(root/'cache'),'--go-bin',str(root/'go'),
                '--buildx-plugin',str(root/'buildx'),'--chrome-binary',str(browser)]

    def test_failed_early_browser_probe_preserves_exact_stage_and_signal_receipts(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder).resolve();output=root/'.cache/mac-recovery/attempt-01';arguments=self.early_arguments(root,output)
            probes=[subprocess.CompletedProcess(['file'],0,'Mach-O 64-bit executable arm64\n',''),
                    subprocess.CompletedProcess(['browser'], -9, '', '')]
            with patch.object(MAC,'ROOT',root),patch.object(sys,'argv',arguments), \
                 patch.object(MAC.REPRO,'run_isolated',side_effect=probes), \
                 patch.object(MAC.REPRO.Reproduction,'prepare') as prepare, \
                 patch.object(MAC.MacRecovery,'execute') as execute:
                with self.assertRaises(SystemExit):MAC.main()
            self.assertTrue((output/'result.json').is_file())
            result=json.loads((output/'result.json').read_text());stages=json.loads((output/'preflight-stages.json').read_text())
            self.assertEqual(result['status'],'failed');self.assertEqual(result['failedStage'],'browser-version')
            version=next(stage for stage in stages if stage['stage']=='browser-version')
            self.assertEqual(version['exitCode'],-9);self.assertEqual(version['exitSignal'],9)
            self.assertEqual(version['status'],'failed');self.assertIn('startedAt',version);self.assertIn('completedAt',version)
            self.assertFalse(result['temporaryProfileDeleted']);prepare.assert_not_called();execute.assert_not_called()

    def test_existing_or_private_output_is_never_written_or_probed(self):
        for relative,existing in [('.cache/mac-recovery/attempt-01',True),('.cache/helmsman-local/fresh',False),
                                  ('.ssh/new-evidence',False),('docs/evidence/early',False)]:
            with self.subTest(relative=relative),tempfile.TemporaryDirectory() as folder:
                root=Path(folder).resolve();output=root/relative;arguments=self.early_arguments(root,output)
                if existing:output.mkdir(parents=True);(output/'sentinel').write_text('preserve')
                with patch.object(MAC,'ROOT',root),patch.object(sys,'argv',arguments), \
                     patch.object(MAC,'validate_browser',side_effect=RuntimeError('browser failure')) as browser, \
                     patch.object(MAC.REPRO.Reproduction,'prepare') as prepare:
                    with self.assertRaises(SystemExit):MAC.main()
                browser.assert_not_called();prepare.assert_not_called()
                if existing:self.assertEqual(list(output.iterdir()),[output/'sentinel']);self.assertEqual((output/'sentinel').read_text(),'preserve')
                else:self.assertFalse(output.exists())

    def test_browser_probes_receive_only_standard_host_variables(self):
        with tempfile.TemporaryDirectory() as folder:
            browser=Path(folder)/'browser';browser.write_bytes(b'fixture');browser.chmod(0o700)
            result=subprocess.CompletedProcess(['file'],0,'Mach-O 64-bit executable x86_64\n','')
            with patch.dict(os.environ,{'AWS_SESSION_TOKEN':'private-cloud','GHCR_TOKEN':'private-registry','DYLD_INSERT_LIBRARIES':'private-hook'}), \
                 patch.object(MAC.REPRO,'run_isolated',return_value=result) as run:
                with self.assertRaises(RuntimeError):MAC.validate_browser(browser)
            environment=run.call_args.kwargs['env']
            self.assertLessEqual(set(environment),{'PATH','HOME','USER','LOGNAME','TMPDIR','LANG','LC_ALL'})
            self.assertNotIn('private-cloud',json.dumps(environment))

    def test_shared_repository_guard_still_runs_before_output_exists_and_its_failure_is_retained(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder).resolve();output=root/'.cache/mac-recovery/attempt-source';arguments=self.early_arguments(root,output)
            def reject_source(runner):
                self.assertFalse(output.exists())
                raise RuntimeError('Committed clean source required')
            with patch.object(MAC,'ROOT',root),patch.object(sys,'argv',arguments), \
                 patch.object(MAC,'validate_browser',return_value={'captureProbe':'passed'}), \
                 patch.object(MAC.REPRO.Reproduction,'prepare',autospec=True,side_effect=reject_source) as prepare, \
                 patch.object(MAC.MacRecovery,'execute') as execute:
                with self.assertRaises(SystemExit):MAC.main()
            prepare.assert_called_once();execute.assert_not_called()
            result=json.loads((output/'result.json').read_text())
            self.assertEqual(result['failedStage'],'repository-preparation');self.assertEqual(result['status'],'failed')
            self.assertIn('Committed clean source',result['error']);self.assertTrue(result['earlyPreflightFailure'])

    def test_symlinked_output_ancestor_is_rejected_without_creating_files_at_target(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder).resolve();(root/'.cache').mkdir();private=root/'private';private.mkdir()
            (root/'.cache/mac-recovery').symlink_to(private,target_is_directory=True)
            output=root/'.cache/mac-recovery/attempt-01';arguments=self.early_arguments(root,output)
            with patch.object(MAC,'ROOT',root),patch.object(sys,'argv',arguments), \
                 patch.object(MAC,'validate_browser') as browser:
                with self.assertRaises(SystemExit):MAC.main()
            browser.assert_not_called();self.assertEqual(list(private.iterdir()),[])

    def test_completed_browser_preflight_leaves_fresh_directory_creation_to_shared_prepare(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder).resolve();output=root/'.cache/mac-recovery/attempt-success';arguments=self.early_arguments(root,output)
            def shared_prepare(runner):
                self.assertFalse(output.exists());output.mkdir(parents=True);runner.output_created=True
            def execute(runner):runner.result['status']='passed'
            with patch.object(MAC,'ROOT',root),patch.object(sys,'argv',arguments), \
                 patch.object(MAC,'validate_browser',return_value={'captureProbe':'passed'}), \
                 patch.object(MAC.REPRO.Reproduction,'prepare',autospec=True,side_effect=shared_prepare) as prepare, \
                 patch.object(MAC.MacRecovery,'execute',autospec=True,side_effect=execute):
                MAC.main()
            prepare.assert_called_once();self.assertEqual(json.loads((output/'result.json').read_text())['status'],'passed')

    def fixture(self, folder, result=None):
        runner = object.__new__(MAC.MacRecovery)
        runner.output = folder / 'output'; runner.output.mkdir()
        runner.checkout = folder / 'checkout'; runner.checkout.mkdir()
        lock_path = runner.checkout / 'deploy/platform/monitoring/image-lock.json'
        lock_path.parent.mkdir(parents=True)
        lock_path.write_bytes((ROOT / 'deploy/platform/monitoring/image-lock.json').read_bytes())
        chrome = folder / 'native-headless-browser'; chrome.write_bytes(b'declared-browser'); chrome.chmod(0o700)
        runner.args = SimpleNamespace(chrome_binary=chrome,vm_cpus=4,vm_memory_gib=4)
        runner.secrets = []
        runner.temp_engine = 'temporary-engine'
        runner.result = {'status': 'failed', 'nativeAmd64GateClosed': False,
                         'hostedExecution': False}
        events = []
        runner.start_environment = Mock(side_effect=lambda **kw: events.append(('environment', kw)))
        runner.require_temp_owner = Mock(side_effect=lambda: events.append(('owner', None)))
        payload = complete_result() if result is None else result

        def command(args, *labels, **kwargs):
            events.append(('command', (args, labels, kwargs)))
            if 'scripts/run-mac-performance.py' in args:
                output = Path(args[args.index('--output') + 1]); output.mkdir(parents=True)
                (output / 'result.json').write_text(json.dumps(payload))
            return ''

        runner.command = Mock(side_effect=command)
        return runner, events

    def test_full_capacity_miss_can_pass_recovery_without_becoming_a_native_gate(self):
        with tempfile.TemporaryDirectory() as temp:
            runner, events = self.fixture(Path(temp))
            runner.execute()
            runner.start_environment.assert_called_once_with(memory_gib=4,cpu_count=4)
            self.assertEqual(events[0], ('environment', {'memory_gib': 4,'cpu_count':4}))
            self.assertEqual(runner.result['status'], 'passed')
            self.assertIs(runner.result['nativeAmd64GateClosed'], False)
            self.assertIs(runner.result['hostedExecution'], False)
            calls = [entry for kind, entry in events if kind == 'command']
            collector = [entry for entry in calls if 'scripts/run-mac-performance.py' in entry[0]]
            self.assertEqual(len(collector), 1)
            args, labels, kwargs = collector[0]
            self.assertEqual(args[0], 'python3')
            self.assertEqual(Path(args[args.index('--output') + 1]), runner.checkout / '.cache/mac-performance')
            self.assertEqual(json.loads((runner.output / 'performance/result.json').read_text()), complete_result())
            self.assertEqual(Path(args[args.index('--chrome-binary') + 1]), runner.args.chrome_binary.resolve())
            self.assertEqual(kwargs['cwd'], runner.checkout)
            self.assertEqual(kwargs.get('timeout', labels[-1] if labels else None), 3600)
            self.assertIs(kwargs.get('isolated'), True)

    def test_every_monitoring_pull_is_digest_pinned_and_preceded_by_owner_verification(self):
        with tempfile.TemporaryDirectory() as temp:
            runner, events = self.fixture(Path(temp))
            runner.execute()
            expected = {row['image'] for row in json.loads(
                (ROOT / 'deploy/platform/monitoring/image-lock.json').read_text())['images'].values()}
            pulls = []
            for index, (kind, entry) in enumerate(events):
                if kind != 'command' or entry[0][0] != 'docker':
                    continue
                args = entry[0]
                self.assertEqual(args[:-1], ['docker', 'exec', 'helmsman-control-plane', 'ctr',
                                           '-n', 'k8s.io', 'images', 'pull'])
                self.assertRegex(args[-1], r'@sha256:[a-f0-9]{64}$')
                self.assertEqual(events[index - 1][0], 'owner')
                pulls.append(args[-1])
            self.assertEqual(set(pulls), expected)
            self.assertEqual(len(pulls), len(expected))

    def test_failed_or_mislabelled_evidence_never_marks_the_replay_passed(self):
        mutations = [('status', 'failed'), ('nativeAmd64GateClosed', True),
                     ('nativeAmd64GateClosed', 0), ('hostedExecution', True),
                     ('hostedExecution', 0), ('finalBusinessSuiteInvocations', 0),
                     ('finalBusinessSuiteInvocations', 2), ('finalBusinessSuiteInvocations', True)]
        for key, value in mutations:
            with self.subTest(key=key, value=value), tempfile.TemporaryDirectory() as temp:
                result = complete_result(); result[key] = value
                runner, _ = self.fixture(Path(temp), result)
                with self.assertRaises(RuntimeError):
                    runner.execute()
                self.assertEqual(runner.result['status'], 'failed')
        for changed in [{'capacity': {'evidenceComplete': False}}, {'capacity': {}},
                        {'ingressRecovery': {'status': 'failed'}}, {'ingressRecovery': {}},
                        {'grafanaSqlite': {}}, {'grafanaSqlite': {'journalMode': 'delete', 'writeVersion': 1, 'readVersion': 1}},
                        {'grafanaSqlite': {'journalMode': 'wal', 'writeVersion': True, 'readVersion': 2}}]:
            with self.subTest(changed=changed), tempfile.TemporaryDirectory() as temp:
                result = dict(complete_result(), **changed)
                runner, _ = self.fixture(Path(temp), result)
                with self.assertRaises(RuntimeError):
                    runner.execute()
                self.assertEqual(runner.result['status'], 'failed')
        for key in ['status', 'nativeAmd64GateClosed', 'hostedExecution', 'finalBusinessSuiteInvocations', 'grafanaSqlite']:
            with self.subTest(missing=key), tempfile.TemporaryDirectory() as temp:
                result = complete_result(); del result[key]
                runner, _ = self.fixture(Path(temp), result)
                with self.assertRaises((RuntimeError, KeyError)):
                    runner.execute()
                self.assertEqual(runner.result['status'], 'failed')

    def test_setup_or_image_pull_failure_stops_before_the_collector(self):
        for failure in ['setup', 'pull']:
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temp:
                runner, _ = self.fixture(Path(temp))
                if failure == 'setup':
                    runner.start_environment.side_effect = RuntimeError('setup failed')
                else:
                    runner.command.side_effect = RuntimeError('image pull failed')
                with self.assertRaises(RuntimeError):
                    runner.execute()
                self.assertFalse(any('scripts/run-mac-performance.py' in call.args[0]
                                     for call in runner.command.call_args_list))
                self.assertEqual(runner.result['status'], 'failed')

    def test_collector_failure_preserves_safe_runtime_output_before_propagating(self):
        with tempfile.TemporaryDirectory() as temp:
            result = dict(complete_result(), status='failed')
            runner, _ = self.fixture(Path(temp), result)
            delegate = runner.command.side_effect

            def fail_collector(args, *labels, **kwargs):
                value = delegate(args, *labels, **kwargs)
                if 'scripts/run-mac-performance.py' in args:
                    output = Path(args[args.index('--output') + 1])
                    (output / 'diagnostic-traefik.txt').write_text('safe retained failure diagnostics\n')
                    raise RuntimeError('collector failed')
                return value

            runner.command.side_effect = fail_collector
            with self.assertRaisesRegex(RuntimeError, 'collector failed'):
                runner.execute()
            self.assertTrue((runner.checkout / '.cache/mac-performance/result.json').is_file())
            saved = runner.output / 'performance'
            self.assertEqual(json.loads((saved / 'result.json').read_text()), result)
            self.assertEqual((saved / 'diagnostic-traefik.txt').read_text(), 'safe retained failure diagnostics\n')
            self.assertEqual(runner.result['status'], 'failed')

    def test_interrupted_collector_preserves_evidence_before_propagating(self):
        for interruption in [InterruptedError, KeyboardInterrupt]:
            with self.subTest(interruption=interruption.__name__), tempfile.TemporaryDirectory() as temp:
                result = dict(complete_result(), status='failed')
                runner, _ = self.fixture(Path(temp), result)
                delegate = runner.command.side_effect

                def interrupt_collector(args, *labels, **kwargs):
                    value = delegate(args, *labels, **kwargs)
                    if 'scripts/run-mac-performance.py' in args:
                        output = Path(args[args.index('--output') + 1])
                        (output / 'diagnostic-traefik.txt').write_text('diagnostics before interruption\n')
                        raise interruption('controlled collector interruption')
                    return value

                runner.command.side_effect = interrupt_collector
                with self.assertRaises(interruption):
                    runner.execute()
                saved = runner.output / 'performance'
                self.assertEqual(json.loads((saved / 'result.json').read_text()), result)
                self.assertEqual((saved / 'diagnostic-traefik.txt').read_text(), 'diagnostics before interruption\n')
                self.assertEqual(runner.result['status'], 'failed')

    def test_missing_browser_is_rejected_before_inherited_preparation(self):
        runner = object.__new__(MAC.MacRecovery)
        runner.result = {}
        runner.args = SimpleNamespace(chrome_binary=Path('/nonexistent/helmsman-headless-browser'),vm_cpus=4,vm_memory_gib=4)
        with patch.object(MAC.REPRO.Reproduction, 'prepare') as prepare:
            with self.assertRaises(RuntimeError):
                runner.prepare()
        prepare.assert_not_called()

    def test_nonexecutable_browser_is_rejected_before_inherited_preparation(self):
        with tempfile.TemporaryDirectory() as temp:
            browser = Path(temp) / 'browser'; browser.write_bytes(b'not executable'); browser.chmod(0o600)
            runner = object.__new__(MAC.MacRecovery)
            runner.result = {}
            runner.args = SimpleNamespace(chrome_binary=browser,vm_cpus=4,vm_memory_gib=4)
            with patch.object(MAC.REPRO.Reproduction, 'prepare') as prepare:
                with self.assertRaises(RuntimeError):
                    runner.prepare()
            prepare.assert_not_called()

    def test_browser_probe_precedes_parent_preparation_and_rejects_invalid_browsers(self):
        with tempfile.TemporaryDirectory() as temp:
            runner, _ = self.fixture(Path(temp))
            events = []
            with patch.object(MAC, 'validate_browser', create=True,
                              side_effect=lambda binary, **kwargs: events.append(('browser', binary))) as probe, \
                    patch.object(MAC.REPRO.Reproduction, 'prepare', side_effect=lambda: events.append(('parent', None))):
                runner.prepare()
            self.assertEqual(events, [('browser', runner.args.chrome_binary), ('parent', None)])
            with patch.object(MAC, 'validate_browser', create=True, side_effect=RuntimeError('invalid native browser')), \
                    patch.object(MAC.REPRO.Reproduction, 'prepare') as prepare:
                with self.assertRaisesRegex(RuntimeError, 'invalid native browser'):
                    runner.prepare()
            prepare.assert_not_called()

    def test_hosted_markers_are_rejected_before_environment_sanitization(self):
        for marker in ['CI', 'GITHUB_ACTIONS', 'GITHUB_RUN_ID']:
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as temp:
                runner, _ = self.fixture(Path(temp))
                with patch.dict(os.environ, {marker: 'true'}, clear=True), \
                        patch.object(MAC, 'validate_browser', create=True), \
                        patch.object(MAC.REPRO.Reproduction, 'prepare') as prepare:
                    with self.assertRaises(RuntimeError):
                        runner.prepare()
                prepare.assert_not_called()

    def test_native_browser_probe_requires_a_real_bounded_local_screenshot(self):
        with tempfile.TemporaryDirectory() as temp:
            browser = Path(temp) / 'browser'; browser.write_bytes(b'declared-browser'); browser.chmod(0o700)
            screenshot_paths = []

            def launch(args, **kwargs):
                self.assertIs(kwargs['start_new_session'], True)
                process = Mock(returncode=0, pid=43210)
                communications = 0

                def communicate(timeout):
                    nonlocal communications
                    communications += 1
                    self.assertGreater(timeout, 0)
                    self.assertLessEqual(timeout, 25)
                    if communications > 1:
                        return '', ''
                    if args[0] == 'file':
                        return 'Mach-O 64-bit executable arm64\n', ''
                    if '--version' in args:
                        return 'Chrome Headless Shell 158.0.8127.88\n', ''
                    self.assertEqual(Path(args[0]), browser.resolve())
                    self.assertIn('--headless', args)
                    self.assertTrue(any(arg.startswith('data:') for arg in args))
                    target = next(arg.split('=', 1)[1] for arg in args if arg.startswith('--screenshot='))
                    path = Path(target); path.write_bytes(b'\x89PNG\r\n\x1a\n' + b'capture' * 4000)
                    screenshot_paths.append(path)
                    return '', ''

                process.communicate.side_effect = communicate
                return process

            with patch('subprocess.Popen', side_effect=launch) as popen, patch('os.killpg') as killpg:
                result = MAC.validate_browser(browser)
            self.assertEqual(result['captureProbe'], 'passed')
            self.assertEqual(result['architecture'], 'darwin-arm64')
            self.assertEqual(len(popen.call_args_list), 3)
            self.assertEqual(killpg.call_count, 6)
            self.assertEqual(len(screenshot_paths), 1)
            self.assertFalse(screenshot_paths[0].exists())

    def test_browser_probe_rejects_wrong_architecture_without_launching_it(self):
        with tempfile.TemporaryDirectory() as temp:
            browser = Path(temp) / 'browser'; browser.write_bytes(b'wrong-architecture'); browser.chmod(0o700)
            process = Mock(returncode=0, pid=43210)
            process.communicate.return_value = 'Mach-O 64-bit executable x86_64\n', ''
            with patch('subprocess.Popen', return_value=process) as popen, patch('os.killpg') as killpg:
                with self.assertRaises(RuntimeError):
                    MAC.validate_browser(browser)
            self.assertEqual(len(popen.call_args_list), 1)
            self.assertEqual(process.communicate.call_count, 3)
            self.assertEqual([call.args for call in killpg.call_args_list],
                             [(43210, MAC.signal.SIGTERM), (43210, MAC.signal.SIGKILL)])

    def test_browser_probe_rejects_missing_capture_timeout_and_interruption_after_group_cleanup(self):
        for failure in ['missing-capture', 'timeout', 'interruption']:
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temp:
                browser = Path(temp) / 'browser'; browser.write_bytes(b'native'); browser.chmod(0o700)

                processes = []

                def launch(args, **kwargs):
                    self.assertIs(kwargs['start_new_session'], True)
                    process = Mock(returncode=0, pid=43210 + len(processes))
                    processes.append(process)
                    if args[0] == 'file':
                        process.communicate.return_value = 'Mach-O 64-bit executable arm64\n', ''
                    elif '--version' in args:
                        process.communicate.return_value = 'Chrome Headless Shell 158.0.8127.88\n', ''
                    elif failure == 'timeout':
                        process.communicate.side_effect = [subprocess.TimeoutExpired(args, 25), ('', ''), ('', '')]
                    elif failure == 'interruption':
                        process.communicate.side_effect = [InterruptedError('controlled browser interruption'), ('', ''), ('', '')]
                    else:
                        process.communicate.return_value = '', ''
                    return process

                with patch('subprocess.Popen', side_effect=launch), patch('os.killpg') as killpg:
                    with self.assertRaises(InterruptedError if failure == 'interruption' else RuntimeError):
                        MAC.validate_browser(browser)
                    self.assertEqual(processes[-1].communicate.call_count, 3)
                    self.assertEqual([call.args for call in killpg.call_args_list],
                                     [(process.pid, sig) for process in processes
                                      for sig in [MAC.signal.SIGTERM, MAC.signal.SIGKILL]])

    def test_existing_cleanup_and_restoration_are_inherited_unchanged(self):
        self.assertIs(MAC.MacRecovery.finalize, MAC.REPRO.Reproduction.finalize)


if __name__ == '__main__':
    unittest.main()
