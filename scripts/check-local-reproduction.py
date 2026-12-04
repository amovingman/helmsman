#!/usr/bin/env python3
"""Fresh local ARM64 deployment/configuration-revert rehearsal; no hosted or cloud execution."""
import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from types import SimpleNamespace
import uuid

ROOT = Path(__file__).resolve().parents[1]
SERVICES = {'gateway','auth','users','orders','inventory','notifications'}
ARCHIVES = {'docker':'public-docker-images.tar','node-platform':'public-node-images.tar'}
PUBLIC_REPOSITORIES = {
    'docker':{'docker.io/library/golang','gcr.io/distroless/static-debian13','docker.io/kindest/node'},
    'node-platform':{'docker.io/library/traefik','docker.io/library/redis','quay.io/argoproj/argocd','registry.k8s.io/metrics-server/metrics-server'},
}


class ReproductionError(RuntimeError):pass


def require(condition, message):
    if not condition:raise ReproductionError(message)


def now():return datetime.now(timezone.utc).isoformat()


def run_isolated(command, *, cwd, env, timeout):
    """Drain one newly owned session and stop descendants on every exit path."""
    process = subprocess.Popen(command, cwd=cwd, env=env, text=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    failure = None
    try:
        stdout, stderr = process.communicate(timeout=timeout)
        result = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    except BaseException as error:
        failure = error

    def stop_group(sig):
        try:os.killpg(process.pid, sig)
        except ProcessLookupError:pass

    try:
        try:
            stop_group(signal.SIGTERM)
            try:process.communicate(timeout=3)
            except subprocess.TimeoutExpired:pass
        finally:
            # A finished direct child does not establish that its descendants
            # exited. Always address only the group created by this Popen.
            stop_group(signal.SIGKILL)
            process.communicate(timeout=3)
    except BaseException as cleanup_error:
        if failure is None:raise
        failure.process_group_cleanup_error = type(cleanup_error).__name__
    if failure is not None:raise failure
    return result


def digest(path):
    value=hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda:stream.read(1024*1024),b''):value.update(block)
    return value.hexdigest()


def module(path):
    spec=importlib.util.spec_from_file_location('reproduction_'+uuid.uuid4().hex,path)
    value=importlib.util.module_from_spec(spec);spec.loader.exec_module(value);return value


def validate_profile(profile, retained):
    require(bool(re.fullmatch(r'helmsman-repro-[a-z0-9][a-z0-9-]{0,55}',profile or '')) and profile!=retained,
            'Use a new helmsman-repro-... profile, never a retained profile')
    require(retained=='helmsman','Only the explicitly owned helmsman profile may be temporarily stopped')


def validate_vm_cpus(value):
    require(type(value) is int and value in {4,6},'Disposable VM CPU count must be exactly 4 or 6')
    return value


def validate_vm_memory_gib(value):
    require(type(value) is int and value in {3,4},'Disposable VM memory must be exactly 3 or 4 GiB')
    return value


def clean_environment(source, checkout, profile, go_bin):
    allowed={'PATH','HOME','USER','LOGNAME','TMPDIR','LANG','LC_ALL','SYSTEMROOT'}
    value={k:v for k,v in source.items() if k in allowed}
    paths=[p for p in source.get('PATH','').split(os.pathsep) if p and not any(Path(p).resolve().is_relative_to(ROOT/f) for f in ('.cache','.tools'))]
    value.update(PATH=os.pathsep.join([str(checkout/'.tools/platform/bin'),str(go_bin),*paths]),
        DOCKER_HOST='unix://'+str(Path(source['HOME'])/'.colima'/profile/'docker.sock'),
        DOCKER_CONFIG=str(checkout/'.tools/docker-config'),BUILDX_CONFIG=str(checkout/'.tools/buildx'),
        GOCACHE=str(checkout/'.cache/go-build'),GOPATH=str(checkout/'.cache/gopath'),
        KUBECONFIG=str(checkout/'.cache/helmsman-kubeconfig'),GOTOOLCHAIN='local',GOENV='off',GOWORK='off',GOPROXY='off',
        GIT_CONFIG_GLOBAL=os.devnull,GIT_CONFIG_NOSYSTEM='1',GIT_TERMINAL_PROMPT='0',GIT_ALLOW_PROTOCOL='file:http',
        GIT_CONFIG_COUNT='2',GIT_CONFIG_KEY_0='core.hooksPath',GIT_CONFIG_VALUE_0=os.devnull,
        GIT_CONFIG_KEY_1='credential.helper',GIT_CONFIG_VALUE_1='',PYTHONDONTWRITEBYTECODE='1')
    return value


