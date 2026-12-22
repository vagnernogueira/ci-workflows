from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import audit, goals
from tests import fleet
from tests.test_installations import FakeHost

NOW = datetime(2026, 12, 21, 12, tzinfo=timezone.utc)


class Audit(unittest.TestCase):
    def test_interface(self):
        make = 'help dev check test build-local package test-package:'
        help_text = '\n'.join(name+' - Descrição' for name in make[:-1].split())
        goals.check_goals(make, {'cli'}, help_text)
        with self.assertRaisesRegex(ValueError,'incompleto'):
            goals.check_goals(make+'\ncustom:',{'cli'},help_text)
        with self.assertRaisesRegex(ValueError,'ausentes'):
            goals.check_goals(make,{'web'},help_text)
        caller = """jobs:
  local:
    runs-on: ubuntu-latest
  shared:
    uses: vagnernogueira/ci-workflows/.github/workflows/validate.yml@old"""
        data = {'components':[{'profile':'cli'}]}
        results = audit.interface(data,make,caller,'','new')
        self.assertIn('local sem justificativa em AGENTS.md', results)
        self.assertIn('shared usa referência divergente old',results)
        self.assertIn('release-cli.yml ausente',results)

    def test_release(self):
        c = dict(id='cli',tagPrefix='v',profile='cli',outputs=['tool'])
        manifest = dict(c,tag='v1.0.0',sha='a'*40,version='1.0.0')
        assets = {n:'sha256:'+'1'*64 for n in ['tool','delivery-release.json','SHA256SUMS']}
        sums = ''.join('1'*64+'  '+n+'\n' for n in ['tool','delivery-release.json'])
        def check():
            audit.metadata('owner/repo',c,'1.0.0','a'*40,assets,manifest,sums)
        check()
        manifest['sha']='b'*40
        with self.assertRaises(ValueError):
            check()
        manifest['sha']='a'*40
        assets['tool']='sha256:'+'2'*64
        with self.assertRaises(ValueError):
            check()


class GitHub:
    """GitHub simulado: conteúdo, execuções e releases por repositório. Nunca consulta ci-workflows."""

    def __init__(self, projects, committed='2026-12-01T00:00:00Z'):
        self.projects, self.committed, self.calls = projects, committed, []

    def item(self, repo):
        if repo == 'vagnernogueira/ci-workflows':
            raise AssertionError('A auditoria não deve ler a main de ci-workflows')
        return self.projects[repo]

    def api(self, repo, path):
        self.calls.append((repo, path))
        item, sha = self.item(repo), 'f' * 40
        names = set(item['files']) | {'delivery.json', 'AGENTS.md', 'Makefile'}
        if path == '':
            return {'full_name': repo, 'default_branch': item.get('default', 'main')}
        if path == 'commits/HEAD':
            return {'sha': sha, 'commit': {'committer': {'date': self.committed}}}
        if path == f'git/trees/{sha}?recursive=1':
            tree = [{'path': p, 'type': 'blob'} for p in names] + [{'path': '.github', 'type': 'tree'}]
            return {'tree': tree[:1], 'truncated': True} if item.get('truncated') else {'tree': tree}
        if path.startswith('contents') and path.endswith(f'?ref={sha}'):
            folder = path[len('contents'):-len(f'?ref={sha}')].lstrip('/')
            if folder in item.get('broken', ()):
                raise subprocess.CalledProcessError(1, 'gh')
            if folder in names:
                return {'type': 'file', 'path': folder}
            prefix = folder + '/' if folder else ''
            children = {n[len(prefix):].split('/')[0]: 'dir' if '/' in n[len(prefix):] else 'file'
                        for n in names if n.startswith(prefix)}
            if not children:
                raise subprocess.CalledProcessError(1, 'gh')
            return [{'name': n, 'type': t} for n, t in children.items()]
        if path.startswith('commits/refs/tags/'):
            tags = item.get('tags', {})
            if path[len('commits/refs/tags/'):] not in tags:
                raise subprocess.CalledProcessError(1, 'gh')
            return {'sha': tags[path[len('commits/refs/tags/'):]]}
        if path.startswith('actions/workflows/delivery.yml/runs?'):
            branch = item.get('default', 'main')
            assert f'head_sha={sha}' in path and 'event=push' in path and f'branch={branch}&' in path, path
            return {'workflow_runs': item.get('runs', [{
                'id': 1, 'run_attempt': 1, 'head_sha': sha, 'event': 'push', 'head_branch': branch,
                'path': fleet.CALLER, 'status': 'completed', 'conclusion': 'success',
                'created_at': '2026-12-01T00:01:00Z', 'html_url': 'https://github.com/x/runs/1'}])}
        raise AssertionError(path)

    def pages(self, repo, path):
        item = self.item(repo)
        if path.startswith('releases?'):
            return item.get('releases', [])
        if path == 'actions/runs/1/attempts/1/jobs?per_page=100':
            return [{'jobs': item.get('jobs', fleet.jobs(repo))}]
        raise AssertionError(path)

    def source(self, repo, sha, path):
        item = self.item(repo)
        if path == 'delivery.json':
            return json.dumps(item['data'])
        if path == 'AGENTS.md':
            return item['agents']
        if path == 'Makefile':
            return MAKE
        return item['files'][path]


