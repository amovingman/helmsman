"""Isolation and cleanup guards; all environment commands are mocked."""
import hashlib
import copy
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('local_reproduction', ROOT / 'scripts/check-local-reproduction.py')
REPRO = importlib.util.module_from_spec(SPEC);SPEC.loader.exec_module(REPRO)


def cache(folder):
    entries=[]
    for filename, kind, content in [('public-docker-images.tar','docker',{'manifest.json':[{'RepoTags':['golang:public-prerequisite']}]}),
                                    ('public-node-images.tar','node-platform',{'index.json':{'manifests':[{'annotations':{'io.containerd.image.name':'registry.k8s.io/metrics-server/metrics-server:test'}}]}})]:
        path=folder/filename
        with tarfile.open(path,'w') as archive:
            for name, value in content.items():
                data=json.dumps(value).encode();info=tarfile.TarInfo(name);info.size=len(data);archive.addfile(info,io.BytesIO(data))
        entries.append({'file':filename,'kind':kind,'sha256':REPRO.digest(path)})
    (folder/'manifest.json').write_text(json.dumps({'files':entries,'platform':'linux/arm64',
        'dockerReferences':['golang:public-prerequisite@sha256:'+'a'*64],
        'nodePlatformReferences':['registry.k8s.io/metrics-server/metrics-server@sha256:'+'b'*64]}))
    return entries


