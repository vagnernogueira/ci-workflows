from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from scripts import policy, workflow_updates as w
from tests.test_compatibility import record

ROOT = Path(__file__).resolve().parents[1]
REPO = 'owner/app'
LEGACY, TARGET, NEWER, OLD, NEXT = '1' * 40, 'a' * 40, '3' * 40, '4' * 40, '6' * 40
NOW = datetime(2026, 12, 21, tzinfo=timezone.utc)
WORKFLOW = {'target': {'sha': TARGET, 'version': 'v1.0.0'},
            'accepted': [{'sha': LEGACY, 'version': 'legacy', 'until': '2027-01-31T00:00:00Z'},
                         {'sha': OLD, 'version': 'v0.9.0', 'until': '2027-01-31T00:00:00Z'},
                         {'sha': NEWER, 'version': 'v2.0.0', 'until': '2027-01-31T00:00:00Z'}]}
RECORD = record(sha=TARGET, accepted=[{'sha': LEGACY, 'version': 'legacy', 'until': '2027-01-31T00:00:00Z'},
                                     {'sha': OLD, 'version': 'v0.9.0', 'until': '2027-01-31T00:00:00Z'}])
CONTRACT = json.loads((ROOT / 'examples/mixed/delivery.json').read_text())
MAKEFILE = (ROOT / 'examples/mixed/Makefile').read_bytes()
EXCEPTION = b'''  lint:
    runs-on: ubuntu-24.04
    steps:
      - run: make lint  # delivery-exception preservada
'''
ENV = {'GIT_AUTHOR_NAME': 'bot', 'GIT_AUTHOR_EMAIL': 'bot@example.com',
       'GIT_COMMITTER_NAME': 'bot', 'GIT_COMMITTER_EMAIL': 'bot@example.com'}
FILE = ('-c', 'protocol.allow=never', '-c', 'protocol.file.allow=always')


def caller(pin=LEGACY, crlf=False, comment=b''):
    text = (ROOT / 'examples/callers/delivery.yml').read_bytes().replace(
        b'SHA_PLACEHOLDER', pin.encode() + comment) + EXCEPTION
    return text.replace(b'\n', b'\r\n') if crlf else text


def uses(name, pin, quote=b'', comment=b'', trail=b''):
    return (b'    uses: ' + quote + b'vagnernogueira/ci-workflows/.github/workflows/' + name + b'@'
            + pin.encode() + quote + comment + trail)


def validate_with(block):
    line = b'    uses: vagnernogueira/ci-workflows/.github/workflows/validate.yml'
    return caller().replace(line, b'    with:\n      ' + block + b'\n' + line)


def files(data=None, **changes):
    result = {'delivery.json': json.dumps(data or CONTRACT, indent=2).encode(),
              'Makefile': MAKEFILE, w.CALLER: caller()}
    result.update(changes)
    return result


def context(rec=RECORD, workflow=WORKFLOW, now=NOW):
    return {'policy': policy.load(workflow), 'record': rec, 'now': now}


