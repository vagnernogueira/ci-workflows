"""Propõe por PR o pin homologado de ci-workflows nos consumidores, sem checkout nem execução.

Lê e grava somente por Git SSH em repositórios vazios temporários e usa a API do GitHub para
metadados, PRs e verificações. A prévia é o padrão; --apply abre PRs só nos --repo escolhidos.
"""
import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.parse import quote

import jsonschema
import yaml

if __package__:
    from . import compatibility, delivery, goals, policy
else:
    import compatibility
    import delivery
    import goals
    import policy

CENTRAL = 'vagnernogueira/ci-workflows'
CALLER = '.github/workflows/delivery.yml'
PREFIX = 'automation/ci-workflows-'
AUTOMATIC = re.compile(re.escape(PREFIX) + r'(v[0-9]+\.[0-9]+\.[0-9]+)(?:-[0-9a-f]{12})?')
SKILL = 'project-delivery'
# Somente transporte SSH, sem hooks nem fsmonitor. Nada do consumidor é executado.
PROTOCOL = ('-c', 'protocol.allow=never', '-c', 'protocol.ssh.allow=always')
SAFE = ('-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false')
USES = re.compile(
    rb'^(?P<lead>[ \t]*(?:-[ \t]+)?uses:[ \t]*)(?P<q>[\'"]?)' + re.escape(CENTRAL.encode())
    + rb'/\.github/workflows/(?P<wf>[A-Za-z0-9._-]+)@(?P<ref>[^\s\'"#]+)(?P=q)'
    + rb'(?P<tail>[ \t]+#[^\r\n]*)?[ \t]*\r?$', re.M)
COMMENT = re.compile(rb'[ \t]+#[ \t]*(v[0-9]+\.[0-9]+\.[0-9]+)[ \t]*')


class Migrate(Exception):
    """Contrato, interface ou SHA de origem desconhecido: encaminhar à skill."""

    def __init__(self, reason, findings=()):
        super().__init__(reason)
        self.findings = list(findings)


class ApiError(ValueError):
    pass


def api(path, body=None, pages=False):
    args = ['gh', 'api', '--hostname', 'github.com', path]
    if pages:
        args.extend(['--paginate', '--slurp'])
    if body is not None:
        args.extend(['--method', 'POST', '--input', '-'])
    result = subprocess.run(args, text=True, capture_output=True, timeout=90,
                            input=json.dumps(body) if body is not None else None)
    if result.returncode:
        raise ApiError(f'gh api {path.split("?")[0]}: {result.stderr.strip()[-300:]}')
    data = json.loads(result.stdout)
    return [item for page in data for item in page] if pages else data


def download(tag):
    return subprocess.run(['gh', 'release', 'download', tag, '-R', CENTRAL, '-p',
                           compatibility.NAME, '-O', '-'], capture_output=True, timeout=90,
                          check=True).stdout


def remote(repo):
    return f'git@github.com:{repo}.git'


def run_git(*args, cwd=None, data=None, env=None):
    result = subprocess.run(['git', *SAFE, *PROTOCOL, *args], cwd=cwd, input=data,
                            capture_output=True, timeout=180,
                            env=dict(os.environ, GIT_TERMINAL_PROMPT='0', **(env or {})))
    if result.returncode:
        raise ValueError(f'git {args[0]} falhou: '
                         + result.stderr.decode(errors='replace').strip()[-400:])
    return result.stdout


def remote_refs(url, *refs):
    rows = (line.split('\t') for line in run_git('ls-remote', url, *refs).decode().splitlines())
    return {name: sha for sha, name in rows}


