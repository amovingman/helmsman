#!/usr/bin/env python3
"""Prepare only pinned public ARM64 dependencies for the local reproduction VM.

Uses an explicitly selected local Docker socket and empty credential config.
Never builds/copies application images, starts containers, or contacts AWS APIs.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from urllib.parse import urlsplit

ROOT=Path(__file__).resolve().parents[1]


def yaml(path):
    return json.loads(subprocess.check_output(['ruby','-ryaml','-rjson','-e','puts JSON.generate(YAML.load_file(ARGV[0], aliases: true))',str(path)],text=True))


def references():
    bases=json.loads((ROOT/'containers/base-images.json').read_text())
    node=yaml(ROOT/'deploy/platform/local/kind.yaml')['nodes'][0]['image']
    lock=json.loads((ROOT/'deploy/platform/local/image-lock.json').read_text())
    public=[item['image'] for item in lock.values() if isinstance(item,dict) and 'image' in item]
    for item in yaml(ROOT/'deploy/argocd/core/kustomization.yaml')['images']:
        public.append(item.get('newName',item['name'])+':'+item['newTag']+'@'+item['digest'])
    groups={'dockerReferences':[bases['go'],bases['runtime'],node],'nodePlatformReferences':public}
    allowed=('golang:','gcr.io/distroless/static-debian13:','kindest/node:', 'traefik:',
             'registry.k8s.io/metrics-server/metrics-server:', 'quay.io/argoproj/argocd:', 'docker.io/library/redis:')
    for values in groups.values():
        for value in values:
            if not value.startswith(allowed) or not re.fullmatch(r'[^\s@]+@sha256:[a-f0-9]{64}',value):
                raise ValueError('Only selected immutable public dependency references are allowed')
    if len(groups['dockerReferences'])!=3 or len(groups['nodePlatformReferences'])!=4:
        raise ValueError('Expected three build/node and four platform dependencies')
    return groups


def sha(path):
    result=hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda:stream.read(8*1024*1024),b''):result.update(block)
    return result.hexdigest()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',required=True,type=Path)
    parser.add_argument('--docker-host',required=True,help='Explicit owned local unix:///.../docker.sock')
    args=parser.parse_args();output=args.output.resolve();logs=output.with_name(output.name+'-logs')
    socket=urlsplit(args.docker_host)
    if socket.scheme!='unix' or socket.netloc or not socket.path.startswith('/') or socket.query or socket.fragment:
        parser.error('Select an explicit local Unix Docker socket')
    if not output.is_relative_to((ROOT/'.cache').resolve()) or output.exists() or logs.exists():
        parser.error('Choose a fresh output directory under project .cache')
    groups=references();output.mkdir(parents=True);logs.mkdir()
    manifest={'platform':'linux/arm64',**groups,'files':[],'applicationImagesCopied':False,
              'scope':'Pinned public dependency content cache; no application state or private registry credentials',
              'provenance':'Anonymous public pulls by immutable digest into an existing local engine, then native Docker archives; canonical names/indexes may be re-resolved during reproduction'}
    environment={k:v for k,v in os.environ.items() if k in {'PATH','HOME','TMPDIR','LANG','LC_ALL','SYSTEMROOT'}}
    with tempfile.TemporaryDirectory(prefix='repro-cache-config-',dir=ROOT/'.cache') as private:
        Path(private,'config.json').write_text('{"auths":{}}\n')
        environment.update(DOCKER_HOST=args.docker_host,DOCKER_CONFIG=private)
        manifest['engineId']=subprocess.check_output(['docker','info','--format','{{.ID}}'],env=environment,text=True,timeout=20).strip()
        for index,ref in enumerate(sum(groups.values(),[]),1):
            print('Preparing public dependency '+str(index)+'/7',flush=True)
            with (logs/('pull-'+str(index)+'.txt')).open('w') as stream:
                subprocess.run(['docker','pull','--platform','linux/arm64',ref],env=environment,stdout=stream,stderr=subprocess.STDOUT,check=True,timeout=300)
        for key,kind,name in [('dockerReferences','docker','public-docker-images.tar'),('nodePlatformReferences','node-platform','public-node-images.tar')]:
            path=output/name
            with (logs/('export-'+kind+'.txt')).open('w') as stream:
                subprocess.run(['docker','image','save','--platform','linux/arm64','--output',str(path),*groups[key]],env=environment,stdout=stream,stderr=subprocess.STDOUT,check=True,timeout=600)
            manifest['files'].append({'file':name,'kind':kind,'sha256':sha(path),'bytes':path.stat().st_size})
    (output/'manifest.json').write_text(json.dumps(manifest,indent=2)+'\n')
    print('PASS: two public dependency archives; no application images or credentials copied')


if __name__=='__main__':main()