class Assess(unittest.TestCase):
    def check(self, status, expected=None, ctx=None, **changes):
        try:
            result = w.assess(files(**changes), 'main', ctx or context())
        except w.Migrate as error:
            result = {'status': 'migrate', 'reason': str(error), 'findings': error.findings}
        self.assertEqual(result['status'], status, result.get('reason'))
        if expected:
            self.assertRegex(result['reason'], expected)
        return result

    def test_first_migration_next_version_and_repeat(self):
        follow = {'target': {'sha': NEXT, 'version': 'v1.1.0'},
                  'accepted': [{'sha': TARGET, 'version': 'v1.0.0', 'until': '2027-01-31T00:00:00Z'}]}
        later = context(record(sha=NEXT, version='v1.1.0', accepted=follow['accepted']), follow)
        for crlf in (False, True):
            eol = b'\r\n' if crlf else b'\n'
            quoted = uses(b'release-web.yml', LEGACY, b'"', trail=b'  ')
            original = caller(crlf=crlf).replace(uses(b'release-web.yml', LEGACY) + eol, quoted + eol)
            first = self.check('ready', **{w.CALLER: original})
            self.assertEqual(first['comments'], {'updated': 0, 'added': 3})
            expected = original.replace(quoted, uses(b'release-web.yml', TARGET, b'"', b' # v1.0.0', b'  '))
            for name in (b'validate.yml', b'release-cli.yml'):
                expected = expected.replace(uses(name, LEGACY) + eol,
                                            uses(name, TARGET, comment=b' # v1.0.0') + eol)
            self.assertEqual(first['content'], expected)
            self.assertEqual(expected.count(b'\r\n'), original.count(b'\r\n'))
            self.assertIn(EXCEPTION.replace(b'\n', eol), expected)
            self.check('current', **{w.CALLER: expected})
            second = self.check('ready', ctx=later, **{w.CALLER: expected})
            self.assertEqual(second['comments'], {'updated': 3, 'added': 0})
            self.assertEqual(second['content'], expected.replace(TARGET.encode(), NEXT.encode())
                             .replace(b'# v1.0.0', b'# v1.1.0'))
            self.assertEqual(second['content'].count(b'# v'), 3)
            self.check('current', ctx=later, **{w.CALLER: second['content']})
        self.assertEqual(first['exceptions'], ['lint'])
        self.assertEqual([r['job'] for r in first['references']], ['validate', 'cli', 'web'])
        self.assertEqual((first['review'], first['rollback']), ('check', False))
        self.assertEqual(first['findings'][0]['code'], 'PIN_ACCEPTED')

    def test_version_comments(self):
        old = caller(OLD, comment=b' # v0.9.0').replace(
            b'release-cli.yml@' + OLD.encode() + b' # v0.9.0', b'release-cli.yml@' + OLD.encode())
        result = self.check('ready', **{w.CALLER: old})
        self.assertEqual(result['comments'], {'updated': 2, 'added': 1})
        self.assertEqual(result['content'], old.replace(OLD.encode(), TARGET.encode()).replace(
            b'# v0.9.0', b'# v1.0.0').replace(uses(b'release-cli.yml', TARGET) + b'\n',
                                              uses(b'release-cli.yml', TARGET, comment=b' # v1.0.0') + b'\n'))
        self.check('current', **{w.CALLER: caller(TARGET, comment=b' # v1.0.0')})
        self.check('migrate', 'diverge do pin', **{w.CALLER: caller(OLD, comment=b' # v0.8.0')})
        self.check('migrate', 'diverge do pin', **{w.CALLER: caller(LEGACY, comment=b' # v0.9.0')})
        self.check('migrate', 'fora do formato', **{w.CALLER: caller(OLD, comment=b' # pin 0.9.0')})

    def test_foreign_comments(self):
        def note(pin):
            return caller(pin).replace(uses(b'release-cli.yml', pin),
                                       uses(b'release-cli.yml', pin, trail=b'   # job de CLI'))
        self.check('migrate', 'terceiros na linha do pin em cli', **{w.CALLER: note(LEGACY)})
        self.check('current', **{w.CALLER: note(TARGET)})

    def test_sources(self):
        self.check('current', **{w.CALLER: caller(TARGET)})
        unknown = self.check('migrate', 'divergente', **{w.CALLER: caller('5' * 40)})
        self.assertEqual(unknown['findings'][0]['code'], 'PIN_UNKNOWN')
        late = datetime(2027, 2, 1, tzinfo=timezone.utc)
        expired = self.check('migrate', 'vencido', ctx=context(now=late))
        self.assertEqual(expired['findings'][0]['code'], 'PIN_EXPIRED')
        undeclared = record(sha=TARGET, accepted=[])
        self.check('migrate', 'compatibilidade', ctx=context(undeclared))
        lapsed = record(sha=TARGET, accepted=[{'sha': LEGACY, 'version': 'legacy',
                                               'until': '2026-12-01T00:00:00Z'}])
        self.check('migrate', 'compatibilidade', ctx=context(lapsed))
        rollback = self.check('ready', ctx=context(undeclared), **{w.CALLER: caller(NEWER)})
        self.assertTrue(rollback['rollback'])
        self.check('waiting', ctx=context(None))
        mixed = caller().replace(b'release-web.yml@' + LEGACY.encode(), b'release-web.yml@' + OLD.encode())
        self.assertEqual(self.check('migrate', 'diferentes', **{w.CALLER: mixed})['findings'][-1]['code'],
                         'PIN_DIVERGENT')
        self.check('migrate', 'SHA completo', **{w.CALLER: caller('v1')})

    def test_unknown_interface(self):
        cases = [
            ('Contrato', {'delivery.json': b'{"schemaVersion": 2}'}),
            ('Contrato', {'delivery.json': b'{'}),
            ('ausente', {'delivery.json': None}),
            ('ausente', {w.CALLER: None}),
            ('branch', {'delivery.json': json.dumps(dict(CONTRACT, branch='dev')).encode()}),
            ('formato desconhecido', {w.CALLER: caller() + b'#   uses: vagnernogueira/ci-workflows/x\n'}),
            ('YAML', {w.CALLER: b'jobs: [\n'}),
            ('foo', {w.CALLER: validate_with(b'foo: 1')}),
            ('with ou secrets', {w.CALLER: caller().replace(b'      packages: write\n',
                                                            b'      packages: write\n    secrets: inherit\n')}),
            ('packages', {w.CALLER: caller().replace(b'      packages: write\n', b'')}),
            ('release-web', {w.CALLER: caller().split(b'  web:')[0] + EXCEPTION}),
            ('Makefile', {'Makefile': MAKEFILE.replace(b'test-image', b'image-test')}),
            ('Makefile', {'Makefile': None}),
        ]
        for expected, change in cases:
            with self.subTest(expected=expected):
                self.check('migrate', expected, **change)
        self.check('migrate', 'release-yaml.yml', **{w.CALLER: caller().replace(
            b'release-cli.yml@', b'release-yaml.yml@')})
        self.check('migrate', 'schemaVersion', ctx=context(record(sha=TARGET, schemaVersions=[2])))

    def test_one_call_per_workflow(self):
        def extra(name, workflow):
            return (caller() + f'  {name}:\n    uses: vagnernogueira/ci-workflows/.github/workflows/'
                    f'{workflow}@{LEGACY}\n'.encode())
        site, cli = CONTRACT['components']
        head, rest = caller().split(b'  cli:')
        web_only = head + b'  web:' + rest.split(b'  web:')[1]
        self.check('migrate', 'validate.yml chamado mais de uma vez: validate, again',
                   **{w.CALLER: extra('again', 'validate.yml')})
        self.check('migrate', 'release-cli.yml chamado mais de uma vez: cli, again',
                   **{w.CALLER: extra('again', 'release-cli.yml')})
        self.check('migrate', 'web chama release-web.yml sem componente desse perfil',
                   **{'delivery.json': json.dumps(dict(CONTRACT, components=[cli])).encode()})
        self.check('migrate', 'Caller sem release-cli.yml', **{w.CALLER: web_only})
        result = self.check('ready', **{'delivery.json': json.dumps(dict(CONTRACT, components=[site])).encode(),
                                        w.CALLER: web_only})
        self.assertEqual((result['exceptions'], [r['job'] for r in result['references']]),
                         (['lint'], ['validate', 'web']))
        self.assertIn(EXCEPTION, result['content'])

    def test_review(self):
        node = json.dumps(dict(CONTRACT, nodeVersion='24.1.0', nodeUpdates='minor')).encode()
        manual = record(sha=TARGET)
        manual['requirements']['callerChangeReview'] = False
        self.assertEqual(self.check('ready', **{'delivery.json': node})['review'], 'matrix')
        self.check('blocked', 'matriz Node', ctx=context(manual), **{'delivery.json': node})
        opted = validate_with(b'all-node-prs: true')
        self.assertEqual(self.check('ready', ctx=context(manual),
                                    **{'delivery.json': node, w.CALLER: opted})['review'], 'matrix')
        self.assertEqual(self.check('ready', ctx=context(manual))['review'], 'check')

    def test_history(self):
        def pr(number, version, state='closed', merged=False):
            return {'number': number, 'version': version, 'state': state, 'html_url': str(number),
                    'merged_at': '2026-12-01T00:00:00Z' if merged else None}
        self.assertEqual(w.screen([pr(2, 'v0.9.0', 'open')], 'v1.0.0')[0], 'open')
        self.assertEqual(w.screen([pr(3, 'v1.0.0'), pr(2, 'v1.0.0', merged=True)], 'v1.0.0')[0], 'declined')
        self.assertEqual(w.screen([pr(3, 'v1.0.0', merged=True)], 'v1.0.0')[0], 'reverted')
        self.assertEqual(w.screen([pr(5, 'v2.0.0', merged=True), pr(3, 'v1.0.0', merged=True)],
                                  'v1.0.0'), (None, None))
        self.assertEqual(w.screen([pr(5, 'v0.9.0')], 'v1.0.0'), (None, None))
        with mock.patch.object(w, 'api', side_effect=w.ApiError('indisponível')):
            self.assertEqual(w.checks(REPO, 'f' * 40), {'error': 'indisponível'})


