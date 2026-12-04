#!/usr/bin/env python3
"""Run the full local ARM64 recovery profile in an owned disposable Colima VM.

Reuses the fresh-reproduction ownership, cleanup and retained-demo restoration
contract. This provides Mac evidence, never a native AMD64 or cloud gate pass.
"""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('mac_recovery_reproduction', ROOT / 'scripts/check-local-reproduction.py')
REPRO = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(REPRO)
require = REPRO.require


BROWSER_ENVIRONMENT_KEYS = {'PATH', 'HOME', 'USER', 'LOGNAME', 'TMPDIR', 'LANG', 'LC_ALL'}


def validate_browser(binary, record=None):
    binary = binary.resolve()
    require(binary.is_file() and os.access(binary, os.X_OK), 'An executable native capture browser is required')

    def probe(stage, command, timeout, check=None):
        receipt = {'stage': stage, 'startedAt': REPRO.now(), 'timeoutSeconds': timeout,
                   'environmentPolicy': 'standard-host-variable-allowlist', 'status': 'failed'}
        try:
            try:
                result = REPRO.run_isolated(command, cwd=ROOT,
                    env={key:value for key,value in os.environ.items() if key in BROWSER_ENVIRONMENT_KEYS}, timeout=timeout)
            except subprocess.TimeoutExpired:
                receipt['timedOut'] = True
                raise REPRO.ReproductionError('Native browser probe exceeded its deadline') from None
            receipt.update(exitCode=result.returncode, stdoutBytes=len(result.stdout.encode()), stderrBytes=len(result.stderr.encode()))
            if result.returncode < 0:receipt['exitSignal'] = -result.returncode
            require(result.returncode == 0, 'Native browser probe failed')
            if check:check(result.stdout)
            receipt['status'] = 'passed'
            return result.stdout.strip()
        except BaseException as error:
            receipt['errorType'] = type(error).__name__
            raise
        finally:
            receipt['completedAt'] = REPRO.now()
            if record:record(receipt)

    def architecture(value):
        require('Mach-O' in value and 'arm64' in value, 'Capture browser must contain native macOS ARM64 code')
    probe('browser-architecture', ['file', str(binary)], 10, architecture)
    version = probe('browser-version', [str(binary), '--version'], 15)
    with tempfile.TemporaryDirectory(prefix='helmsman-browser-probe-') as directory:
        output = Path(directory) / 'probe.png'
        def captured(_):
            require(output.is_file() and output.stat().st_size > 1000 and output.read_bytes().startswith(b'\x89PNG\r\n\x1a\n'),
                    'Native browser did not produce a real PNG capture')
        probe('browser-png', [str(binary), '--headless', '--no-sandbox', '--disable-gpu', '--no-first-run',
               '--disable-background-networking', '--user-data-dir=' + str(Path(directory) / 'profile'),
               '--window-size=800,600', '--timeout=10000', '--screenshot=' + str(output),
               'data:text/html,<html><body><h1>Helmsman capture probe</h1></body></html>'], 25, captured)
    return {'binarySha256': REPRO.digest(binary), 'version': version, 'architecture': 'darwin-arm64', 'captureProbe': 'passed'}


