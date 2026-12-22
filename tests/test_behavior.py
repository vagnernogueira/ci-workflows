from datetime import datetime, timedelta, timezone
import unittest

import yaml

from scripts import audit, behavior as b, policy
from tests import fleet

NOW = datetime(2026, 12, 21, 12, tzinfo=timezone.utc)
PINS = policy.load({'target': {'sha': fleet.LEGACY, 'version': 'legacy'}})


def analyze(item, files=None):
    files = dict(item['files'], **(files or {}))
    files = {k: v for k, v in files.items() if v is not None}
    return b.analyze(files.get, set(files), item['data'], item['agents'], PINS, NOW, 'owner/repo')


def codes(result):
    return sorted({f['code'] for f in result['findings']})


def change(item, old, new, path=fleet.CALLER):
    text = item['files'][path]
    assert text.count(old) == 1, old
    return dict(item, files=dict(item['files'], **{path: text.replace(old, new)}))


def scenario(name, event, ref, **extra):
    return b.Scenario(name, event, ref, **extra).setup('owner/repo', 'main')


class Reader(unittest.TestCase):
    def test_yaml(self):
        doc = b.load("on:\n  push:\n    branches: [main]\njobs:\n  a:\n    if: false\n    runs-on: x\n"
                     "    with: {yes: on, b: True, c: '${{ github.sha }}'}\n")
        self.assertIn('on', doc)
        self.assertIs(doc['jobs']['a']['if'], False)
        self.assertEqual(doc['jobs']['a']['with'], {'yes': 'on', 'b': True, 'c': '${{ github.sha }}'})
        self.assertIn(True, yaml.safe_load('on: push\n'))  # leitor anterior: on vira True
        for bad in ['on: push\non: pull_request\njobs: {}', 'jobs:\n  a: {}\n  a: {}\n',
                    'x: &a {b: 1}\njobs:\n  <<: *a\n', 'jobs: [', '- a', 'on: push\n']:
            with self.subTest(bad=bad), self.assertRaises(b.WorkflowError):
                b.load(bad)

    def test_expressions(self):
        push = scenario('p', 'push', 'refs/heads/main')
        tag = scenario('t', 'push', 'refs/tags/v1.2.3')
        deleted = scenario('d', 'push', 'refs/tags/v1.2.3', deleted=True)
        pr = scenario('pr', 'pull_request', 'refs/pull/1/merge')
        dispatch = scenario('w', 'workflow_dispatch', 'refs/tags/v1.2.3')
        release = "github.event_name == 'push' && github.ref_type == 'tag' && !github.event.deleted"
        validate = "github.ref_type != 'tag' || github.event_name != 'push'"
        table = {release: [False, True, False, False, False], validate: [True, False, False, True, True],
                 '${{ !github.event.deleted }}': [True, True, False, True, True],
                 "startsWith(github.ref, 'refs/tags/V')": [False, True, True, False, True],
                 "contains(github.event_name, 'PULL')": [False, False, False, True, False],
                 False: [False] * 5, 'true': [True] * 5}
        for raw, expected in table.items():
            for sc, wanted in zip([push, tag, deleted, pr, dispatch], expected):
                with self.subTest(raw=raw, sc=sc.name):
                    self.assertIs(b.decide(raw, b.Context(sc.values, sc.nulls)), wanted)
        for raw in ["github.actor == 'me'", "fromJSON('{}')", '${{ true }} && false', "github.event.forced",
                    "github.ref == 'a' ||", 'secrets.TOKEN == 1']:
            with self.subTest(raw=raw), self.assertRaises(b.Unknown):
                b.decide(raw, b.Context(push.values, push.nulls))
        ctx = b.Context(push.values, push.nulls, {'build': False})
        self.assertIs(b.decide(None, ctx), False)
        self.assertIs(b.decide('always()', ctx), True)
        self.assertIs(b.decide("needs.build.result == 'skipped'", ctx), False)
        self.assertIs(b.decide("always() && needs.build.result == 'skipped'", ctx), True)
        self.assertIsNone(b.decide(None, b.Context(push.values, push.nulls, {'build': None})))
        token = ("${{ github.event_name == 'pull_request' && github.event.pull_request.head.repo.full_name"
                 " == github.repository && secrets.T || '' }}")
        fork = scenario('f', 'pull_request', 'refs/pull/2/merge', fork=True)
        self.assertEqual([isinstance(b.resolve(token, b.Context(s.values, s.nulls)), b.Secret)
                          for s in (pr, fork, push, dispatch)], [True, False, False, False])

    def test_filters(self):
        for patterns, name, wanted in [(['v*'], 'v1.2.3-rc.1', True), (['v*'], 'cli-v1.2.3', False),
                                       (['**'], 'feature/x', True), (['*'], 'feature/x', False),
                                       (['v[0-9]+.[0-9]+.[0-9]+'], 'v10.2.3', True),
                                       (['v[0-9]+.[0-9]+.[0-9]+'], 'v1.2.3-rc.1', False),
                                       (['v*', '!v*-rc.*'], 'v1.2.3-rc.1', False),
                                       (['v*', '!v*-rc.*', 'v1.2.3-rc.1'], 'v1.2.3-rc.1', True),
                                       ('main', 'main', True), (['releases/**'], 'releases/a/b', True)]:
            with self.subTest(patterns=patterns, name=name):
                self.assertIs(b.matches(patterns, name), wanted)
        for bad in [[], [1], ['[a'], ['?']]:
            with self.subTest(bad=bad), self.assertRaises(b.Unknown):
                b.matches(bad, 'x')


