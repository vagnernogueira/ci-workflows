"""Propose stable Node.js updates through GitHub without running project code."""
import argparse
import base64
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.parse import quote
from urllib.request import urlopen

if __package__:
    from . import delivery
else:
    import delivery

PREFIX = 'automation/node-'
# Branch automática: automation/node-X.Y.Z ou, com histórico incompatível, -<12 hex da base>.
AUTOMATIC = re.compile(re.escape(PREFIX) + r'(\d+\.\d+\.\d+)(?:-[0-9a-f]{12})?')
INDEX = 'https://nodejs.org/dist/index.json'
TARGETS = {'ubuntu-24.04': ('linux', 'x64'), 'macos-15': ('darwin', 'arm64'),
           'windows-2025': ('win32', 'x64')}


def api(path, body=None, pages=False):
    args = ['gh', 'api', '--hostname', 'github.com', path]
    if pages:
        args.extend(['--paginate', '--slurp'])
    if body is not None:
        args.extend(['--method', 'POST', '--input', '-'])
    result = subprocess.run(args, text=True, timeout=90, check=True, stdout=subprocess.PIPE,
                            input=json.dumps(body) if body is not None else None)
    data = json.loads(result.stdout)
    return [item for page in data for item in page] if pages else data


def releases():
    with urlopen(INDEX, timeout=30) as response:
        versions = {row['version'][1:] for row in json.load(response)
                    if re.fullmatch(r'v[1-9]\d{0,2}(?:\.(?:0|[1-9]\d{0,2})){2}', row['version'])}
    meta = api('repos/actions/node-versions/commits/main')
    path = 'repos/actions/node-versions/git/trees/' + meta['commit']['tree']['sha']
    blob, = [x for x in api(path)['tree'] if x['path'] == 'versions-manifest.json']
    manifest = api('repos/actions/node-versions/git/blobs/' + blob['sha'])
    rows = json.loads(base64.b64decode(manifest['content']))
    available = {row['version']: {(f['platform'], f['arch']) for f in row['files']}
                 for row in rows if row['version'] in versions and row['stable'] is True}
    if not available:
        raise ValueError('No common stable Node.js releases in the official feeds')
    return available


def semver(value):
    return tuple(map(int, value.split('.')))


def candidate(contract, available):
    policy = contract.get('nodeUpdates', 'manual')
    if policy == 'manual':
        return None
    current = semver(contract['nodeVersion'])
    required = {TARGETS['ubuntu-24.04']}
    for component in contract['components']:
        required.update(TARGETS[label] for label in component.get('runners', {}).values())
    keep = 2 if policy == 'patch' else 1
    allowed = [v for v, platforms in available.items()
               if semver(v) > current and semver(v)[:keep] == current[:keep]
               and required <= platforms]
    return max(allowed, key=semver, default=None)


def replacement(text, contract, target):
    pattern = r'("nodeVersion"\s*:\s*")' + re.escape(contract['nodeVersion']) + '"'
    changed, count = re.subn(pattern, lambda m: m[1] + target + '"', text)
    if count != 1 or json.loads(changed) != dict(contract, nodeVersion=target):
        raise ValueError('Not a single nodeVersion change')
    return changed


def propose(repo, available, apply):
    if not re.fullmatch(r'[A-Za-z0-9-]+/[A-Za-z0-9_.-]+', repo):
        raise ValueError('Invalid GitHub repository')
    base = 'repos/' + repo
    meta = api(base)
    if meta['full_name'].lower() != repo.lower() or meta['archived'] or meta['disabled']:
        raise ValueError('Repository moved, archived or disabled')
    branch = meta['default_branch']
    head = api(base + '/commits/HEAD')
    original = api(base + '/contents/delivery.json?ref=' + head['sha'])
    if original['type'] != 'file' or original['path'] != 'delivery.json':
        raise ValueError('Expected delivery.json at the repository root')
    text = base64.b64decode(original['content']).decode()
    with tempfile.TemporaryDirectory() as tmp:
        filename = Path(tmp) / 'delivery.json'
        filename.write_text(text, encoding='utf-8')
        contract = delivery.read_contract(filename)
    if contract['branch'] != branch:
        raise ValueError('Default branch changed')
    old = contract.get('nodeVersion')
    if not old:
        return {'status': 'no-node'}
    if contract.get('nodeUpdates', 'manual') == 'manual':
        return {'status': 'manual', 'current': old}
    if not any(semver(v)[0] == semver(old)[0] for v in available):
        raise ValueError('No stable releases for this major in both feeds')
    new = candidate(contract, available)
    result = {'current': old, 'target': new}
    if not new:
        return dict(result, status='current')
    prs = history(base, repo, branch)
    opened = next((pr for pr in prs if pr['state'] == 'open'), None)
    if opened:
        return dict(result, status='open', url=opened['html_url'])
    last = next((pr for pr in prs if pr['version'] == new), None)
    if last and not last.get('merged_at'):
        return dict(result, status='closed', url=last['html_url'])
    if last:
        result['reverted'] = last['html_url']
    changed = replacement(text, contract, new)
    kind = 'patch' if semver(old)[:2] == semver(new)[:2] else 'minor'
    title = f'chore(node): {old} → {new} ({kind})'
    body = (f'Atualiza somente nodeVersion de {old} para {new} em delivery.json.\n\n'
            f'[Node.js {new}](https://nodejs.org/en/blog/release/v{new}) · '
            f'[Distribuições oficiais]({INDEX})\n\n'
            'Confira os testes e os pacotes ou imagens na CI antes de integrar. '
            'A publicação continua reservada à tag do projeto.')
    if last:
        body += (f'\n\nA proposta anterior para {new} foi integrada e depois revertida '
                 f'({last["html_url"]}). A elegibilidade foi recalculada sobre a branch padrão atual.')
    for ref in (PREFIX + new, PREFIX + new + '-' + head['sha'][:12]):
        state = branch_state(base, ref, head['sha'], title, changed)
        if state != 'foreign':
            break
        result.setdefault('skipped', []).append(ref)
    else:
        raise ValueError('Automatic branches have different history, inspect ' + PREFIX + new)
    result['branch'] = ref
    if not apply:
        return dict(result, status='planned', kind=kind)
    if state == 'absent':
        tree = api(base + '/git/trees', {'base_tree': head['commit']['tree']['sha'], 'tree': [
            {'path': 'delivery.json', 'mode': '100644', 'type': 'blob', 'content': changed}]})
        commit = api(base + '/git/commits', {'message': title, 'tree': tree['sha'],
                                             'parents': [head['sha']]})
        if api(base + '/commits/HEAD')['sha'] != head['sha']:
            raise ValueError('Default branch advanced, retry on the next run')
        api(base + '/git/refs', {'ref': 'refs/heads/' + ref, 'sha': commit['sha']})
    pr = api(base + '/pulls', {'base': branch, 'head': ref, 'title': title, 'body': body})
    return dict(result, status='created', url=pr['html_url'])