class ReproductionTests(unittest.TestCase):
    def cpu_environment(self, folder, actual, memory_actual=str(3*(1<<30))):
        runner=object.__new__(REPRO.Reproduction)
        runner.args=SimpleNamespace(profile='helmsman-repro-cpus',retained_profile='helmsman')
        runner.home=folder;runner.output=folder;runner.initial_running=False;runner.temp_attempted=False
        runner.retained_owner={'engineId':'retained-engine'};runner.profiles=Mock(return_value=[]);runner.result={}
        def command(args,label=None,*rest,**kwargs):
            if label=='temporary-engine':return 'new-engine'
            if label=='temporary-architecture':return 'arm64'
            if label=='temporary-cpus':return actual
            if label=='temporary-memory':return memory_actual
            if label=='public-docker-import':raise RuntimeError('reached imports after CPU verification')
            return ''
        runner.command=Mock(side_effect=command)
        return runner

    def test_default_and_six_cpu_profiles_verify_actual_count_before_image_or_kind_mutations(self):
        for requested in [4,6]:
            with self.subTest(requested=requested),tempfile.TemporaryDirectory() as folder:
                runner=self.cpu_environment(Path(folder),str(requested),str((3 if requested==4 else 4)*(1<<30)))
                runner.cache={'docker':{'path':'declared-public.tar'}}
                with self.assertRaisesRegex(RuntimeError,'reached imports'):
                    if requested==4:runner.start_environment()
                    else:runner.start_environment(memory_gib=4,cpu_count=requested)
                calls=runner.command.call_args_list;start=calls[0].args[0]
                self.assertEqual(start[start.index('--cpu')+1],str(requested))
                self.assertEqual(start[start.index('--memory')+1],'3' if requested==4 else '4')
                self.assertEqual(start[start.index('--disk')+1],'20');self.assertEqual(start[start.index('--root-disk')+1],'20')
                self.assertEqual(start[start.index('--mount')+1],'none');self.assertIn('--activate=false',start)
                labels=[call.args[1] for call in calls]
                self.assertLess(labels.index('temporary-cpus'),labels.index('public-docker-import'))
                cpu_call=next(call for call in calls if call.args[1]=='temporary-cpus')
                self.assertEqual(cpu_call.args[0],['docker','info','--format','{{.NCPU}}'])
                self.assertEqual(cpu_call.args[2],30);self.assertEqual(runner.result['actualVMCPUs'],requested)

    def test_memory_bounds_are_attested_after_cpu_and_before_imports(self):
        for requested in [3,4]:
            size=requested*(1<<30);minimum=(size*9+9)//10
            for actual in [minimum,size*94//100,size]:
                with self.subTest(requested=requested,actual=actual),tempfile.TemporaryDirectory() as folder:
                    runner=self.cpu_environment(Path(folder),'4',str(actual));runner.cache={'docker':{'path':'public.tar'}}
                    with self.assertRaisesRegex(RuntimeError,'reached imports'):
                        if requested==3:runner.start_environment()
                        else:runner.start_environment(memory_gib=requested)
                    calls=runner.command.call_args_list;labels=[call.args[1] for call in calls]
                    self.assertLess(labels.index('temporary-cpus'),labels.index('temporary-memory'))
                    self.assertLess(labels.index('temporary-memory'),labels.index('public-docker-import'))
                    memory_call=next(call for call in calls if call.args[1]=='temporary-memory')
                    self.assertEqual(memory_call.args[0],['docker','info','--format','{{.MemTotal}}'])
                    self.assertEqual(memory_call.args[2],30)
                    self.assertEqual(runner.result['requestedVMMemoryGiB'],requested)
                    self.assertEqual(runner.result['actualVMMemoryBytes'],actual)

    def test_wrong_or_malformed_vm_memory_blocks_imports_and_kind_creation(self):
        for requested in [3,4]:
            size=requested*(1<<30);minimum=(size*9+9)//10
            other=(4 if requested==3 else 3)*(1<<30)*94//100
            for actual in [str(minimum-1),str(size+1),str(other),'0','-1','3.0','3e9','',True,None,'３２２１２２５４７２']:
                with self.subTest(requested=requested,actual=actual),tempfile.TemporaryDirectory() as folder:
                    runner=self.cpu_environment(Path(folder),'4',actual)
                    with self.assertRaisesRegex(REPRO.ReproductionError,'memory'):
                        runner.start_environment(memory_gib=requested)
                    labels=[call.args[1] for call in runner.command.call_args_list]
                    self.assertNotIn('public-docker-import',labels);self.assertNotIn('owned-kind-create',labels)
                    self.assertNotIn('actualVMMemoryBytes',runner.result)

    def test_invalid_memory_is_rejected_before_inventory_or_retained_vm_mutations(self):
        for value in [True,False,3.0,4.0,'3',None,2,5]:
            with self.subTest(value=value),tempfile.TemporaryDirectory() as folder:
                runner=self.cpu_environment(Path(folder),'4');runner.initial_running=True;runner.retained_snapshot=Mock()
                with self.assertRaises(REPRO.ReproductionError):runner.start_environment(memory_gib=value)
                runner.profiles.assert_not_called();runner.command.assert_not_called();runner.retained_snapshot.assert_not_called()
                self.assertFalse(runner.temp_attempted)

    def test_wrong_or_unreadable_engine_cpu_count_blocks_imports_and_kind_creation(self):
        for actual in ['4','8','6.0','true','',True]:
            with self.subTest(actual=actual),tempfile.TemporaryDirectory() as folder:
                runner=self.cpu_environment(Path(folder),actual)
                with self.assertRaisesRegex(REPRO.ReproductionError,'CPU count'):
                    runner.start_environment(memory_gib=4,cpu_count=6)
                labels=[call.args[1] for call in runner.command.call_args_list]
                self.assertNotIn('public-docker-import',labels);self.assertNotIn('owned-kind-create',labels)
                self.assertNotIn('actualVMCPUs',runner.result)

    def test_invalid_cpu_count_is_rejected_before_inventory_or_retained_vm_mutations(self):
        for value in [True,False,4.0,'6',None,2,5,8]:
            with self.subTest(value=value),tempfile.TemporaryDirectory() as folder:
                runner=self.cpu_environment(Path(folder),'6');runner.initial_running=True
                runner.retained_snapshot=Mock()
                with self.assertRaises(REPRO.ReproductionError):runner.start_environment(memory_gib=4,cpu_count=value)
                runner.profiles.assert_not_called();runner.command.assert_not_called();runner.retained_snapshot.assert_not_called()
                self.assertFalse(runner.temp_attempted)

    def test_profile_cannot_select_a_retained_or_unrelated_environment(self):
        REPRO.validate_profile('helmsman-repro-20261127','helmsman')
        for name in ['helmsman','ledgerly','default','../helmsman-repro-test','helmsman-repro-','helmsman-repro-test/other']:
            with self.subTest(name=name), self.assertRaises(REPRO.ReproductionError):REPRO.validate_profile(name,'helmsman')
        with self.assertRaises(REPRO.ReproductionError):REPRO.validate_profile('helmsman-repro-test','helmsman-repro-test')

    def test_child_environment_drops_credentials_and_selectors_and_pins_clone_paths(self):
        source={'PATH':'/usr/bin:/tools','HOME':'/Users/example','USER':'example','GITHUB_TOKEN':'private',
                'AWS_PROFILE':'paid','DEMO_PASSWORD':'old','AUTH_SIGNING_KEY':'old-key','HTTP_PROXY':'external',
                'DOCKER_CONTEXT':'ledgerly','DOCKER_HOST':'tcp://remote','BUILDX_BUILDER':'shared',
                'GOCACHE':'/old-cache','GOPATH':'/old-gopath','GIT_SSH_COMMAND':'private','GIT_CONFIG_COUNT':'9'}
        result=REPRO.clean_environment(source,Path('/fresh/checkout'),'helmsman-repro-test',Path('/declared/go/bin'))
        self.assertEqual(result['DOCKER_HOST'],'unix:///Users/example/.colima/helmsman-repro-test/docker.sock')
        for key, value in [('DOCKER_CONFIG','.tools/docker-config'),('BUILDX_CONFIG','.tools/buildx'),
                           ('GOCACHE','.cache/go-build'),('GOPATH','.cache/gopath'),('KUBECONFIG','.cache/helmsman-kubeconfig')]:
            self.assertEqual(result[key],str(Path('/fresh/checkout')/value))
        self.assertFalse({'GITHUB_TOKEN','AWS_PROFILE','DEMO_PASSWORD','AUTH_SIGNING_KEY','HTTP_PROXY','DOCKER_CONTEXT','BUILDX_BUILDER','GIT_SSH_COMMAND'}&set(result))
        self.assertEqual(result['GIT_CONFIG_GLOBAL'],os.devnull)
        self.assertEqual(result['GIT_CONFIG_NOSYSTEM'],'1')
        self.assertEqual(result['GIT_CONFIG_VALUE_0'],os.devnull)
        self.assertEqual(result['GIT_CONFIG_VALUE_1'],'')
        self.assertEqual(result['GOTOOLCHAIN'],'local')

    def test_exact_public_archive_manifest_and_hashes_are_required(self):
        with tempfile.TemporaryDirectory() as temp:
            folder=Path(temp);entries=cache(folder)
            self.assertEqual(set(REPRO.verify_cache(folder)),{'docker','node-platform'})
            (folder/entries[0]['file']).write_bytes(b'changed')
            with self.assertRaises(REPRO.ReproductionError):REPRO.verify_cache(folder)
        for mutation in ['extra','traversal','duplicate','symlink']:
            with self.subTest(mutation=mutation),tempfile.TemporaryDirectory() as temp:
                folder=Path(temp);entries=cache(folder)
                if mutation=='extra':(folder/'other.tar').write_bytes(b'private')
                if mutation=='traversal':entries[0]['file']='../elsewhere.tar'
                if mutation=='duplicate':entries[1]['kind']='docker'
                if mutation=='symlink':
                    path=folder/entries[0]['file'];data=path.read_bytes();path.unlink();(folder/'target').write_bytes(data);path.symlink_to(folder/'target')
                (folder/'manifest.json').write_text(json.dumps({'files':entries}))
                with self.assertRaises(REPRO.ReproductionError):REPRO.verify_cache(folder)

    def test_application_images_are_not_accepted_as_dependency_cache(self):
        with tempfile.TemporaryDirectory() as temp:
            folder=Path(temp);entries=cache(folder);path=folder/entries[0]['file']
            with tarfile.open(path,'w') as archive:
                data=json.dumps([{'RepoTags':['helmsman/gateway:old-app']}]).encode();info=tarfile.TarInfo('manifest.json');info.size=len(data);archive.addfile(info,io.BytesIO(data))
            entries[0]['sha256']=REPRO.digest(path);(folder/'manifest.json').write_text(json.dumps({'files':entries}))
            with self.assertRaises(REPRO.ReproductionError):REPRO.verify_cache(folder)

    def test_platform_archives_are_checked_before_copy_and_no_state_is_copied(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);source=root/'source';checkout=root/'checkout';source.mkdir();checkout.mkdir()
            downloads=source/'.tools/platform/downloads';downloads.mkdir(parents=True)
            lock={'platforms':{'darwin-arm64':{}}}
            for name in ['helm','kubectl','kind','k6']:
                data=name.encode();(downloads/name).write_bytes(data);lock['platforms']['darwin-arm64'][name]={'archive':name,'sha256':hashlib.sha256(data).hexdigest()}
            (source/'containers').mkdir();(source/'containers/platform-tools.json').write_text(json.dumps(lock))
            (source/'.cache').mkdir();(source/'.cache/credentials.json').write_text('never-copy')
            plugin=root/'docker-buildx';plugin.write_bytes(b'declared-tool');plugin.chmod(0o700)
            result=REPRO.copy_dependencies(source,checkout,plugin)
            self.assertEqual(len(result['platformArchives']),4)
            self.assertEqual(json.loads((checkout/'.tools/docker-config/config.json').read_text()),{'auths':{}})
            self.assertFalse((checkout/'.cache').exists())
            (downloads/'kind').write_bytes(b'bad')
            with self.assertRaises(REPRO.ReproductionError):REPRO.copy_dependencies(source,root/'other',plugin)

    def test_clone_is_independent_and_excludes_ignored_state(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);source=root/'source';source.mkdir()
            environment=dict(os.environ,GIT_CONFIG_GLOBAL=os.devnull,GIT_CONFIG_NOSYSTEM='1')
            def git(*args):return subprocess.check_output(['git','-C',str(source),*args],env=environment,text=True).strip()
            git('init','--initial-branch=main');git('config','user.name','Local test');git('config','user.email','local@example.invalid')
            (source/'.gitignore').write_text('.cache/\n.tools/\n');(source/'tracked').write_text('committed')
            git('add','.');git('-c','commit.gpgsign=false','commit','-m','local fixture');revision=git('rev-parse','HEAD')
            (source/'.cache').mkdir();(source/'.cache/private').write_text('not copied')
            clone=root/'clone';REPRO.independent_clone(source,clone,revision,environment)
            self.assertFalse((clone/'.cache').exists());self.assertFalse((clone/'.tools').exists())
            self.assertFalse((clone/'.git/objects/info/alternates').exists())
            self.assertEqual(subprocess.check_output(['git','-C',str(clone),'remote'],env=environment,text=True),'')
            self.assertEqual(subprocess.check_output(['git','-C',str(clone),'rev-parse','HEAD'],env=environment,text=True).strip(),revision)

    def test_cleanup_failure_stops_only_temporary_profile_and_always_restores(self):
        for failed in [None,'fixture','kind','vm']:
            runner=REPRO.Reproduction.__new__(REPRO.Reproduction);runner.result={'status':'passed'};events=[]
            runner.temp_attempted=True;runner.temp_deleted=False;runner.retained_stopped=True
            def action(name):
                events.append(name)
                if name==failed:raise RuntimeError('controlled failure')
                if name=='vm':runner.temp_deleted=True
            runner.cleanup_fixture=lambda:action('fixture');runner.cleanup_cluster=lambda:action('kind')
            runner.cleanup_vm=lambda:action('vm');runner.stop_temporary=lambda:action('stop-temporary')
            runner.restore_retained=lambda:action('restore')
            runner.finalize()
            self.assertEqual(events[-1],'restore')
            if failed:
                self.assertEqual(runner.result['status'],'failed');self.assertIn('stop-temporary',events)
            if failed=='fixture':self.assertNotIn('kind',events);self.assertNotIn('vm',events)
            if failed=='kind':self.assertNotIn('vm',events)

    def test_profile_absence_guard_checks_inventory_and_filesystem(self):
        with tempfile.TemporaryDirectory() as temp:
            home=Path(temp)
            REPRO.require_absent_profile('helmsman-repro-test',[],home)
            with self.assertRaises(REPRO.ReproductionError):REPRO.require_absent_profile('helmsman-repro-test',[{'name':'helmsman-repro-test','status':'Stopped'}],home)
            (home/'.colima/helmsman-repro-test').mkdir(parents=True)
            with self.assertRaises(REPRO.ReproductionError):REPRO.require_absent_profile('helmsman-repro-test',[],home)

    def test_existing_evidence_is_never_overwritten_on_preflight_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            folder=Path(temp);(folder/'result.json').write_text('original failed evidence')
            argv=['repro','--output',str(folder),'--profile','helmsman-repro-test','--cache-dir',str(folder),
                  '--go-bin',str(folder),'--buildx-plugin',str(folder/'plugin')]
            with patch.object(REPRO.sys,'argv',argv),patch.object(REPRO.platform,'system',return_value='Darwin'), \
                 patch.object(REPRO.platform,'machine',return_value='arm64'),patch.object(REPRO.subprocess,'run') as command:
                with self.assertRaises(SystemExit):REPRO.main()
                command.assert_not_called()
            self.assertEqual((folder/'result.json').read_text(),'original failed evidence')
            self.assertFalse((folder/'commands.json').exists())

    def test_new_vm_command_is_isolated_and_restore_has_no_size_or_mount_overrides(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);runner=REPRO.Reproduction.__new__(REPRO.Reproduction)
            runner.result={}
            runner.args=SimpleNamespace(profile='helmsman-repro-test',retained_profile='helmsman')
            runner.home=root;runner.initial_running=False;runner.temp_attempted=False;runner.output=root
            runner.retained_owner={'engineId':'retained-engine'};runner.profiles=lambda:[]
            runner.command=Mock(side_effect=['new-engine','new-engine','wrong-architecture'])
            with self.assertRaises(REPRO.ReproductionError):runner.execute()
            start=runner.command.call_args_list[0].args[0]
            self.assertEqual(start[:4],['colima','start','--profile','helmsman-repro-test'])
            for option,value in [('--cpu','4'),('--memory','3'),('--disk','20'),('--root-disk','20'),('--mount','none'),
                                 ('--runtime','docker'),('--vm-type','vz'),('--arch','aarch64')]:
                self.assertEqual(start[start.index(option)+1],value)
            self.assertIn('--activate=false',start);self.assertIn('--ssh-config=false',start)
            self.assertIn('--template=false',start);self.assertIn('--kubernetes=false',start)

    def test_vm_deletion_refuses_changed_engine_before_colima_delete(self):
        runner=REPRO.Reproduction.__new__(REPRO.Reproduction)
        runner.args=SimpleNamespace(profile='helmsman-repro-test',retained_profile='helmsman')
        runner.temp_engine='owned-engine';runner.command=Mock(return_value='other-engine')
        with self.assertRaises(REPRO.ReproductionError):runner.cleanup_vm()
        runner.command.assert_called_once()
        self.assertEqual(runner.command.call_args.args[0][0],'docker')

    def test_retained_restore_preserves_configuration_and_checks_health_without_resize(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);private=root/'.cache/helmsman-local';private.mkdir(parents=True)
            (private/'credentials.json').write_text(json.dumps({'DEMO_PASSWORD':'new-memory-only-secret','AUTH_SIGNING_KEY':'shared-key'}))
            runner=REPRO.Reproduction.__new__(REPRO.Reproduction)
            runner.args=SimpleNamespace(retained_profile='helmsman');runner.retained_stopped=True
            runner.before={'identity':'owned'};runner.original_hashes={'file':'unchanged'}
            runner.retained_owner={'engineId':'owned-engine','nodeId':'owned-node'}
            runner.retained_snapshot=Mock(return_value=runner.before);runner.state_hashes=Mock(return_value=runner.original_hashes)
            runner.retained_environment=Mock(return_value={'KUBECONFIG':'/private/owned'})
            def command(args,*a,**kwargs):
                if args[:3]==['docker','info','--format']:return 'owned-engine'
                if '{{.Id}}' in args:return 'owned-node'
                if '{{.State.Running}}' in args:return 'false'
                return ''
            runner.command=Mock(side_effect=command);runner.write=Mock();runner.secrets=[];runner.result={}
            observer=Mock()
            with patch.object(REPRO,'ROOT',root),patch.object(REPRO,'module',return_value=observer):runner.restore_retained()
            self.assertEqual(runner.command.call_args_list[0].args[0],['colima','start','--profile','helmsman','--save-config=false','--activate=false','--ssh-config=false'])
            self.assertTrue(any(c.args[0]==['docker','start','owned-node'] for c in runner.command.call_args_list))
            observer.wait_for_ingress.assert_called_once()
            self.assertEqual(observer.wait_for_ingress.call_args.args[1],120)
            self.assertTrue(runner.result['retainedRestoredAndHealthy'])

    def test_new_profile_deletion_removes_runtime_data_and_import_keeps_digest_names(self):
        runner=REPRO.Reproduction.__new__(REPRO.Reproduction)
        runner.args=SimpleNamespace(profile='helmsman-repro-test',retained_profile='helmsman')
        runner.checkout=Path('/not-a-reproduction-checkout')
        runner.temp_engine='owned-engine';runner.command=Mock(return_value='owned-engine');runner.profiles=lambda:[]
        runner.cleanup_vm()
        self.assertEqual(runner.command.call_args.args[0],['colima','delete','--profile','helmsman-repro-test','--data','--force'])
        self.assertTrue(runner.temp_deleted)
        command=REPRO.node_import_command()
        self.assertEqual(command[:8],['docker','exec','helmsman-control-plane','ctr','-n','k8s.io','images','import'])
        self.assertIn('--digests',command);self.assertEqual(command[command.index('--platform')+1],'linux/arm64')
        self.assertEqual(command[-1],'/var/tmp/helmsman-public-platform.tar')

    def test_source_cleanliness_is_checked_before_evidence_directory_creation(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);go=root/'go';go.mkdir();(go/'go').write_text('compiler');(go/'gofmt').write_text('formatter')
            args=SimpleNamespace(output=root/'new-evidence',profile='helmsman-repro-test',retained_profile='helmsman',
                                 cache_dir=root,go_bin=go,buildx_plugin=root/'plugin')
            runner=REPRO.Reproduction(args);runner.profiles=Mock(side_effect=REPRO.ReproductionError('stop before inventory'))
            def preflight(command,**kwargs):
                self.assertFalse(args.output.exists())
                return subprocess.CompletedProcess(command,0,'a'*40+'\n' if 'rev-parse' in command else '', '')
            with patch.object(REPRO.platform,'system',return_value='Darwin'),patch.object(REPRO.platform,'machine',return_value='arm64'), \
                 patch.object(REPRO.shutil,'which',return_value='/declared/tool'),patch.object(REPRO,'verify_cache',return_value={}), \
                 patch.object(REPRO.subprocess,'run',side_effect=preflight) as command:
                with self.assertRaisesRegex(REPRO.ReproductionError,'stop before inventory'):runner.prepare()
            self.assertEqual(command.call_count,2)
            self.assertTrue(args.output.is_dir())
            self.assertTrue((args.output/'source-preflight-0.txt').is_file())

    def test_sigterm_becomes_exception_and_main_always_finalizes(self):
        with self.assertRaises(InterruptedError):REPRO.interrupted(REPRO.signal.SIGTERM,None)
        fake=SimpleNamespace(prepare=Mock(side_effect=InterruptedError('controlled interruption')),execute=Mock(),
                             finalize=Mock(),result={'status':'failed'},safe=str,output_created=False)
        args=['repro','--output','unused','--profile','helmsman-repro-test','--cache-dir','unused','--go-bin','unused','--buildx-plugin','unused']
        with patch.object(REPRO.sys,'argv',args),patch.object(REPRO,'Reproduction',return_value=fake), \
             patch.object(REPRO.signal,'signal',return_value=REPRO.signal.SIG_DFL) as handler:
            with self.assertRaises(SystemExit):REPRO.main()
        fake.finalize.assert_called_once();fake.execute.assert_not_called()
        self.assertEqual(fake.result['errorType'],'InterruptedError')
        self.assertEqual(handler.call_args_list[0].args,(REPRO.signal.SIGTERM,REPRO.interrupted))

    def test_unrelated_profile_inventory_is_hashed_and_raw_profile_output_is_private(self):
        profiles=[{'name':'helmsman','status':'Running'},{'name':'unrelated-private-project','status':'Stopped'}]
        value=REPRO.inventory_summary(profiles,'helmsman','helmsman-repro-test')
        self.assertNotIn('unrelated-private-project',json.dumps(value))
        self.assertEqual(value['unrelatedProfileCount'],1)
        changed=[profiles[0],dict(profiles[1],status='Running')]
        self.assertNotEqual(value['unrelatedInventorySha256'],REPRO.inventory_summary(changed,'helmsman','helmsman-repro-test')['unrelatedInventorySha256'])
        runner=REPRO.Reproduction.__new__(REPRO.Reproduction);runner.command=Mock(return_value=json.dumps(profiles))
        self.assertEqual(runner.profiles(),profiles)
        self.assertTrue(runner.command.call_args.kwargs['private'])

    def test_unnamed_native_oci_archives_use_declared_immutable_public_references(self):
        with tempfile.TemporaryDirectory() as temp:
            folder=Path(temp);entries=cache(folder);manifest=json.loads((folder/'manifest.json').read_text())
            for record,host,repo in [(entries[0],'docker.io','library/golang'),(entries[1],'registry.k8s.io','metrics-server/metrics-server')]:
                metadata={'schemaVersion':2,'manifests':[{'platform':{'os':'linux','architecture':'arm64'},
                          'annotations':{'containerd.io/distribution.source.'+host:repo}}]}
                with tarfile.open(folder/record['file'],'w') as archive:
                    for name,value in [('manifest.json',[{'RepoTags':None}]),('index.json',metadata)]:
                        data=json.dumps(value).encode();info=tarfile.TarInfo(name);info.size=len(data);archive.addfile(info,io.BytesIO(data))
                record['sha256']=REPRO.digest(folder/record['file'])
            manifest['files']=entries;(folder/'manifest.json').write_text(json.dumps(manifest))
            value=REPRO.verify_cache(folder)
            self.assertEqual(value['docker']['canonicalReferences'],manifest['dockerReferences'])
            self.assertEqual(value['node-platform']['canonicalReferences'],manifest['nodePlatformReferences'])
            docker=REPRO.dependency_pull_commands('docker',value['docker']['canonicalReferences'])
            node=REPRO.dependency_pull_commands('node-platform',value['node-platform']['canonicalReferences'])
            self.assertEqual(docker[0],['docker','pull','--platform','linux/arm64',manifest['dockerReferences'][0]])
            self.assertEqual(node[0],['docker','exec','helmsman-control-plane','ctr','-n','k8s.io','images','pull','--platform','linux/arm64',manifest['nodePlatformReferences'][0]])

    def test_ctr_uses_fully_qualified_public_references_without_changing_digest(self):
        short='traefik:v3.8.0@sha256:'+'a'*64
        qualified='docker.io/library/'+short
        commands=REPRO.dependency_pull_commands('node-platform',[short,qualified])
        self.assertEqual([command[-1] for command in commands],[qualified,qualified])

    def test_declared_nonpublic_mutable_or_wrong_role_references_are_rejected(self):
        for ref in ['private.invalid/team/golang@sha256:'+'a'*64,
                    'ghcr.io/amovingman/helmsman-gateway@sha256:'+'a'*64,'golang:latest',
                    'docker.io/library/redis@sha256:'+'a'*64]:
            with self.subTest(ref=ref),tempfile.TemporaryDirectory() as temp:
                folder=Path(temp);cache(folder);manifest=json.loads((folder/'manifest.json').read_text())
                manifest['dockerReferences']=[ref];(folder/'manifest.json').write_text(json.dumps(manifest))
                with self.assertRaises(REPRO.ReproductionError):REPRO.verify_cache(folder)

    def test_distribution_annotations_cannot_hide_an_unexpected_repository(self):
        with tempfile.TemporaryDirectory() as temp:
            folder=Path(temp);cache(folder);manifest=json.loads((folder/'manifest.json').read_text());record=manifest['files'][0]
            with tarfile.open(folder/record['file'],'w') as archive:
                for name,value in [('manifest.json',[{'RepoTags':None}]),('index.json',{'manifests':[{
                        'platform':{'os':'linux','architecture':'arm64'},
                        'annotations':{'containerd.io/distribution.source.ghcr.io':'amovingman/helmsman-gateway'}}]})]:
                    data=json.dumps(value).encode();info=tarfile.TarInfo(name);info.size=len(data);archive.addfile(info,io.BytesIO(data))
            record['sha256']=REPRO.digest(folder/record['file']);(folder/'manifest.json').write_text(json.dumps(manifest))
            with self.assertRaises(REPRO.ReproductionError):REPRO.verify_cache(folder)

    def test_delete_and_fallback_stop_refuse_changed_engine_or_node(self):
        for change in ['engine','node']:
            for operation in ['cleanup_vm','stop_temporary']:
                with self.subTest(change=change,operation=operation),tempfile.TemporaryDirectory() as temp:
                    runner=REPRO.Reproduction.__new__(REPRO.Reproduction)
                    runner.args=SimpleNamespace(profile='helmsman-repro-test',retained_profile='helmsman')
                    runner.checkout=Path(temp);owner=runner.checkout/'.cache/helmsman-local/owner.json';owner.parent.mkdir(parents=True)
                    owner.write_text(json.dumps({'engineId':'owned-engine','nodeId':'owned-node','creationPending':False}))
                    runner.temp_engine='owned-engine';runner.temp_node='owned-node'
                    def command(args,*a,**kwargs):
                        if args[:2]==['docker','info']:return 'replacement-engine' if change=='engine' else 'owned-engine'
                        if args[:2]==['docker','inspect']:return 'replacement-node'
                        raise AssertionError('Ownership refusal must happen before mutation')
                    runner.command=Mock(side_effect=command)
                    with self.assertRaises(REPRO.ReproductionError):getattr(runner,operation)()
                    self.assertTrue(all(c.args[0][0]=='docker' for c in runner.command.call_args_list))

    def test_failed_start_without_captured_engine_preserves_partial_profile(self):
        runner=REPRO.Reproduction.__new__(REPRO.Reproduction)
        runner.args=SimpleNamespace(profile='helmsman-repro-test',retained_profile='helmsman');runner.command=Mock()
        for operation in ['cleanup_vm','stop_temporary']:
            with self.subTest(operation=operation),self.assertRaises(REPRO.ReproductionError):getattr(runner,operation)()
        runner.command.assert_not_called()

    def test_all_six_retained_deployments_and_every_current_pod_must_be_ready(self):
        deployments=[];pods=[]
        for name in sorted(REPRO.SERVICES):
            count=2 if name=='gateway' else 1
            deployments.append({'metadata':{'name':name,'generation':1},'spec':{'replicas':count},
                                'status':{'observedGeneration':1,'updatedReplicas':count,'readyReplicas':count,'availableReplicas':count}})
            for index in range(count):
                pods.append({'metadata':{'name':name+'-'+str(index),'namespace':'helmsman','labels':{'app.kubernetes.io/name':name}},
                             'status':{'phase':'Running','conditions':[{'type':'Ready','status':'True'}],
                                       'containerStatuses':[{'name':name,'ready':True,'imageID':'sha256:'+'a'*64}]}})
        REPRO.validate_retained_ready(deployments,pods)
        for mutation in ['missing-users','unready-users','missing-pod','wrong-label','terminating','runtime-id']:
            with self.subTest(mutation=mutation):
                d=copy.deepcopy(deployments);p=copy.deepcopy(pods)
                user=next(item for item in d if item['metadata']['name']=='users')
                user_pod=next(item for item in p if item['metadata']['labels']['app.kubernetes.io/name']=='users')
                if mutation=='missing-users':d.remove(user)
                if mutation=='unready-users':user['status']['readyReplicas']=0
                if mutation=='missing-pod':p.remove(user_pod)
                if mutation=='wrong-label':user_pod['metadata']['labels']['app.kubernetes.io/name']='gateway'
                if mutation=='terminating':user_pod['metadata']['deletionTimestamp']='2026-11-27T00:00:00Z'
                if mutation=='runtime-id':user_pod['status']['containerStatuses'][0]['imageID']=''
                with self.assertRaises(REPRO.ReproductionError):REPRO.validate_retained_ready(d,p)

    def test_valid_ingress_cannot_mark_restore_healthy_when_users_remains_unready(self):
        runner=REPRO.Reproduction.__new__(REPRO.Reproduction)
        runner.args=SimpleNamespace(retained_profile='helmsman');runner.retained_stopped=True
        runner.retained_owner={'engineId':'owned-engine','nodeId':'owned-node'}
        runner.retained_environment=lambda:{'KUBECONFIG':'/dummy-only'}
        runner.retained_snapshot=Mock(side_effect=REPRO.ReproductionError('users not ready'))
        def command(args,*a,**kwargs):
            if args[:2]==['docker','info']:return 'owned-engine'
            if '{{.Id}}' in args:return 'owned-node'
            return 'true'
        runner.command=Mock(side_effect=command);runner.result={}
        observer=Mock();observer.wait_for_ingress.return_value={'status':'passed'}
        with patch.object(REPRO.time,'monotonic',side_effect=[0,121]),patch.object(REPRO,'module',return_value=observer):
            with self.assertRaisesRegex(REPRO.ReproductionError,'users not ready'):runner.restore_retained()
        self.assertFalse(runner.result.get('retainedRestoredAndHealthy',False))
        observer.wait_for_ingress.assert_not_called()


if __name__=='__main__':unittest.main()