def require_absent_profile(profile, profiles, home):
    require(not any(p.get('name')==profile for p in profiles),'Temporary profile already exists; preserve it')
    require(not (home/'.colima'/profile).exists(),'Temporary profile directory already exists; preserve it')


def inventory_summary(profiles,retained,temporary):
    selected={p['name']:p.get('status') for p in profiles if p['name'] in {retained,temporary}}
    unrelated=sorted([{'name':p['name'],'status':p.get('status')} for p in profiles if p['name'] not in {retained,temporary}],key=lambda p:p['name'])
    return {'ownedProfiles':selected,'unrelatedProfileCount':len(unrelated),
            'unrelatedInventorySha256':hashlib.sha256(json.dumps(unrelated,sort_keys=True).encode()).hexdigest()}


def public_repository(reference,kind,immutable=False):
    require(isinstance(reference,str) and not re.search(r'\s',reference),'Invalid public dependency reference')
    if immutable:require(bool(re.fullmatch(r'[a-z0-9./_-]+(?::[A-Za-z0-9._-]+)?@sha256:[a-f0-9]{64}',reference)),'Public dependencies must use immutable sha256 references')
    name=reference.split('@',1)[0]
    if name.rfind(':')>name.rfind('/'):name=name.rsplit(':',1)[0]
    if '/' not in name:name='docker.io/library/'+name
    elif '.' not in name.split('/')[0] and ':' not in name.split('/')[0]:name='docker.io/'+name
    require(name in PUBLIC_REPOSITORIES[kind],'Unexpected dependency repository: '+name)
    return name


def archive_references(archive,kind):
    named=[];repositories=set()
    def annotations(value):
        if isinstance(value,dict):
            for key,ref in value.get('annotations',{}).items():
                if key.startswith('containerd.io/distribution.source.'):
                    host=key[len('containerd.io/distribution.source.'):]
                    for repo in ref.split(','):repositories.add(public_repository(host+'/'+repo.strip(),kind))
                elif key in {'io.containerd.image.name','org.opencontainers.image.ref.name'} and not ref.startswith('sha256:'):
                    named.append(ref);repositories.add(public_repository(ref,kind))
            for nested in value.values():annotations(nested)
        elif isinstance(value,list):
            for nested in value:annotations(nested)
    for entry in archive.getmembers():
        if not entry.isfile() or entry.size>1024*1024 or not (entry.name in {'manifest.json','index.json'} or entry.name.startswith('blobs/sha256/')):continue
        try:data=json.load(archive.extractfile(entry))
        except (ValueError,UnicodeDecodeError):continue
        if entry.name=='manifest.json':
            for image in data:
                for ref in image.get('RepoTags') or []:named.append(ref);repositories.add(public_repository(ref,kind))
        if entry.name=='index.json':
            for descriptor in data.get('manifests',[]):
                target=descriptor.get('platform')
                if target:require(target.get('os')=='linux' and target.get('architecture')=='arm64','Dependency archive contains a non-native platform')
        annotations(data)
    return named,repositories


def verify_cache(directory):
    require(directory.is_dir() and not (directory/'manifest.json').is_symlink(),'Expected a prepared public dependency manifest')
    manifest=json.loads((directory/'manifest.json').read_text());records=manifest.get('files',[])
    require(manifest.get('platform','linux/arm64')=='linux/arm64','Dependency cache must be native Linux ARM64')
    require(len(records)==2,'Dependency manifest must contain exactly two public archives')
    result={}
    for record in records:
        kind=record.get('kind');name=record.get('file')
        require(kind in ARCHIVES and kind not in result and name==ARCHIVES[kind],'Unexpected dependency archive or kind')
        path=directory/name
        require(path.is_file() and not path.is_symlink(),'Dependency archives must be regular files')
        require(bool(re.fullmatch('[a-f0-9]{64}',record.get('sha256',''))) and digest(path)==record['sha256'],'Dependency archive checksum mismatch')
        with tarfile.open(path) as archive:
            references,repositories=archive_references(archive,kind)
        canonical=manifest.get('dockerReferences' if kind=='docker' else 'nodePlatformReferences',references)
        require(isinstance(canonical,list) and canonical and len(set(canonical))==len(canonical),'Declare canonical immutable public dependencies')
        expected={public_repository(ref,kind,immutable=True) for ref in canonical}
        require(repositories==expected,'Archive repositories differ from declared public dependencies')
        result[kind]={'path':path,'sha256':record['sha256'],'references':references,'canonicalReferences':canonical}
    require({p.name for p in directory.iterdir()}=={'manifest.json',*ARCHIVES.values()},'Unexpected files in dependency cache')
    return result


