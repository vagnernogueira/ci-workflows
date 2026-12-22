import copy
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from scripts import compatibility as c

ROOT = Path(__file__).resolve().parents[1]
CALLS = {
    'validate.yml': {'inputs': {'all-node-prs': False, 'allow-node-removal': False},
                     'secrets': {'packages-token': False}, 'permissions': {'contents': 'read'}},
    'release-cli.yml': {'inputs': {}, 'secrets': {}, 'permissions': {'contents': 'write'}},
    'release-web.yml': {'inputs': {'require-endpoints': False},
                        'secrets': {'packages-token': False, 'frontend-http': False,
                                    'frontend-ws': False},
                        'permissions': {'contents': 'write', 'packages': 'write'}},
}
LEGACY = {'sha': '1' * 40, 'version': 'legacy', 'until': '2027-01-31T00:00:00Z'}
EVIDENCE = [{'name': 'self-test', 'url': 'https://github.com/vagnernogueira/ci-workflows/actions/runs/1'}]


def git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@t',
                           *args], check=True, capture_output=True, text=True).stdout.strip()


def record(**changes):
    data = {'version': 'v1.0.0', 'sha': 'a' * 40, 'schemaVersions': [1], 'skillCommit': 'b' * 40,
            'workflows': list(c.WORKFLOWS),
            'requirements': {'callerChangeReview': True, 'calls': copy.deepcopy(CALLS)},
            'accepted': [dict(LEGACY)], 'evidence': copy.deepcopy(EVIDENCE)}
    data.update(changes)
    return data


class Record(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        git(self.repo, 'init', '-q')
        for path in ['schemas/delivery.schema.json',
                     *('.github/workflows/' + name for name in c.WORKFLOWS)]:
            (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / path, self.repo / path)
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'central')
        self.sha = git(self.repo, 'rev-parse', 'HEAD')

    def test_generate_and_check(self):
        result = c.generate(self.repo, 'v1.0.0', self.sha, 'b' * 40, EVIDENCE, [LEGACY], True)
        self.assertEqual(list(result), list(c.KEYS))
        self.assertEqual(result['schemaVersions'], [1])
        self.assertEqual(result['workflows'], ['validate.yml', 'release-cli.yml', 'release-web.yml'])
        self.assertEqual(result['requirements'], {'callerChangeReview': True, 'calls': CALLS})
        self.assertEqual(result['accepted'], [LEGACY])
        c.check(result, self.repo)
        self.assertEqual(c.parse(json.dumps(result)), result)
        for path, value in [(('requirements', 'calls', 'release-cli.yml', 'permissions'), {}),
                            (('schemaVersions',), [1, 2])]:
            changed = copy.deepcopy(result)
            target = changed
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, 'diverge'):
                c.check(changed, self.repo)
        with self.assertRaisesRegex(ValueError, 'ausente'):
            c.check(dict(result, sha='f' * 40), self.repo)

    def test_tag_and_inputs(self):
        (self.repo / 'other').write_text('x')
        git(self.repo, 'add', 'other')
        git(self.repo, 'commit', '-qm', 'other')
        git(self.repo, 'tag', 'v1.0.0')
        with self.assertRaisesRegex(ValueError, 'outro commit'):
            c.generate(self.repo, 'v1.0.0', self.sha, 'b' * 40, EVIDENCE)
        for version, sha in [('v1.0.0-rc.1', self.sha), ('1.0.0', self.sha), ('v1.0.0', self.sha[:12])]:
            with self.subTest(version=version, sha=sha), self.assertRaises(ValueError):
                c.generate(self.repo, version, sha, 'b' * 40, EVIDENCE)

    def test_cli(self):
        out = self.repo / 'out.json'
        args = ['generate', '--repo', str(self.repo), '--version', 'v2.0.0', '--sha', self.sha,
                '--skill-commit', 'b' * 40, '--evidence', 'pilot=https://example.com/pr/1',
                '--accepted', 'legacy=' + '1' * 40 + '@2027-01-31T00:00:00Z']
        with open(out, 'w') as handle, mock.patch('sys.stdout', handle):
            self.assertEqual(c.main(args), 0)
        data = c.parse(out.read_bytes())
        self.assertEqual(data['accepted'], [LEGACY])
        self.assertFalse(data['requirements']['callerChangeReview'])
        with mock.patch('sys.stdout'):
            self.assertEqual(c.main(['validate', str(out), '--git', '--repo', str(self.repo)]), 0)
            with self.assertRaisesRegex(ValueError, 'diverge'):
                c.main(['validate', str(out), '--version', 'v2.0.1'])
            with self.assertRaises(SystemExit), mock.patch('sys.stderr'):
                c.main(args[:-2] + ['--accepted', 'legacy:' + '1' * 40])


