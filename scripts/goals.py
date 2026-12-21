"""Check the public Make interface without running consumer recipes."""
import re


def check_goals(makefile, profiles, help_text=None):
    required = {'help', 'dev', 'test', 'check', 'build-local'}
    if 'cli' in profiles:
        required.update(['package', 'test-package'])
    if 'web' in profiles:
        required.add('test-image')
    targets = set()
    for group in re.findall(r'^([a-zA-Z0-9_ -]+):(?!=)', makefile, re.M):
        targets.update(group.split())
    missing = required - targets
    if missing:
        raise ValueError('Alvos ausentes: ' + ', '.join(sorted(missing)))
    if help_text is None:
        help_text = '\n'.join(re.findall(r'^\t@echo "([^"]+)"', makefile, re.M))
    documented = re.findall(r'^([\w-]+) - \S.+$', help_text, re.M)
    if targets != set(documented) or len(documented) != len(set(documented)):
        raise ValueError('make help incompleto ou repetido: ' +
                         ', '.join(sorted(targets ^ set(documented))))
