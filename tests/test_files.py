"""Checagem compartilhada de saídas e companheiros nos passos gerados, como o bash dos runners."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

from scripts import render

ROOT = Path(__file__).resolve().parents[1]
STUBS = r'''
produce() {
  local path=$1 name=${1##*/}
  if [[ "$name" != "$BAD" || "$KIND" == valid ]]; then echo content > "$path"; return; fi
  case $KIND in
    directory) mkdir "$path"; echo content > "$path/inner" ;;
    empty) : > "$path" ;;
    link) echo content > "$DIST/real"; ln -s real "$path" ;;
  esac
}
make() {
  if [[ $1 == package ]]; then
    for name in tool extra.tar.gz; do produce "$DIST/$name"; done
  fi
}
docker() { if [[ $1 == save ]]; then produce "$4"; fi; }
jq() { if [[ -n $COMPANIONS ]]; then printf '%s\r\n' "$COMPANIONS"; fi; }
cygpath() { printf '%s\n' "$2"; }
shasum() { shift 2; sha256sum "$@"; }
'''


def step(workflow, job, text):
    jobs = yaml.safe_load((ROOT / '.github/workflows' / workflow).read_text())['jobs']
    found, = [s for s in jobs[job]['steps'] if text in s.get('run', '')]
    return found


class Files(unittest.TestCase):
    CASES = [('validate.yml', 'node-review', 'make test-package', 'tool'),
             ('release-cli.yml', 'build', 'make test-package', 'tool'),
             ('release-web.yml', 'build', 'docker save', 'backend')]

    def run_step(self, case, system, kind, bad):
        workflow, job, text, output = case
        with tempfile.TemporaryDirectory() as work:
            env = dict(os.environ, RUNNER_TEMP=work, RUNNER_OS=system, OUTPUT=output, BAD=bad,
                       KIND=kind, COMPONENT='cli', VERSION='1.2.3', PLAN='{}',
                       COMPANIONS='extra.tar.gz' if output == 'tool' else '')
            result = subprocess.run(['bash', '--noprofile', '--norc', '-eo', 'pipefail', '-c',
                                     STUBS + step(workflow, job, text)['run']],
                                    env=env, capture_output=True, text=True)
            sums = Path(work, 'dist', 'SHA256SUMS')
            return result, sums.read_text() if sums.exists() else None

    def test_shared(self):
        for workflow, job, text, _ in self.CASES:
            self.assertIn(render.FILES, step(workflow, job, text)['run'])

    def test_kinds(self):
        for case in self.CASES:
            targets = [case[3], 'extra.tar.gz'] if case[3] == 'tool' else [case[3]]
            for system in ['Linux', 'macOS', 'Windows']:
                for bad in targets:
                    for kind in ['valid', 'directory', 'empty', 'missing', 'link']:
                        with self.subTest(workflow=case[0], system=system, bad=bad, kind=kind):
                            result, sums = self.run_step(case, system, kind, bad)
                            if kind == 'valid':
                                self.assertEqual(result.returncode, 0, result.stderr)
                                if case[1] == 'build':
                                    self.assertIn('  ' + bad + '\n', sums)
                            else:
                                self.assertNotEqual(result.returncode, 0)
                                self.assertIn('não regular: ' + bad, result.stdout)
                                self.assertIsNone(sums)

    def test_review_never_publishes(self):
        job = yaml.safe_load((ROOT / '.github/workflows/validate.yml').read_text())['jobs']['node-review']
        self.assertEqual(job['permissions'], {'contents': 'read'})
        text = str(job)
        for word in ['upload-artifact', 'docker push', 'skopeo', 'gh release', 'ghcr.io', 'docker login']:
            self.assertNotIn(word, text)


if __name__ == '__main__':
    unittest.main()