class Repo:
    """Repositório vazio temporário: lê e grava objetos sem checkout, índice da árvore ou hooks."""

    def __init__(self, folder, url):
        self.folder, self.url = folder, url
        self.git('init', '--bare', '-q', '.')

    def git(self, *args, data=None, env=None):
        return run_git(*args, cwd=self.folder, data=data, env=env)

    def head(self, ref):
        return remote_refs(self.url, ref).get(ref)

    def fetch(self, ref, local):
        self.git('fetch', '-q', '--no-tags', '--depth=1', self.url, f'{ref}:{local}')
        return self.git('rev-parse', '--verify', local + '^{commit}').decode().strip()

    def read(self, rev, path):
        out = self.git('ls-tree', '-z', rev, '--', path)
        if not out:
            return None, None
        meta, name = out.rstrip(b'\0').split(b'\t', 1)
        mode, kind, oid = meta.decode().split()
        if kind != 'blob' or mode not in ('100644', '100755') or name.decode() != path:
            raise Migrate(path + ' não é um arquivo regular')
        return mode, self.git('cat-file', 'blob', oid)

    def tree(self, base, path, mode, data):
        blob = self.git('hash-object', '-w', '--no-filters', '--stdin', data=data).decode().strip()
        env = {'GIT_INDEX_FILE': os.path.join(self.folder, 'proposal.index')}
        self.git('read-tree', base, env=env)
        self.git('update-index', '--cacheinfo', f'{mode},{blob},{path}', env=env)
        return self.git('write-tree', env=env).decode().strip()

    def commit(self, tree, parent, message):
        return self.git('commit-tree', '--no-gpg-sign', tree, '-p', parent, '-F', '-',
                        data=message.encode()).decode().strip()

    def describe(self, rev):
        header, _, message = self.git('cat-file', 'commit', rev).decode(
            'utf-8', 'replace').partition('\n\n')
        fields = [line.split(' ', 1) for line in header.splitlines() if ' ' in line]
        return ([v for k, v in fields if k == 'parent'], dict(fields)['tree'], message.strip())

    def push(self, commit, branch):
        # Sem + nem --force: o servidor recusa se a branch surgiu ou mudou entretanto.
        self.git('push', '-q', '--porcelain', self.url, f'{commit}:refs/heads/{branch}')


class Text:
    """Entrega bytes ao validador de contrato sem gravar arquivo."""

    def __init__(self, data):
        self.data = data

    def read_text(self, encoding='utf-8'):
        return self.data.decode(encoding)


def contract(data):
    if data is None:
        raise Migrate('delivery.json ausente')
    try:
        return delivery.read_contract(Text(data))
    except jsonschema.ValidationError as error:
        raise Migrate('Contrato desconhecido: ' + error.message) from error
    except ValueError as error:
        raise Migrate(f'Contrato desconhecido: {error}') from error


def references(data):
    """Referências centrais do caller, conferidas entre o texto e o YAML."""
    try:
        document = yaml.safe_load(data)
    except yaml.YAMLError as error:
        raise Migrate('Caller não é YAML válido') from error
    jobs = document.get('jobs') if isinstance(document, dict) else None
    if not isinstance(jobs, dict) or not all(isinstance(j, dict) for j in jobs.values()):
        raise Migrate('Caller sem jobs no formato conhecido')
    central = [(n, j) for n, j in jobs.items() if isinstance(j.get('uses'), str)
               and j['uses'].lower().startswith(CENTRAL + '/')]
    local = [n for n, _ in jobs.items() if n not in dict(central)]
    matches = list(USES.finditer(data))
    if (len(re.findall(re.escape(CENTRAL.encode()), data, re.I)) != len(matches)
            or len(matches) != len(central)):
        raise Migrate('Referência central em formato desconhecido')
    refs = []
    for match, (name, job) in zip(matches, central):
        workflow, ref = match['wf'].decode(), match['ref'].decode()
        if job['uses'] != f'{CENTRAL}/.github/workflows/{workflow}@{ref}':
            raise Migrate('Referência central em formato desconhecido')
        if not re.fullmatch('[0-9a-f]{40}', ref):
            raise Migrate(f'{name} não fixa ci-workflows por SHA completo')
        # Sem comentário, # vX.Y.Z entra logo após o SHA ou a aspa final, antes dos espaços e do CRLF.
        row = {'job': name, 'workflow': workflow, 'ref': ref, 'span': match.span('ref'),
               'line': data.count(b'\n', 0, match.start()) + 1, 'comment': None,
               'foreign': False, 'insert': match.end('ref') + len(match['q'])}
        if match['tail']:
            found = COMMENT.fullmatch(match['tail'])
            if found:
                start = match.start('tail')
                row.update(comment=found[1].decode(),
                           commentSpan=(start + found.start(1), start + found.end(1)))
            elif re.search(rb'v?[0-9]+\.[0-9]+\.[0-9]+', match['tail']):
                raise Migrate(f'{name}: comentário de versão fora do formato # vX.Y.Z')
            else:
                row['foreign'] = True
        refs.append(row)
    return document, dict(central), local, refs