class Fleet(unittest.TestCase):
    def test_positive(self):
        for name, item in fleet.shapes().items():
            with self.subTest(name=name):
                result = analyze(item)
                self.assertEqual(result['findings'], [])
                report = result['scenarios']
                for sc in [n for n in report if n.startswith(('tag_delete', 'tag_invalid', 'dispatch_tag'))]:
                    self.assertEqual(report[sc]['publishes'], [])
                for sc in ('pull_request', 'pull_request_fork', 'push_branch', 'workflow_dispatch', 'push_other_branch'):
                    self.assertEqual(report[sc]['publishes'], [])
        shapes = fleet.shapes()
        self.assertEqual(analyze(shapes['owner/cli-tests'])['required'], [
            'validate / contract', 'validate / check', 'compatibility / cli', 'compatibility / inventory'])
        self.assertEqual(analyze(shapes['owner/web-endpoints'])['required'],
                         ['validate / contract', 'validate / check', 'frontend'])
        mixed = analyze(shapes['owner/mixed'])['scenarios']
        self.assertEqual(mixed['tag_stable:cli']['publishes'], ['cli'])
        self.assertEqual(mixed['tag_rc:site']['publishes'], ['web'])
        self.assertEqual(mixed['tag_stable:cli']['reached'], ['cli', 'web'])
        tests = analyze(shapes['owner/cli-tests'])['scenarios']
        self.assertEqual(tests['tag_stable:cli']['reached'], ['cli', 'compatibility'])

    def test_false_positives(self):
        item = fleet.shapes()['owner/cli-all-node-prs']
        without_tags = change(item, "    tags: ['**']\n", '')
        self.assertEqual(audit.interface(item['data'], '', without_tags['files'][fleet.CALLER], fleet.AGENTS,
                                         fleet.LEGACY)[1:],
                         ['Filtro de tags não cobre v1.2.3, v10.20.30, v1.2.3-rc.1, v0.10.0-rc.12'])
        self.assertEqual(codes(analyze(without_tags)), ['WF_FILTER_TAG'])
        disabled = change(item, "  cli:\n    if: github.event_name == 'push' && github.ref_type == 'tag' && "
                          "!github.event.deleted\n", '  cli:\n    if: false\n')
        result = analyze(disabled)
        self.assertEqual(codes(result), ['WF_UNREACHABLE'])
        self.assertEqual(sorted(f['scenario'] for f in result['findings']), ['tag_rc:cli', 'tag_stable:cli'])
        self.assertTrue(all(f['job'] == 'cli' and f['file'] == fleet.CALLER for f in result['findings']))

    def test_deviations(self):
        shapes = fleet.shapes()
        item, web, tests = shapes['owner/cli-companion'], shapes['owner/web-endpoints'], shapes['owner/cli-tests']
        validate = "    if: github.ref_type != 'tag' || github.event_name != 'push'\n"
        release = "  cli:\n    if: github.event_name == 'push' && github.ref_type == 'tag' && !github.event.deleted\n"
        publisher = """  publish:
    runs-on: ubuntu-latest
    permissions:
      contents: write
    steps:
      - run: gh release upload "$GITHUB_REF_NAME" dist/*
"""
        cases = {
            'WF_FILTER_BRANCH': change(item, "branches: ['main']", "branches: ['master']"),
            'WF_FILTER_TAG': change(item, "tags: ['v*']", "tags: ['v[0-9]+.[0-9]+.[0-9]+']"),
            'WF_FILTER_PATHS': change(item, '  pull_request:\n', "  pull_request:\n    paths: ['src/**']\n"),
            'WF_FILTER_EVENT': change(item, '  pull_request:\n', '  pull_request:\n    types: [opened]\n'),
            'WF_EVENT_UNEXPECTED': change(item, '  workflow_dispatch:\n', '  workflow_dispatch:\n  pull_request_target:\n'),
            'WF_EVENT_MISSING': change(item, '  workflow_dispatch:\n', ''),
            'WF_UNREACHABLE': change(item, release, release.replace('  cli:\n', '  cli:\n    needs: validate\n')),
            'WF_PERMISSIONS_BROAD': change(item, 'permissions:\n  contents: read\n', 'permissions: write-all\n'),
            'WF_PERMISSIONS_MISSING': change(web, '      packages: write\n', ''),
            'WF_REQUIRED_MISSING': change(item, validate + '    uses: vagnernogueira/ci-workflows/.github/workflows/'
                                          'validate.yml@' + fleet.LEGACY + '\n', '    runs-on: ubuntu-latest\n'),
            'WF_PROFILE_EXTRA': change(item, release, '  web:\n    uses: vagnernogueira/ci-workflows/.github/workflows/'
                                       f'release-web.yml@{fleet.LEGACY}\n    permissions:\n      contents: write\n'
                                       '      packages: write\n' + release),
            'WF_CONDITION_UNKNOWN': change(tests, '  compatibility:\n', "  compatibility:\n    if: github.actor == 'me'\n"),
            'WF_SECRET_SCOPE': change(web, "${{ github.event_name == 'pull_request' && github.event.pull_request.head"
                                      ".repo.full_name == github.repository && secrets.GH_PACKAGES_TOKEN || '' }}",
                                      '${{ secrets.GH_PACKAGES_TOKEN }}'),
            'WF_SECRETS_INHERIT': change(tests, '    uses: ./.github/workflows/tests.yml\n',
                                         '    uses: ./.github/workflows/tests.yml\n    secrets: inherit\n'),
            'WF_ENDPOINTS_MISSING': change(web, '      frontend-ws: ${{ secrets.FRONTEND_WS_URL }}\n', ''),
            'WF_PUBLISH_UNGATED': change(web, '    needs: frontend\n', ''),
            'WF_EXCEPTION_MISSING': dict(tests, agents=fleet.AGENTS),
            'WF_LOCAL_CALL_MISSING': change(tests, 'tests.yml\n', 'other.yml\n'),
            'WF_NEEDS_UNKNOWN': change(tests, '    needs: compatibility\n', '    needs: compat\n'),
            'WF_YAML_INVALID': change(item, '  workflow_dispatch:\n', '  workflow_dispatch:\n  pull_request:\n'),
            'PIN_UNKNOWN': change(item, 'release-cli.yml@' + fleet.LEGACY, 'release-cli.yml@' + fleet.LEGACY[:-1] + '0'),
            'WF_CALL_INVALID': change(item, validate, validate + '    with:\n      debug: true\n'),
        }
        for code, case in cases.items():
            with self.subTest(code=code):
                found = analyze(case)
                self.assertIn(code, codes(found), found['findings'])
        unknown = analyze(cases['WF_CONDITION_UNKNOWN'])['findings']
        self.assertIn({'code': 'WF_CONDITION_UNKNOWN', 'file': fleet.CALLER, 'job': 'compatibility',
                       'reason': 'Condição para revisão: contexto não interpretado: github.actor'}, unknown)
        self.assertIn('PIN_DIVERGENT', codes(analyze(cases['PIN_UNKNOWN'])))
        local = change(item, release, publisher + release)
        local['agents'] = fleet.AGENTS + '\n- delivery-exception publish - Publica os pacotes com o processo antigo.\n'
        self.assertEqual(codes(analyze(local)), ['WF_LOCAL_WRITE', 'WF_PUBLISH_PATH', 'WF_PUBLISH_UNGATED'])
        extra = {'.github/workflows/release.yml': """on:
  push:
    tags: ['v*']
permissions:
  contents: write
jobs:
  release:
    runs-on: ubuntu-latest
    steps:
      - uses: softprops/action-gh-release@v2
""", '.github/workflows/copy.yaml': f"""on: [push]
jobs:
  cli:
    permissions:
      contents: write
    uses: vagnernogueira/ci-workflows/.github/workflows/release-cli.yml@{fleet.LEGACY}
""", '.github/workflows/lint.yml': 'on: [pull_request]\njobs:\n  lint:\n    runs-on: x\n    steps:\n      - run: make lint\n'}
        found = analyze(item, extra)['findings']
        self.assertEqual(sorted({(f['code'], f['file']) for f in found}), [
            ('WF_LOCAL_WRITE', '.github/workflows/release.yml'),
            ('WF_PARALLEL_PUBLISHER', '.github/workflows/copy.yaml'),
            ('WF_PERMISSIONS_BROAD', '.github/workflows/lint.yml'),
            ('WF_PERMISSIONS_BROAD', '.github/workflows/release.yml'),
            ('WF_PUBLISH_PATH', '.github/workflows/release.yml')])
        nested = change(tests, 'permissions:\n  contents: read\njobs:\n',
                        'permissions:\n  contents: write\njobs:\n', '.github/workflows/tests.yml')
        self.assertEqual({(f['code'], f['file']) for f in analyze(nested)['findings']},
                         {('WF_PERMISSIONS_BROAD', '.github/workflows/tests.yml')})
        uses = '    uses: vagnernogueira/ci-workflows/.github/workflows/release-cli.yml'
        wide = change(item, '      contents: write\n' + uses, '      contents: write\n      actions: write\n' + uses)
        self.assertEqual(codes(analyze(wide)), ['WF_PERMISSIONS_BROAD'])
        removal = change(item, validate, validate + "    with:\n      allow-node-removal: 'motivo revisado'\n")
        self.assertEqual(analyze(removal)['findings'], [])
        writer = change(item, validate, validate + '    permissions:\n      contents: write\n')
        self.assertEqual(codes(analyze(writer)), ['WF_PERMISSIONS_BROAD'])

    def test_no_contract(self):
        files = {'.github/workflows/cli-release.yml': """on:
  push:
    tags: ['cli-v*']
permissions:
  contents: read
jobs:
  publish:
    permissions:
      contents: write
    runs-on: ubuntu-latest
    steps:
      - run: git push origin HEAD:main
"""}
        found = b.analyze(files.get, set(files), None, '', PINS, NOW)['findings']
        self.assertEqual(sorted(f['code'] for f in found), ['WF_LOCAL_WRITE', 'WF_PUBLISH_PATH'])