class Hub:
    """GitHub simulado: metadados, PRs, arquivos, verificações e releases."""

    def __init__(self):
        self.prs, self.posts, self.files, self.hooks = [], [], {}, []
        self.releases = []

    def pr(self, branch, state='open', merged=False, base='main', origin=REPO):
        number = 100 + len(self.prs)
        item = {'number': number, 'state': state, 'html_url': f'https://github.com/{REPO}/pull/{number}',
                'head': {'ref': branch, 'sha': 'f' * 40, 'repo': {'full_name': origin}},
                'base': {'ref': base}, 'merged_at': '2026-12-01T00:00:00Z' if merged else None}
        self.prs.append(item)
        return item

    def __call__(self, path, body=None, pages=False):
        if body is not None:
            self.posts.append((path, body))
            return self.pr(body['head'])
        if path == 'repos/' + REPO:
            return {'full_name': REPO, 'archived': False, 'disabled': False, 'default_branch': 'main'}
        if '/pulls?' in path:
            hook = self.hooks.pop(0) if self.hooks else None
            if hook:
                hook()
            return list(reversed(self.prs))
        if path.endswith('/files?per_page=100'):
            return self.files.get(path.split('/')[-2], [])
        if '/check-runs' in path:
            return {'total_count': 2, 'check_runs': [
                {'name': 'validate / check', 'status': 'completed', 'conclusion': 'success'},
                {'name': 'validate / node-review (tool)', 'status': 'queued', 'conclusion': None}]}
        if path.endswith('/releases?per_page=100'):
            return self.releases
        raise AssertionError(path)


