import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import jsonschema
import yaml

from scripts import delivery as d, release as r

ROOT = Path(__file__).resolve().parents[1]


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        shutil.copytree(ROOT / 'examples/mixed', Path(tmp.name) / 'repo',
                        ignore=shutil.ignore_patterns('dist'))
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(Path(tmp.name) / 'repo')
        self.path = Path('delivery.json')
        self.data = d.read_contract(self.path)


class Contract(Fixture):
    def test_schema(self):
        schema = json.loads((ROOT / 'schemas/delivery.schema.json').read_text())
        jsonschema.Draft202012Validator.check_schema(schema)
        for field, value in [('branch', 'main\n'), ('branch', '../main'), ('schemaVersion', True),
                             ('components', []), ('unexpected', 0)]:
            with self.subTest(field=field), self.assertRaises(jsonschema.ValidationError):
                self.path.write_text(json.dumps({**self.data, field: value}))
                d.read_contract(self.path)

    def test_optional_node_version(self):
        self.assertNotIn('nodeVersion', d.plan(self.data, 'cli-v1.2.3'))
        for bad in ['latest', '24', 'v24.24.0', '>=24', '24.01.0', '24.0.0\\n', 24, None, '1.2.3;env']:
            self.path.write_text(json.dumps(dict(self.data, nodeVersion=bad)))
            with self.subTest(bad=bad), self.assertRaises(jsonschema.ValidationError):
                d.read_contract(self.path)
        for version in ['24.24.0', '22.17.1']:
            self.path.write_text(json.dumps(dict(self.data, nodeVersion=version)))
            data = d.read_contract(self.path)
            for tag in ['cli-v1.2.3', 'v2.0.0-rc.1']:
                self.assertEqual(d.plan(data, tag)['nodeVersion'], version)
            with patch.object(d, 'git', return_value='a'*40):
                result = d.verify(data, 'push', 'refs/heads/main', 'a'*40, 'main')
                self.assertEqual(result['nodeVersion'], version)

    def test_component(self):
        for field, value in [('id', 'site'), ('tagPrefix', 'v'), ('id', '$(id)'),
                             ('profile', 'python'), ('tagPrefix', 'v.*'), ('outputs', []),
                             ('outputs', ['../file']), ('outputs', ['a', 'a']),
                             ('outputs', ['SHA256SUMS']), ('outputs', ['a\nb']),
                             ('outputs', ['delivery-release.json']), ('run', 'whoami')]:
            with self.subTest(field=field, value=value), self.assertRaises((ValueError, jsonschema.ValidationError)):
                data = json.loads(json.dumps(self.data))
                data['components'][1][field] = value
                self.path.write_text(json.dumps(data))
                d.read_contract(self.path)
        self.data['components'][0]['outputs'] = ['image:latest']
        self.path.write_text(json.dumps(self.data))
        with self.assertRaises(jsonschema.ValidationError):
            d.read_contract(self.path)

    def test_native_matrix(self):
        cli = self.data['components'][1]
        cli['runners'] = {'tool.pyz': 'windows-2025', 'tool.tar.gz': 'macos-15'}
        self.path.write_text(json.dumps(self.data))
        plan = d.plan(d.read_contract(self.path), 'cli-v1.2.3')
        self.assertEqual(plan['matrix'], [
            {'output': 'tool.pyz', 'runner': 'windows-2025'},
            {'output': 'tool.tar.gz', 'runner': 'macos-15'}])
        del cli['runners']['tool.pyz']
        self.assertEqual(d.plan(self.data, 'cli-v1.2.3')['matrix'][0]['runner'], 'ubuntu-24.04')
        for index, runners in [(1, {'other': 'macos-15'}), (1, {'tool.pyz': 'self-hosted'}),
                               (0, {'backend': 'windows-2025'})]:
            self.data['components'][index]['runners'] = runners
            self.path.write_text(json.dumps(self.data))
            with self.assertRaises((ValueError, jsonschema.ValidationError)):
                d.read_contract(self.path)
            del self.data['components'][index]['runners']

    def test_duplicate_key(self):
        self.path.write_text('{"branch":"trunk",' + self.path.read_text()[1:])
        with self.assertRaises(ValueError):
            d.read_contract(self.path)

    def test_selection(self):
        self.assertEqual(d.plan(self.data, 'v2.0.0-rc.1')['action'], 'prerelease')
        self.assertEqual(d.plan(self.data, 'cli-v0.0.0')['id'], 'cli')
        for tag in ['v1', 'v1.2.3-rc.0', 'v1.2.3-rc.01', 'v01.2.3', 'v1.2.3+meta',
                    'v1.2.3\n', 'other-v1.2.3', 'v1.2.3-beta.1', 'cli-v1.2.03']:
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                d.plan(self.data, tag)
        self.data['components'] *= 2
        with self.assertRaises(ValueError):
            d.plan(self.data, 'v1.2.3')

    def test_embedded_validator_annotated_tag(self):
        d.git('init', '-q', '-b', 'main')
        d.git('add', '.')
        config = ['-c', 'user.name=Fixture', '-c', 'user.email=test@example.org',
                  '-c', 'commit.gpgSign=false', '-c', 'tag.gpgSign=false']
        d.git(*config, 'commit', '-qm', 'fixture')
        d.git(*config, 'tag', '-a', 'v2.0.0-rc.1', '-m', 'rc')
        sha = d.git('rev-parse', 'HEAD')
        d.git('update-ref', 'refs/remotes/origin/main', sha)
        workflow = yaml.safe_load((ROOT / '.github/workflows/validate.yml').read_text())
        script = workflow['jobs']['contract']['steps'][-1]['run']
        code = script.split("<<'PY'\n")[1].rsplit('\nPY', 1)[0]
        env = dict(os.environ, DEFAULT_BRANCH='main', GITHUB_EVENT_NAME='push',
                   GITHUB_REF='refs/tags/v2.0.0-rc.1', GITHUB_SHA=sha, GITHUB_OUTPUT='out')
        subprocess.run([sys.executable, '-I', '-', 'ci', 'delivery.json'],
                       env=env, text=True, input=code, check=True)
        result = json.loads(Path('out').read_text().removeprefix('plan='))
        self.assertEqual((result['sha'], result['profile'], result['action']),
                         (sha, 'web', 'prerelease'))

    def test_git_and_events(self):
        d.git('init', '-q', '-b', 'main')
        d.git('add', '.')
        def commit():
            d.git('-c', 'user.name=Fixture', '-c', 'user.email=test@example.org',
                  '-c', 'commit.gpgSign=false', 'commit', '-qm', 'test', '--allow-empty')
            return d.git('rev-parse', 'HEAD')
        sha = commit()
        d.git('update-ref', 'refs/remotes/origin/main', sha)
        ref = 'refs/tags/cli-v1.2.3'
        d.git('update-ref', ref, sha)
        for event, reference in [('pull_request', 'refs/pull/1/merge'),
                                 ('workflow_dispatch', ref), ('push', 'refs/heads/main')]:
            self.assertEqual(d.verify(self.data, event, reference, sha, 'main')['action'], 'validate')
        self.assertEqual(d.verify(self.data, 'push', ref, sha, 'main')['sha'], sha)
        for event, reference, revision, branch in [
                ('push', 'refs/heads/dev', sha, 'main'), ('push', ref, sha, 'trunk'),
                ('push', ref, 'a'*40, 'main'), ('pull_request_target', ref, sha, 'main')]:
            with self.assertRaises(ValueError):
                d.verify(self.data, event, reference, revision, branch)
        d.git('update-ref', 'refs/tags/cli-v1.2.4', sha)
        with self.assertRaisesRegex(ValueError, 'Versão'):
            d.verify(self.data, 'push', 'refs/tags/cli-v1.2.4', sha, 'main')
        new = commit()
        with self.assertRaisesRegex(ValueError, 'SHA da tag'):
            d.verify(self.data, 'push', ref, new, 'main')
        d.git('update-ref', ref, new)
        with self.assertRaises(subprocess.CalledProcessError):
            d.verify(self.data, 'push', ref, new, 'main')

    def test_example(self):
        subprocess.run(['make', 'check'], check=True)
        for output in self.data['components'][1]['outputs']:
            with tempfile.TemporaryDirectory() as dist:
                subprocess.run(['make', 'package', 'test-package', 'COMPONENT=cli',
                                'VERSION=1.2.3', 'OUTPUT=' + output, 'DIST=' + dist], check=True)
                self.assertTrue((Path(dist) / output).stat().st_size)