MAKE = '\n'.join(['help:', *(f'\t@echo "{t} - Descrição"' for t in
                             ['help', 'dev', 'test', 'check', 'build-local', 'package', 'test-package', 'test-image']),
                  'dev test check build-local package test-package test-image:'])


class Fleet(unittest.TestCase):
    def run_fleet(self, projects, workflow, now=NOW, **extra):
        github = GitHub(projects)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / 'fleet.json'
        config = dict({'projects': {name: {'installation': []} for name in projects}}, **extra)
        if workflow is not None:
            config['workflow'] = workflow
        path.write_text(json.dumps(config))
        out, err = io.StringIO(), io.StringIO()
        with patch.object(audit, 'api', github.api), patch.object(audit, 'pages', github.pages), \
                patch.object(audit, 'source', github.source), patch.object(audit, 'published'), \
                patch.object(audit.policy, 'utc', side_effect=lambda value=None: now if value is None
                             else value.astimezone(timezone.utc)), \
                redirect_stdout(out), redirect_stderr(err):
            code = audit.main([str(path)])
        return code, json.loads(out.getvalue()), err.getvalue()

    def statuses(self, report):
        return {name: (row['status'], tuple(f['code'] for f in row['failures'] + row['warnings']))
                for name, row in report['results'].items()}

    def test_docs_only_commit(self):
        code, report, _ = self.run_fleet(fleet.shapes(), {'target': {'sha': fleet.LEGACY, 'version': 'legacy'}})
        self.assertEqual(code, 0)
        self.assertEqual(set(self.statuses(report).values()), {('ok', ())})
        self.assertEqual(report['pin'], fleet.LEGACY)
        self.assertEqual(report['projects'], {name: [] for name in fleet.shapes()})
        self.assertEqual(report['summary'], {'failures': 0, 'warnings': 0, 'failed': [], 'pending': []})

    def test_transition(self):
        until = '2027-01-31T00:00:00Z'
        legacy = {'sha': fleet.LEGACY, 'version': 'legacy', 'until': until}
        updated = {'sha': fleet.NEXT, 'version': '1.0.0', 'until': until}
        current = {'target': {'sha': fleet.NEXT, 'version': '1.0.0'}, 'accepted': [legacy]}
        old, new = fleet.shapes(), fleet.shapes(fleet.NEXT)
        code, report, _ = self.run_fleet(old, current)
        self.assertEqual(code, 0)
        self.assertEqual({s for s, _ in self.statuses(report).values()}, {'warning'})
        row = report['results']['owner/cli-companion']
        self.assertEqual([w['code'] for w in row['warnings']], ['PIN_ACCEPTED', 'PIN_ACCEPTED'])
        self.assertEqual(row['warnings'][0]['repo'], 'owner/cli-companion')
        self.assertEqual(report['projects']['owner/cli-companion'], [])
        partial = {name: (new if i % 2 else old)[name] for i, name in enumerate(old)}
        code, report, _ = self.run_fleet(partial, current)
        self.assertEqual(code, 0)
        self.assertEqual({s for s, _ in self.statuses(report).values()}, {'ok', 'warning'})
        rollback = {'target': {'sha': fleet.LEGACY, 'version': 'legacy'}, 'accepted': [updated]}
        code, report, _ = self.run_fleet(partial, rollback)
        self.assertEqual(code, 0)
        self.assertEqual(report['workflow']['target']['sha'], fleet.LEGACY)
        code, report, _ = self.run_fleet(old, current, now=datetime(2027, 2, 1, tzinfo=timezone.utc))
        self.assertEqual(code, 1)
        self.assertEqual(self.statuses(report)['owner/mixed'], ('failure', ('PIN_EXPIRED',) * 3))
        self.assertTrue(report['workflow']['accepted'][0]['expired'])

    def test_tampered(self):
        projects = fleet.shapes()
        tampered = fleet.LEGACY[:-1] + '0'
        item = projects['owner/cli-companion']
        projects['owner/tampered'] = dict(item, files={fleet.CALLER: item['files'][fleet.CALLER].replace(
            'release-cli.yml@' + fleet.LEGACY, 'release-cli.yml@' + tampered)})
        code, report, _ = self.run_fleet(projects, {'target': {'sha': fleet.LEGACY, 'version': 'legacy'}})
        self.assertEqual(code, 1)
        statuses = self.statuses(report)
        self.assertEqual({statuses[name] for name in fleet.SIX}, {('ok', ())})
        self.assertEqual(statuses['owner/tampered'], ('failure', ('PIN_UNKNOWN', 'PIN_DIVERGENT')))
        self.assertEqual(report['projects']['owner/tampered'][0], 'cli usa referência divergente ' + tampered)
        self.assertEqual(report['summary']['failed'], ['owner/tampered'])

    def test_central_error(self):
        projects = {'owner/mixed': fleet.shapes()['owner/mixed']}
        for workflow, message in [(None, 'fleet.workflow ausente'),
                                  ({'target': {'sha': 'main', 'version': 'legacy'}}, 'workflow.target.sha'),
                                  ({'target': {'sha': fleet.LEGACY, 'version': 'legacy'},
                                    'accepted': [{'sha': fleet.NEXT, 'version': '1', 'until': '2027-01-31'}]},
                                   'UTC')]:
            with self.subTest(message=message):
                code, report, err = self.run_fleet(projects, workflow)
                self.assertEqual(code, 2)
                self.assertEqual(report['error']['code'], 'CONFIG_INVALID')
                self.assertIn(message, report['error']['reason'])
                self.assertIn('Configuração da frota inválida', err)
        code, report, _ = self.run_fleet(projects, {'target': {'sha': fleet.LEGACY, 'version': 'legacy'}}, extra=1)
        self.assertEqual((code, report['error']['code']), (2, 'CONFIG_INVALID'))

    def test_options_ci_and_drafts(self):
        projects = fleet.shapes()
        projects['owner/cli-native'] = dict(projects['owner/cli-native'], runs=[])
        projects['owner/cli-tests'] = dict(projects['owner/cli-tests'], jobs=[
            j for j in fleet.jobs('owner/cli-tests') if j['name'] != 'compatibility / inventory'])
        projects['bad name'] = {}
        workflow = {'target': {'sha': fleet.LEGACY, 'version': 'legacy'}}
        github = GitHub(projects)
        options = {name: {'installation': []} for name in projects}
        options['owner/mixed'] = {'containers': {'frontend': 'site', 'tool.pyz': 'cli'}, 'installation': []}
        options['owner/cli-companion'] = {'pending': 'yes', 'other': 1}
        options['owner/cli-all-node-prs'] = {'pending': True, 'containers': {'x': '-rm'}}
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / 'fleet.json'
        path.write_text(json.dumps({'workflow': workflow, 'projects': options}))
        out = io.StringIO()
        with patch.object(audit, 'api', github.api), patch.object(audit, 'pages', github.pages), \
                patch.object(audit, 'source', github.source), patch.object(audit, 'published'), redirect_stdout(out):
            code = audit.main([str(path)])
        report = json.loads(out.getvalue())
        self.assertEqual(code, 1)
        statuses = self.statuses(report)
        self.assertEqual(statuses['owner/web-endpoints'], ('ok', ()))
        self.assertEqual(statuses['owner/cli-native'], ('failure', ('CI_RUN_MISSING',)))
        self.assertEqual(statuses['owner/cli-tests'], ('failure', ('CI_JOB_MISSING',)))
        self.assertEqual(report['results']['owner/cli-tests']['failures'][0]['job'], 'compatibility / inventory')
        self.assertEqual(statuses['owner/mixed'], ('failure', ('FLEET_OPTION_INVALID',)))
        self.assertEqual(report['projects']['owner/mixed'], ['containers.tool.pyz não corresponde a uma saída web'])
        self.assertEqual(statuses['owner/cli-companion'][1], ('FLEET_OPTION_INVALID',) * 2)
        self.assertEqual(statuses['owner/cli-all-node-prs'][1], ('FLEET_OPTION_INVALID',))
        self.assertEqual(statuses['bad name'][1], ('FLEET_OPTION_INVALID',))
        self.assertEqual(report['summary']['failed'], ['bad name', 'owner/cli-all-node-prs', 'owner/cli-companion',
                                                       'owner/cli-native', 'owner/cli-tests', 'owner/mixed'])
        self.assertEqual(statuses['owner/cli-native-alt'], ('ok', ()))
        self.assertFalse(any(repo == 'bad name' for repo, _ in github.calls))

    def test_compat(self):
        projects = fleet.shapes()
        github = GitHub(projects)
        with patch.object(audit, 'api', github.api), patch.object(audit, 'pages', github.pages), \
                patch.object(audit, 'source', github.source), patch.object(audit, 'published'):
            self.assertEqual(audit.inspect_repo('owner/cli-native', {}, fleet.LEGACY), [])
            self.assertEqual(audit.inspect_repo('owner/cli-native', {}, fleet.NEXT),
                             ['validate usa referência divergente ' + fleet.LEGACY,
                              'cli usa referência divergente ' + fleet.LEGACY])
        self.assertEqual(set(audit.CODES.values()), {'failure', 'warning'})

    def test_branch_and_tree(self):
        projects = fleet.shapes()
        workflow = {'target': {'sha': fleet.LEGACY, 'version': 'legacy'}}
        projects['owner/cli-native'] = dict(projects['owner/cli-native'], default='trunk')
        projects['owner/cli-tests'] = dict(projects['owner/cli-tests'], truncated=True)
        projects['owner/web-endpoints'] = dict(projects['owner/web-endpoints'], truncated=True,
                                               broken=['.github/workflows'])
        code, report, _ = self.run_fleet(projects, workflow)
        self.assertEqual(code, 1)
        statuses = self.statuses(report)
        native = report['results']['owner/cli-native']
        self.assertEqual(native['branch'], 'trunk')
        self.assertEqual(statuses['owner/cli-native'][1][:2], ('CONTRACT_BRANCH_MISMATCH', 'WF_FILTER_BRANCH'))
        self.assertEqual(native['failures'][0]['reason'], 'branch main difere da branch padrão trunk')
        self.assertEqual(statuses['owner/cli-tests'], ('ok', ()))
        self.assertEqual(statuses['owner/web-endpoints'], ('failure', ('TREE_INCOMPLETE',)))
        self.assertIn('Árvore truncada', report['projects']['owner/web-endpoints'][0])
        self.assertEqual(statuses['owner/mixed'], ('ok', ()))

    def test_drafts(self):
        projects = fleet.shapes()
        draft = {'draft': True, 'target_commitish': 'main', 'created_at': '2026-12-01T06:00:00Z'}
        projects['owner/web-endpoints'] = dict(projects['owner/web-endpoints'], tags={'v1.0.0': 'e' * 40}, releases=[
            dict(draft, tag_name='v1.0.0', name='v1.0.0', html_url='https://github.com/x/releases/1',
                 assets=[{'name': 'SHA256SUMS'}, {'name': 'delivery-release.json'}]),
            dict(draft, tag_name='v1.1.0', name='v1.1.0', created_at='bad', assets=[]),
            dict(draft, tag_name='', name='sem tag', assets=[]),
            {'draft': False, 'tag_name': 'v0.9.0'}])
        code, report, _ = self.run_fleet(projects, {'target': {'sha': fleet.LEGACY, 'version': 'legacy'}})
        self.assertEqual(code, 0)
        row = report['results']['owner/web-endpoints']
        self.assertEqual((row['status'], row['failures'], row['warnings']), ('ok', [], []))
        self.assertEqual(row['drafts'], [
            {'tag': 'v1.0.0', 'tag_sha': 'e' * 40, 'target_commitish': 'main', 'name': 'v1.0.0',
             'created_at': '2026-12-01T06:00:00Z', 'age_days': 20, 'assets': ['SHA256SUMS', 'delivery-release.json'],
             'url': 'https://github.com/x/releases/1'},
            {'tag': 'v1.1.0', 'tag_sha': None, 'target_commitish': 'main', 'name': 'v1.1.0', 'created_at': 'bad',
             'age_days': None, 'assets': [], 'url': None, 'tag_sha_unavailable': 'Tag inexistente ou inacessível'},
            {'tag': None, 'tag_sha': None, 'target_commitish': 'main', 'name': 'sem tag',
             'created_at': '2026-12-01T06:00:00Z', 'age_days': 20, 'assets': [], 'url': None,
             'tag_sha_unavailable': 'Rascunho sem tag'}])
        self.assertEqual(report['results']['owner/mixed']['drafts'], [])

    def test_installations(self):
        """Instalações conferidas pelo novo leitor, com contrato, releases, CI e pending juntos."""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        host = FakeHost(folder.name)
        stale = host.root / 'bin/tool-stale'
        stale.write_bytes(b'outra build')
        binary = {'type': 'binary', 'path': str(host.root / 'bin/tool'), 'artifact': 'tool-linux-x64',
                  'version': '1.0.0', 'service': 'tool.service'}
        image = {'type': 'container', 'artifact': 'site', 'version': '1.0.0', 'container': 'site'}
        projects = fleet.shapes()
        for name, version in [('owner/cli-native', 'cli'), ('owner/cli-native-alt', 'cli'),
                              ('owner/web-endpoints', 'site'), ('owner/cli-all-node-prs', 'cli')]:
            item = projects[name]
            projects[name] = dict(item, files=dict(item['files'], **{f'versions/{version}.txt': '1.0.0\n'}))
        options = {name: {'installation': []} for name in projects}
        options['owner/cli-native'] = {'installation': [binary]}
        options['owner/cli-native-alt'] = {'installation': [
            {k: v for k, v in binary.items() if k != 'service'} | {'path': str(stale)}]}
        options['owner/web-endpoints'] = {'containers': {'site': 'site'}, 'installation': [image]}
        options['owner/cli-all-node-prs'] = {'pending': True, 'installation': [dict(binary, extra=1)]}
        options['owner/cli-companion'] = {}
        github = GitHub(projects)
        path = Path(folder.name) / 'fleet.json'
        path.write_text(json.dumps({'workflow': {'target': {'sha': fleet.LEGACY, 'version': 'legacy'}},
                                    'projects': options}))
        out = io.StringIO()
        with patch.object(audit, 'api', github.api), patch.object(audit, 'pages', github.pages), \
                patch.object(audit, 'source', github.source), patch.object(audit, 'published') as published, \
                patch.object(audit.installations, 'Host', lambda: host), redirect_stdout(out):
            code = audit.main([str(path)])
        report = json.loads(out.getvalue())
        statuses = self.statuses(report)
        self.assertEqual(code, 1)
        self.assertNotIn('installations', report)
        self.assertEqual(statuses['owner/cli-native'], ('ok', ()))
        self.assertEqual(statuses['owner/web-endpoints'], ('ok', ()))
        self.assertEqual(statuses['owner/cli-native-alt'], ('failure', ('INSTALL_CONTENT_MISMATCH',)))
        failure = report['results']['owner/cli-native-alt']['failures'][0]
        self.assertEqual((failure['severity'], failure['repo'], failure['target']),
                         ('failure', 'owner/cli-native-alt', str(stale)))
        self.assertEqual(report['projects']['owner/cli-native-alt'], [failure['reason']])
        self.assertEqual(statuses['owner/cli-companion'], ('warning', ('INSTALL_UNREGISTERED',)))
        self.assertEqual(report['projects']['owner/cli-companion'], [])
        self.assertEqual(statuses['owner/cli-all-node-prs'], ('failure', ('INSTALL_INVALID',)))
        self.assertEqual(report['summary']['failed'], ['owner/cli-native-alt'])
        self.assertEqual(report['summary']['pending'], ['owner/cli-all-node-prs'])
        calls = {c.args[0]: c.args for c in published.call_args_list}
        self.assertEqual(calls['owner/web-endpoints'][3], {'site': 'site'})
        self.assertEqual(host.calls.count('releases/tags/v1.0.0'), 3)

    def test_legacy_inventory(self):
        """Inventário anterior, sem installation: instalações ficam informativas e a saída segue 0."""
        projects = fleet.shapes()
        github = GitHub(projects)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / 'fleet.json'
        path.write_text(json.dumps({'workflow': {'target': {'sha': fleet.LEGACY, 'version': 'legacy'}},
                                    'projects': {name: {} for name in projects}}))
        out = io.StringIO()
        with patch.object(audit, 'api', github.api), patch.object(audit, 'pages', github.pages), \
                patch.object(audit, 'source', github.source), patch.object(audit, 'published'), \
                patch.object(audit.installations.Host, 'run', side_effect=AssertionError('sem host')), \
                redirect_stdout(out):
            code = audit.main([str(path)])
        report = json.loads(out.getvalue())
        self.assertEqual(code, 0)
        self.assertEqual(set(self.statuses(report).values()), {('warning', ('INSTALL_UNREGISTERED',))})
        self.assertEqual(report['projects'], {name: [] for name in projects})
        self.assertEqual(report['summary']['warnings'], len(projects))
