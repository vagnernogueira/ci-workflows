from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import base64
import tempfile
import unittest
from unittest.mock import patch

import jsonschema
import yaml
from scripts import delivery as d, node_updates as u

ROOT = Path(__file__).resolve().parents[1]
REPO = 'owner/example'
DATA = dict(json.loads((ROOT/'examples/mixed/delivery.json').read_text()),
            nodeVersion='24.9.9', nodeUpdates='minor')
AVAILABLE = {v: set(u.TARGETS.values()) for v in ['24.9.10', '24.10.0', '24.8.99', '25.0.1']}


class Updates(unittest.TestCase):
    def test_track(self):
        self.assertEqual(u.candidate(DATA, AVAILABLE), '24.10.0')
        self.assertEqual(u.candidate(dict(DATA,nodeUpdates='patch'), AVAILABLE), '24.9.10')
        self.assertIsNone(u.candidate(dict(DATA,nodeUpdates='manual'), AVAILABLE))
        self.assertIsNone(u.candidate(dict(DATA,nodeVersion='24.10.0'), AVAILABLE))
        self.assertIsNone(u.candidate({}, AVAILABLE))

    def test_platform(self):
        data = json.loads(json.dumps(DATA))
        data['components'][1]['runners'] = {'tool.pyz': 'windows-2025'}
        versions = dict(AVAILABLE, **{'24.11.0': {('linux','x64')}})
        self.assertEqual(u.candidate(data, versions), '24.10.0')

    def test_releases(self):
        manifest = [dict(version=v,stable=True,files=[dict(platform='linux',arch='x64')])
                    for v in ['24.9.9','24.9.10-rc.1','24.10.0']]
        with patch.object(u,'urlopen') as url, patch.object(u,'api') as api:
            url.return_value.__enter__.return_value.read.return_value = json.dumps(
                [{'version':'v24.9.9'},{'version':'v24.9.10-rc.1'}])
            api.side_effect = [{'commit':{'tree':{'sha':'x'}}},
                               {'tree':[{'path':'versions-manifest.json','sha':'x'}]},
                               {'content':base64.b64encode(json.dumps(manifest).encode())}]
            self.assertEqual(set(u.releases()), {'24.9.9'})

    def test_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'delivery.json'
            for data in [dict(DATA,nodeUpdates='major'),dict(DATA,nodeUpdates=True),
                         {k:v for k,v in DATA.items() if k!='nodeVersion'}]:
                path.write_text(json.dumps(data))
                with self.assertRaises(jsonschema.ValidationError):
                    d.read_contract(path)

    def test_review_matrix(self):
        with patch.object(Path, 'read_text', return_value='1.2.3'):
            self.assertEqual(d.node_review(DATA,DATA),{})
            self.assertEqual(len(d.node_review(DATA,DATA,True)['review']),4)
            self.assertEqual(len(d.node_review(DATA,{},False)['review']),4)
            self.assertEqual(d.node_review({},DATA,True),{})
        job = yaml.safe_load((ROOT/'.github/workflows/validate.yml').read_text())['jobs']['node-review']
        self.assertEqual(job['permissions'], {'contents':'read'})
        self.assertIn("github.event_name == 'pull_request'",job['if'])
        self.assertNotIn('docker push',str(job))

    def exercise(self, apply=True, prs=(), refs=None):
        """Simula o GitHub: prs é o histórico e refs mapeia branch para (pais, mensagem, conteúdo)."""
        self.posts, self.calls = [], []
        refs = refs or {}
        head = 'a'*40
        def fake(path, body=None, pages=False):
            self.calls.append((path, pages))
            if body:
                self.posts.append((path, body))
                return {'sha':'new','html_url':'test'}
            if path.endswith('commits/HEAD'):
                return {'sha':head,'commit':{'tree':{'sha':'tree'}}}
            if '/pulls?' in path:
                return list(prs)
            if 'matching-refs/heads/' in path:
                prefix = path.split('matching-refs/heads/')[1]
                return [{'ref':'refs/heads/'+name,'object':{'sha':'sha-'+name}}
                        for name in refs if name.startswith(prefix)]
            if 'git/commits/sha-' in path:
                parents, message, _ = refs[path.split('git/commits/sha-')[1]]
                return {'sha':path.split('git/commits/')[1],'parents':[{'sha':x} for x in parents],
                        'message':message}
            if '/compare/' in path:
                return {'files':[{'filename':'delivery.json'}]}
            if 'contents/' in path:
                ref = path.split('?ref=')[1]
                text = (json.dumps(DATA, indent=4) if ref == head
                        else refs[ref.removeprefix('sha-')][2])
                return {'type':'file','path':'delivery.json','content':base64.b64encode(text.encode())}
            return {'full_name':REPO,'archived':False,'disabled':False,'default_branch':'main'}
        with patch.object(u,'api',fake):
            return u.propose(REPO,AVAILABLE,apply)

    def pr(self, number, ref, state='closed', merged=False, base='main', origin=REPO):
        return {'number':number,'state':state,'merged_at':'2026-01-01T00:00:00Z' if merged else None,
                'html_url':f'pr{number}','head':{'ref':ref,'repo':origin and {'full_name':origin}},
                'base':{'ref':base}}

    def test_preview_and_duplicates(self):
        result = self.exercise(False)
        self.assertEqual((result['status'], result['branch']), ('planned', 'automation/node-24.10.0'))
        self.assertEqual(self.posts,[])
        history, = [c for c in self.calls if '/pulls?' in c[0]]
        self.assertTrue(history[1])
        self.assertIn('state=all', history[0])
        self.assertIn('base=main', history[0])
        result = self.exercise(prs=[self.pr(3,'automation/node-24.9.10',state='open')])
        self.assertEqual((result['status'], result['url']), ('open', 'pr3'))
        self.assertEqual(self.posts,[])
        result = self.exercise(prs=[self.pr(4,'automation/node-24.10.0')])
        self.assertEqual((result['status'], result['url']), ('closed', 'pr4'))
        self.assertEqual(self.posts,[])

    def test_irrelevant_history(self):
        for pr in [self.pr(1,'automation/node-24.10.0',state='open',origin='fork/example'),
                   self.pr(2,'automation/node-24.10.0',state='open',origin=None),
                   self.pr(3,'automation/node-24.10.0',state='open',base='develop'),
                   self.pr(4,'automation/node-docs',state='open'),
                   self.pr(5,'feature/node-24.10.0',state='open'),
                   self.pr(6,'automation/node-24.9.10')]:
            with self.subTest(pr=pr['number']):
                self.assertEqual(self.exercise(prs=[pr])['status'],'created')

    def test_revert_history(self):
        merged, refused = self.pr(5,'automation/node-24.10.0',merged=True), self.pr(2,'automation/node-24.10.0')
        result = self.exercise(prs=[refused, merged])
        self.assertEqual((result['status'], result['reverted']), ('created', 'pr5'))
        self.assertIn('revertida (pr5)', self.posts[-1][1]['body'])
        refused['number'] = 9
        self.assertEqual(self.exercise(prs=[merged, refused])['status'],'closed')
        self.assertEqual(self.posts,[])

    def test_rerun_without_duplicate(self):
        self.assertEqual(self.exercise()['status'],'created')
        head = self.posts[-1][1]['head']
        self.assertEqual(self.exercise(prs=[self.pr(7,head,state='open')])['status'],'open')
        self.assertEqual(self.posts,[])

    def test_concurrent_branch(self):
        ref = 'automation/node-24.10.0'
        title = 'chore(node): 24.9.9 → 24.10.0 (minor)'
        same = ([ 'a'*40 ], title, json.dumps(dict(DATA,nodeVersion='24.10.0'), indent=4))
        result = self.exercise(refs={ref: same})
        self.assertEqual((result['status'], result['branch']), ('created', ref))
        self.assertEqual([p for p, _ in self.posts], ['repos/'+REPO+'/pulls'])
        for foreign in [(['old'], title, same[2]), (['a'*40], 'manual work', same[2]),
                        (['a'*40], title, same[2] + '\n')]:
            with self.subTest(foreign=foreign):
                result = self.exercise(refs={ref: foreign})
                fallback = ref + '-' + 'a'*12
                self.assertEqual((result['branch'], result['skipped']), (fallback, [ref]))
                self.assertEqual(self.posts[2][1]['ref'], 'refs/heads/' + fallback)
                self.assertEqual(self.posts[3][1]['head'], fallback)
                self.assertFalse(any(p.endswith('/git/refs/heads/' + ref) for p, _ in self.posts))
        with self.assertRaisesRegex(ValueError,'different history'):
            self.exercise(refs={ref: foreign, ref + '-' + 'a'*12: foreign})
        self.assertEqual(self.posts,[])

    def test_only_contract(self):
        self.assertEqual(self.exercise()['status'],'created')
        self.assertEqual(len(self.posts),4)
        change, = self.posts[0][1]['tree']
        self.assertEqual(change['path'],'delivery.json')
        self.assertEqual(change['content'], json.dumps(dict(DATA,nodeVersion='24.10.0'), indent=4))
        self.assertEqual(self.posts[2][1]['ref'],'refs/heads/automation/node-24.10.0')
        self.assertEqual(self.posts[3][1]['base'],'main')


