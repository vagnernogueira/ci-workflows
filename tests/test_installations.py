from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from scripts import audit, installations as inst

ROOT = Path(__file__).resolve().parents[1]
REPO = 'owner/app'
SHA = 'a' * 40
NOW = datetime(2026, 12, 21, 12, tzinfo=timezone.utc)
IMAGE = 'sha256:' + 'c' * 64
DATA = {'components': [{'id': 'cli', 'tagPrefix': 'v', 'profile': 'cli'}]}


def hexdigest(payload):
    return hashlib.sha256(payload).hexdigest()


class FakeHost(inst.Host):
    """Release v1.0.0 com binário, pacote e imagem; estado de systemd, podman e /proc simulado."""

    def __init__(self, folder):
        self.root = Path(folder)
        self.proc = self.root / 'proc'
        self.binary = b'\x7fELF tool 1.0.0'
        files = {'app.py': b'print(1)\n', 'lib/core.py': b'x = 1\n', 'install.sh': b'#!/bin/sh\n',
                 'bundle.json': json.dumps({'tag': 'v1.0.0', 'commit': SHA}).encode()}
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w') as archive:
            for name, payload in files.items():
                archive.writestr(name, payload)
        self.zip = buffer.getvalue()
        self.files = files
        self.manifest = {'tag': 'v1.0.0', 'version': '1.0.0', 'sha': SHA,
                         'outputs': ['tool-linux-x64', 'pkg.zip'], 'images': {'site': 'ghcr.io/owner/app@' + IMAGE}}
        self.payloads = {'tool-linux-x64': self.binary, 'pkg.zip': self.zip}
        self.publish()
        self.units = [{'ActiveState': 'active', 'SubState': 'running', 'MainPID': '4242'}]
        self.state = (IMAGE, True)
        self.calls = []
        self.install()

    def publish(self):
        manifest = json.dumps(self.manifest).encode()
        sums = ''.join(f'{hexdigest(p)}  {n}\n' for n, p in {**self.payloads, 'delivery-release.json': manifest}.items())
        self.release = {**self.payloads, 'delivery-release.json': manifest, 'SHA256SUMS': sums.encode()}

    def install(self):
        tool = self.root / 'bin/tool'
        tool.parent.mkdir(parents=True)
        tool.write_bytes(self.binary)
        pkg = self.root / 'share/pkg/v1.0.0'
        for name in ('app.py', 'lib/core.py'):
            (pkg / name).parent.mkdir(parents=True, exist_ok=True)
            (pkg / name).write_bytes(self.files[name])
        (pkg / '.venv/bin').mkdir(parents=True)
        (pkg / '.venv/bin/python').write_bytes(b'venv')
        (pkg / 'lib/__pycache__').mkdir()
        (pkg / 'lib/__pycache__/core.pyc').write_bytes(b'cache')
        (self.root / 'bin/pkg').write_text(f'#!/bin/sh\nexec {pkg}/.venv/bin/python {pkg}/app.py "$@"\n')
        (self.proc / '4242').mkdir(parents=True)
        os.symlink(tool, self.proc / '4242/exe')

    def api(self, repo, path):
        self.calls.append(path)
        if path == 'commits/refs/tags/v1.0.0':
            return {'sha': SHA}
        if path == 'releases/tags/v1.0.0':
            return {'tag_name': 'v1.0.0', 'draft': False,
                    'assets': [{'name': n, 'state': 'uploaded', 'digest': 'sha256:' + hexdigest(p)}
                               for n, p in self.release.items()]}
        raise inst.subprocess.CalledProcessError(1, ['gh', 'api', path])

    def download(self, repo, tag, name):
        return self.release[name]

    def unit(self, name):
        return self.units.pop(0) if len(self.units) > 1 else self.units[0]

    def container(self, name):
        return self.state

    def run(self, *args, binary=False):
        raise AssertionError('nenhum comando real nos testes')