def comments(refs, version):
    expected = 'v' + version.removeprefix('v')
    for row in refs:
        if row['comment'] and row['comment'] != expected:
            raise Migrate(f"{row['job']}: comentário {row['comment']} diverge do pin {version}")


def granted(value, scope):
    if value in ('read-all', 'write-all'):
        return value[:-4]
    return value.get(scope, 'none') if isinstance(value, dict) else None


def interface(data, document, central, makefile, record):
    """Uma chamada a validate.yml e uma ao release de cada perfil, como na auditoria de behavior.py."""
    calls = record['requirements']['calls']
    profiles = {c['profile'] for c in data['components']}
    shared = {}
    for name, job in central.items():
        shared.setdefault(job['uses'].split('@')[0].rsplit('/', 1)[1], []).append(name)
    for workflow, names in shared.items():
        if workflow not in calls:
            raise Migrate(f'{names[0]} usa {workflow}, ausente na release alvo')
        if len(names) > 1:
            raise Migrate(f'{workflow} chamado mais de uma vez: ' + ', '.join(names))
        if workflow.startswith('release-') and workflow[8:-4] not in profiles:
            raise Migrate(f'{names[0]} chama {workflow} sem componente desse perfil')
    missing = [w for w in ['validate.yml', *('release-' + p + '.yml' for p in sorted(profiles))]
               if w not in shared]
    if missing:
        raise Migrate('Caller sem ' + ', '.join(missing))
    for (workflow, (name,)) in shared.items():
        job = central[name]
        spec, given, secrets = calls[workflow], job.get('with') or {}, job.get('secrets') or {}
        if not isinstance(given, dict) or not isinstance(secrets, dict):
            raise Migrate(f'{name}: with ou secrets fora do formato conhecido')
        unknown = sorted(set(given) - set(spec['inputs'])) + sorted(set(secrets) - set(spec['secrets']))
        missing = [k for kind, values in (('inputs', given), ('secrets', secrets))
                   for k, required in spec[kind].items() if required and k not in values]
        if unknown or missing:
            raise Migrate(f'{name}: interface desconhecida em {workflow}: '
                          + ', '.join(unknown + missing))
        grant = job.get('permissions', document.get('permissions'))
        for scope, level in spec['permissions'].items():
            have = granted(grant, scope)
            if have not in compatibility.LEVELS or (
                    compatibility.LEVELS.index(have) < compatibility.LEVELS.index(level)):
                raise Migrate(f'{name}: permissão {scope}: {level} ausente para {workflow}')
    try:
        goals.check_goals((makefile or b'').decode('utf-8'), profiles)
    except (ValueError, UnicodeDecodeError) as error:
        raise Migrate(f'Makefile: {error}') from error


def review(data, central, record):
    """Como a CI valida um PR que só troca o SHA: matrix, check ou None (sem validação)."""
    if not data.get('nodeVersion'):
        return 'check'
    if record['requirements']['callerChangeReview'] or any(
            job['uses'].split('@')[0].endswith('/validate.yml')
            and (job.get('with') or {}).get('all-node-prs') in (True, 'true')
            for job in central.values()):
        return 'matrix'
    return None