class Release(Fixture):
    def setUp(self):
        super().setUp()
        self.cli = dict(d.plan(self.data, 'cli-v1.2.3'), sha='a'*40, single=False)
        self.web = dict(d.plan(self.data, 'v2.0.0-rc.1'), sha='a'*40, single=False)
        env = patch.dict(os.environ, GITHUB_REPOSITORY='Owner/Repo', GITHUB_SERVER_URL='https://github.com',
                         GITHUB_EVENT_NAME='push', GITHUB_SHA='a'*40, GITHUB_RUN_ID='12',
                         GITHUB_RUN_ATTEMPT='1', GITHUB_OUTPUT='out', GITHUB_REF='refs/tags/cli-v1.2.3')
        env.start()
        self.addCleanup(env.stop)

    def prepare(self, plan):
        for name in plan['outputs']:
            folder = Path('incoming', plan['profile'] + '-' + name)
            folder.mkdir(parents=True)
            path = folder / name
            path.write_text(name)
            (folder / 'SHA256SUMS').write_text(f'{r.sha256(path)}  {name}\n')

    def test_single_output(self):
        plan = dict(self.cli, outputs=['tool.pyz'])
        self.prepare(plan)
        folder = Path('incoming/cli-tool.pyz')
        for path in folder.iterdir():
            path.rename(folder.parent / path.name)
        folder.rmdir()
        self.assertEqual(r.artifacts(plan), {'tool.pyz': Path('incoming/tool.pyz')})

    def test_binary_checksum(self):
        self.prepare(self.cli)
        folder = Path('incoming/cli-tool.pyz')
        checksum = folder / 'SHA256SUMS'
        digest = r.sha256(folder / 'tool.pyz')
        checksum.write_text(f'{digest} *tool.pyz\n')
        self.assertEqual(list(r.artifacts(self.cli)), self.cli['outputs'])
        for line in [f'{digest} *other', f'{digest} ?tool.pyz', '0'*64 + ' *tool.pyz']:
            checksum.write_text(line + '\n')
            with self.assertRaisesRegex(ValueError, 'Hash'):
                r.artifacts(self.cli)

    def test_matrix(self):
        self.prepare(self.cli)
        self.assertEqual(list(r.artifacts(self.cli)), self.cli['outputs'])
        path = Path('incoming/cli-tool.pyz/tool.pyz')
        path.write_text('corrupt')
        with self.assertRaisesRegex(ValueError, 'Hash'):
            r.artifacts(self.cli)
        shutil.rmtree(path.parent)
        with self.assertRaisesRegex(ValueError, 'Matriz'):
            r.artifacts(self.cli)

    def test_companions(self):
        names = ['tool', 'tool.sha256', 'skills.tar.gz']
        plan = dict(self.cli, outputs=names, companions={n: 'tool' for n in names[1:]})
        self.assertEqual(len(d.plan({'components': [plan]}, plan['tag'])['matrix']), 1)
        root = Path('incoming')
        root.mkdir()
        for name in names:
            (root/name).write_text(name)
        def sums():
            (root/'SHA256SUMS').write_text(''.join(f'{r.sha256(root/n)}  {n}\n' for n in names))
        sums()
        with self.assertRaisesRegex(ValueError, 'individual'):
            r.artifacts(plan)
        (root/'tool.sha256').write_text(r.sha256(root/'tool')+'  tool\n')
        sums()
        self.assertEqual(list(r.artifacts(plan)), names)

    @patch.object(r, 'inspect_digest')
    @patch.object(subprocess, 'run')
    def test_aliases(self, run, inspect):
        digest = 'sha256:' + 'a'*64
        images = {n:r.image_repo(self.web, n)+'@'+digest for n in self.web['outputs']}
        inspect.return_value = 'sha256:' + 'b'*64
        with self.assertRaisesRegex(ValueError, 'divergente'):
            r.promote(self.web, images, False)
        run.assert_not_called()
        inspect.return_value = digest
        r.promote(self.web, images, False)
        self.assertEqual(run.call_count, 2)
        self.assertNotIn('latest', str(run.call_args_list))
        self.assertEqual(r.image_repo(dict(self.web, imageLayout='root'), 'web'), 'ghcr.io/owner/repo')

    def test_latest(self):
        single = dict(self.cli, single=True)
        self.assertTrue(r.latest(single, []))
        self.assertFalse(r.latest(self.cli, []))
        self.assertFalse(r.latest(dict(self.web, single=True), []))
        self.assertFalse(r.latest(single, [dict(tag_name='cli-v1.10.0', draft=False, prerelease=False)]))

    @patch('scripts.release.subprocess.run')
    def test_stage(self, run):
        self.prepare(self.web)
        Path('digest').write_text('sha256:' + 'd'*64)
        r.stage(self.web)
        self.assertEqual(run.call_count, 2)
        images = json.loads(Path('out').read_text().split('=', 1)[1])
        self.assertIn('ghcr.io/owner/repo/site/backend@sha256:', images['backend'])
        images['backend'] = 'ghcr.io/owner/repo/site/backend:latest'
        with self.assertRaises(ValueError):
            r.check_images(self.web, images)
        del images['backend']
        with self.assertRaises(ValueError):
            r.check_images(self.web, images)

    def fake_api(self, endpoint, *args, body=None):
        if endpoint.startswith('commits/'):
            return {'sha': 'a'*40}
        if endpoint.startswith('releases?'):
            return [[]]
        if endpoint == 'releases':
            self.assertTrue(body['draft'])
            return dict(id=5, upload_url='https://uploads.github.com/fake{?name}')
        if '/assets?' in endpoint:
            return [[dict(name=p.name, state='uploaded', digest='sha256:' + r.sha256(p))
                     for p in Path('release').iterdir()]]
        self.assertEqual(endpoint, 'releases/5')
        self.assertEqual(body, {'draft': False, 'make_latest': 'false'})
        self.promoted = True

    @patch.object(r, 'promote')
    def test_publish_both(self, promote):
        self.prepare(self.cli)
        for plan in (self.cli, self.web):
            self.promoted = False
            os.environ['GITHUB_REF'] = 'refs/tags/' + plan['tag']
            os.environ['IMAGES'] = json.dumps({name: r.image_repo(plan, name) + '@sha256:' + 'b'*64
                                               for name in plan['outputs']})
            with patch.object(r, 'api', self.fake_api), patch.object(subprocess, 'run') as upload:
                r.publish(plan)
            self.assertTrue(self.promoted)
            self.assertEqual(upload.call_count, 4 if plan == self.cli else 2)
            manifest = json.loads(Path('release/delivery-release.json').read_text())
            self.assertEqual(manifest['sha'], plan['sha'])
            if plan == self.web:
                self.assertEqual(set(manifest['images']), set(plan['outputs']))
            subprocess.run(['sha256sum', '-c', 'SHA256SUMS'], cwd='release', check=True)
            shutil.rmtree('release')

    @patch('scripts.release.api')
    def test_blocks(self, api):
        os.environ['GITHUB_EVENT_NAME'] = 'workflow_dispatch'
        with self.assertRaises(ValueError):
            r.publish(self.cli)
        api.assert_not_called()
        os.environ['GITHUB_EVENT_NAME'] = 'push'
        self.prepare(self.cli)
        api.side_effect = [{'sha': self.cli['sha']}, [[{'tag_name': self.cli['tag']}]]]
        with self.assertRaisesRegex(ValueError, 'já existe'):
            r.publish(self.cli)
        shutil.rmtree('release')
        api.side_effect = [{'sha': self.cli['sha']}, [[]], dict(id=5, upload_url='fake'), [[]]]
        with patch.object(subprocess, 'run'), self.assertRaisesRegex(ValueError, 'Assets'):
            r.publish(self.cli)
        self.assertEqual(api.call_count, 6)