def history(base, repo, branch):
    """PRs automáticos do próprio repositório para a branch padrão, do mais recente ao mais antigo."""
    rows = api(base + '/pulls?state=all&sort=created&direction=desc&per_page=100&base='
               + quote(branch, safe=''), pages=True)
    relevant = []
    for pr in rows:
        match = AUTOMATIC.fullmatch(pr['head']['ref'])
        origin = pr['head']['repo']
        if (match and origin and origin['full_name'].lower() == repo.lower()
                and pr['base']['ref'] == branch):
            relevant.append(dict(pr, version=match[1]))
    return sorted(relevant, key=lambda pr: pr['number'], reverse=True)


def branch_state(base, ref, head, title, changed):
    """absent, reusable (mesma proposta sobre a base atual) ou foreign (nunca sobrescrita)."""
    refs = api(base + '/git/matching-refs/heads/' + ref)
    existing = next((r for r in refs if r['ref'] == 'refs/heads/' + ref), None)
    if not existing:
        return 'absent'
    commit = api(base + '/git/commits/' + existing['object']['sha'])
    if [p['sha'] for p in commit['parents']] != [head] or commit['message'] != title:
        return 'foreign'
    diff = api(base + '/compare/' + head + '...' + commit['sha'])
    content = api(base + '/contents/delivery.json?ref=' + commit['sha'])
    if ([f['filename'] for f in diff['files']] != ['delivery.json']
            or base64.b64decode(content['content']).decode() != changed):
        return 'foreign'
    return 'reusable'


def inventory(path):
    """Projetos do inventário. Falha inteira só quando o arquivo não pode ser lido."""
    try:
        projects = json.loads(path.read_text(encoding='utf-8'))['projects']
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(f'{type(exc).__name__}: {exc}') from exc
    if not isinstance(projects, dict):
        raise ValueError('projects deve ser um objeto')
    return projects


def option_problem(options):
    if not isinstance(options, dict):
        return 'Opções do projeto devem ser um objeto'
    if not isinstance(options.get('pending', False), bool):
        return 'pending deve ser true ou false'
    return None


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('fleet', type=Path)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args(argv)
    try:
        projects = inventory(args.fleet)
    except ValueError as exc:
        print(json.dumps({'inventory': 'unreadable', 'reason': str(exc)}, ensure_ascii=False))
        return 2
    results = {}
    for repo, options in projects.items():
        problem = option_problem(options)
        if problem:
            results[repo] = {'status': 'error', 'reason': problem}
        elif options.get('pending'):
            results[repo] = {'status': 'pending'}
    if len(results) < len(projects):
        try:
            available = releases()
        except Exception as exc:
            print(json.dumps({'sources': 'unavailable', 'reason': str(exc), 'projects': results},
                             indent=2, ensure_ascii=False))
            return 3
    for repo in projects:
        if repo in results:
            continue
        try:
            results[repo] = propose(repo, available, args.apply)
        except Exception as exc:
            results[repo] = {'status': 'error', 'reason': str(exc)}
    print(json.dumps(results, indent=2, ensure_ascii=False))
    return int(any(row['status'] == 'error' for row in results.values()))


if __name__ == '__main__':
    sys.exit(main())