def rewrite(data, document, refs, record):
    edits = [(row['span'], record['sha']) for row in refs]
    for row in refs:
        if row['comment']:
            edits.append((row['commentSpan'], record['version']))
        else:
            edits.append(((row['insert'], row['insert']), ' # ' + record['version']))
    out = bytearray(data)
    for (start, end), value in sorted(edits, reverse=True):
        out[start:end] = value.encode()
    expected = copy.deepcopy(document)
    for row in refs:
        expected['jobs'][row['job']]['uses'] = (
            f"{CENTRAL}/.github/workflows/{row['workflow']}@{record['sha']}")
    if yaml.safe_load(bytes(out)) != expected or any(
            (row['ref'], row['comment']) != (record['sha'], record['version'])
            for row in references(bytes(out))[3]):
        raise ValueError('A troca alteraria mais que as referências centrais')
    return bytes(out)


def assess(files, branch, ctx):
    """Classifica o consumidor sem rede. Devolve o resultado final ou status ready."""
    rules, record, now = ctx['policy'], ctx['record'], ctx['now']
    data = contract(files['delivery.json'])
    if data['branch'] != branch:
        raise Migrate('branch de delivery.json diverge da branch padrão')
    if files[CALLER] is None:
        raise Migrate(CALLER + ' ausente')
    document, central, local, refs = references(files[CALLER])
    if not refs:
        raise Migrate('Caller sem referências a ci-workflows')
    findings = policy.check_refs(rules, {row['job']: row['ref'] for row in refs}, now)
    pins = {row['ref'] for row in refs}
    if len(pins) != 1:
        raise Migrate('Jobs centrais com SHAs diferentes', findings)
    pin, = pins
    found = policy.classify(rules, pin, now)
    result = {'pin': {'sha': pin, 'version': found.version}, 'exceptions': local}
    if findings:
        result['findings'] = findings
    if found.status == 'target':
        comments(refs, rules.target.version)
        return dict(result, status='current')
    if found.status != 'accepted':
        raise Migrate(findings[0]['reason'], findings)
    comments(refs, found.version)
    if record is None:
        return dict(result, status='waiting',
                    reason='Alvo sem release homologada; nenhuma proposta')
    foreign = [row['job'] for row in refs if row['foreign']]
    if foreign:
        raise Migrate('Comentário de terceiros na linha do pin em ' + ', '.join(foreign)
                      + '; a posição de # vX.Y.Z é ambígua', findings)
    rollback = compatibility.order(found.version) > compatibility.order(record['version'])
    declared = {e['sha']: e for e in record['accepted']}.get(pin)
    if not rollback and (not declared or policy.parse_utc(declared['until']) <= now):
        raise Migrate('SHA de origem sem compatibilidade vigente na release alvo', findings)
    if data['schemaVersion'] not in record['schemaVersions']:
        raise Migrate(f"schemaVersion {data['schemaVersion']} fora da release alvo")
    interface(data, document, central, files['Makefile'], record)
    result.update(rollback=rollback, references=[
        {k: row[k] for k in ('job', 'workflow', 'line')} for row in refs],
        comments={'updated': sum(bool(row['comment']) for row in refs),
                  'added': sum(not row['comment'] for row in refs)},
        review=review(data, central, record))
    if result['review'] is None:
        return dict(result, status='blocked', reason=(
            'PR só de SHA não acionaria a matriz Node: a release alvo precisa de '
            'callerChangeReview ou o caller de with.all-node-prs: true'))
    return dict(result, status='ready', content=rewrite(files[CALLER], document, refs, record))