class Runs(unittest.TestCase):
    sha = 'c' * 40
    required = ['validate / contract', 'validate / check', 'frontend']

    def run_(self, **extra):
        return dict({'id': 1, 'run_attempt': 2, 'head_sha': self.sha, 'event': 'push', 'head_branch': 'main',
                     'path': '.github/workflows/delivery.yml', 'status': 'completed', 'conclusion': 'success',
                     'created_at': '2026-12-21T10:00:00Z', 'html_url': 'https://github.com/x/runs/1'}, **extra)

    def check(self, run, jobs=(), committed=NOW - timedelta(hours=2)):
        return [(f['code'], f.get('job')) for f in b.check_run(run, list(jobs), self.required, committed, NOW,
                                                              timedelta(minutes=30))]

    def test_select(self):
        old = self.run_(head_sha='d' * 40, id=7)
        wrong = [self.run_(event='pull_request'), self.run_(head_branch='dev'),
                 self.run_(path='.github/workflows/other.yml'), old]
        self.assertIsNone(b.select_run(wrong, self.sha, 'main'))
        latest = self.run_(id=9, created_at='2026-12-21T11:00:00Z')
        self.assertIs(b.select_run(wrong + [self.run_(), latest], self.sha, 'main'), latest)

    def test_states(self):
        jobs = fleet.jobs('owner/web-endpoints')
        self.assertEqual(self.check(self.run_(), jobs), [])
        self.assertEqual(self.check(None), [('CI_RUN_MISSING', None)])
        self.assertEqual(self.check(None, committed=NOW - timedelta(minutes=5)), [('CI_RUN_PENDING', None)])
        self.assertEqual(self.check(self.run_(status='in_progress', conclusion=None)), [('CI_RUN_IN_PROGRESS', None)])
        self.assertEqual(self.check(self.run_(conclusion='cancelled'), jobs), [('CI_RUN_CANCELLED', None)])
        failed = fleet.jobs('owner/web-endpoints', 'failure')
        self.assertEqual(self.check(self.run_(conclusion='failure'), failed), [
            ('CI_RUN_FAILED', None), ('CI_JOB_FAILED', 'validate / contract'), ('CI_JOB_FAILED', 'validate / check')])
        omitted = [j for j in jobs if j['name'] != 'validate / check']
        self.assertEqual(self.check(self.run_(), omitted), [('CI_JOB_MISSING', 'validate / check')])
        skipped = [dict(j, conclusion='skipped') if j['name'] == 'frontend' else j for j in jobs]
        self.assertEqual(self.check(self.run_(), skipped), [('CI_JOB_SKIPPED', 'frontend')])
        matrix = fleet.jobs('owner/cli-tests')
        matrix[3]['conclusion'] = 'failure'
        self.required = ['compatibility / cli']
        self.assertEqual(self.check(self.run_(), matrix), [('CI_JOB_FAILED', 'compatibility / cli (windows-latest)')])
        severity = {code: audit.CODES[code] for code in ('CI_RUN_PENDING', 'CI_RUN_IN_PROGRESS', 'CI_RUN_MISSING')}
        self.assertEqual(severity, {'CI_RUN_PENDING': 'warning', 'CI_RUN_IN_PROGRESS': 'warning',
                                    'CI_RUN_MISSING': 'failure'})