class Installations(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder)
        self.host = FakeHost(self.folder)
        root = self.host.root
        self.targets = [
            {'type': 'binary', 'path': str(root / 'bin/tool'), 'artifact': 'tool-linux-x64',
             'version': '1.0.0', 'service': 'tool.service'},
            {'type': 'package', 'path': str(root / 'share/pkg/v1.0.0'), 'artifact': 'pkg.zip', 'version': '1.0.0',
             'launcher': str(root / 'bin/pkg'), 'launcherExec': ['{path}/.venv/bin/python', '{path}/app.py', '$@'],
             'ignore': ['.venv', '__pycache__'],
             'packageOnly': ['install.sh', 'bundle.json']},
            {'type': 'container', 'artifact': 'site', 'version': '1.0.0', 'container': 'site'},
        ]

    def run_audit(self, targets=None, current='1.0.0'):
        return inst.audit(REPO, self.targets if targets is None else targets, DATA, {'cli': current}, NOW, self.host)

    def codes(self, items):
        return {i['code'] for i in items}

    def test_matching_installations(self):
        self.assertEqual(self.run_audit(), [])
        self.assertEqual(self.host.calls.count('releases/tags/v1.0.0'), 1)

    def test_outdated_version(self):
        items = self.run_audit(current='1.1.0')
        self.assertEqual(self.codes(items), {'INSTALL_VERSION_OUTDATED'})
        self.assertEqual(len(inst.failures(items)), 3)

    def test_modified_files(self):
        (self.host.root / 'bin/tool').write_bytes(b'patched')
        pkg = self.host.root / 'share/pkg/v1.0.0'
        (pkg / 'app.py').write_bytes(b'print(2)\n')
        (pkg / 'extra.py').write_bytes(b'')
        (pkg / 'lib/core.py').unlink()
        items = self.run_audit()
        self.assertTrue({'INSTALL_CONTENT_MISMATCH', 'INSTALL_CONTENT_EXTRA', 'INSTALL_CONTENT_MISSING'} <= self.codes(items))
        files = {i['code']: i.get('files') for i in items if i.get('files')}
        os.symlink('/inexistente', pkg / 'lib/core.py')
        self.assertIn('INSTALL_CONTENT_MISMATCH', self.codes(self.run_audit([self.targets[1]])))
        self.assertEqual(files, {'INSTALL_CONTENT_MISMATCH': ['app.py'], 'INSTALL_CONTENT_EXTRA': ['extra.py'],
                                 'INSTALL_CONTENT_MISSING': ['lib/core.py']})

    def test_launcher_checked_apart_from_package(self):
        launcher = self.host.root / 'bin/pkg'
        pkg = self.host.root / 'share/pkg/v1.0.0'
        good = launcher.read_text()
        cases = [
            'exec /outro/v0.9.0/.venv/bin/python /outro/v0.9.0/app.py "$@"\n',
            f'#!/bin/sh\n# exec {pkg}/.venv/bin/python {pkg}/app.py "$@"\nexec /outro/app.py "$@"\n',
            f'exec /outro/app.py "$@"  # {pkg}/app.py\n',
            good + 'rm -rf /tmp/x\n',
            f'{pkg}/.venv/bin/python {pkg}/app.py "$@"\n',
            f'exec {pkg}/.venv/bin/python -c pwn {pkg}/app.py "$@"\n',
            'exec "unterminated\n',
        ]
        for text in cases:
            launcher.write_text(text)
            with self.subTest(text=text):
                self.assertEqual(self.codes(self.run_audit([self.targets[1]])), {'INSTALL_LAUNCHER_MISMATCH'})
        launcher.write_text(good)
        (pkg / '.venv/bin/python').unlink()
        items = self.run_audit([self.targets[1]])
        self.assertEqual(self.codes(items), {'INSTALL_LAUNCHER_MISMATCH'})
        self.assertIn('ausentes', items[0]['reason'])
        launcher.unlink()
        self.assertEqual(self.codes(self.run_audit([self.targets[1]])), {'INSTALL_MISSING'})

    def test_inactive_service_and_container(self):
        self.host.units = [{'ActiveState': 'inactive', 'SubState': 'dead', 'MainPID': '0'}]
        self.host.state = (IMAGE, False)
        items = self.run_audit()
        self.assertEqual([i['code'] for i in items], ['INSTALL_SERVICE_INACTIVE'] * 2)

    def test_stale_process(self):
        old = self.host.root / 'old-tool'
        old.write_bytes(self.host.binary)
        exe = self.host.proc / '4242/exe'
        exe.unlink()
        os.symlink(old, exe)
        items = self.run_audit()
        self.assertEqual(self.codes(items), {'INSTALL_PROCESS_STALE'})
        self.assertIn('coincide com', items[0]['reason'])

    def test_pid_changed_during_read(self):
        self.host.units = [{'ActiveState': 'active', 'SubState': 'running', 'MainPID': '4242'},
                           {'ActiveState': 'active', 'SubState': 'running', 'MainPID': '5000'}]
        self.assertEqual(self.codes(self.run_audit()), {'INSTALL_EVIDENCE_UNSTABLE'})

    def test_valid_and_expired_exception(self):
        valid = {'covers': 'version', 'reason': 'Aguarda janela de manutenção', 'expires': '2026-12-31'}
        targets = [dict(t, exception=valid) for t in self.targets]
        items = self.run_audit(targets, current='1.1.0')
        self.assertEqual(self.codes(items), {'INSTALL_VERSION_EXCEPTED'})
        self.assertEqual(inst.failures(items), [])
        self.assertEqual(self.codes(self.run_audit(targets)), {'INSTALL_EXCEPTION_UNUSED'})
        expired = [dict(t, exception=dict(valid, expires='2026-12-20')) for t in self.targets]
        self.assertEqual(self.codes(self.run_audit(expired, current='1.1.0')),
                         {'INSTALL_EXCEPTION_EXPIRED', 'INSTALL_VERSION_OUTDATED'})
        self.assertEqual(self.codes(self.run_audit(expired)), {'INSTALL_EXCEPTION_EXPIRED'})

    def test_exception_keeps_integrity_and_availability(self):
        valid = {'covers': 'version', 'reason': 'Aguarda janela de manutenção', 'expires': '2026-12-31'}
        targets = [dict(t, exception=valid) for t in self.targets]
        (self.host.root / 'share/pkg/v1.0.0/app.py').write_bytes(b'changed')
        self.host.units = [{'ActiveState': 'failed', 'SubState': 'failed', 'MainPID': '0'}]
        self.host.state = ('sha256:' + 'd' * 64, True)
        items = self.run_audit(targets, current='1.1.0')
        self.assertEqual({i['code'] for i in inst.failures(items)},
                         {'INSTALL_CONTENT_MISMATCH', 'INSTALL_SERVICE_INACTIVE'})
        self.assertIn('INSTALL_VERSION_EXCEPTED', self.codes(items))

    def test_release_evidence(self):
        self.host.manifest['sha'] = 'b' * 40
        self.host.publish()
        items = self.run_audit()
        self.assertEqual({i['code'] for i in items}, {'INSTALL_RELEASE_INVALID'})
        self.host.manifest['sha'] = SHA
        self.host.publish()
        self.host.release['SHA256SUMS'] = f'{"0" * 64}  tool-linux-x64\n'.encode()
        self.assertIn('INSTALL_RELEASE_INVALID', self.codes(self.run_audit()))
        missing = [dict(self.targets[0], version='9.9.9')]
        self.assertIn('INSTALL_QUERY_FAILED', self.codes(self.run_audit(missing, current='9.9.9')))

    def repack(self, files):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w') as archive:
            for name, payload in files.items():
                archive.writestr(name, payload)
        self.host.payloads['pkg.zip'] = buffer.getvalue()
        self.host.publish()

    def test_bundle_must_match_tag(self):
        bundles = {'commit': json.dumps({'tag': 'v1.0.0', 'commit': 'f' * 40}),
                   'tag': json.dumps({'tag': 'v0.9.0', 'commit': SHA}), 'list': '[]'}
        for case, bundle in bundles.items():
            self.repack(dict(self.host.files, **{'bundle.json': bundle.encode()}))
            with self.subTest(case=case):
                items = self.run_audit([self.targets[1]])
                self.assertEqual(self.codes(items), {'INSTALL_RELEASE_INVALID'})
                self.assertIn('bundle.json diverge', items[0]['reason'])

    def test_bundle_is_required(self):
        self.repack({n: p for n, p in self.host.files.items() if n != 'bundle.json'})
        items = self.run_audit([self.targets[1]])
        self.assertEqual(self.codes(items), {'INSTALL_RELEASE_INVALID'})
        self.assertIn('sem bundle.json', items[0]['reason'])

    def test_legacy_inventory_is_informative(self):
        self.assertEqual([i['code'] for i in inst.audit(REPO, None, DATA, {}, NOW, self.host)], ['INSTALL_UNREGISTERED'])
        incomplete = [{'type': 'binary', 'path': '~/.local/bin/tool'}, {'path': '~/.local/bin/x'}]
        items = inst.audit(REPO, incomplete, DATA, {}, NOW, self.host)
        self.assertEqual([i['code'] for i in items], ['INSTALL_INCOMPLETE'] * 2)
        self.assertEqual(inst.failures(items), [])
        self.assertEqual(self.host.calls, [])
        self.assertEqual(inst.audit(REPO, [], DATA, {}, NOW, self.host), [])

    def test_invalid_inventory(self):
        bad = [{'type': 'binary', 'path': 'relative', 'artifact': 'x', 'version': '1.0'},
               {'type': 'snap', 'artifact': 'x', 'version': '1.0.0'},
               dict(self.targets[2], exception={'covers': 'integrity', 'reason': 'curta', 'expires': 'amanhã'}),
               dict(self.targets[2], service='site.service'),
               {k: v for k, v in self.targets[1].items() if k != 'launcherExec'},
               dict(self.targets[1], launcherExec='exec x')]
        items = inst.audit(REPO, bad, DATA, {}, NOW, self.host)
        self.assertEqual([i['code'] for i in items], ['INSTALL_INVALID'] * 6)
        self.assertIn('exception.covers', items[2]['reason'])
        self.assertEqual(inst.audit(REPO, {'type': 'binary'}, DATA, {}, NOW, self.host)[0]['code'], 'INSTALL_INVALID')
        multi = {'components': DATA['components'] + [{'id': 'web', 'tagPrefix': 'web-v'}]}
        items = inst.audit(REPO, self.targets[:1], multi, {}, NOW, self.host)
        self.assertEqual(self.codes(items), {'INSTALL_INVALID'})

    def test_audit_integration(self):
        contract = (ROOT / 'examples/mixed/delivery.json').read_text()
        files = {'delivery.json': contract, 'versions/cli.txt': '1.0.0\n', 'versions/site.txt': '1.0.0\n'}
        tree = {'tree': [{'path': p} for p in files]}
        def api(repo, path):
            return {'sha': SHA} if path == 'commits/HEAD' else tree
        sink = []
        with patch.object(audit, 'api', api), patch.object(audit, 'source', lambda r, s, p: files[p]), \
                patch.object(audit, 'published', lambda *a: None), \
                patch.object(audit.installations, 'audit', return_value=[
                    inst.note('INSTALL_UNREGISTERED', 'informativo'), inst.note('INSTALL_MISSING', 'x: ausente')]) as check:
            findings = audit.inspect_repo(REPO, {'installation': ['marcador']}, 'pin', sink)
        args = check.call_args.args
        self.assertEqual((args[0], args[1]), (REPO, ['marcador']))
        self.assertEqual(set(args[3]), {c['id'] for c in json.loads(contract)['components']})
        self.assertEqual([i['code'] for i in sink], ['INSTALL_UNREGISTERED', 'INSTALL_MISSING'])
        self.assertIn('x: ausente', findings)
        self.assertNotIn('informativo', findings)


if __name__ == '__main__':
    unittest.main()