class Remote(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.remote = self.tmp / 'remote.git'
        self.git(self.tmp, 'init', '-q', '--bare', str(self.remote))
        self.work = self.tmp / 'work'
        self.git(self.tmp, 'init', '-q', '-b', 'main', str(self.work))
        for path, data in files().items():
            (self.work / path).parent.mkdir(parents=True, exist_ok=True)
            (self.work / path).write_bytes(data)
        (self.work / 'run.sh').write_text('#!/bin/sh\necho nunca executado\n')
        (self.work / 'run.sh').chmod(0o755)
        self.commit('consumer')
        self.hub = Hub()
        self.enterContext(mock.patch.object(w, 'api', self.hub))
        self.enterContext(mock.patch.object(w, 'remote', lambda repo: 'file://' + str(self.remote)))
        self.enterContext(mock.patch.object(w, 'PROTOCOL', FILE))
        self.enterContext(mock.patch.dict(os.environ, ENV))

    def git(self, cwd, *args):
        return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', *args], cwd=cwd,
                              check=True, capture_output=True).stdout.decode().strip()

    def commit(self, message, branch='main'):
        self.git(self.work, 'add', '-A')
        self.git(self.work, 'commit', '-qm', message)
        # Simula terceiros, que podem reescrever branches; o atualizador nunca usa +.
        self.git(self.work, 'push', '-q', str(self.remote), f'+HEAD:refs/heads/{branch}')
        return self.git(self.work, 'rev-parse', 'HEAD')

    def refs(self):
        return self.git(self.remote, 'for-each-ref', '--format=%(refname) %(objectname)')

    def propose(self, apply=False, ctx=None):
        return w.propose(REPO, ctx or context(), apply)

    def test_preview_apply_and_repeat(self):
        base = self.git(self.work, 'rev-parse', 'HEAD')
        before = self.refs()
        result = self.propose()
        self.assertEqual(result['status'], 'planned', result)
        self.assertEqual((result['branch'], result['base']), ('automation/ci-workflows-v1.0.0', base))
        self.assertEqual(result['title'], 'chore(ci): ci-workflows legacy → v1.0.0')
        self.assertEqual((self.refs(), self.hub.posts), (before, []))
        self.assertEqual(self.propose()['status'], 'planned')
        created = self.propose(apply=True)
        self.assertEqual(created['status'], 'created', created)
        self.assertEqual(created['checks'], {'total': 2, 'pending': ['validate / node-review (tool)'],
                                             'failed': [], 'review': 1})
        branch = 'refs/heads/automation/ci-workflows-v1.0.0'
        head = self.git(self.remote, 'rev-parse', branch)
        self.assertEqual(self.git(self.remote, 'rev-parse', head + '^'), base)
        self.assertEqual(self.git(self.remote, 'diff', '--name-only', base, head), w.CALLER)
        blob = subprocess.run(['git', 'show', f'{head}:{w.CALLER}'], cwd=self.remote,
                              capture_output=True, check=True).stdout
        self.assertEqual(blob, caller().replace(b'@' + LEGACY.encode() + b'\n',
                                                b'@' + TARGET.encode() + b' # v1.0.0\n'))
        self.assertEqual(self.git(self.remote, 'ls-tree', head, 'run.sh').split()[0], '100755')
        (path, body), = self.hub.posts
        self.assertEqual((path, body['base'], body['head']), (f'repos/{REPO}/pulls', 'main',
                                                              'automation/ci-workflows-v1.0.0'))
        self.assertIn('make check; projeto sem Node', body['body'])
        self.assertIn(RECORD['evidence'][0]['url'], body['body'])
        after = self.refs()
        for apply in (False, True):
            again = self.propose(apply=apply)
            self.assertEqual((again['status'], again['proposal']), ('open', 'v1.0.0'))
            self.assertEqual(again['checks']['review'], 1)
        self.assertEqual((self.refs(), len(self.hub.posts)), (after, 1))
        self.hub.prs.clear()
        reused = self.propose(apply=True)
        self.assertEqual(reused['status'], 'created')
        self.assertEqual((self.refs(), len(self.hub.posts)), (after, 2))

    def test_foreign_branch_and_concurrent_file(self):
        self.git(self.work, 'checkout', '-q', '-b', 'other')
        (self.work / 'note.txt').write_text('alheio')
        self.commit('foreign', 'automation/ci-workflows-v1.0.0')
        self.git(self.work, 'checkout', '-q', 'main')
        human = self.hub.pr('feature/caller')
        self.hub.files[str(human['number'])] = [{'filename': w.CALLER}]
        self.hub.pr('automation/ci-workflows-v1.0.0', base='dev')
        self.hub.pr('automation/ci-workflows-v1.0.0', origin='fork/app')
        result = self.propose(apply=True)
        base = self.git(self.work, 'rev-parse', 'HEAD')
        self.assertEqual(result['status'], 'created', result)
        self.assertEqual(result['skipped'], ['automation/ci-workflows-v1.0.0'])
        self.assertEqual(result['branch'], 'automation/ci-workflows-v1.0.0-' + base[:12])
        self.assertEqual(result['concurrent'], [human['html_url']])
        self.assertIn(human['html_url'], self.hub.posts[0][1]['body'])
        self.hub.prs = [p for p in self.hub.prs if not p['head']['ref'].endswith(base[:12])]
        self.git(self.work, 'checkout', '-q', 'other')
        (self.work / 'note.txt').write_text('alheio de novo')
        self.commit('foreign again', 'automation/ci-workflows-v1.0.0-' + base[:12])
        with self.assertRaisesRegex(ValueError, 'histórico divergente'):
            self.propose()

    def test_base_advanced_and_states(self):
        before = self.refs()

        def advance():
            (self.work / 'README.md').write_text('novo')
            self.commit('advance')
        self.hub.hooks = [advance]
        with self.assertRaisesRegex(ValueError, 'avançou'):
            self.propose(apply=True)
        self.assertEqual(self.hub.posts, [])
        self.assertNotIn('automation', self.refs())
        self.assertNotEqual(self.refs(), before)

        def race():
            self.git(self.work, 'checkout', '-q', '-b', 'race')
            (self.work / 'race.txt').write_text('terceiro')
            self.commit('race', 'automation/ci-workflows-v1.0.0')
            self.git(self.work, 'checkout', '-q', 'main')
        self.hub.hooks = [None, race]
        with self.assertRaisesRegex(ValueError, 'git push'):
            self.propose(apply=True)
        foreign = self.git(self.work, 'rev-parse', 'race')
        self.assertEqual(self.git(self.remote, 'rev-parse', 'automation/ci-workflows-v1.0.0'), foreign)
        self.assertEqual(self.hub.posts, [])
        self.git(self.remote, 'update-ref', '-d', 'refs/heads/automation/ci-workflows-v1.0.0')
        self.hub.pr('automation/ci-workflows-v1.0.0', state='closed')
        self.assertEqual(self.propose(apply=True)['status'], 'declined')
        self.hub.prs[-1]['merged_at'] = '2026-12-01T00:00:00Z'
        self.assertEqual(self.propose(apply=True)['status'], 'reverted')
        self.assertEqual(self.hub.posts, [])
        (self.work / w.CALLER).write_bytes(caller('5' * 40))
        self.commit('unknown pin')
        result = self.propose(apply=True)
        self.assertEqual((result['status'], result['skill']), ('migrate', 'project-delivery'))
        os.remove(self.work / w.CALLER)
        os.symlink('../../Makefile', self.work / w.CALLER)
        self.commit('link')
        self.assertRegex(self.propose()['reason'], 'regular')

    def test_history_changes_before_write(self):
        before = self.refs()
        for state, merged, expected in [('closed', False, 'declined'), ('closed', True, 'reverted'),
                                        ('open', False, 'open')]:
            self.hub.prs.clear()
            self.hub.hooks = [None, lambda state=state, merged=merged: self.hub.pr(
                'automation/ci-workflows-v1.0.0', state=state, merged=merged)]
            result = self.propose(apply=True)
            with self.subTest(expected=expected):
                self.assertEqual((result['status'], result['proposal'], result['changed']),
                                 (expected, 'v1.0.0', True))
                self.assertEqual((self.hub.posts, self.refs()), ([], before))
                self.assertEqual('checks' in result, expected == 'open')
        self.hub.prs.clear()
        self.assertEqual(self.propose()['status'], 'planned')

    def test_ssh_only(self):
        with mock.patch.object(w, 'PROTOCOL', ('-c', 'protocol.allow=never',
                                               '-c', 'protocol.ssh.allow=always')):
            with self.assertRaisesRegex(ValueError, 'git ls-remote'):
                w.remote_refs('file://' + str(self.remote), 'refs/heads/main')


