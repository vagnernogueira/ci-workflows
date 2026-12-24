"""Exercise both consumers of companion names with native Windows line endings."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


class WindowsOutput(unittest.TestCase):
    def test_crlf(self):
        data = yaml.safe_load(Path('.github/workflows/release-cli.yml').read_text())
        script, = [s['run'] for s in data['jobs']['build']['steps'] if 'make test-package' in s.get('run', '')]
        with tempfile.TemporaryDirectory() as work:
            setup = r'''
jq() { printf 'tool\r\ntool.sha256\r\n'; }
cygpath() { printf '%s\n' "$2"; }
make() {
  if [[ $1 == package ]]; then
    for name in tool.exe tool tool.sha256; do echo content > "$DIST/$name"; done
  else
    printf '%s\n' "$4" >> "$RUNNER_TEMP/tested"
  fi
}
'''
            subprocess.run(['bash','-eo','pipefail','-c',setup+script],check=True,
                           env=dict(os.environ,RUNNER_TEMP=work,RUNNER_OS='Windows',
                                    OUTPUT='tool.exe',PLAN='{}',COMPONENT='cli',VERSION='1.0.0'))
            self.assertEqual(Path(work,'tested').read_bytes(),
                             b'OUTPUT=tool.exe\nOUTPUT=tool\nOUTPUT=tool.sha256\n')
            self.assertFalse(Path(work, "dist/tool").exists())
            self.assertTrue(Path(work, "dist/tool.exe").is_file())
            sums = Path(work,'dist/SHA256SUMS').read_bytes().splitlines()
            self.assertEqual([line.split()[-1] for line in sums], [b'tool.exe',b'tool',b'tool.sha256'])
