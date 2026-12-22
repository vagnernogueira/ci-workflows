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


class GitHub:
    """GitHub, GHCR e artefatos do Actions simulados para ensaiar interrupções do job publish."""

    def __init__(self, test, sha='a'*40):
        self.test, self.sha = test, sha
        self.releases, self.registry, self.store, self.writes = [], {}, {}, []
        self.interrupt = self.current = self.target = self.after_upload = self.between = None
        self.after_promote = None
        self.compare = 'ahead'

    def write(self, *event):
        self.test.assertIn(self.current, self.store, 'Escrita antes da evidência persistida')
        if event[:2] == self.interrupt:
            self.interrupt = None
            raise RuntimeError('Execução interrompida')
        self.writes.append(event)

    def release(self, number):
        item, = [item for item in self.releases if item['id'] == number]
        return item

    def api(self, endpoint, *args, body=None):
        if endpoint.startswith('commits/refs/tags/'):
            return {'sha': self.sha}
        if endpoint.startswith('compare/'):
            self.test.assertEqual(endpoint, 'compare/' + 'a'*40 + '...main')
            return {'status': self.compare}
        if endpoint.startswith('releases?'):
            return [[{k: v for k, v in item.items() if k != 'assets'} for item in self.releases]]
        if endpoint == 'releases':
            self.write('create', body['tag_name'])
            number = 100 + len(self.releases)
            item = dict(body, id=number, author={'login': r.BOT}, assets=[],
                        upload_url=f'https://uploads.github.com/repos/o/r/releases/{number}/assets{{?name,label}}')
            if self.target:
                item['target_commitish'] = self.target
            self.releases.append(item)
            return {k: v for k, v in item.items() if k != 'assets'}
        number, _, rest = endpoint.removeprefix('releases/').partition('/')
        item = self.release(int(number))
        if rest.startswith('assets?'):
            return [[dict(asset) for asset in item['assets']]]
        self.test.assertEqual((rest, args), ('', ('--method', 'PATCH')))
        self.write('finish', item['tag_name'], body['make_latest'])
        item.update(draft=body['draft'], make_latest=body['make_latest'])

    def run(self, cmd, check=False, **kwargs):
        if cmd[:4] == ['docker', 'buildx', 'imagetools', 'create']:
            target = cmd[cmd.index('-t') + 1]
            self.write('promote', target)
            self.registry[target] = cmd[-1].split('@')[1]
            if self.after_promote:
                self.after_promote(target)
            return
        self.test.assertEqual(cmd[:4], ['gh', 'api', '--method', 'POST'])
        url, name = cmd[-1].split('?name=')
        item = self.release(int(url.split('/')[-2]))
        self.write('upload', name)
        if any(asset['name'] == name for asset in item['assets']):
            raise subprocess.CalledProcessError(1, cmd)
        path = Path(cmd[cmd.index('--input') + 1])
        item['assets'].append(dict(name=name, state='uploaded', digest='sha256:' + r.sha256(path)))
        if self.after_upload:
            self.after_upload(name)

    def inspect(self, ref):
        return self.registry.get(ref)

    def attempt(self, plan, number, run='12'):
        """Um job publish em runner limpo: prepara, persiste, relê a evidência e publica."""
        os.environ.update(GITHUB_RUN_ID=run, GITHUB_RUN_ATTEMPT=str(number))
        for folder in ('release', r.EVIDENCE, r.PERSISTED):
            shutil.rmtree(folder, ignore_errors=True)
        self.current = f'delivery-evidence-{run}-{number}'
        with patch.object(r, 'api', self.api), patch.object(r.subprocess, 'run', self.run), \
                patch.object(r, 'inspect_digest', self.inspect):
            before = list(self.writes)
            r.prepare(plan)
            self.test.assertEqual(self.writes, before)
            path, = r.EVIDENCE.iterdir()
            self.test.assertNotIn(self.current, self.store)
            self.store[self.current] = path.name, path.read_bytes()
            run_items = {k: v for k, v in self.store.items() if k.startswith(f'delivery-evidence-{run}-')}
            for artifact, (name, raw) in run_items.items():
                folder = r.PERSISTED if len(run_items) == 1 else r.PERSISTED / artifact
                folder.mkdir(parents=True, exist_ok=True)
                (folder / name).write_bytes(raw)
            if self.between:
                self.between()
            r.publish(plan)

    def since(self, count):
        return self.writes[count:]