class Fleet(unittest.TestCase):
    def run_fleet(self, text, releases=lambda: AVAILABLE):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'fleet.json'
            if text is not None:
                path.write_text(text)
            seen = []
            def propose(repo, available, apply):
                seen.append(repo)
                return {'status':'current'}
            out = io.StringIO()
            with patch.object(u,'releases',side_effect=releases) as feed, \
                    patch.object(u,'propose',propose), redirect_stdout(out):
                code = u.main([str(path)])
            return code, json.loads(out.getvalue()), seen, feed.call_count

    def test_project_options(self):
        projects = {'o/null':None, 'o/list':[], 'o/text':'x', 'o/pending':{'pending':'yes'},
                    'o/null-pending':{'pending':None}, 'o/wait':{'pending':True},
                    'o/ok':{'pending':False,'containers':{}}, 'o/last':{}}
        code, report, seen, _ = self.run_fleet(json.dumps({'projects':projects}))
        self.assertEqual(code, 1)
        self.assertEqual(seen, ['o/ok','o/last'])
        self.assertEqual(report['o/wait'], {'status':'pending'})
        for repo in ['o/null','o/list','o/text','o/pending','o/null-pending']:
            self.assertEqual(report[repo]['status'],'error', repo)
        self.assertEqual(self.run_fleet(json.dumps({'projects':{'o/ok':{}}}))[0], 0)

    def test_unreadable_inventory(self):
        for text in [None, '{', '[]', '{"other":{}}', '{"projects":[]}', '{"projects":null}']:
            with self.subTest(text=text):
                code, report, seen, calls = self.run_fleet(text)
                self.assertEqual((code, report['inventory'], seen, calls), (2, 'unreadable', [], 0))

    def test_unavailable_sources(self):
        def down():
            raise OSError('offline')
        code, report, seen, _ = self.run_fleet(json.dumps({'projects':{'o/a':{},'o/b':None}}), down)
        self.assertEqual((code, report['sources'], seen), (3, 'unavailable', []))
        self.assertEqual(report['projects']['o/b']['status'], 'error')
        code, report, seen, calls = self.run_fleet(json.dumps({'projects':{'o/w':{'pending':True}}}), down)
        self.assertEqual((code, calls), (0, 0))
