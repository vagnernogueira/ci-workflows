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

    def exercise(self, apply=True, opened=None, closed=None, existing=None):
        self.posts = []
        def fake(path, body=None, pages=False):
            if body:
                self.posts.append((path, body))
                return {'sha':'new','html_url':'test'}
            if path.endswith('commits/HEAD'):
                return {'sha':'base','commit':{'tree':{'sha':'tree'}}}
            if 'contents/' in path:
                return {'type':'file','path':'delivery.json',
                        'content':base64.b64encode(json.dumps(DATA, indent=4).encode())}
            if 'state=open' in path:
                return opened or []
            if 'state=closed' in path:
                return closed or []
            if 'matching-refs' in path:
                return existing or []
            if 'git/commits/' in path:
                return {'parents':[], 'message':'unrelated'}
            return {'full_name':REPO,'archived':False,'disabled':False,'default_branch':'main'}
        with patch.object(u,'api',fake):
            return u.propose(REPO,AVAILABLE,apply)

    def test_preview_and_duplicates(self):
        self.assertEqual(self.exercise(False)['status'],'planned')
        self.assertEqual(self.posts,[])
        self.assertEqual(self.exercise(opened=[{'head':{'ref':'automation/node-24.9.10',
                                     'repo':{'full_name':REPO}},'html_url':'pr'}])['status'],'open')
        self.assertEqual(self.posts,[])
        self.assertEqual(self.exercise(closed=[{'html_url':'pr'}])['status'],'closed')
        self.assertEqual(self.posts,[])
        with self.assertRaises(ValueError):
            self.exercise(existing=[{'ref':'refs/heads/automation/node-24.10.0','object':{'sha':'x'}}])
        self.assertEqual(self.posts,[])

    def test_only_contract(self):
        self.assertEqual(self.exercise()['status'],'created')
        self.assertEqual(len(self.posts),4)
        change, = self.posts[0][1]['tree']
        self.assertEqual(change['path'],'delivery.json')
        self.assertEqual(change['content'], json.dumps(dict(DATA,nodeVersion='24.10.0'), indent=4))
        self.assertEqual(self.posts[2][1]['ref'],'refs/heads/automation/node-24.10.0')
        self.assertEqual(self.posts[3][1]['base'],'main')