class Main(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.fleet = self.tmp / 'fleet.json'
        self.write()
        self.hub = Hub()
        self.hub.releases = [
            {'tag_name': t, 'html_url': t, 'draft': d, 'prerelease': p,
             'assets': [{'name': 'delivery-compatibility.json'}] if t == 'v1.1.0' else []}
            for t, d, p in [('v1.1.0', False, False), ('v1.0.0', False, False), ('v0.5.0', False, False),
                            ('v1.2.0', True, False), ('v1.2.0-rc.1', False, True), ('v2.0.0', False, False)]]
        self.enterContext(mock.patch.object(w, 'api', self.hub))
        self.calls = []
        self.enterContext(mock.patch.object(
            w, 'propose', lambda repo, ctx, apply: self.calls.append((repo, apply)) or {'status': 'planned'}))

    def write(self, workflow=WORKFLOW, projects=None):
        self.fleet.write_text(json.dumps({'workflow': workflow, 'projects': projects or {
            REPO: {}, 'owner/cli': {}, 'owner/wip': {'pending': True}}}))

    def run_main(self, *args):
        with mock.patch('sys.stdout') as out, mock.patch.object(w, 'central', return_value=RECORD):
            code = w.main([str(self.fleet), *args])
        return code, json.loads(''.join(call.args[0] for call in out.write.call_args_list))

    def test_preview_inventory(self):
        code, report = self.run_main()
        self.assertEqual(code, 0)
        self.assertEqual(self.calls, [(REPO, False), ('owner/cli', False)])
        self.assertEqual(report['projects']['owner/wip'], {'status': 'pending'})
        self.assertEqual([r['version'] for r in report['unapproved']], ['v1.1.0'])
        self.assertTrue(report['unapproved'][0]['record'])
        self.assertEqual(report['policy']['target'], WORKFLOW['target'])
        self.calls.clear()
        self.assertEqual(self.run_main('--apply', '--repo', 'owner/cli')[0], 0)
        self.assertEqual(self.calls, [('owner/cli', True)])

    def test_guards(self):
        for args in (['--apply'], ['--apply', '--repo', REPO, '--record', 'x.json']):
            with self.subTest(args=args), self.assertRaises(SystemExit), mock.patch('sys.stderr'):
                w.main([str(self.fleet), *args])
        self.assertEqual(self.run_main('--repo', 'owner/missing')[0], 2)
        for workflow in [None, {'target': {'sha': 'abc', 'version': 'v1.0.0'}},
                         {'target': WORKFLOW['target'], 'extra': 1}]:
            self.write(workflow)
            with self.subTest(workflow=workflow):
                self.assertEqual(self.run_main()[1]['inventory'], 'unreadable')
        self.write()
        self.assertEqual(self.calls, [])

    def test_records(self):
        bad = record(sha=TARGET)
        del bad['accepted']
        for name, data in [('partial', bad), ('sha', record(sha='b' * 40)),
                           ('label', record(sha=TARGET, accepted=[dict(
                               sha=LEGACY, version='v0.1.0', until='2027-01-31T00:00:00Z')])),
                           ('extra', dict(record(sha=TARGET), unexpected=True))]:
            path = self.tmp / (name + '.json')
            path.write_text(json.dumps(data))
            code, report = self.run_main('--record', str(path))
            with self.subTest(record=name):
                self.assertEqual((code, report['record']), (3, 'unavailable'))
        path = self.tmp / 'ok.json'
        path.write_text(json.dumps(RECORD))
        self.assertEqual(self.run_main('--record', str(path))[0], 0)
        self.write(dict(WORKFLOW, target={'sha': TARGET, 'version': 'legacy'}, accepted=[]))
        with mock.patch.object(w, 'central', side_effect=AssertionError):
            with mock.patch('sys.stdout') as out:
                self.assertEqual(w.main([str(self.fleet)]), 0)
        report = json.loads(''.join(c.args[0] for c in out.write.call_args_list))
        self.assertEqual([r['version'] for r in report['unapproved']], ['v0.5.0', 'v1.0.0', 'v1.1.0', 'v2.0.0'])

    def test_central(self):
        payload = json.dumps(RECORD).encode()
        release = {'draft': False, 'prerelease': False, 'tag_name': 'v1.0.0', 'assets': [
            {'name': 'delivery-compatibility.json', 'state': 'uploaded',
             'digest': 'sha256:' + hashlib.sha256(payload).hexdigest()}]}
        target = policy.load(WORKFLOW).target

        def fetch(data=release, body=payload, tag=TARGET):
            with mock.patch.object(w, 'api', return_value=data), \
                    mock.patch.object(w, 'download', return_value=body), \
                    mock.patch.object(w, 'remote_refs', return_value={
                        'refs/tags/v1.0.0': 'e' * 40, 'refs/tags/v1.0.0^{}': tag}) as refs:
                result = w.central(target)
            self.assertEqual(refs.call_args.args[0], 'git@github.com:vagnernogueira/ci-workflows.git')
            return result
        self.assertEqual(fetch(), RECORD)
        self.assertEqual(w.remote('owner/app'), 'git@github.com:owner/app.git')
        for name, change in [('draft', dict(data=dict(release, draft=True))),
                             ('rc', dict(data=dict(release, prerelease=True))),
                             ('asset', dict(data=dict(release, assets=[]))),
                             ('digest', dict(body=payload + b' ')),
                             ('tag', dict(tag='e' * 40))]:
            with self.subTest(case=name), self.assertRaises(ValueError):
                fetch(**change)


if __name__ == '__main__':
    unittest.main()