class Release(Fixture):
    def setUp(self):
        super().setUp()
        self.cli = dict(d.plan(self.data, 'cli-v1.2.3'), sha='a'*40, single=False)
        self.web = dict(d.plan(self.data, 'v2.0.0-rc.1'), sha='a'*40, single=False)
        env = patch.dict(os.environ, GITHUB_REPOSITORY='Owner/Repo', GITHUB_SERVER_URL='https://github.com',
                         GITHUB_EVENT_NAME='push', GITHUB_SHA='a'*40, GITHUB_RUN_ID='12',
                         GITHUB_RUN_ATTEMPT='1', GITHUB_OUTPUT='out', GITHUB_REF='refs/tags/cli-v1.2.3',
                         DEFAULT_BRANCH='main')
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
        newer = [dict(tag_name='cli-v1.10.0', draft=True, prerelease=False)]
        self.assertTrue(r.latest(single, newer))
        self.assertFalse(r.latest(single, newer, drafts=True))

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

    def images(self, plan):
        os.environ['IMAGES'] = json.dumps({name: r.image_repo(plan, name) + '@sha256:' + 'b'*64
                                           for name in plan['outputs']})

    def interrupted(self, plan, *where):
        os.environ['GITHUB_REF'] = 'refs/tags/' + plan['tag']
        gh = GitHub(self)
        gh.interrupt = where
        with self.assertRaisesRegex(RuntimeError, 'interrompida'):
            gh.attempt(plan, 1)
        return gh

    def evidence(self, gh, number=1):
        return json.loads(gh.store[f'delivery-evidence-12-{number}'][1])

    def test_publish_both(self):
        self.prepare(self.cli)
        for plan in (self.cli, self.web):
            os.environ['GITHUB_REF'] = 'refs/tags/' + plan['tag']
            self.images(plan)
            gh = GitHub(self)
            gh.attempt(plan, 1)
            release, = gh.releases
            self.assertFalse(release['draft'])
            self.assertEqual(release['body'], r.marker('12', 1, gh.store['delivery-evidence-12-1'][1]))
            self.assertEqual(release['target_commitish'], plan['sha'])
            uploads = [event[1] for event in gh.writes if event[0] == 'upload']
            self.assertEqual(uploads, list(self.evidence(gh)['assets']))
            self.assertEqual(uploads[-1], 'SHA256SUMS')
            self.assertEqual(len(uploads), 4 if plan == self.cli else 2)
            self.assertEqual(gh.writes[-1], ('finish', plan['tag'], 'false'))
            manifest = json.loads(Path('release/delivery-release.json').read_text())
            self.assertEqual(manifest['sha'], plan['sha'])
            self.assertEqual(self.evidence(gh)['manifest'], manifest)
            if plan == self.web:
                self.assertEqual(set(manifest['images']), set(plan['outputs']))
                self.assertEqual(set(gh.registry), {r.image_repo(plan, n) + ':' + plan['tag'] for n in plan['outputs']})
            subprocess.run(['sha256sum', '-c', 'SHA256SUMS'], cwd='release', check=True,
                           stdout=subprocess.DEVNULL)

    def test_resume_before_upload(self):
        self.prepare(self.cli)
        for where in [('create', self.cli['tag']), ('upload', 'delivery-release.json')]:
            with self.subTest(where=where):
                gh = self.interrupted(self.cli, *where)
                self.assertEqual([len(item['assets']) for item in gh.releases],
                                 [] if where[0] == 'create' else [0])
                count = len(gh.writes)
                gh.attempt(self.cli, 2)
                self.assertEqual([e[1] for e in gh.since(count) if e[0] == 'upload'], list(self.evidence(gh)['assets']))
                release, = gh.releases
                self.assertFalse(release['draft'])
                self.assertEqual(release['body'], r.marker('12', 1, gh.store['delivery-evidence-12-1'][1]))
                self.assertEqual([e for e in gh.writes if e[0] == 'create'], [('create', self.cli['tag'])])

    def test_resume_partial_upload(self):
        self.prepare(self.cli)
        gh = self.interrupted(self.cli, 'upload', 'tool.tar.gz')
        kept = [dict(asset) for asset in gh.releases[0]['assets']]
        self.assertEqual([asset['name'] for asset in kept], ['delivery-release.json', 'tool.pyz'])
        count = len(gh.writes)
        gh.attempt(self.cli, 2)
        self.assertEqual(gh.since(count), [('upload', 'tool.tar.gz'), ('upload', 'SHA256SUMS'),
                                           ('finish', self.cli['tag'], 'false')])
        self.assertEqual(gh.releases[0]['assets'][:2], kept)
        self.assertEqual(self.evidence(gh, 2)['assets'], self.evidence(gh)['assets'])

    def test_resume_partial_promotion(self):
        plan = dict(d.plan(self.data, 'v2.0.0'), sha='a'*40, single=True)
        self.images(plan)
        tags = lambda *aliases: {r.image_repo(plan, n) + ':' + a for n in plan['outputs'] for a in aliases}
        newest = dict(id=1, tag_name='v2.1.0', name='v2.1.0', draft=False, prerelease=False, assets=[])
        for newer in [None, False, True, 'deleted']:
            with self.subTest(newer=newer):
                os.environ['GITHUB_REF'] = 'refs/tags/' + plan['tag']
                gh = GitHub(self)
                gh.interrupt = ('promote', r.image_repo(plan, 'frontend') + ':v2.0.0')
                if newer == 'deleted':
                    gh.releases.append(dict(newest))
                with self.assertRaisesRegex(RuntimeError, 'interrompida'):
                    gh.attempt(plan, 1)
                self.assertEqual(set(gh.registry), {r.image_repo(plan, 'backend') + ':v2.0.0'})
                self.assertEqual(self.evidence(gh)['latest'], newer != 'deleted')
                if newer == 'deleted':
                    gh.releases.remove(newest)
                elif newer is not None:
                    gh.releases.append(dict(newest, draft=newer))
                count = len(gh.writes)
                gh.attempt(plan, 2)
                release, = [item for item in gh.releases if item['tag_name'] == plan['tag']]
                self.assertFalse(release['draft'])
                if newer is None:
                    self.assertEqual(set(gh.registry), tags('v2.0.0', 'v2.0', 'v2', 'latest'))
                    self.assertEqual(release['make_latest'], 'true')
                else:
                    self.assertEqual(set(gh.registry), tags('v2.0.0'))
                    self.assertEqual(release['make_latest'], 'false')
                    self.assertTrue(all(e[1].endswith(':v2.0.0') for e in gh.since(count) if e[0] == 'promote'))
                self.assertFalse([e for e in gh.since(count) if e[0] in ('upload', 'create')])

    def test_resume_blocks(self):
        self.prepare(self.cli)
        future = lambda: r.datetime.now(r.timezone.utc) + r.WINDOW + r.timedelta(minutes=1)
        def rebuild():
            folder = Path('incoming/cli-tool.pyz')
            (folder / 'tool.pyz').write_text('rebuilt')
            (folder / 'SHA256SUMS').write_text(r.sha256(folder / 'tool.pyz') + '  tool.pyz\n')
        def two(gh):
            gh.releases.append(dict(gh.releases[0], id=1, assets=[]))
        cases = [
            ('Asset divergente', lambda gh: gh.releases[0]['assets'][0].update(digest='sha256:' + '0'*64)),
            ('incompleto', lambda gh: gh.releases[0]['assets'][0].update(state='starter')),
            ('Arquivo extra', lambda gh: gh.releases[0]['assets'].append(
                dict(name='extra.txt', state='uploaded', digest='sha256:' + '1'*64))),
            ('Tag alterada', lambda gh: setattr(gh, 'sha', 'b'*40)),
            ('Evidência divergente', lambda gh: rebuild()),
            ('sem vínculo', lambda gh: gh.store.pop('delivery-evidence-12-1')),
            ('sem vínculo', lambda gh: gh.releases[0].update(body='')),
            ('não criado pelo workflow', lambda gh: gh.releases[0].update(author={'login': 'someone'})),
            ('Rascunho divergente', lambda gh: gh.releases[0].update(prerelease=True)),
            ('Mais de uma', two),
            ('Arquivos divergentes', lambda gh: setattr(
                gh, 'between', lambda: Path('release/tool.pyz').write_text('tampered'))),
        ]
        for reason, change in cases + [('Prova expirada', None), ('sem vínculo', 'run')]:
            with self.subTest(reason=reason):
                shutil.rmtree('incoming')
                self.prepare(self.cli)
                gh = self.interrupted(self.cli, 'upload', 'tool.tar.gz')
                if callable(change):
                    change(gh)
                kept = json.loads(json.dumps(gh.releases))
                count = len(gh.writes)
                with self.assertRaisesRegex(ValueError, reason), \
                        patch.object(r, 'now', future if change is None else r.now):
                    if change == 'run':
                        gh.attempt(self.cli, 1, run='13')
                    else:
                        gh.attempt(self.cli, 2)
                self.assertEqual(gh.since(count), [])
                self.assertEqual(gh.releases, kept)
                if reason == 'Tag alterada':
                    self.assertNotIn('delivery-evidence-12-2', gh.store)
        gh = GitHub(self)
        gh.attempt(self.cli, 1)
        with self.assertRaisesRegex(ValueError, 'já publicada'):
            gh.attempt(self.cli, 2)

    def test_rerun_failed_jobs_without_rebuild(self):
        """Só publish volta a rodar: os artefatos de build da execução são os originais."""
        self.prepare(self.cli)
        built = {p: p.read_bytes() for p in Path('incoming').rglob('*') if p.is_file()}
        gh = self.interrupted(self.cli, 'upload', 'tool.pyz')
        for number in (2, 3):
            gh.interrupt = ('finish', self.cli['tag']) if number == 2 else None
            if number == 2:
                with self.assertRaisesRegex(RuntimeError, 'interrompida'):
                    gh.attempt(self.cli, number)
            else:
                gh.attempt(self.cli, number)
        self.assertEqual({p: p.read_bytes() for p in Path('incoming').rglob('*') if p.is_file()}, built)
        self.assertEqual([e[1] for e in gh.writes if e[0] == 'upload'],
                         ['delivery-release.json', 'tool.pyz', 'tool.tar.gz', 'SHA256SUMS'])
        self.assertFalse(gh.releases[0]['draft'])
        self.assertEqual(len({json.dumps({k: v for k, v in self.evidence(gh, n).items()
                                          if k in r.IDENTITY}) for n in (1, 2, 3)}), 1)

    def test_lost_evidence_without_draft(self):
        self.prepare(self.cli)
        gh = self.interrupted(self.cli, 'create', self.cli['tag'])
        self.assertEqual(gh.releases, [])
        shutil.rmtree('incoming')
        self.prepare(self.cli)
        folder = Path('incoming/cli-tool.pyz')
        (folder / 'tool.pyz').write_text('rebuilt')
        (folder / 'SHA256SUMS').write_text(r.sha256(folder / 'tool.pyz') + '  tool.pyz\n')
        with self.assertRaisesRegex(ValueError, 'Evidência divergente'):
            gh.attempt(self.cli, 2)
        self.assertEqual((gh.writes, gh.releases), ([], []))
        gh.store.clear()
        gh.attempt(self.cli, 3)
        release, = gh.releases
        self.assertEqual(release['body'], r.marker('12', 3, gh.store['delivery-evidence-12-3'][1]))
        self.assertFalse(release['draft'])

    def test_expired_binaries(self):
        self.prepare(self.cli)
        gh = self.interrupted(self.cli, 'upload', 'tool.tar.gz')
        shutil.rmtree('incoming')
        count = len(gh.writes)
        with self.assertRaisesRegex(ValueError, 'ausentes ou expirados'):
            gh.attempt(self.cli, 2)
        self.assertNotIn('delivery-evidence-12-2', gh.store)
        self.assertEqual(gh.since(count), [])

    def test_target_commitish(self):
        self.prepare(self.cli)
        for target, status, reason in [('main', 'ahead', None), ('main', 'identical', None),
                                       ('b'*40, 'ahead', 'target_commitish divergente'),
                                       ('main', 'diverged', 'sem vínculo verificável'),
                                       ('main', 'behind', 'sem vínculo verificável'),
                                       ('dev', 'ahead', 'sem vínculo verificável')]:
            with self.subTest(target=target, status=status):
                gh = GitHub(self)
                gh.target, gh.compare = target, status
                if reason is None:
                    gh.attempt(self.cli, 1)
                    self.assertFalse(gh.releases[0]['draft'])
                    continue
                with self.assertRaisesRegex(ValueError, reason):
                    gh.attempt(self.cli, 1)
                self.assertEqual(gh.writes, [('create', self.cli['tag'])])
        gh = self.interrupted(self.cli, 'upload', 'tool.tar.gz')
        gh.releases[0]['target_commitish'] = 'c'*40
        with self.assertRaisesRegex(ValueError, 'target_commitish divergente'):
            gh.attempt(self.cli, 2)

    def test_recheck_before_promotion(self):
        plan = dict(d.plan(self.data, 'v2.0.0'), sha='a'*40, single=True)
        self.images(plan)
        os.environ['GITHUB_REF'] = 'refs/tags/v2.0.0'
        newer = dict(id=1, tag_name='v2.1.0', name='v2.1.0', draft=False, prerelease=False, assets=[])
        for change, reason in [(lambda gh: gh.releases.append(newer), None),
                               (lambda gh: gh.releases[0].update(draft=False), 'alterado'),
                               (lambda gh: gh.releases[0].update(body='edited'), 'sem vínculo'),
                               (lambda gh: gh.releases.append(dict(gh.releases[0], id=2)), 'alterado')]:
            with self.subTest(reason=reason):
                gh = GitHub(self)
                gh.after_upload = lambda name, gh=gh, change=change: name == 'SHA256SUMS' and change(gh)
                if reason:
                    with self.assertRaisesRegex(ValueError, reason):
                        gh.attempt(plan, 1)
                    self.assertFalse([e for e in gh.writes if e[0] in ('promote', 'finish')])
                    continue
                gh.attempt(plan, 1)
                self.assertEqual(set(gh.registry), {r.image_repo(plan, n) + ':v2.0.0' for n in plan['outputs']})
                self.assertEqual(gh.writes[-1], ('finish', 'v2.0.0', 'false'))

    def test_recheck_after_promotion(self):
        """Mudanças durante a promoção web impedem o PATCH; a reexecução publica sem regredir latest."""
        plan = dict(d.plan(self.data, 'v2.0.0'), sha='a'*40, single=True)
        self.images(plan)
        os.environ['GITHUB_REF'] = 'refs/tags/v2.0.0'
        frontend = r.image_repo(plan, 'frontend') + ':v2.0.0'
        newer = dict(id=1, tag_name='v2.1.0', name='v2.1.0', draft=False, prerelease=False, assets=[])

        def setup(change, attempt=1, release=plan):
            gh = GitHub(self)
            if attempt == 2:
                gh.interrupt = ('promote', r.image_repo(plan, 'backend') + ':v2.0.0')
                with self.assertRaisesRegex(RuntimeError, 'interrompida'):
                    gh.attempt(release, 1)
            gh.after_promote = lambda target: target == frontend and change(gh)
            return gh, len(gh.writes)

        asset = lambda gh: gh.releases[0]['assets'][0]
        for reason, change, attempt in [
                ('Assets enviados divergentes', lambda gh: asset(gh).update(digest='sha256:' + '0'*64), 1),
                ('Assets incompletos', lambda gh: asset(gh).update(state='starter'), 1),
                ('Assets incompletos', lambda gh: gh.releases[0]['assets'].pop(), 1),
                ('Assets incompletos', lambda gh: gh.releases[0]['assets'].append(
                    dict(name='extra.txt', state='uploaded', digest='sha256:' + '1'*64)), 1),
                ('Tag alterada', lambda gh: setattr(gh, 'sha', 'b'*40), 1),
                ('alterado', lambda gh: gh.releases[0].update(draft=False), 1),
                ('alterado', lambda gh: gh.releases.append(dict(gh.releases[0], id=2)), 1),
                ('sem vínculo', lambda gh: gh.releases[0].update(body='edited'), 1),
                ('Rascunho divergente', lambda gh: gh.releases[0].update(prerelease=True), 1),
                ('não criado pelo workflow', lambda gh: gh.releases[0].update(author={'login': 'x'}), 1),
                ('target_commitish divergente', lambda gh: gh.releases[0].update(target_commitish='c'*40), 1),
                ('Decisão de latest', lambda gh: gh.releases.append(dict(newer)), 1),
                ('Decisão de latest', lambda gh: gh.releases.append(dict(newer, draft=True)), 2),
                ('Assets enviados divergentes', lambda gh: asset(gh).update(digest='sha256:' + '0'*64), 0),
                ('sem vínculo', lambda gh: gh.releases[0].update(body='edited'), 0)]:
            with self.subTest(reason=reason, attempt=attempt):
                # Tentativa 0 marca o caso sem mover latest: a reconferência vale do mesmo jeito.
                release = dict(plan, single=False) if attempt == 0 else plan
                gh, count = setup(change, attempt, release)
                with self.assertRaisesRegex(ValueError, reason):
                    gh.attempt(release, attempt or 1)
                self.assertIn(('promote', frontend), gh.since(count))
                self.assertFalse([e for e in gh.since(count) if e[0] == 'finish'])

        gh, _ = setup(lambda gh: gh.releases.append(dict(newer)))
        with self.assertRaisesRegex(ValueError, 'Decisão de latest'):
            gh.attempt(plan, 1)
        moved = dict(gh.registry)
        self.assertIn(r.image_repo(plan, 'backend') + ':latest', moved)
        self.assertTrue(gh.release(100)['draft'])
        gh.after_promote, count = None, len(gh.writes)
        gh.attempt(plan, 2)
        self.assertEqual(gh.registry, moved)
        self.assertTrue(all(e[1].endswith(':v2.0.0') for e in gh.since(count) if e[0] == 'promote'))
        self.assertEqual(gh.since(count)[-1], ('finish', 'v2.0.0', 'false'))

        for single, change in [(True, lambda gh: None), (False, lambda gh: gh.releases.append(dict(newer))),
                               (True, lambda gh: gh.releases.append(dict(newer, tag_name='v1.9.0')))]:
            with self.subTest(single=single):
                positive = dict(plan, single=single)
                gh, count = setup(change, release=positive)
                gh.attempt(positive, 1)
                self.assertEqual(gh.writes[-1], ('finish', 'v2.0.0', 'true' if single else 'false'))
                self.assertFalse(gh.release(100)['draft'])

    def test_unpersisted_evidence(self):
        self.prepare(self.cli)
        gh = self.interrupted(self.cli, 'upload', 'tool.tar.gz')
        earlier = gh.store['delivery-evidence-12-1']
        kept, count = json.loads(json.dumps(gh.releases)), len(gh.writes)
        os.environ['GITHUB_RUN_ATTEMPT'] = '2'
        for name in ('release', r.EVIDENCE):
            shutil.rmtree(name)
        with patch.object(r, 'api', gh.api), patch.object(r.subprocess, 'run', gh.run):
            r.prepare(self.cli)
            current = (r.EVIDENCE / 'evidence-12-2.json').read_bytes()
            for files in [{}, {'evidence-12-1.json': earlier[1]},
                          {'evidence-12-1.json': earlier[1], 'evidence-12-2.json': current + b' '}]:
                shutil.rmtree(r.PERSISTED, ignore_errors=True)
                r.PERSISTED.mkdir()
                for name, raw in files.items():
                    (r.PERSISTED / name).write_bytes(raw)
                with self.subTest(files=list(files)), self.assertRaisesRegex(ValueError, 'não persistida'):
                    r.publish(self.cli)
        self.assertEqual((gh.since(count), gh.releases), ([], kept))

    def test_draft_only_on_rerun(self):
        self.prepare(self.cli)
        gh = GitHub(self)
        with patch.object(r, 'api', gh.api), patch.object(r.subprocess, 'run', gh.run):
            r.prepare(self.cli)
            path, = r.EVIDENCE.iterdir()
            gh.releases.append(dict(id=1, tag_name=self.cli['tag'], name=self.cli['tag'], draft=True,
                                    prerelease=False, author={'login': r.BOT}, target_commitish='a'*40,
                                    body=r.marker('12', 1, path.read_bytes()), assets=[]))
            r.PERSISTED.mkdir()
            shutil.copy(path, r.PERSISTED)
            with self.assertRaisesRegex(ValueError, 'fora de reexecução'):
                r.publish(self.cli)
        self.assertEqual(gh.writes, [])

    @patch('scripts.release.api')
    def test_blocks(self, api):
        os.environ['GITHUB_EVENT_NAME'] = 'workflow_dispatch'
        for step in (r.prepare, r.publish):
            with self.assertRaisesRegex(ValueError, 'Evento'):
                step(self.cli)
        api.assert_not_called()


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

    def test_evidence_steps(self):
        for profile in ['cli', 'web']:
            jobs = yaml.safe_load((ROOT / f'.github/workflows/release-{profile}.yml').read_text())['jobs']
            build, = [s for s in jobs['build']['steps'] if s.get('uses', '').startswith('actions/upload-artifact@')]
            self.assertIs(build['with']['overwrite'], False)
            self.assertEqual(build['with']['retention-days'], r.WINDOW.days)
            steps = jobs['publish']['steps']
            names = [step.get('name') for step in steps]
            index = names.index('Prepare release evidence')
            prepare, persist, read, publish = steps[index:]
            self.assertTrue(prepare['run'].rstrip().endswith("prepare(json.loads(os.environ['PLAN']))\nPY"))
            self.assertTrue(persist['uses'].startswith('actions/upload-artifact@'))
            self.assertEqual(persist['with'], {
                'name': 'delivery-evidence-${{ github.run_id }}-${{ github.run_attempt }}',
                'path': 'evidence/', 'if-no-files-found': 'error', 'retention-days': 30, 'overwrite': False})
            self.assertGreaterEqual(persist['with']['retention-days'], r.WINDOW.days)
            self.assertTrue(read['uses'].startswith('actions/download-artifact@'))
            self.assertEqual(read['with'], {'pattern': 'delivery-evidence-${{ github.run_id }}-*',
                                            'path': 'evidence-run'})
            self.assertTrue(publish['run'].rstrip().endswith("publish(json.loads(os.environ['PLAN']))\nPY"))
            self.assertEqual(publish['env']['DEFAULT_BRANCH'], '${{ github.event.repository.default_branch }}')
            for step in steps[:index]:
                self.assertNotIn('publish(', step.get('run', ''))
                if 'download-artifact' in step.get('uses', ''):
                    self.assertEqual(step['with'], {'pattern': profile + '-*', 'path': 'incoming'})
            self.assertEqual(profile == 'cli', any('download-artifact' in s.get('uses', '') for s in steps[:index]))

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