def history(repo, branch):
    rows = api(f'repos/{repo}/pulls?state=all&sort=created&direction=desc&per_page=100&base='
               + quote(branch, safe=''), pages=True)
    automatic, others = [], []
    for pr in rows:
        match = AUTOMATIC.fullmatch(pr['head']['ref'])
        origin = pr['head']['repo']
        if (match and origin and origin['full_name'].lower() == repo.lower()
                and pr['base']['ref'] == branch):
            automatic.append(dict(pr, version=match[1]))
        elif pr['state'] == 'open':
            others.append(pr)
    return sorted(automatic, key=lambda pr: pr['number'], reverse=True), others


def screen(prs, version):
    """Um PR ativo por consumidor, recusa respeitada e reversão manual sem nova proposta."""
    opened = next((pr for pr in prs if pr['state'] == 'open'), None)
    if opened:
        return 'open', opened
    last = next((pr for pr in prs if pr['version'] == version), None)
    if last and not last.get('merged_at'):
        return 'declined', last
    if last and not any(pr.get('merged_at') and pr['number'] > last['number'] for pr in prs):
        return 'reverted', last
    return None, None


def concurrent(repo, others):
    found = []
    for pr in others:
        files = api(f"repos/{repo}/pulls/{pr['number']}/files?per_page=100", pages=True)
        if any(CALLER in (f.get('filename'), f.get('previous_filename')) for f in files):
            found.append(pr['html_url'])
    return found


def checks(repo, sha):
    try:
        data = api(f'repos/{repo}/commits/{sha}/check-runs?per_page=100')
    except ApiError as error:
        return {'error': str(error)}
    runs = data.get('check_runs', [])
    return {'total': data.get('total_count', len(runs)),
            'pending': sorted(r['name'] for r in runs if r['status'] != 'completed'),
            'failed': sorted(r['name'] for r in runs if r['status'] == 'completed'
                             and r['conclusion'] not in ('success', 'neutral', 'skipped')),
            'review': sum('node-review' in r['name'] for r in runs)}


def text(result, record, title, others):
    source, target = result['pin'], record
    rows = '\n'.join(f"| {r['job']} | {r['workflow']} | {r['line']} |" for r in result['references'])
    evidence = '\n'.join(f"- [{e['name']}]({e['url']})" for e in record['evidence'])
    check = ('make check e a matriz de pacotes ou imagens de validate, sem publicar'
             if result['review'] == 'matrix' else
             'make check; projeto sem Node, pacotes e imagens são testados na próxima RC')
    body = (f"{title}\n\nTroca o pin de ci-workflows de {source['version']} "
            f"(`{source['sha']}`) para {target['version']} (`{target['sha']}`) em `{CALLER}`. "
            'Somente os SHAs centrais e os comentários `# vX.Y.Z` mudam: os existentes passam '
            'para a nova versão e as linhas sem comentário o recebem após o SHA ou a aspa final. '
            f"Os demais bytes são preservados.\n\n| Job | Workflow | Linha |\n| --- | --- | --- |\n{rows}"
            f"\n\n[Release {target['version']}](https://github.com/{CENTRAL}/releases/tag/"
            f"{target['version']}) · {compatibility.NAME} com skill {SKILL} em "
            f"`{record['skillCommit']}`\n\n{evidence}\n\nVerificação esperada: {check}. "
            'Integre só após a CI completa e depois de terminar publicações em andamento. '
            'Não há merge, tag nem deploy automático.')
    if others:
        body += '\n\nOutros PRs abertos alteram o caller: ' + ', '.join(others)
    return body


def settle(result, repo, state, pr):
    """Mesma política nas duas leituras do histórico: open, declined ou reverted encerram."""
    result = dict(result, status=state, url=pr['html_url'], proposal=pr['version'])
    if state == 'open':
        result['checks'] = checks(repo, pr['head']['sha'])
    return result


