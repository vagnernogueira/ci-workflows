"""Transições de Node em PRs, comparadas com a base real em um Git temporário."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

from scripts import delivery as d

ROOT = Path(__file__).resolve().parents[1]
NODE = {'nodeVersion': '24.9.9', 'nodeUpdates': 'minor'}
REASON = 'Projeto migrou para Python; make check e a matriz nativa cobrem os pacotes'
# Matriz nativa do llama-cli com companheiros em três sistemas.
LLAMA = {
    'schemaVersion': 1, 'nodeVersion': '24.24.0', 'nodeUpdates': 'minor', 'branch': 'main',
    'components': [{
        'id': 'cli', 'profile': 'cli', 'tagPrefix': 'v',
        'outputs': ['llama-linux-x64', 'llama-linux-x64.sha256', 'llama-darwin-arm64',
                    'llama-darwin-arm64.sha256', 'llama-win-x64.exe', 'llama-win-x64.exe.sha256',
                    'llama-win-x64', 'llama-win-x64.sha256', 'skills.tar.gz', 'skills.tar.gz.sha256'],
        'runners': {'llama-darwin-arm64': 'macos-15', 'llama-win-x64.exe': 'windows-2025'},
        'companions': {
            'llama-linux-x64.sha256': 'llama-linux-x64', 'skills.tar.gz': 'llama-linux-x64',
            'skills.tar.gz.sha256': 'llama-linux-x64',
            'llama-darwin-arm64.sha256': 'llama-darwin-arm64',
            'llama-win-x64.exe.sha256': 'llama-win-x64.exe', 'llama-win-x64': 'llama-win-x64.exe',
            'llama-win-x64.sha256': 'llama-win-x64.exe'}}]}


class Transitions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        shutil.copytree(ROOT / 'examples/mixed', Path(tmp.name) / 'repo',
                        ignore=shutil.ignore_patterns('dist'))
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(Path(tmp.name) / 'repo')
        self.mixed = json.loads(Path('delivery.json').read_text())
        Path('.github/workflows').mkdir(parents=True)
        Path(d.CALLER).write_text((ROOT / 'examples/callers/delivery.yml').read_text())
        d.git('init', '-q', '-b', 'main')

    def commit(self, contract, caller=None):
        if contract is None:
            Path('delivery.json').unlink(missing_ok=True)
        else:
            Path('delivery.json').write_text(json.dumps(contract, indent=2))
        if caller:
            Path(d.CALLER).write_text(caller)
        d.git('add', '-A')
        d.git('-c', 'user.name=Fixture', '-c', 'user.email=test@example.org',
              '-c', 'commit.gpgSign=false', 'commit', '-qm', 'step', '--allow-empty')
        return d.git('rev-parse', 'HEAD')

    def review(self, before, after, caller=None, **env):
        base = self.commit(before)
        head = self.commit(after, caller)
        return d.pull_request(d.read_contract(Path('delivery.json')), base, head, env)

    def test_adoption_and_policy(self):
        node = dict(self.mixed, **NODE)
        for before in [self.mixed, None, dict(node, nodeUpdates='patch'),
                       dict(node, nodeVersion='24.9.8'), {k: v for k, v in node.items() if k != 'nodeUpdates'}]:
            with self.subTest(before=before):
                rows = self.review(before, node)['review']
                self.assertEqual([(r['component'], r['output']) for r in rows],
                                 [('site', 'backend'), ('site', 'frontend'),
                                  ('cli', 'tool.pyz'), ('cli', 'tool.tar.gz')])
        self.assertEqual(self.review(node, node), {})
        self.assertEqual(len(self.review(node, node, ALL_NODE_PRS='true')['review']), 4)

    def test_python_without_node(self):
        self.assertEqual(self.review(self.mixed, self.mixed), {})
        self.assertEqual(self.review(None, self.mixed), {})
        self.assertEqual(self.review(self.mixed, self.mixed, ALL_NODE_PRS='true'), {})
        self.assertEqual(self.review(self.mixed, self.mixed, caller='jobs: {}\n'), {})

    def test_caller_change(self):
        node = dict(self.mixed, **NODE)
        caller = Path(d.CALLER).read_text().replace('validate:\n', 'validate:\n    with:\n      all-node-prs: false\n', 1)
        self.assertEqual(len(self.review(node, node, caller=caller)['review']), 4)
        base = self.commit(node)
        Path(d.CALLER).unlink()
        head = self.commit(node)
        self.assertEqual(len(d.pull_request(node, base, head, {})['review']), 4)

    def test_removal(self):
        node = dict(self.mixed, **NODE)
        with self.assertRaisesRegex(ValueError, 'implícita'):
            self.review(node, self.mixed)
        with self.assertRaisesRegex(ValueError, 'implícita'):
            self.review(dict(node, nodeUpdates='manual'), self.mixed)
        result = self.review(node, self.mixed, ALLOW_NODE_REMOVAL=REASON)
        self.assertEqual(result['nodeRemoval'], REASON)
        self.assertEqual(len(result['review']), 4)
        for reason in ['curto', 'x' * 501, REASON + '\nsegunda linha', '   ']:
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, 'justificativa'):
                self.review(node, self.mixed, ALLOW_NODE_REMOVAL=reason)
        with self.assertRaisesRegex(ValueError, 'all-node-prs'):
            self.review(node, self.mixed, ALLOW_NODE_REMOVAL=REASON, ALL_NODE_PRS='true')

    def test_improper_signal(self):
        node = dict(self.mixed, **NODE)
        for before, after in [(self.mixed, self.mixed), (node, node), (self.mixed, node),
                              (None, self.mixed), (None, node)]:
            with self.subTest(before=before, after=after), self.assertRaisesRegex(ValueError, 'retire o sinal'):
                self.review(before, after, ALLOW_NODE_REMOVAL=REASON)
        with self.assertRaisesRegex(ValueError, 'Invalid PR base'):
            d.pull_request(node, 'main', 'a' * 40, {})

    def test_unreadable_base(self):
        node = dict(self.mixed, **NODE)
        for broken in ['{', '[]']:
            Path('delivery.json').write_text(broken)
            d.git('add', '-A')
            d.git('-c', 'user.name=Fixture', '-c', 'user.email=test@example.org',
                  '-c', 'commit.gpgSign=false', 'commit', '-qm', 'broken')
            base = d.git('rev-parse', 'HEAD')
            head = self.commit(node)
            with self.subTest(broken=broken):
                self.assertEqual(len(d.pull_request(node, base, head, {})['review']), 4)
                with self.assertRaisesRegex(ValueError, 'retire o sinal'):
                    d.pull_request(self.mixed, base, head, {'ALLOW_NODE_REMOVAL': REASON})

    def test_llama_native_matrix(self):
        Path('versions/cli.txt').write_text('1.2.3\n')
        Path('versions/site.txt').unlink()
        rows = self.review(dict(LLAMA, nodeVersion='24.23.0'), LLAMA)['review']
        self.assertEqual([(r['output'], r['runner'], r['companions'].split('\n')) for r in rows], [
            ('llama-linux-x64', 'ubuntu-24.04',
             ['llama-linux-x64.sha256', 'skills.tar.gz', 'skills.tar.gz.sha256']),
            ('llama-darwin-arm64', 'macos-15', ['llama-darwin-arm64.sha256']),
            ('llama-win-x64.exe', 'windows-2025',
             ['llama-win-x64.exe.sha256', 'llama-win-x64', 'llama-win-x64.sha256'])])
        self.assertEqual({(r['component'], r['profile'], r['version']) for r in rows},
                         {('cli', 'cli', '1.2.3')})
        caller = Path(d.CALLER).read_text() + '# pin\n'
        self.assertEqual(len(self.review(LLAMA, LLAMA, caller=caller)['review']), 3)

    def test_embedded_validator(self):
        node = dict(self.mixed, **NODE)
        base = self.commit(node)
        head = self.commit(self.mixed)
        workflow = yaml.safe_load((ROOT / '.github/workflows/validate.yml').read_text())
        signal = workflow[True]['workflow_call']['inputs']['allow-node-removal']
        self.assertEqual((signal['type'], signal['default']), ('string', ''))
        step = workflow['jobs']['contract']['steps'][-1]
        self.assertEqual(step['env']['ALLOW_NODE_REMOVAL'], '${{ inputs.allow-node-removal }}')
        code = step['run'].split("<<'PY'\n")[1].rsplit('\nPY', 1)[0]
        env = dict(os.environ, DEFAULT_BRANCH='main', GITHUB_EVENT_NAME='pull_request',
                   GITHUB_REF='refs/pull/1/merge', GITHUB_SHA=head, GITHUB_OUTPUT='out', PR_BASE=base)
        def run(**extra):
            return subprocess.run([sys.executable, '-I', '-', 'ci', 'delivery.json'], text=True,
                                  input=code, env=dict(env, **extra), capture_output=True)
        refused = run()
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn('Remoção implícita', refused.stderr)
        self.assertEqual(run(ALLOW_NODE_REMOVAL=REASON).returncode, 0)
        plan = json.loads(Path('out').read_text().removeprefix('plan='))
        self.assertEqual((plan['nodeRemoval'], len(plan['review'])), (REASON, 4))
        self.assertNotIn('nodeVersion', plan)


if __name__ == '__main__':
    unittest.main()