class Validation(unittest.TestCase):
    def test_valid(self):
        c.validate(record())
        c.validate(record(accepted=[], schemaVersions=[1, 2]))
        c.validate(record(accepted=[dict(LEGACY), {'sha': '2' * 40, 'version': 'v0.9.0',
                                                   'until': '2027-01-31T00:00:00Z'}]))

    def test_partial(self):
        for key in c.KEYS:
            data = record()
            del data[key]
            with self.subTest(missing=key), self.assertRaisesRegex(ValueError, 'ausentes'):
                c.validate(data)
        nested = [('requirements', lambda d: d['requirements'].pop('calls')),
                  ('calls', lambda d: d['requirements']['calls'].pop('release-web.yml')),
                  ('call', lambda d: d['requirements']['calls']['validate.yml'].pop('secrets')),
                  ('accepted', lambda d: d['accepted'][0].pop('until')),
                  ('evidence', lambda d: d['evidence'][0].pop('url'))]
        for name, change in nested:
            data = record()
            change(data)
            with self.subTest(nested=name), self.assertRaises(ValueError):
                c.validate(data)

    def test_unexpected(self):
        bad = [('extra', record(extra=1)), ('version', record(version='v1.0')),
               ('rc', record(version='v1.0.0-rc.1')), ('sha', record(sha='A' * 40)),
               ('short', record(skillCommit='b' * 12)), ('schema', record(schemaVersions=[])),
               ('schema-bool', record(schemaVersions=[True])), ('schema-dup', record(schemaVersions=[1, 1])),
               ('no-validate', record(workflows=['release-cli.yml'])),
               ('traversal', record(workflows=['validate.yml', '../x.yml'])),
               ('dup', record(workflows=['validate.yml', 'validate.yml'])),
               ('review', record(requirements={'callerChangeReview': 'yes', 'calls': CALLS})),
               ('newer', record(accepted=[dict(LEGACY, version='v1.0.0')])),
               ('later', record(accepted=[dict(LEGACY, version='v2.0.0')])),
               ('self', record(accepted=[dict(LEGACY, sha='a' * 40)])),
               ('date', record(accepted=[dict(LEGACY, until='2027-01-31')])),
               ('tz', record(accepted=[dict(LEGACY, until='2027-01-31T00:00:00-03:00')])),
               ('repeat', record(accepted=[dict(LEGACY), dict(LEGACY, version='v0.1.0')])),
               ('accepted-extra', record(accepted=[dict(LEGACY, note='x')])),
               ('evidence', record(evidence=[])),
               ('http', record(evidence=[{'name': 'a', 'url': 'http://example.com'}])),
               ('spaces', record(evidence=[{'name': 'Self test', 'url': 'https://example.com'}])),
               ('same', record(evidence=EVIDENCE * 2)), ('list', record(accepted={}))]
        perms = record()
        perms['requirements']['calls']['validate.yml']['permissions'] = {'contents': 'none'}
        inputs = record()
        inputs['requirements']['calls']['validate.yml']['inputs'] = {'all-node-prs': 'false'}
        bad += [('perm', perms), ('input', inputs)]
        for name, data in bad:
            with self.subTest(case=name), self.assertRaises(ValueError):
                c.validate(data)
        with self.assertRaisesRegex(ValueError, 'repetida'):
            c.parse('{"version": "v1.0.0", "version": "v1.0.1"}')
        with self.assertRaisesRegex(ValueError, 'ilegível'):
            c.parse(b'\xff')

    def test_order(self):
        self.assertLess(c.order('legacy'), c.order('0.0.1'))
        self.assertLess(c.order('v1.9.0'), c.order('1.10.0'))
        self.assertEqual(c.order('v1.2.3'), c.order('1.2.3'))


if __name__ == '__main__':
    unittest.main()