def copy_dependencies(source, checkout, plugin):
    lock=json.loads((source/'containers/platform-tools.json').read_text())['platforms']['darwin-arm64']
    selected=[]
    for name,item in lock.items():
        path=source/'.tools/platform/downloads'/item['archive']
        require(path.is_file() and not path.is_symlink() and digest(path)==item['sha256'],'Pinned platform archive checksum mismatch: '+name)
        selected.append((path,item['sha256']))
    require(plugin.is_file() and not plugin.is_symlink() and os.access(plugin,os.X_OK),'Declare an executable host Buildx plugin')
    downloads=checkout/'.tools/platform/downloads';downloads.mkdir(parents=True)
    for path,_ in selected:shutil.copyfile(path,downloads/path.name)
    config=checkout/'.tools/docker-config';(config/'cli-plugins').mkdir(parents=True)
    shutil.copyfile(plugin,config/'cli-plugins/docker-buildx');(config/'cli-plugins/docker-buildx').chmod(0o755)
    (config/'config.json').write_text('{"auths":{}}\n')
    return {'platformArchives':[{'file':p.name,'sha256':sha} for p,sha in selected],
            'buildxPlugin':{'source':str(plugin),'sha256':digest(plugin)},'applicationBinariesOrStateCopied':False}


def independent_clone(source, checkout, revision, environment, run=None):
    require(not checkout.exists(),'Checkout path must be new')
    require(bool(re.fullmatch('[a-f0-9]{40}',revision)),'Expected a committed source SHA')
    checkout.parent.mkdir(parents=True,exist_ok=True)
    execute=run or (lambda command:subprocess.check_output(command,env=environment,text=True,stderr=subprocess.STDOUT))
    execute(['git','clone','--no-local','--no-hardlinks',str(source),str(checkout)])
    execute(['git','-C',str(checkout),'checkout','--detach',revision])
    execute(['git','-C',str(checkout),'remote','remove','origin'])
    require(execute(['git','-C',str(checkout),'rev-parse','HEAD']).strip()==revision,'Cloned source revision differs')
    require(not execute(['git','-C',str(checkout),'status','--porcelain','--untracked-files=all']).strip(),'Fresh checkout is dirty')
    require((checkout/'.git').is_dir() and not (checkout/'.git').is_symlink() and not (checkout/'.git/objects/info/alternates').exists(),'Checkout metadata must be independent')
    require(not (checkout/'.cache').exists() and not (checkout/'.tools').exists(),'Checkout contains preseeded project state')


def committed_source(source,environment):
    records=[]
    for args in [('rev-parse','HEAD'),('status','--porcelain','--untracked-files=all')]:
        command=['git','-C',str(source),*args];started=now()
        result=subprocess.run(command,env=environment,text=True,capture_output=True,timeout=30)
        records.append({'command':command,'startedAt':started,'completedAt':now(),'timeoutSeconds':30,'exitCode':result.returncode,'output':result.stdout+result.stderr})
        require(result.returncode==0,'Committed source preflight failed')
    revision=records[0]['output'].strip()
    require(bool(re.fullmatch('[a-f0-9]{40}',revision)),'Expected a committed source revision')
    require(not records[1]['output'].strip(),'Commit the source candidate before reproduction')
    return revision,records


def interrupted(signum,frame):raise InterruptedError('Interrupted; attempting owned cleanup and retained-profile restoration')


NODE_ARCHIVE='/var/tmp/helmsman-public-platform.tar'


def node_import_command():
    return ['docker','exec','helmsman-control-plane','ctr','-n','k8s.io','images','import','--digests','--platform','linux/arm64',NODE_ARCHIVE]


def dependency_pull_commands(kind,references):
    for ref in references:public_repository(ref,kind,immutable=True)
    prefix=['docker','pull'] if kind=='docker' else ['docker','exec','helmsman-control-plane','ctr','-n','k8s.io','images','pull']
    commands=[]
    for ref in references:
        # ctr requires fully qualified names; Docker accepts Hub shorthand.
        if kind=='node-platform':
            name=ref.split('@',1)[0]
            if '/' not in name:ref='docker.io/library/'+ref
            elif '.' not in name.split('/')[0] and ':' not in name.split('/')[0]:ref='docker.io/'+ref
        commands.append([*prefix,'--platform','linux/arm64',ref])
    return commands