def propose(repo, ctx, apply):
    if not re.fullmatch(r'[A-Za-z0-9-]+/[A-Za-z0-9_.-]+', repo):
        raise ValueError('Repositório GitHub inválido')
    meta = api('repos/' + repo)
    if meta['full_name'].lower() != repo.lower() or meta['archived'] or meta['disabled']:
        raise ValueError('Repositório movido, arquivado ou desativado')
    branch = meta['default_branch']
    with tempfile.TemporaryDirectory(prefix='workflow-updates-') as folder:
        git = Repo(folder, remote(repo))
        base = git.fetch('refs/heads/' + branch, 'refs/proposal/base')
        try:
            files, modes = {}, {}
            for path in ('delivery.json', 'Makefile', CALLER):
                modes[path], files[path] = git.read(base, path)
            result = assess(files, branch, ctx)
        except Migrate as error:
            result = {'status': 'migrate', 'skill': SKILL, 'reason': str(error)}
            return dict(result, findings=error.findings) if error.findings else result
        result['base'] = base
        if result['status'] != 'ready':
            return result
        record, content = ctx['record'], result.pop('content')
        result['target'] = {'sha': record['sha'], 'version': record['version']}
        prs, others = history(repo, branch)
        state, pr = screen(prs, record['version'])
        if state:
            return settle(result, repo, state, pr)
        title = f"chore(ci): ci-workflows {result['pin']['version']} → {record['version']}"
        if result['rollback']:
            title += ' (reversão)'
        tree = git.tree(base, CALLER, modes[CALLER], content)
        for ref in (PREFIX + record['version'], PREFIX + record['version'] + '-' + base[:12]):
            head = git.head('refs/heads/' + ref)
            if not head:
                commit = None
                break
            git.fetch('refs/heads/' + ref, 'refs/proposal/' + ref)
            if git.describe(head) == ([base], tree, title):
                commit = head
                break
            result.setdefault('skipped', []).append(ref)
        else:
            raise ValueError('Branches automáticas com histórico divergente; inspecione '
                             + PREFIX + record['version'])
        result.update(branch=ref, title=title, concurrent=concurrent(repo, others))
        if not apply:
            return dict(result, status='planned')
        if git.head('refs/heads/' + branch) != base:
            raise ValueError('A branch padrão avançou; repita a prévia')
        # O histórico pode ter mudado desde a prévia: recusa, merge e PR aberto também param aqui.
        state, pr = screen(history(repo, branch)[0], record['version'])
        if state:
            return dict(settle(result, repo, state, pr), changed=True)
        if not commit:
            commit = git.commit(tree, base, title)
            git.push(commit, ref)
        try:
            pr = api(f'repos/{repo}/pulls', {'base': branch, 'head': ref, 'title': title,
                                             'body': text(result, record, title,
                                                          result['concurrent'])})
        except ApiError as error:
            opened = [p for p in history(repo, branch)[0]
                      if p['state'] == 'open' and p['head']['ref'] == ref]
            if '422' not in str(error) or not opened:
                raise
            pr = opened[0]
            return dict(result, status='open', url=pr['html_url'], proposal=pr['version'],
                        checks=checks(repo, commit))
        return dict(result, status='created', url=pr['html_url'], checks=checks(repo, commit))


def central(target):
    """Registro da release homologada: estável, digest do GitHub e tag no SHA do alvo."""
    release = api(f'repos/{CENTRAL}/releases/tags/{target.version}')
    if release['draft'] or release['prerelease'] or release['tag_name'] != target.version:
        raise ValueError('A release do alvo não é estável e publicada')
    assets = [a for a in release['assets']
              if a['name'] == compatibility.NAME and a['state'] == 'uploaded']
    if len(assets) != 1:
        raise ValueError('Release do alvo sem ' + compatibility.NAME)
    payload = download(target.version)
    if 'sha256:' + hashlib.sha256(payload).hexdigest() != assets[0].get('digest'):
        raise ValueError('Digest do registro diverge do informado pelo GitHub')
    tag = 'refs/tags/' + target.version
    refs = remote_refs(remote(CENTRAL), tag, tag + '^{}')
    if refs.get(tag + '^{}', refs.get(tag)) != target.sha:
        raise ValueError('A tag do alvo aponta para outro commit')
    return compatibility.parse(payload)


