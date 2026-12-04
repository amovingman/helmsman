"""Mac-only replay context, immutable source images and strict recovery sequencing."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('mac_performance_test', ROOT / 'scripts/run-mac-performance.py')
MAC = importlib.util.module_from_spec(SPEC);SPEC.loader.exec_module(MAC)
RELEASE_SPEC = importlib.util.spec_from_file_location('mac_snapshot_fixture', ROOT / 'tests/release_verification_test.py')
RELEASE = importlib.util.module_from_spec(RELEASE_SPEC);RELEASE_SPEC.loader.exec_module(RELEASE)


class MacPerformanceTests(unittest.TestCase):
    def context(self):
        root = Path('/workspace/.cache/local-reproduction-abc123/checkout')
        env = {'HOME': '/home/test', 'DOCKER_HOST': 'unix:///home/test/.colima/helmsman-repro-test/docker.sock'}
        return root, env

    def test_only_isolated_native_mac_context_is_accepted(self):
        root, env = self.context()
        MAC.validate_context(env, 'Darwin', 'arm64', root)
        for change in [{'GITHUB_ACTIONS': 'true'}, {'CI': 'true'}, {'GHCR_TOKEN': 'private'},
                       {'DOCKER_HOST': 'tcp://remote:2375'}, {'DOCKER_HOST': 'unix:///home/test/.colima/helmsman/docker.sock'},
                       {'DOCKER_CONTEXT': 'colima-helmsman'}, {'HTTP_PROXY': 'http://proxy:8080'},
                       {'HTTPS_PROXY': 'http://proxy:8080'}, {'http_proxy': 'http://proxy:8080'}, {'K6_CLOUD_TOKEN': 'private'}]:
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                MAC.validate_context(dict(env, **change), 'Darwin', 'arm64', root)
        for system, arch in [('Linux', 'arm64'), ('Darwin', 'x86_64')]:
            with self.assertRaises(RuntimeError):MAC.validate_context(env, system, arch, root)
        with self.assertRaises(RuntimeError):MAC.validate_context(env, 'Darwin', 'arm64', ROOT)

    def image_state(self):
        return {'verificationGitSha': 'a' * 40, 'sourceFingerprint': 'b' * 64, 'imageArchitecture': 'arm64',
                'tag': 'gitops-arm64-' + 'b' * 12,
                'images': [{'service': n, 'reference': 'helmsman/' + n + ':gitops-arm64-' + 'b' * 12,
                            'architecture': 'arm64', 'configDigest': 'sha256:' + str(i) * 64}
                           for i, n in enumerate(MAC.RUNTIME.OBSERVE.SERVICES)]}

    def test_local_identity_mapping_remains_bound_to_exact_verified_source(self):
        state = self.image_state();images = MAC.local_images(state, 'a' * 40)
        self.assertEqual(set(images), set(MAC.RUNTIME.OBSERVE.SERVICES))
        for image in images.values():
            self.assertEqual(image['digest'], image['configDigest'])
            self.assertEqual(image['sourceGitSha'], 'a' * 40)
            self.assertEqual(image['platform'], 'linux/arm64')
        for mutation in [lambda s: s.update(verificationGitSha='c' * 40), lambda s: s.update(imageArchitecture='amd64'),
                         lambda s: s['images'].append(s['images'][0]), lambda s: s['images'].pop(),
                         lambda s: s['images'][0].update(reference='ghcr.io/unrelated/image:latest'),
                         lambda s: s['images'][0].update(configDigest='not-a-digest')]:
            candidate = copy.deepcopy(state);mutation(candidate)
            with self.subTest(mutation=mutation), self.assertRaises(RuntimeError):MAC.local_images(candidate, 'a' * 40)

    def inspection(self, image, alias=None):
        return {'status': {'id': image['configDigest'], 'repoTags': ['docker.io/' + image['reference']],
                           'repoDigests': [alias or 'docker.io/library/import-2026-11-30@sha256:' + 'f' * 64]},
                'info': {'imageSpec': {'architecture': 'arm64', 'os': 'linux',
                         'config': {'Labels': {'io.helmsman.gitops.inputs': image['sourceFingerprint']}}}}}

    def local_snapshot(self):
        fixture = RELEASE.ReleaseVerificationTests();fixture.setUp()
        ctx = object.__new__(MAC.MacRuntime)
        ctx.images = MAC.local_images(self.image_state(), fixture.revision)
        ctx.revision = fixture.revision
        ctx.runtime_image_aliases = {name: MAC.attest_local_image(image, self.inspection(image)) for name, image in ctx.images.items()}
        for app in fixture.apps:app['spec']['source']['repoURL'] = MAC.OBSERVE.CLUSTER_REPO
        for deployment, pod in zip(fixture.deployments, fixture.pods):
            name = deployment['metadata']['name'];image = ctx.images[name]
            deployment['spec']['template']['spec']['containers'][0]['image'] = image['reference']
            pod['spec']['containers'][0]['image'] = image['reference']
            pod['status']['containerStatuses'][0]['imageID'] = ctx.runtime_image_aliases[name]['repoDigests'][0]
        return ctx, (fixture.apps, fixture.deployments, fixture.pods)

    def test_attested_import_alias_passes_without_rewriting_raw_or_returned_identity(self):
        ctx, state = self.local_snapshot();before = copy.deepcopy(state)
        identities = ctx.validate_snapshot(state)
        self.assertEqual(state, before)
        self.assertEqual(len(identities), 6)
        for identity in identities:
            self.assertEqual(identity['pods'][0]['imageID'], ctx.runtime_image_aliases[identity['service']]['repoDigests'][0])
            self.assertEqual(identity['configDigest'], ctx.images[identity['service']]['configDigest'])

    def test_alias_requires_exact_config_source_tag_and_immutable_canonical_digest(self):
        image = MAC.local_images(self.image_state(), 'a' * 40)['auth']
        proof = MAC.attest_local_image(image, self.inspection(image))
        self.assertEqual(proof['configDigest'], image['configDigest'])
        self.assertNotEqual(proof['repoDigests'][0].split('@')[1], proof['configDigest'])
        for change in [lambda p: p['status'].update(id='sha256:' + 'e' * 64),
                       lambda p: p['status'].update(repoTags=['docker.io/helmsman/auth:other']),
                       lambda p: p['status'].update(repoTags='prefix-' + 'docker.io/' + image['reference']),
                       lambda p: p['status'].update(repoDigests=['docker.io/library/import:latest']),
                       lambda p: p['status'].update(repoDigests=['docker.io/library/import@sha256:short']),
                       lambda p: p['status'].update(repoDigests=['import/name@sha256:' + 'f' * 64]),
                       lambda p: p['info']['imageSpec'].update(architecture='amd64'),
                       lambda p: p['info']['imageSpec'].pop('architecture'),
                       lambda p: p['info']['imageSpec']['config']['Labels'].update({'io.helmsman.gitops.inputs': 'e' * 64})]:
            candidate = self.inspection(image);change(candidate)
            with self.subTest(change=change), self.assertRaises(RuntimeError):MAC.attest_local_image(image, candidate)

    def test_unattested_runtime_alias_or_digest_suffix_cannot_pass(self):
        for invalid in ['docker.io/library/unattested@sha256:' + 'f' * 64,
                        'arbitrary-prefix-sha256:' + '0' * 64, 'sha256:' + 'e' * 64]:
            ctx, state = self.local_snapshot();state[2][0]['status']['containerStatuses'][0]['imageID'] = invalid
            with self.subTest(invalid=invalid), self.assertRaises(RuntimeError):ctx.validate_snapshot(state)

    def test_bound_config_ids_and_standard_runtime_prefixes_remain_supported(self):
        for prefix in ['', 'containerd://', 'docker://', 'docker-pullable://']:
            ctx, state = self.local_snapshot()
            for pod in state[2]:
                name = pod['metadata']['labels']['app.kubernetes.io/name']
                pod['status']['containerStatuses'][0]['imageID'] = prefix + ctx.images[name]['configDigest']
            self.assertEqual(len(ctx.validate_snapshot(state)), 6)

    def test_attested_alias_does_not_bypass_shared_git_rollout_or_pod_checks(self):
        for change in [lambda s: s[0][-1]['status']['sync'].update(revision='e' * 40),
                       lambda s: s[1][0]['status'].update(readyReplicas=0),
                       lambda s: s[2][0]['status']['conditions'][0].update(status='False'),
                       lambda s: s[2][0]['spec']['containers'][0].update(image='unrelated:tag')]:
            ctx, state = self.local_snapshot();change(state)
            with self.subTest(change=change), self.assertRaises(RuntimeError):ctx.validate_snapshot(state)

    def test_node_attestation_is_owned_and_exports_only_the_bound_projection(self):
        ctx = object.__new__(MAC.MacRuntime);ctx.owner = {'runId': 'owned', 'engineId': 'engine', 'nodeId': 'node'}
        ctx.images = MAC.local_images(self.image_state(), 'a' * 40);ctx.write = Mock()
        def run(command, *args, **kwargs):
            name = command[-1].split('/')[1].split(':')[0]
            proof = self.inspection(ctx.images[name]);proof['private'] = 'sentinel-private'
            return json.dumps(proof)
        ctx.run = Mock(side_effect=run)
        with patch.object(MAC.BOOT.LOCAL, 'owned_cluster', return_value=ctx.owner):ctx.attest_images()
        self.assertEqual(set(ctx.runtime_image_aliases), set(ctx.images))
        self.assertNotIn('sentinel-private', json.dumps(ctx.write.call_args.args))
        self.assertTrue(all(call.kwargs.get('private') is True for call in ctx.run.call_args_list))
        ctx.run.reset_mock()
        with patch.object(MAC.BOOT.LOCAL, 'owned_cluster', return_value=dict(ctx.owner, nodeId='unrelated')):
            with self.assertRaises(RuntimeError):ctx.attest_images()
        ctx.run.assert_not_called()

    def journal_context(self, folder, header='2 2', config_matches=True):
        ctx = object.__new__(MAC.MacRuntime)
        ctx.owner = {'runId': 'owned', 'engineId': 'engine', 'nodeId': 'node'}
        ctx.repo = Path(folder);path = ctx.repo / 'deploy/platform/monitoring/grafana.ini'
        path.parent.mkdir(parents=True);path.write_text('[database]\nwal = true\n')
        ctx.revision = 'a' * 40;ctx.meta = {};ctx.write = Mock();ctx.runner = Mock()
        ctx.runner.get.return_value = {'metadata': {'labels': {'helmsman.dev/local-owner': 'owned'}}}
        digest = MAC.sha256(path) if config_matches else 'f' * 64
        ctx.run = Mock(side_effect=[digest + '  /etc/grafana/config/grafana.ini', header])
        return ctx

    def test_effective_wal_requires_owned_namespace_matching_config_and_metadata(self):
        with tempfile.TemporaryDirectory() as folder:
            ctx = self.journal_context(folder)
            with patch.object(MAC.BOOT.LOCAL, 'owned_cluster', return_value=ctx.owner):
                ctx.verify_grafana_sqlite()
            proof = ctx.meta['grafanaSqlite']
            self.assertEqual(proof['journalMode'], 'wal')
            self.assertEqual(proof['readVersion'], 2);self.assertEqual(proof['writeVersion'], 2)
            self.assertEqual(proof['profileGitSha'], ctx.revision)
            command = ctx.run.call_args_list[-1].args[0]
            self.assertEqual(command[-6:], ['od', '-An', '-tu1', '-j18', '-N2', '/var/lib/grafana/grafana.db'])
            self.assertIn('od', command)
            self.assertNotIn('SELECT', str(ctx.run.call_args_list))
            ctx.write.assert_called_once()

    def test_wrong_or_malformed_journal_metadata_cannot_pass(self):
        for header in ['1 1', '2 1', '2 2 2', 'wal', '']:
            with self.subTest(header=header), tempfile.TemporaryDirectory() as folder:
                ctx = self.journal_context(folder, header)
                with patch.object(MAC.BOOT.LOCAL, 'owned_cluster', return_value=ctx.owner):
                    with self.assertRaises(RuntimeError):ctx.verify_grafana_sqlite()
                ctx.write.assert_not_called();self.assertNotIn('grafanaSqlite', ctx.meta)

    def test_journal_verification_refuses_wrong_owner_and_config(self):
        with tempfile.TemporaryDirectory() as folder:
            ctx = self.journal_context(folder)
            with patch.object(MAC.BOOT.LOCAL, 'owned_cluster', return_value=dict(ctx.owner, nodeId='other')):
                with self.assertRaises(RuntimeError):ctx.verify_grafana_sqlite()
            ctx.run.assert_not_called();ctx.runner.get.assert_not_called()
        with tempfile.TemporaryDirectory() as folder:
            ctx = self.journal_context(folder)
            ctx.runner.get.return_value = {'metadata': {'labels': {'helmsman.dev/local-owner': 'other'}}}
            with patch.object(MAC.BOOT.LOCAL, 'owned_cluster', return_value=ctx.owner):
                with self.assertRaises(RuntimeError):ctx.verify_grafana_sqlite()
            ctx.run.assert_not_called()
        with tempfile.TemporaryDirectory() as folder:
            ctx = self.journal_context(folder, config_matches=False)
            with patch.object(MAC.BOOT.LOCAL, 'owned_cluster', return_value=ctx.owner):
                with self.assertRaises(RuntimeError):ctx.verify_grafana_sqlite()
            self.assertEqual(ctx.run.call_count, 1);ctx.write.assert_not_called()

    def test_capacity_then_ingress_then_one_strict_suite_without_native_claim(self):
        with tempfile.TemporaryDirectory() as folder:
            ctx = Mock();ctx.output = Path(folder);ctx.meta = {'status': 'failed'}
            ctx.checkout = 'a' * 40;ctx.revision = 'b' * 40
            events = []
            ctx.open.side_effect = lambda: events.append('open')
            ctx.verify_grafana_sqlite.side_effect = lambda: events.append('journal-mode')
            ctx.wait_apps.side_effect = lambda label, **kw: events.append(label)
            def command(args, label, *rest):
                events.append(label)
                return ctx.checkout if label == 'final-source-sha' else ''
            ctx.run.side_effect = command
            with patch.object(MAC.MON, 'verify_monitoring', side_effect=lambda c: events.append('monitoring')), \
                 patch.object(MAC.PERF, 'capacity', side_effect=lambda c: events.append('capacity') or {'screenshotCapturedDuringSteady': True, 'targetMet': False}), \
                 patch.object(MAC.PERF.INGRESS, 'wait_for_ingress', side_effect=lambda c: events.append('ingress') or {'status': 'passed'}):
                MAC.run_replay(ctx)
            self.assertLess(events.index('monitoring'), events.index('journal-mode'))
            self.assertLess(events.index('journal-mode'), events.index('capacity'))
            self.assertLess(events.index('capacity'), events.index('recovered-apps'))
            self.assertLess(events.index('recovered-apps'), events.index('ingress'))
            self.assertLess(events.index('ingress'), events.index('recovered-after-ingress'))
            self.assertLess(events.index('recovered-after-ingress'), events.index('recovered-business'))
            self.assertEqual(events.count('recovered-business'), 1)
            self.assertEqual(ctx.meta['status'], 'passed');self.assertFalse(ctx.meta['nativeAmd64GateClosed'])
            self.assertFalse(ctx.meta['capacity']['targetMet'])
            ctx.finish.assert_called_once_with(None)

    def test_recovery_failure_does_not_retry_or_invoke_strict_suite(self):
        with tempfile.TemporaryDirectory() as folder:
            ctx = Mock();ctx.output = Path(folder);ctx.meta = {'status': 'failed'}
            failure = RuntimeError('bounded ingress failed')
            with patch.object(MAC.MON, 'verify_monitoring'), \
                 patch.object(MAC.PERF, 'capacity', return_value={'screenshotCapturedDuringSteady': True}), \
                 patch.object(MAC.PERF.INGRESS, 'wait_for_ingress', side_effect=failure):
                with self.assertRaises(RuntimeError):MAC.run_replay(ctx)
            self.assertFalse(ctx.run.called)
            ctx.finish.assert_called_once_with(failure)
            self.assertFalse(ctx.meta['nativeAmd64GateClosed'])

    def test_strict_suite_failure_is_preserved_without_retry(self):
        with tempfile.TemporaryDirectory() as folder:
            ctx = Mock();ctx.output = Path(folder);ctx.meta = {'status': 'failed'}
            failure = RuntimeError('strict business failure');ctx.run.side_effect = failure
            with patch.object(MAC.MON, 'verify_monitoring'), \
                 patch.object(MAC.PERF, 'capacity', return_value={'screenshotCapturedDuringSteady': True}), \
                 patch.object(MAC.PERF.INGRESS, 'wait_for_ingress', return_value={'status': 'passed'}):
                with self.assertRaises(RuntimeError):MAC.run_replay(ctx)
            self.assertEqual(ctx.meta['finalBusinessSuiteInvocations'], 1)
            self.assertEqual(ctx.run.call_count, 1);ctx.finish.assert_called_once_with(failure)
            self.assertEqual(ctx.meta['status'], 'failed')

    def test_unisolated_core_cannot_touch_docker_or_cluster(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, clear=True):
            ctx = MAC.MacRuntime(Path(folder), Path(folder) / 'chrome');ctx.run = Mock()
            with patch.object(MAC.platform, 'system', return_value='Darwin'), \
                 patch.object(MAC.platform, 'machine', return_value='arm64'):
                with self.assertRaises(RuntimeError):ctx.open()
            ctx.run.assert_not_called()

    def test_failed_capacity_evidence_retains_mac_placement(self):
        with tempfile.TemporaryDirectory() as folder:
            ctx = Mock();ctx.output = Path(folder);ctx.meta = {'status': 'failed'}
            capacity = ctx.output / 'capacity';capacity.mkdir()
            (capacity / 'analysis.json').write_text(json.dumps({'evidenceComplete': True, 'targetMet': False,
                                                             'executionEnvironment': 'same native host'}))
            capture = ctx.output / 'capacity-live-capture.json'
            capture.write_text(json.dumps({'placement': 'Chrome shares the native runner with kind and k6'}))
            with patch.object(MAC.MON, 'verify_monitoring'), patch.object(MAC.PERF, 'capacity', side_effect=RuntimeError('capture failed')):
                with self.assertRaises(RuntimeError):MAC.run_replay(ctx)
            saved = json.loads((capacity / 'analysis.json').read_text())
            self.assertIn('Colima', saved['executionEnvironment']);self.assertFalse(saved['targetMet'])
            self.assertEqual(json.loads(capture.read_text())['placement'], MAC.PLACEMENT)

    def test_browser_shim_quotes_spaces_and_metacharacters(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, clear=False):
            root = Path(folder);binary = root / "Browser 'with spaces'";binary.write_text('#!/bin/sh\nexit 0\n');binary.chmod(0o700)
            ctx = MAC.MacRuntime(root, binary)
            with patch.object(MAC, 'ROOT', root), patch.object(ctx, 'run', return_value='Mach-O 64-bit executable arm64'):
                ctx.prepare_browser()
            shim = root / '.tools/mac-browser/google-chrome'
            import subprocess
            result = subprocess.run([str(shim), '--version'], capture_output=True)
            self.assertEqual(result.returncode, 0)


if __name__ == '__main__':unittest.main()