def validate_retained_ready(deployments,pods):
    require(len(deployments)==6 and {d['metadata']['name'] for d in deployments}==SERVICES,'Expected six retained application Deployments')
    expected={}
    for deployment in deployments:
        name=deployment['metadata']['name'];desired=deployment.get('spec',{}).get('replicas');status=deployment.get('status',{})
        require(type(desired) is int and desired>0,'Invalid retained replica count')
        require(status.get('observedGeneration',0)>=deployment['metadata'].get('generation',1) and
                all(status.get(key)==desired for key in ['updatedReplicas','readyReplicas','availableReplicas']),'Retained Deployment is not fully ready: '+name)
        expected[name]=desired
    require(len(pods)==sum(expected.values()),'Retained current pod count differs from desired replicas')
    counts={name:0 for name in SERVICES}
    for pod in pods:
        metadata=pod.get('metadata',{});name=metadata.get('labels',{}).get('app.kubernetes.io/name');status=pod.get('status',{})
        require(name in SERVICES and metadata.get('namespace')=='helmsman' and not metadata.get('deletionTimestamp') and
                status.get('phase')=='Running','Unexpected or noncurrent retained pod')
        containers=status.get('containerStatuses',[])
        require(len(containers)==1 and containers[0].get('name')==name and containers[0].get('ready') is True and
                isinstance(containers[0].get('imageID'),str) and bool(containers[0]['imageID']) and
                any(c.get('type')=='Ready' and c.get('status')=='True' for c in status.get('conditions',[])),'Retained application pod is not ready with a runtime identity')
        counts[name]+=1
    require(counts==expected,'Retained per-service ready pod counts differ')