class Workflows(unittest.TestCase):
    def test_runtime_scope(self):
        for workflow, expected in [('validate', {'check', 'node-review'}), ('release-cli', {'build'}),
                                   ('release-web', {'build', 'test'})]:
            jobs = yaml.safe_load((ROOT / f'.github/workflows/{workflow}.yml').read_text())['jobs']
            seen = set()
            for key, job in jobs.items():
                for step in job.get('steps', []):
                    if step.get('uses', '').startswith('actions/setup-node@'):
                        seen.add(key)
                        self.assertIn("nodeVersion != ''", step['if'])
                        self.assertIn('.nodeVersion', step['with']['node-version'])
                        self.assertFalse(step['with']['package-manager-cache'])
            self.assertEqual(seen, expected)

    def test_workflows(self):
        for profile in ['cli', 'web']:
            jobs = yaml.safe_load((ROOT / f'.github/workflows/release-{profile}.yml').read_text())['jobs']
            self.assertEqual(jobs['validate']['uses'], './.github/workflows/validate.yml')
            self.assertIn("github.event_name == 'push'", jobs['build']['if'])
            self.assertEqual(jobs['publish']['permissions'], {'contents': 'write', **({'packages': 'write'} if profile == 'web' else {})})
            self.assertNotIn('permissions', jobs['build'])
            self.assertFalse(any('checkout' in step.get('uses', '') for step in jobs['publish']['steps']))
            if profile == 'web':
                self.assertIn('test', jobs['publish']['needs'])
                self.assertEqual(jobs['stage']['permissions'], {'packages': 'write'})
                self.assertEqual(jobs['test']['permissions']['packages'], 'read')
            for job in jobs.values():
                for step in job.get('steps', []):
                    if 'uses' in step:
                        self.assertRegex(step['uses'], '@[a-f0-9]{40}$')
                    script = step.get('run', '')
                    if "<<'PY'" in script:
                        compile(script.split("<<'PY'\n")[1].rsplit('\nPY', 1)[0], 'workflow', 'exec')