def consistent(rules, record):
    if (record['version'], record['sha']) != (rules.target.version, rules.target.sha):
        raise ValueError('Registro diverge de workflow.target')
    declared = {e['sha']: e['version'] for e in record['accepted']}
    for pin in rules.accepted:
        if declared.get(pin.sha, pin.version) != pin.version:
            raise ValueError(f'Rótulo divergente para {pin.sha[:12]} entre política e registro')
    return record


def unapproved(rules):
    """Releases estáveis mais novas que o alvo e ainda fora da política: apenas informativo."""
    known = {rules.target.version, *(p.version for p in rules.accepted)}
    floor = compatibility.order(rules.target.version)
    try:
        rows = api(f'repos/{CENTRAL}/releases?per_page=100', pages=True)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        return {'error': str(error)}
    found = [{'version': r['tag_name'], 'url': r['html_url'],
              'record': any(a['name'] == compatibility.NAME for a in r['assets'])}
             for r in rows if not r['draft'] and not r['prerelease']
             and compatibility.STABLE.fullmatch(r['tag_name']) and r['tag_name'] not in known
             and compatibility.order(r['tag_name']) > floor]
    return sorted(found, key=lambda r: compatibility.order(r['version']))


def inventory(path):
    try:
        config = json.loads(path.read_text(encoding='utf-8'),
                            object_pairs_hook=delivery.unique_object)
    except (OSError, ValueError) as error:
        raise ValueError(f'{type(error).__name__}: {error}') from error
    projects = config.get('projects') if isinstance(config, dict) else None
    if not isinstance(projects, dict):
        raise ValueError('projects deve ser um objeto')
    return policy.from_fleet(config), projects


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('fleet', type=Path)
    parser.add_argument('--apply', action='store_true', help='Abre PRs nos --repo escolhidos')
    parser.add_argument('--repo', action='append', default=[], help='Seleciona um projeto')
    parser.add_argument('--record', type=Path, help='Registro local, somente na prévia')
    args = parser.parse_args(argv)
    if args.apply and not args.repo:
        parser.error('--apply exige ao menos um --repo')
    if args.apply and args.record:
        parser.error('--record vale somente na prévia')
    try:
        rules, projects = inventory(args.fleet)
        missing = [r for r in args.repo if r not in projects]
        if missing:
            raise ValueError('Fora do inventário: ' + ', '.join(missing))
    except ValueError as error:
        print(json.dumps({'inventory': 'unreadable', 'reason': str(error)}, ensure_ascii=False))
        return 2
    now = policy.utc()
    try:
        record = None
        if args.record:
            record = consistent(rules, compatibility.parse(args.record.read_bytes()))
        elif compatibility.STABLE.fullmatch(rules.target.version):
            record = consistent(rules, central(rules.target))
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        print(json.dumps({'record': 'unavailable', 'reason': str(error)}, ensure_ascii=False))
        return 3
    ctx = {'policy': rules, 'record': record, 'now': now}
    results = {}
    for repo in args.repo or projects:
        options = projects[repo]
        if not isinstance(options, dict) or not isinstance(options.get('pending', False), bool):
            results[repo] = {'status': 'error', 'reason': 'Opções do projeto inválidas'}
        elif options.get('pending'):
            results[repo] = {'status': 'pending'}
        else:
            try:
                results[repo] = propose(repo, ctx, args.apply)
            except Exception as error:
                results[repo] = {'status': 'error', 'reason': str(error)}
    print(json.dumps({'policy': rules.summary(now), 'unapproved': unapproved(rules),
                      'projects': results}, indent=2, ensure_ascii=False, default=str))
    return int(any(row['status'] == 'error' for row in results.values()))


if __name__ == '__main__':
    sys.exit(main())