class MacRecovery(REPRO.Reproduction):
    def __init__(self, args):
        super().__init__(args)
        self.result['scope'] = 'Local ARM64 Mac monitoring/HPA/capacity/ingress recovery; not native AMD64 replay'
        self.result['requestedVMCPUs'] = args.vm_cpus
        self.result['requestedVMMemoryGiB'] = args.vm_memory_gib
        self.preflight_stages = []

    def record_preflight(self, receipt):
        self.__dict__.setdefault('preflight_stages', []).append(receipt)
        if receipt['status'] == 'failed' and hasattr(self, 'result'):
            self.result.setdefault('failedStage', receipt['stage'])
            self.result.setdefault('errorType', receipt.get('errorType', 'ReproductionError'))

    def preflight_step(self, name, action):
        receipt = {'stage': name, 'startedAt': REPRO.now(), 'status': 'failed'}
        try:
            value = action();receipt['status'] = 'passed';return value
        except BaseException as error:
            receipt['errorType'] = type(error).__name__;raise
        finally:
            receipt['completedAt'] = REPRO.now();self.record_preflight(receipt)

    def validate_preflight_request(self):
        REPRO.validate_vm_cpus(self.args.vm_cpus)
        REPRO.validate_vm_memory_gib(self.args.vm_memory_gib)
        REPRO.validate_profile(self.args.profile, self.args.retained_profile)
        raw = self.args.output.absolute()
        require(raw == self.output and not any(path.is_symlink() for path in (raw, *raw.parents)),
                'Evidence output must be unlinked without path traversal')
        cache = ROOT / '.cache'
        require(self.output.is_relative_to(cache), 'Mac recovery evidence must be under root .cache')
        parts = self.output.relative_to(cache).parts
        require(parts and re.fullmatch(r'mac-recovery(?:-[a-z0-9-]+)?', parts[0]) and
                (len(parts) > 1 or parts[0] != 'mac-recovery') and
                all(re.fullmatch(r'attempt-[a-z0-9-]+', part) for part in parts[1:]),
                'Use a dedicated mac-recovery/attempt-... evidence directory')
        require(not self.output.exists(), 'Use a fresh evidence directory')

    def preserve_early_failure(self):
        if self.output_created or self.result['status'] != 'failed':return
        try:
            self.validate_preflight_request()
            # Exclusive leaf reservation cannot overwrite an older attempt.
            self.output.mkdir(parents=True, exist_ok=False)
        except (OSError, RuntimeError):
            self.result['evidenceNotWritten'] = 'Fresh safe output reservation was rejected'
            return
        self.output_created = True
        self.result['earlyPreflightFailure'] = True

    def check_host_space(self):
        required=16*(1<<30)
        self.result['requiredFreeBytes']=required
        available=shutil.disk_usage(ROOT).free
        self.result['availableFreeBytes']=available
        require(available>=required,
                f'Host free space is {available} bytes; requires at least {required} bytes '
                'for local VM/image/swap headroom (a preflight threshold, not a guarantee)')

    def prepare(self):
        REPRO.validate_vm_cpus(self.args.vm_cpus)
        REPRO.validate_vm_memory_gib(self.args.vm_memory_gib)
        require(not any(value for key, value in os.environ.items() if key == 'CI' or key.startswith('GITHUB_')),
                'This wrapper is for local Mac execution, never hosted CI')
        self.preflight_step('host-free-space',self.check_host_space)
        self.preflight_step('browser-executable', lambda: require(
            self.args.chrome_binary.is_file() and os.access(self.args.chrome_binary, os.X_OK),
            '--chrome-binary must name an executable native capture browser'))
        self.result['browser'] = validate_browser(self.args.chrome_binary, record=self.record_preflight)
        self.preflight_step('repository-preparation', super().prepare)

    def execute(self):
        cpu_count=REPRO.validate_vm_cpus(self.args.vm_cpus)
        memory_gib=REPRO.validate_vm_memory_gib(self.args.vm_memory_gib)
        self.result['requestedVMCPUs']=cpu_count
        self.result['requestedVMMemoryGiB']=memory_gib
        self.start_environment(memory_gib=memory_gib,cpu_count=cpu_count)
        lock = json.loads((self.checkout / 'deploy/platform/monitoring/image-lock.json').read_text())
        for name, item in lock['images'].items():
            reference = item['image']
            require(re.fullmatch(r'[a-z0-9./_-]+:[A-Za-z0-9._-]+@sha256:[a-f0-9]{64}', reference) and
                    'linux/arm64' in item['platforms'], 'Expected pinned ARM64 monitoring dependencies')
            self.require_temp_owner()
            self.command(['docker', 'exec', 'helmsman-control-plane', 'ctr', '-n', 'k8s.io', 'images', 'pull', reference],
                         'monitoring-image-' + name, 600)
        runtime_output = self.checkout / '.cache/mac-performance'
        try:
            self.command(['python3', 'scripts/run-mac-performance.py', '--output', str(runtime_output),
                          '--chrome-binary', str(self.args.chrome_binary.resolve())],
                         'mac-performance', 3600, cwd=self.checkout, isolated=True)
        finally:
            if runtime_output.exists():
                require(runtime_output.is_dir() and not runtime_output.is_symlink() and
                        not any(path.is_symlink() for path in runtime_output.rglob('*')), 'Refusing linked runtime evidence')
                shutil.copytree(runtime_output, self.output / 'performance')
        performance = json.loads((self.output / 'performance/result.json').read_text())
        require(performance.get('status') == 'passed' and performance.get('nativeAmd64GateClosed') is False and
                performance.get('hostedExecution') is False and type(performance.get('finalBusinessSuiteInvocations')) is int and
                performance['finalBusinessSuiteInvocations'] == 1 and performance.get('capacity', {}).get('evidenceComplete') is True and
                performance.get('grafanaSqlite', {}).get('journalMode') == 'wal' and
                all(type(performance.get('grafanaSqlite', {}).get(k)) is int and performance['grafanaSqlite'][k] == 2
                    for k in ('writeVersion', 'readVersion')) and
                performance.get('ingressRecovery', {}).get('status') == 'passed',
                'Mac recovery evidence is failed, incomplete or incorrectly scoped')
        self.result.update(status='passed', performance=performance, temporaryEngineId=self.temp_engine)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--profile', required=True)
    parser.add_argument('--cache-dir', type=Path, required=True)
    parser.add_argument('--retained-profile', default='helmsman')
    parser.add_argument('--go-bin', type=Path, required=True)
    parser.add_argument('--buildx-plugin', type=Path, required=True)
    parser.add_argument('--chrome-binary', type=Path, required=True)
    parser.add_argument('--vm-cpus', type=int, choices=(4,6), default=4,
                        help='Disposable VM CPUs for the bounded local experiment (default: 4)')
    parser.add_argument('--vm-memory-gib', type=int, choices=(3,4), default=4,
                        help='Disposable VM memory GiB for the bounded local experiment (default: 4)')
    run = MacRecovery(parser.parse_args())
    previous = signal.signal(signal.SIGTERM, REPRO.interrupted)
    try:
        run.preflight_step('request-guards', run.validate_preflight_request)
        run.prepare()
        run.execute()
    except Exception as error:
        run.result.update(status='failed', errorType=type(error).__name__, error=run.safe(error))
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            run.preserve_early_failure()
            run.finalize()
            if run.output_created:
                run.result['completedAt'] = REPRO.now()
                run.write('preflight-stages.json', run.preflight_stages)
                run.write('commands.json', run.commands)
                run.write('result.json', run.result)
        finally:
            signal.signal(signal.SIGTERM, previous)
    if run.result['status'] != 'passed':
        raise SystemExit('FAIL: Mac recovery; inspect sanitized evidence and preserved state')
    print('PASS: full Mac recovery profile; native AMD64 gate remains open')


if __name__ == '__main__':
    main()