class VPS(Fixture):
    def test_operator(self):
        import runpy
        vps = runpy.run_path('vps.py')
        def download(cmd, **kwargs):
            if cmd[0] != 'gh':
                return
            directory = Path(cmd[cmd.index('--dir') + 1])
            manifest = directory / 'delivery-release.json'
            images = {role: f'ghcr.io/owner/repo/site/{role}@sha256:' + 'b'*64
                      for role in ('backend', 'frontend')}
            manifest.write_text(json.dumps(dict(images=images, tag='v1.0.0', version='1.0.0',
                                                profile='web', id='site', sha='a'*40)))
            (directory / 'SHA256SUMS').write_text(r.sha256(manifest) + '  delivery-release.json\n')
        with patch.object(subprocess, 'run', side_effect=download) as run:
            vps['run']('Owner/Repo', '1.0.0')
            self.assertEqual(run.call_count, 3)
            self.assertEqual(run.call_args_list[1].args[0][-1], 'pull')
            self.assertEqual(run.call_args_list[2].args[0][-1], '--wait')
            self.assertIn('@sha256:', run.call_args.kwargs['env']['BACKEND'])
            with self.assertRaises(ValueError):
                vps['run']('another/repo', '1.0.0')
            self.assertEqual(run.call_count, 4)