class Reproduction:
    def __init__(self,args):
        self.args=args;self.output=args.output.resolve();self.home=Path(os.environ['HOME'])
        self.checkout=ROOT/'.cache'/('local-reproduction-'+uuid.uuid4().hex)/'checkout'
        self.env=clean_environment(os.environ,self.checkout,args.profile,args.go_bin.resolve())
        self.commands=[];self.secrets=[];self.temp_attempted=False;self.temp_deleted=False;self.retained_stopped=False;self.output_created=False
        self.result={'status':'failed','startedAt':now(),'scope':'Fresh local ARM64 source build, configuration release/revert and finite traffic; not native published-image rollback',
                     'nativeAmd64GateClosed':False,'awsResourcesCreated':False,'hostedExecution':False,
                     'temporaryProfile':args.profile,'checkout':str(self.checkout),
                     'fixtureRestartDisclosure':'Stopping/restarting the retained VM can reset process-local fixture data, stock and idempotency records; token validity depends on expiry/signing-key preservation.'}

    def safe(self,value):
        text=str(value)
        for secret in sorted((v for v in self.secrets if v),key=len,reverse=True):text=text.replace(secret,'[REDACTED]')
        return re.sub(r'v1\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}','[REDACTED_TOKEN]',text)

    def write(self,name,data):
        path=self.output/name;path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(self.safe(json.dumps(data,indent=2,default=str))+'\n')

    def command(self,command,label=None,timeout=180,*,cwd=None,environment=None,private=False,isolated=False):
        announced=label is not None
        label=label or 'command-'+str(len(self.commands)+1)
        record={'command':command,'startedAt':now(),'timeoutSeconds':timeout};self.commands.append(record)
        if isolated:record['isolatedProcessGroup']=True
        self.write('progress.json',{'label':label,'status':'running',**record})
        if announced:print(now()+' '+label+': running',flush=True)
        try:
            if isolated:
                result=run_isolated(command,cwd=cwd or ROOT,env=environment or self.env,timeout=timeout)
            else:
                result=subprocess.run(command,cwd=cwd or ROOT,env=environment or self.env,text=True,capture_output=True,timeout=timeout)
            record['exitCode']=result.returncode;stdout=result.stdout;stderr=result.stderr
        except subprocess.TimeoutExpired as error:
            def decoded(value):return value.decode(errors='replace') if isinstance(value,bytes) else value or ''
            stdout,stderr=decoded(error.stdout),decoded(error.stderr);record.update(exitCode=None,timedOut=True)
            if hasattr(error,'process_group_cleanup_error'):record['processGroupCleanupError']=error.process_group_cleanup_error
        record['completedAt']=now()
        credentials=self.checkout/'.cache/helmsman-local/credentials.json'
        if credentials.is_file():
            values=json.loads(credentials.read_text());self.secrets.extend(values.values())
        (self.output/(label+'.txt')).write_text('Private output omitted\n' if private else self.safe(stdout+stderr))
        self.write('progress.json',{'label':label,'status':'passed' if record.get('exitCode')==0 else 'failed',**record})
        require(record.get('exitCode')==0 and not record.get('timedOut'),label+' failed; inspect sanitized output')
        return stdout.strip()

    def profiles(self):
        raw=self.command(['colima','list','--json'],timeout=20,private=True)
        try:value=json.loads(raw)
        except ValueError:value=[json.loads(line) for line in raw.splitlines() if line.strip()]
        return value if isinstance(value,list) else [value]

    def retained_environment(self):
        value=dict(self.env,DOCKER_HOST='unix://'+str(self.home/'.colima'/self.args.retained_profile/'docker.sock'),
                   KUBECONFIG=str(ROOT/'.cache/helmsman-kubeconfig'))
        return value

    def state_hashes(self):
        paths=['.cache/helmsman-local/owner.json','.cache/helmsman-local/credentials.json','.cache/helmsman-kubeconfig',
               '.cache/helmsman-gitops/fixture.json','.cache/helmsman-gitops/active.json']
        values={p:digest(ROOT/p) if (ROOT/p).is_file() else None for p in paths}
        for path in [self.home/'.colima'/self.args.retained_profile/'colima.yaml',self.home/'.docker/config.json',self.home/'.ssh/config']:
            values[str(path)]=digest(path) if path.is_file() else None
        return values

    def retained_snapshot(self):
        env=self.retained_environment();owner=self.retained_owner
        engine=self.command(['docker','info','--format','{{.ID}}'],timeout=15,environment=env)
        node=self.command(['docker','inspect','--format','{{.Id}}','helmsman-control-plane'],timeout=15,environment=env)
        require((engine,node)==(owner['engineId'],owner['nodeId']),'Retained engine/node ownership differs')
        kubectl=getattr(self,'snapshot_kubectl',self.checkout/'.tools/platform/bin/kubectl')
        raw=self.command([str(kubectl),'--kubeconfig',env['KUBECONFIG'],'--context','kind-helmsman',
                          '--request-timeout=10s','-n','helmsman','get','deployments','-o','json'],timeout=15,environment=env,private=True)
        items=json.loads(raw)['items']
        raw_pods=self.command([str(kubectl),'--kubeconfig',env['KUBECONFIG'],'--context','kind-helmsman','--request-timeout=10s',
                               '-n','helmsman','get','pods','-l','app.kubernetes.io/part-of=helmsman','-o','json'],timeout=15,environment=env,private=True)
        validate_retained_ready(items,json.loads(raw_pods)['items'])
        specs=sorted([{'name':d['metadata']['name'],'spec':d['spec']} for d in items],key=lambda d:d['name'])
        return {'engineId':engine,'nodeId':node,'applicationSpecSha256':hashlib.sha256(json.dumps(specs,sort_keys=True).encode()).hexdigest()}

    def prepare(self):
        validate_profile(self.args.profile,self.args.retained_profile)
        require(platform.system()=='Darwin' and platform.machine() in {'arm64','aarch64'},'This adapter supports local Darwin ARM64 only')
        require(not self.output.exists(),'Use a fresh evidence directory')
        require((self.args.go_bin/'go').is_file() and (self.args.go_bin/'gofmt').is_file(),'--go-bin must contain the declared Go compiler and gofmt')
        require(all(shutil.which(name,path=self.env['PATH']) for name in ['git','colima','docker','ruby','node','make','python3']),'Missing declared host prerequisites')
        revision,preflight=committed_source(ROOT,self.env)
        self.output.mkdir(parents=True)
        self.output_created=True
        for index,record in enumerate(preflight):
            (self.output/('source-preflight-'+str(index)+'.txt')).write_text(self.safe(record.pop('output')))
            self.commands.append(record)
        self.cache=verify_cache(self.args.cache_dir.resolve())
        profiles=self.profiles();require_absent_profile(self.args.profile,profiles,self.home)
        self.initial_profiles={p['name']:p.get('status') for p in profiles}
        self.write('profile-inventory-before.json',inventory_summary(profiles,self.args.retained_profile,self.args.profile))
        retained=[p for p in profiles if p.get('name')==self.args.retained_profile]
        require(len(retained)==1,'Retained profile inventory is ambiguous')
        self.initial_running=str(retained[0].get('status','')).lower()=='running'
        owner_path=ROOT/'.cache/helmsman-local/owner.json'
        self.retained_owner=json.loads(owner_path.read_text())
        require(self.retained_owner.get('name')=='helmsman' and self.retained_owner.get('nodeId') and not self.retained_owner.get('creationPending'),'Expected settled retained ownership')
        require(not (ROOT/'.cache/helmsman-gitops/fixture.json').exists(),'Retained Git fixture is active; preserve it rather than stopping its VM')
        self.retained_lock=(ROOT/'.cache/helmsman-local/.operation.lock').open('a')
        fcntl.flock(self.retained_lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        self.original_hashes=self.state_hashes()
        self.snapshot_kubectl=ROOT/'.tools/platform/bin/kubectl'
        pinned=json.loads((ROOT/'containers/platform-tools.json').read_text())['platforms']['darwin-arm64']['kubectl']['sha256']
        require(self.snapshot_kubectl.is_file() and digest(self.snapshot_kubectl)==pinned,'Retained snapshot requires the declared checksum-pinned kubectl')
        if self.initial_running:self.before=self.retained_snapshot();self.write('retained-before.json',self.before)
        self.write('retained-state-hashes-before.json',self.original_hashes)
        independent_clone(ROOT,self.checkout,revision,self.env,run=lambda c:self.command(c))
        self.result.update(sourceGitSha=revision,freshClone=True,dependencyCache=copy_dependencies(ROOT,self.checkout,self.args.buildx_plugin.resolve()),
                           publicImageArchives={k:{'sha256':v['sha256'],'references':v['references'],'canonicalReferences':v['canonicalReferences']} for k,v in self.cache.items()},
                           hostGoCompiler={'binDirectory':str(self.args.go_bin.resolve()),'goSha256':digest(self.args.go_bin/'go'),'gofmtSha256':digest(self.args.go_bin/'gofmt')},
                           sourceSha256={p:digest(self.checkout/p) for p in ['scripts/check-local-reproduction.py','scripts/check-local-git-rollback.py',
                               'scripts/install-platform-tools.py','containers/platform-tools.json','go.mod']})
        self.command(['make','platform-tools','fmt-check','test','vet','smoke-six','chart-check','reproduction-helper-tests'],'fresh-prerequisites',1200,cwd=self.checkout)
        self.snapshot_kubectl=self.checkout/'.tools/platform/bin/kubectl'
        for name,command in [('go',['go','version']),('buildx',['docker','buildx','version']),('colima',['colima','version']),('ruby',['ruby','--version']),('node',['node','--version'])]:
            self.command(command,'version-'+name,30,cwd=self.checkout)
        self.result['retainedInitiallyRunning']=self.initial_running

    def start_environment(self, memory_gib=3, cpu_count=4):
        validate_vm_memory_gib(memory_gib)
        validate_vm_cpus(cpu_count)
        self.result['requestedVMMemoryGiB']=memory_gib
        require_absent_profile(self.args.profile,self.profiles(),self.home)
        if self.initial_running:
            require(self.retained_snapshot()==self.before,'Retained configuration changed before stop')
            self.retained_stopped=True
            self.command(['colima','stop','--profile',self.args.retained_profile],'retained-stop',180)
        self.temp_attempted=True
        # Installed `colima start --help` retains --cpu in its CPU sizing example.
        self.command(['colima','start','--profile',self.args.profile,'--cpu',str(cpu_count),'--memory',str(memory_gib),'--disk','20','--root-disk','20',
                      '--mount','none','--template=false','--runtime','docker','--kubernetes=false','--vm-type','vz','--arch','aarch64',
                      '--activate=false','--ssh-config=false'],'temporary-start',600)
        self.temp_engine=self.command(['docker','info','--format','{{.ID}}'],'temporary-engine',30)
        require(self.temp_engine!=self.retained_owner['engineId'],'Temporary engine must differ from retained engine')
        require(self.command(['docker','info','--format','{{.Architecture}}'],'temporary-architecture',30) in {'arm64','aarch64'},'Native ARM64 engine required')
        actual_cpus=self.command(['docker','info','--format','{{.NCPU}}'],'temporary-cpus',30)
        require(actual_cpus==str(cpu_count),'Disposable VM CPU count differs from requested allocation')
        self.result['actualVMCPUs']=cpu_count
        actual_memory=self.command(['docker','info','--format','{{.MemTotal}}'],'temporary-memory',30)
        require(type(actual_memory) is str and re.fullmatch(r'[0-9]+',actual_memory),
                'Disposable VM memory must be a positive decimal byte count')
        actual_memory=int(actual_memory)
        requested_memory=memory_gib*(1<<30)
        require(actual_memory>0 and requested_memory*9<=actual_memory*10 and actual_memory<=requested_memory,
                'Disposable VM memory must be within 90% to 100% of the requested GiB allocation')
        self.result['actualVMMemoryBytes']=actual_memory
        self.command(['docker','load','--input',str(self.cache['docker']['path'])],'public-docker-import',600)
        for index,command in enumerate(dependency_pull_commands('docker',self.cache['docker']['canonicalReferences'])):
            self.command(command,'public-docker-canonical-'+str(index),300)
        creation=('import importlib.util;from pathlib import Path\n'
                  's=importlib.util.spec_from_file_location("fresh_cluster","scripts/local-cluster.py")\n'
                  'm=importlib.util.module_from_spec(s);s.loader.exec_module(m)\n'
                  'm.STATE.mkdir(parents=True,exist_ok=True)\n'
                  f'with m.operation_lock():m.create(Path({str(self.output/"kind-create")!r}))\n')
        (self.output/'kind-create').mkdir()
        self.command(['python3','-c',creation],'owned-kind-create',480,cwd=self.checkout)
        self.require_temp_owner()
        # Docker copying into kind's /tmp tmpfs can succeed without a visible file.
        self.command(['docker','cp',str(self.cache['node-platform']['path']),'helmsman-control-plane:'+NODE_ARCHIVE],'public-node-copy',300)
        copied=self.command(['docker','exec','helmsman-control-plane','sha256sum',NODE_ARCHIVE],'public-node-checksum',30)
        require(copied.split()[0]==self.cache['node-platform']['sha256'],'Copied public archive checksum differs')
        self.command(node_import_command(),'public-node-import',600)
        for index,command in enumerate(dependency_pull_commands('node-platform',self.cache['node-platform']['canonicalReferences'])):
            self.require_temp_owner();self.command(command,'public-node-canonical-'+str(index),300)

    def execute(self):
        self.start_environment()
        self.command(['make','cluster-check','KUBERNETES_OUTPUT='+str(self.output/'cluster')],'fresh-cluster-check',2400,cwd=self.checkout)
        self.command(['make','gitops-check','GITOPS_OUTPUT='+str(self.output/'gitops')],'fresh-gitops-check',3600,cwd=self.checkout)
        fixture=json.loads((self.checkout/'.cache/helmsman-gitops/fixture.json').read_text())
        self.command(['python3','scripts/check-local-git-rollback.py','--repo',fixture['sourcePath'],'--output',str(self.output/'git-rollback')],
                     'fresh-git-rollback',1200,cwd=self.checkout)
        credentials=json.loads((self.checkout/'.cache/helmsman-local/credentials.json').read_text());self.secrets.extend(credentials.values())
        traffic_env=dict(self.env,DEMO_PASSWORD=credentials['DEMO_PASSWORD'],BASE_URL='http://127.0.0.1:8088',INGRESS_HOST='helmsman.local',
                         REQUEST_RATE='25',DURATION_SECONDS='90',SUMMARY_PATH=str(self.output/'load-summary.json'))
        self.command(['k6','run','--quiet','tests/k6/gitops-rollout.js'],'bounded-local-load',115,cwd=self.checkout,environment=traffic_env)
        traffic=json.loads((self.output/'load-summary.json').read_text());elapsed=traffic.get('state',{}).get('testRunDurationMs')
        require(type(elapsed) in {int,float} and math.isfinite(elapsed) and elapsed>=89750,'Bounded local traffic ended early')
        self.result['traffic']=module(self.checkout/'scripts/test-rollout.py').validate_summary(traffic,2250,allow_boundary=True)
        self.result.update(status='passed',temporaryEngineId=self.temp_engine)

    def require_temp_owner(self):
        require(self.command(['docker','info','--format','{{.ID}}'],timeout=15)==self.temp_engine,'Temporary engine ownership changed')
        owner=json.loads((self.checkout/'.cache/helmsman-local/owner.json').read_text())
        node=self.command(['docker','inspect','--format','{{.Id}}','helmsman-control-plane'],timeout=15)
        require(owner.get('engineId')==self.temp_engine and owner.get('nodeId')==node and not owner.get('creationPending'),'Temporary node ownership changed')
        if hasattr(self,'temp_node'):require(self.temp_node==node,'Captured temporary node identity changed')
        else:self.temp_node=node

    def require_temp_vm_identity(self):
        require(bool(getattr(self,'temp_engine',None)),'No captured temporary engine identity; preserve the partial profile')
        require(self.command(['docker','info','--format','{{.ID}}'],timeout=15)==self.temp_engine,'Temporary VM engine ownership changed')
        if (self.checkout/'.cache/helmsman-local/owner.json').exists():self.require_temp_owner()

    def cleanup_fixture(self):
        if (self.checkout/'.cache/helmsman-gitops/fixture.json').exists():
            self.require_temp_owner();self.command(['python3','scripts/gitops-fixture.py','stop'],'cleanup-fixture',180,cwd=self.checkout)

    def cleanup_cluster(self):
        if (self.checkout/'.cache/helmsman-local/owner.json').exists():
            self.require_temp_owner();self.command(['bash','scripts/local-cluster.sh','down'],'cleanup-kind',240,cwd=self.checkout)

    def cleanup_vm(self):
        validate_profile(self.args.profile,self.args.retained_profile)
        self.require_temp_vm_identity()
        self.command(['colima','delete','--profile',self.args.profile,'--data','--force'],'cleanup-temporary-vm',240)
        require(not any(p.get('name')==self.args.profile for p in self.profiles()),'Temporary profile deletion is incomplete')
        self.temp_deleted=True

    def stop_temporary(self):
        validate_profile(self.args.profile,self.args.retained_profile)
        self.require_temp_vm_identity()
        self.command(['colima','stop','--profile',self.args.profile],'cleanup-temporary-stop',180)

    def restore_retained(self):
        if not self.retained_stopped:
            if hasattr(self,'original_hashes'):
                require(self.state_hashes()==self.original_hashes,'Retained private state/config hashes changed')
                self.write('retained-state-hashes-after.json',self.state_hashes())
            return
        self.command(['colima','start','--profile',self.args.retained_profile,'--save-config=false','--activate=false','--ssh-config=false'],
                     'retained-restore',600,environment=self.retained_environment())
        deadline=time.monotonic()+120
        while True:
            try:
                env=self.retained_environment()
                engine=self.command(['docker','info','--format','{{.ID}}'],timeout=15,environment=env)
                node=self.command(['docker','inspect','--format','{{.Id}}','helmsman-control-plane'],timeout=15,environment=env)
                require((engine,node)==(self.retained_owner['engineId'],self.retained_owner['nodeId']),'Retained engine/node ownership differs during restoration')
                running=self.command(['docker','inspect','--format','{{.State.Running}}','helmsman-control-plane'],timeout=15,environment=env)
                if running=='false':self.command(['docker','start',self.retained_owner['nodeId']],'retained-node-start',60,environment=env)
                after=self.retained_snapshot();require(after==self.before,'Retained application configuration changed');break
            except Exception:
                if time.monotonic()>=deadline:raise
                time.sleep(3)
        require(self.state_hashes()==self.original_hashes,'Retained private state/config hashes changed')
        self.write('retained-after.json',after);self.write('retained-state-hashes-after.json',self.state_hashes())
        credentials=json.loads((ROOT/'.cache/helmsman-local/credentials.json').read_text());self.secrets.extend(credentials.values())
        env=dict(self.retained_environment(),DEMO_PASSWORD=credentials['DEMO_PASSWORD'])
        runner=SimpleNamespace(command=lambda c,timeout=30:self.command(c,timeout=timeout,environment=env))
        context=SimpleNamespace(env=env,runner=runner,write=lambda name,data:self.write('retained-recovery/'+name,data))
        module(ROOT/'scripts/check-ingress-recovery.py').wait_for_ingress(context,120)
        self.result['retainedRestoredAndHealthy']=True

    def finalize(self):
        def attempt(name,action):
            try:action();return True
            except Exception as error:
                self.result.update(status='failed');self.result.setdefault('cleanupFailures',[]).append({'stage':name,'errorType':type(error).__name__});return False
        try:
            if self.temp_attempted:
                if attempt('fixture',self.cleanup_fixture) and attempt('kind',self.cleanup_cluster):attempt('vm',self.cleanup_vm)
                if not self.temp_deleted:attempt('temporary-stop',self.stop_temporary)
        finally:
            try:
                attempt('restore-retained',self.restore_retained)
                if hasattr(self,'initial_profiles'):
                    def check_profiles():
                        profiles=self.profiles();current={p['name']:p.get('status') for p in profiles}
                        self.write('profile-inventory-after.json',inventory_summary(profiles,self.args.retained_profile,self.args.profile))
                        require(all(current.get(name)==status for name,status in self.initial_profiles.items()),'An original profile running/stopped state changed')
                        require(not (set(current)-set(self.initial_profiles)-{self.args.profile}),'Unexpected profile appeared')
                    attempt('profile-preservation',check_profiles)
            finally:
                lock=getattr(self,'retained_lock',None)
                if lock:lock.close()
                self.result['temporaryProfileDeleted']=self.temp_deleted


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--profile',required=True)
    parser.add_argument('--cache-dir',type=Path,required=True)
    parser.add_argument('--retained-profile',default='helmsman')
    parser.add_argument('--go-bin',type=Path,required=True)
    parser.add_argument('--buildx-plugin',type=Path,required=True)
    args=parser.parse_args();run=Reproduction(args)
    previous=signal.signal(signal.SIGTERM,interrupted)
    try:run.prepare();run.execute()
    except Exception as error:run.result.update(status='failed',errorType=type(error).__name__,error=run.safe(error))
    finally:
        signal.signal(signal.SIGTERM,signal.SIG_IGN)
        try:
            run.finalize()
            if run.output_created:
                run.result['completedAt']=now();run.write('commands.json',run.commands);run.write('result.json',run.result)
        finally:signal.signal(signal.SIGTERM,previous)
    if run.result['status']!='passed':raise SystemExit('FAIL: local reproduction; inspect sanitized evidence and preserved state')
    print('PASS: fresh local ARM64 configuration-release/revert reproduction; native AMD64 gate remains open')


if __name__=='__main__':main()
