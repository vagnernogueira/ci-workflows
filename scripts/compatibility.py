"""Gera e valida delivery-compatibility.json, o registro de compatibilidade da release central."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

import yaml

if __package__:
    from . import delivery, policy
else:
    import delivery
    import policy

NAME = 'delivery-compatibility.json'
WORKFLOWS = ('validate.yml', 'release-cli.yml', 'release-web.yml')
KEYS = ('version', 'sha', 'schemaVersions', 'skillCommit', 'workflows', 'requirements',
        'accepted', 'evidence')
STABLE = re.compile(r'v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)')
LEVELS = ('none', 'read', 'write')


def semver(version):
    match = STABLE.fullmatch(version) if isinstance(version, str) else None
    if not match:
        raise ValueError(f'Versão estável vX.Y.Z inválida: {version!r}')
    return tuple(map(int, match.groups()))


def sha(value, field):
    if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{40}', value):
        raise ValueError(f'{field} deve ser um SHA completo de 40 hexadecimais')
    return value


def order(label):
    """Ordena rótulos de pin: vX.Y.Z ou X.Y.Z pela versão, demais (como legacy) antes de todos."""
    match = re.fullmatch(r'v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)', label)
    return (1, *map(int, match.groups())) if match else (0,)


def exact(obj, keys, where):
    if not isinstance(obj, dict):
        raise ValueError(f'{where} deve ser um objeto')
    missing = [k for k in keys if k not in obj]
    extra = sorted(set(obj) - set(keys))
    if missing or extra:
        raise ValueError(f'{where}: campos ausentes {missing} ou inesperados {extra}')


def names(value, pattern, where):
    if not isinstance(value, dict) or any(
            not re.fullmatch(pattern, k) or type(v) is not bool for k, v in value.items()):
        raise ValueError(f'{where} deve mapear nomes para obrigatoriedade booleana')


def validate(record):
    """Recusa registro parcial ou com campo, tipo ou valor imprevisto."""
    exact(record, KEYS, 'Registro')
    semver(record['version'])
    sha(record['sha'], 'sha')
    sha(record['skillCommit'], 'skillCommit')
    versions = record['schemaVersions']
    if (not isinstance(versions, list) or not versions or len(set(versions)) != len(versions)
            or any(type(v) is not int or v < 1 for v in versions)):
        raise ValueError('schemaVersions deve listar inteiros positivos únicos')
    workflows = record['workflows']
    if (not isinstance(workflows, list) or 'validate.yml' not in workflows
            or len(set(workflows)) != len(workflows) or any(
                not isinstance(n, str) or not re.fullmatch(r'[a-z0-9][a-z0-9-]*\.yml', n)
                for n in workflows)):
        raise ValueError('workflows deve listar nomes de arquivo únicos, inclusive validate.yml')
    requirements = record['requirements']
    exact(requirements, ('callerChangeReview', 'calls'), 'requirements')
    if type(requirements['callerChangeReview']) is not bool:
        raise ValueError('requirements.callerChangeReview deve ser booleano')
    calls = requirements['calls']
    if not isinstance(calls, dict) or set(calls) != set(workflows):
        raise ValueError('requirements.calls deve descrever exatamente os workflows')
    for name, call in calls.items():
        where = 'requirements.calls.' + name
        exact(call, ('inputs', 'secrets', 'permissions'), where)
        names(call['inputs'], r'[A-Za-z_][A-Za-z0-9_-]*', where + '.inputs')
        names(call['secrets'], r'[A-Za-z_][A-Za-z0-9_-]*', where + '.secrets')
        permissions = call['permissions']
        if not isinstance(permissions, dict) or any(
                not re.fullmatch('[a-z][a-z-]*', k) or v not in LEVELS[1:]
                for k, v in permissions.items()):
            raise ValueError(where + '.permissions deve mapear escopos para read ou write')
    if not isinstance(record['accepted'], list):
        raise ValueError('accepted deve ser uma lista')
    # Mesmo contrato de pins de fleet.workflow: sha, rótulo e prazo UTC, sem repetição.
    policy.load({'target': {'sha': record['sha'], 'version': record['version']},
                 'accepted': record['accepted']})
    if any(order(e['version']) >= order(record['version']) for e in record['accepted']):
        raise ValueError('accepted deve listar somente versões legadas anteriores')
    evidence = record['evidence']
    if not isinstance(evidence, list) or not evidence:
        raise ValueError('evidence deve ter ao menos um link')
    labels = set()
    for item in evidence:
        exact(item, ('name', 'url'), 'evidence')
        label, url = item['name'], item['url']
        if (not isinstance(label, str) or not re.fullmatch('[a-z0-9][a-z0-9-]{0,63}', label)
                or label in labels):
            raise ValueError('evidence.name deve ser único, minúsculo e sem espaços')
        if not isinstance(url, str) or len(url) > 2048 or not re.fullmatch(r'https://\S+', url):
            raise ValueError('evidence.url deve ser um link https')
        labels.add(label)
    return record


def parse(payload):
    """Lê o registro rejeitando JSON com chave repetida."""
    try:
        record = json.loads(payload, object_pairs_hook=delivery.unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f'{NAME} ilegível: {error}') from error
    return validate(record)


def git(repo, *args):
    result = subprocess.run(['git', '-C', str(repo), *args], capture_output=True, text=True,
                            timeout=60)
    if result.returncode:
        raise ValueError(f'git {args[0]} falhou: {result.stderr.strip()}')
    return result.stdout


def permissions(value, where):
    if value is None:
        return {}
    if not isinstance(value, dict) or any(v not in LEVELS for v in value.values()):
        raise ValueError('Permissões não suportadas em ' + where)
    return {k: v for k, v in value.items() if v != 'none'}


def merge(grant, extra):
    for scope, level in extra.items():
        if LEVELS.index(level) > LEVELS.index(grant.get(scope, 'none')):
            grant[scope] = level
    return grant


def calls(repo, commit, workflows=WORKFLOWS):
    """Deriva da revisão os inputs, secrets e permissões que cada caller precisa conhecer."""
    cache = {}

    def need(name, stack=()):
        if name in stack:
            raise ValueError('Chamada circular em ' + name)
        if name not in cache:
            data = yaml.safe_load(git(repo, 'show', f'{commit}:.github/workflows/{name}'))
            trigger = data.get('on', data.get(True)) if isinstance(data, dict) else None
            if not isinstance(trigger, dict) or 'workflow_call' not in trigger:
                raise ValueError(name + ' não é um workflow reutilizável')
            spec = trigger['workflow_call'] or {}
            top = permissions(data.get('permissions'), name)
            grant = {}
            for job in data['jobs'].values():
                uses = job.get('uses')
                if uses and not re.fullmatch(r'\./\.github/workflows/[a-z0-9-]+\.yml', uses):
                    raise ValueError('Chamada externa em ' + name)
                inherited = need(uses.rsplit('/', 1)[1], stack + (name,))['permissions'] \
                    if uses else top
                merge(grant, permissions(job['permissions'], name)
                      if 'permissions' in job else inherited)
            cache[name] = {kind: {k: bool((v or {}).get('required', False))
                                  for k, v in (spec.get(kind) or {}).items()}
                           for kind in ('inputs', 'secrets')}
            cache[name]['permissions'] = dict(sorted(grant.items()))
        return cache[name]
    return {name: need(name) for name in workflows}


def schema_versions(repo, commit):
    schema = json.loads(git(repo, 'show', f'{commit}:schemas/delivery.schema.json'))
    field = schema['properties']['schemaVersion']
    return [field['const']] if 'const' in field else sorted(field['enum'])


def lookup(repo, rev):
    result = subprocess.run(['git', '-C', str(repo), 'rev-parse', '--verify', '-q', rev],
                            capture_output=True, text=True, timeout=60)
    return result.stdout.strip() if result.returncode == 0 else None


def resolve(repo, commit, version):
    if lookup(repo, commit + '^{commit}') != commit:
        raise ValueError('SHA ausente no repositório local')
    tagged = lookup(repo, f'refs/tags/{version}^{{commit}}')
    if tagged and tagged != commit:
        raise ValueError(f'A tag local {version} aponta para outro commit')


def generate(repo, version, commit, skill, evidence, accepted=(), review=False):
    semver(version)
    sha(commit, 'sha')
    resolve(repo, commit, version)
    record = {'version': version, 'sha': commit, 'schemaVersions': schema_versions(repo, commit),
              'skillCommit': skill, 'workflows': list(WORKFLOWS),
              'requirements': {'callerChangeReview': review, 'calls': calls(repo, commit)},
              'accepted': sorted(accepted, key=lambda e: order(e['version'])),
              'evidence': list(evidence)}
    return validate(record)


def check(record, repo):
    """Confere o registro contra a revisão local: SHA, tag, schema e interface derivada."""
    validate(record)
    resolve(repo, record['sha'], record['version'])
    if record['schemaVersions'] != schema_versions(repo, record['sha']):
        raise ValueError('schemaVersions diverge do schema da revisão')
    if record['requirements']['calls'] != calls(repo, record['sha'], record['workflows']):
        raise ValueError('requirements.calls diverge dos workflows da revisão')


def pair(text):
    name, sep, url = text.partition('=')
    if not sep:
        raise argparse.ArgumentTypeError('use nome=https://...')
    return {'name': name, 'url': url}


def legacy(text):
    match = re.fullmatch(r'([^=@]+)=([^=@]+)@([^=@]+)', text)
    if not match:
        raise argparse.ArgumentTypeError('use rótulo=SHA@AAAA-MM-DDTHH:MM:SSZ')
    version, commit, deadline = match.groups()
    return {'sha': commit, 'version': version, 'until': deadline}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    new = commands.add_parser('generate', help='Imprime o registro da revisão')
    new.add_argument('--version', required=True)
    new.add_argument('--sha', required=True)
    new.add_argument('--skill-commit', required=True)
    new.add_argument('--skill-repo', type=Path, help='Checkout de agent-skills para conferir')
    new.add_argument('--evidence', type=pair, action='append', required=True)
    new.add_argument('--accepted', type=legacy, action='append', default=[])
    new.add_argument('--caller-change-review', action='store_true')
    new.add_argument('--repo', type=Path, default=Path('.'))
    old = commands.add_parser('validate', help='Valida um registro existente')
    old.add_argument('file', type=Path)
    old.add_argument('--version')
    old.add_argument('--sha')
    old.add_argument('--git', action='store_true', help='Confere contra a revisão local')
    old.add_argument('--repo', type=Path, default=Path('.'))
    args = parser.parse_args(argv)
    if args.command == 'generate':
        if args.skill_repo:
            git(args.skill_repo, 'cat-file', '-e',
                sha(args.skill_commit, 'skillCommit') + ':skills/project-delivery/SKILL.md')
        record = generate(args.repo, args.version, args.sha, args.skill_commit, args.evidence,
                          args.accepted, args.caller_change_review)
        print(json.dumps(record, indent=2, ensure_ascii=False))
        return 0
    record = parse(args.file.read_bytes())
    if (args.version or record['version']) != record['version'] or (
            args.sha or record['sha']) != record['sha']:
        raise ValueError('Registro diverge da versão ou do SHA esperado')
    if args.git:
        check(record, args.repo)
    print(NAME + ' válido')
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (ValueError, OSError) as error:
        sys.exit(f'Registro recusado: {error}')
