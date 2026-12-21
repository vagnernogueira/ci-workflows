import unittest
from scripts import audit, goals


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
