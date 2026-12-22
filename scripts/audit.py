"""Read-only audit. Never checkout or execute files from monitored repositories."""
import argparse
from datetime import datetime, timedelta
import base64
import concurrent.futures
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.parse import quote

if __package__:
    from . import behavior, delivery, goals, installations, policy
else:
    import behavior, delivery, goals, installations, policy, release

REPO = re.compile(r'[A-Za-z0-9-]+/[A-Za-z0-9_.-]+')
CONTAINER = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}')
FLEET_KEYS = {'podman', 'projects', 'monitorFrom', 'workflow', 'ciGraceMinutes'}
PROJECT_OPTIONS = {'pending', 'containers', 'installation'}
GRACE = 30
# Códigos estáveis do relatório. A severidade de cada código é fixa.
CODES = {
    **policy.CODES,
    **installations.CODES,
    'CONFIG_INVALID': 'failure',
    'FLEET_OPTION_INVALID': 'failure',
    'PROJECT_ERROR': 'failure',
    'TREE_INCOMPLETE': 'failure',
    'CONTRACT_MISSING': 'failure',
    'CONTRACT_BRANCH_MISMATCH': 'failure',
    'CONTRACT_INVALID': 'failure',
    'MAKE_INTERFACE': 'failure',
    'AGENTS_INSTRUCTIONS_MISSING': 'failure',
    'NODE_VERSION_MISSING': 'failure',
    'NODE_UPDATES_IMPLICIT': 'failure',
    'RELEASE_INVALID': 'failure',
    'DRAFTS_QUERY_FAILED': 'warning',
    'WF_MISSING': 'failure',
    'WF_YAML_INVALID': 'failure',
    'WF_REQUIRED_MISSING': 'failure',
    'WF_DUPLICATE_CALL': 'failure',
    'WF_CALL_UNKNOWN': 'failure',
    'WF_CALL_INVALID': 'failure',
    'WF_PROFILE_EXTRA': 'failure',
    'WF_EXCEPTION_MISSING': 'failure',
    'WF_EVENT_UNEXPECTED': 'failure',
    'WF_EVENT_MISSING': 'failure',
    'WF_FILTER_BRANCH': 'failure',
    'WF_FILTER_TAG': 'failure',
    'WF_FILTER_PATHS': 'failure',
    'WF_FILTER_EVENT': 'failure',
    'WF_FILTER_UNKNOWN': 'failure',
    'WF_CONDITION_UNKNOWN': 'failure',
    'WF_NEEDS_UNKNOWN': 'failure',
    'WF_UNREACHABLE': 'failure',
    'WF_PUBLISH_UNGATED': 'failure',
    'WF_PERMISSIONS_BROAD': 'failure',
    'WF_PERMISSIONS_MISSING': 'failure',
    'WF_LOCAL_WRITE': 'failure',
    'WF_PUBLISH_PATH': 'failure',
    'WF_PARALLEL_PUBLISHER': 'failure',
    'WF_LOCAL_CALL_MISSING': 'failure',
    'WF_LOCAL_ACTION_REVIEW': 'failure',
    'WF_EXTERNAL_CALL': 'failure',
    'WF_SECRETS_INHERIT': 'failure',
    'WF_SECRET_SCOPE': 'failure',
    'WF_ENDPOINTS_MISSING': 'failure',
    'CI_RUN_PENDING': 'warning',
    'CI_RUN_IN_PROGRESS': 'warning',
    'CI_RUN_MISSING': 'failure',
    'CI_RUN_FAILED': 'failure',
    'CI_RUN_CANCELLED': 'failure',
    'CI_JOB_MISSING': 'failure',
    'CI_JOB_SKIPPED': 'failure',
    'CI_JOB_FAILED': 'failure',
    'CI_QUERY_FAILED': 'failure',
}


def command(*args):
    return subprocess.check_output(args, timeout=90, text=True)


def api(repo, path):
    return json.loads(command('gh', 'api', f'repos/{repo}/{path}' if path else f'repos/{repo}'))


def pages(repo, path):
    return [item for page in json.loads(command('gh', 'api', '--paginate', '--slurp', f'repos/{repo}/{path}'))
            for item in (page if isinstance(page, list) else [page])]


def source(repo, sha, path):
    item = api(repo, f'contents/{quote(path)}?ref={sha}')
    return base64.b64decode(item['content']).decode()


def finding(code, reason, **context):
    """Achado estruturado: código estável, severidade fixa, motivo e contexto opcional."""
    return {'code': code, 'severity': CODES[code], 'reason': reason,
            **{k: v for k, v in context.items() if v is not None}}


def describe(item):
    """Texto de um achado para as listas compatíveis com a versão anterior."""
    reason, job, file = item['reason'], item.get('job'), item.get('file')
    where = [file] if file and file.startswith(behavior.WORKFLOWS) and file != behavior.CALLER else []
    if job and not reason.startswith(job + ' '):
        where.append(job)
    return (' '.join(where) + ': ' if where else '') + reason


def structured(items, repo=None):
    return [finding(i['code'], i['reason'], repo=repo, **{k: v for k, v in i.items()
                                                          if k not in ('code', 'reason', 'severity')})
            for i in items]


def legacy_pins(pin):
    return pin if isinstance(pin, policy.Policy) else policy.Policy(policy.Pin(pin, 'legacy'))


def interface(data, make, caller, agents, pin, now=None):
    """Compatível com a API anterior: devolve as falhas de alvos, instruções e workflow em texto."""
    findings = []
    profiles = {c['profile'] for c in data['components']}
    try:
        goals.check_goals(make, profiles)
    except ValueError as error:
        findings.append(str(error))
    files = {behavior.CALLER: caller} if caller else {}
    result = behavior.analyze(files.get, set(files), data, agents, legacy_pins(pin), now)
    findings += [describe(i) for i in result['findings'] if CODES[i['code']] == 'failure']
    if 'project-delivery:begin' not in agents:
        findings.append('Instruções de entrega ausentes')
    return findings


def metadata(repo, component, version, sha, assets, manifest, sums):
    tag = component['tagPrefix'] + version
    expected = {'delivery-release.json', 'SHA256SUMS'}
    if component['profile'] == 'cli':
        expected.update(component['outputs'])
    elif component['profile'] == 'web':
        images = manifest['images']
        if set(images) != set(component['outputs']):
            raise ValueError('Imagens incompletas')
        for name, image in images.items():
            path = repo.lower()
            if component.get('imageLayout') != 'root':
                path += '/' + component['id'] + '/' + name
            if not re.fullmatch(re.escape('ghcr.io/'+path)+r'@sha256:[a-f0-9]{64}', image):
                raise ValueError('Digest ou origem divergente')
    if (manifest['tag'] != tag or manifest['sha'] != sha or manifest['version'] != version
            or any(manifest.get(k) != v for k, v in component.items())):
        raise ValueError('Contrato, versão ou SHA divergente')
    if set(assets) != expected:
        raise ValueError('Conjunto de assets divergente')
    lines = sorted(sums.splitlines())
    wanted = sorted(assets[n].removeprefix('sha256:')+'  '+n for n in expected - {'SHA256SUMS'})
    if lines != wanted or not all(re.fullmatch('sha256:[a-f0-9]{64}', d) for d in assets.values()):
        raise ValueError('SHA256SUMS divergente')


def published(repo, component, version, containers, single):
    tag = component['tagPrefix'] + version
    if not re.fullmatch(delivery.VERSION, version):
        raise ValueError('Versão inválida')
    sha = api(repo, 'commits/refs/tags/'+tag)['sha']
    info = api(repo, 'releases/tags/'+tag)
    if info['draft'] or info['prerelease'] != ('-rc.' in version) or info['tag_name'] != tag:
        raise ValueError('Canal de release divergente')
    latest = api(repo, 'releases/latest') if '-rc.' not in version and single else None
    if latest and latest['tag_name'].startswith(component['tagPrefix']) and latest['tag_name'] != tag:
        raise ValueError('Versão estável divergente da última release')
    assets = {a['name']: a['digest'] for a in info['assets'] if a['state']=='uploaded'}
    def download(name):
        payload = subprocess.check_output(['gh','release','download',tag,'-R',repo,'-p',name,'-O','-'],timeout=90)
        if 'sha256:'+hashlib.sha256(payload).hexdigest() != assets[name]:
            raise ValueError('Hash inválido em '+name)
        return payload
    manifest = json.loads(download('delivery-release.json'))
    metadata(repo, component, version, sha, assets, manifest, download('SHA256SUMS').decode())
    for output, ref in manifest.get('images', {}).items():
        if output in containers:
            actual = command('podman','inspect','--format','{{.ImageDigest}} {{.State.Running}}',containers[output])
            if actual.strip() != ref.split('@')[1]+' true':
                raise ValueError('Contêiner inativo ou digest divergente em '+output)


def drafts(repo, now):
    """Inventário informativo de rascunhos de release; não altera o resultado da auditoria.

    O SHA da tag é resolvido à parte de target_commitish. Sem tag, o SHA fica indisponível com motivo."""
    rows = []
    for release in pages(repo, 'releases?per_page=100'):
        if not release.get('draft'):
            continue
        tag, created = release.get('tag_name') or None, release.get('created_at')
        try:
            age = (now - datetime.fromisoformat(created.replace('Z', '+00:00'))).days
        except (AttributeError, TypeError, ValueError):
            age = None
        row = {'tag': tag, 'tag_sha': None, 'target_commitish': release.get('target_commitish'),
               'name': release.get('name'), 'created_at': created, 'age_days': age,
               'assets': sorted(str(a.get('name')) for a in release.get('assets') or []),
               'url': release.get('html_url')}
        if not tag:
            row['tag_sha_unavailable'] = 'Rascunho sem tag'
        else:
            try:
                row['tag_sha'] = api(repo, 'commits/' + quote('refs/tags/' + tag, safe='/'))['sha']
            except (subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError):
                row['tag_sha_unavailable'] = 'Tag inexistente ou inacessível'
        rows.append(row)
    return rows


def ci(repo, sha, branch, required, commit_time, now, grace):
    """Consulta a execução de delivery.yml no push da branch padrão para o SHA exato."""
    try:
        runs = api(repo, 'actions/workflows/delivery.yml/runs?event=push&per_page=20'
                   f'&branch={quote(branch, safe="")}&head_sha={sha}')['workflow_runs']
        run = behavior.select_run(runs, sha, branch)
        jobs = [] if run is None or run.get('status') != 'completed' else [
            job for page in pages(repo, f"actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs?per_page=100")
            for job in page.get('jobs', [])]
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError) as error:
        return [behavior.note('CI_QUERY_FAILED', f'Falha ao consultar execuções: {error}', behavior.CALLER)], None
    return behavior.check_run(run, jobs, required, commit_time, now, grace), run and run.get('html_url')


def option_errors(options):
    if not isinstance(options, dict):
        return ['Opções do projeto devem ser um objeto']
    errors = [f'Opção desconhecida: {key}' for key in sorted(set(options) - PROJECT_OPTIONS)]
    if not isinstance(options.get('pending', False), bool):
        errors.append('pending deve ser booleano')
    containers = options.get('containers', {})
    if not isinstance(containers, dict):
        errors.append('containers deve mapear saída web para contêiner')
    else:
        for output, name in containers.items():
            if not re.fullmatch(r'[A-Za-z0-9._-]+', output) or not isinstance(name, str) or not CONTAINER.fullmatch(name):
                errors.append(f'containers.{output} inválido')
    return errors


def tree(repo, head):
    """Arquivos do SHA e um verificador de existência. Árvore truncada usa as listagens das pastas lidas."""
    data = api(repo, 'git/trees/'+head+'?recursive=1')
    paths = {item['path'] for item in data['tree'] if item.get('type') != 'tree'}
    if not data.get('truncated'):
        return paths, paths.__contains__
    def listing(folder):
        entries = api(repo, f'contents/{quote(folder)}?ref={head}' if folder else f'contents?ref={head}')
        if not isinstance(entries, list):
            raise ValueError(f'{folder or "raiz"} não é uma pasta')
        return {e['name']: e['type'] for e in entries}
    try:
        root = listing('')
        paths = {name for name, kind in root.items() if kind != 'dir'}
        for folder in [f for f in ('.github', 'versions') if root.get(f) == 'dir']:
            names = listing(folder)
            if folder == '.github' and names.get('workflows') == 'dir':
                paths |= {'.github/workflows/' + n for n, k in listing('.github/workflows').items() if k == 'file'}
            elif folder == 'versions':
                paths |= {'versions/' + n for n, k in names.items() if k == 'file'}
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError) as error:
        raise LookupError(f'Árvore truncada e listagem de workflows indisponível: {error}') from None
    def exists(path):
        if path in paths:
            return True
        try:
            return api(repo, f'contents/{quote(path)}?ref={head}').get('type') == 'file'
        except (subprocess.SubprocessError, OSError, ValueError, AttributeError):
            return False
    return paths, exists


def audit_repo(repo, options, pins, now=None, grace=timedelta(minutes=GRACE)):
    """Audita um repositório e devolve o resultado estruturado com falhas, avisos e rascunhos."""
    now = policy.utc(now)
    items, result = [], {'repo': repo}
    default = result['branch'] = api(repo, '')['default_branch']
    meta = api(repo, 'commits/HEAD')
    head = result['sha'] = meta['sha']
    try:
        paths, exists = tree(repo, head)
    except LookupError as error:
        return dict(result, items=[behavior.note('TREE_INCOMPLETE', str(error))])
    def read(file):
        return source(repo, head, file) if exists(file) else ''
    try:
        result['drafts'] = drafts(repo, now)
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError) as error:
        items.append(behavior.note('DRAFTS_QUERY_FAILED', f'Rascunhos não consultados: {error}'))
    if 'delivery.json' not in paths:
        items.append(behavior.note('CONTRACT_MISSING', 'Sem delivery.json', 'delivery.json'))
        try:
            goals.check_goals(read('Makefile'), set())
        except ValueError as error:
            items.append(behavior.note('MAKE_INTERFACE', str(error), 'Makefile'))
        items += behavior.analyze(read, paths, None, '', pins, now, repo, exists)['findings']
        return dict(result, items=items)
    with tempfile.TemporaryDirectory() as folder:
        f = Path(folder)/'delivery.json'
        f.write_text(read('delivery.json'))
        try:
            data = delivery.read_contract(f)
        except Exception as error:
            items.append(behavior.note('CONTRACT_INVALID', f'delivery.json inválido: {error}', 'delivery.json'))
            return dict(result, items=items)
    agents = read('AGENTS.md')
    try:
        goals.check_goals(read('Makefile'), {c['profile'] for c in data['components']})
    except ValueError as error:
        items.append(behavior.note('MAKE_INTERFACE', str(error), 'Makefile'))
    if data['branch'] != default:
        items.append(behavior.note('CONTRACT_BRANCH_MISMATCH',
                                   f"branch {data['branch']} difere da branch padrão {default}", 'delivery.json'))
    analysis = behavior.analyze(read, paths, dict(data, branch=default), agents, pins, now, repo, exists)
    items += analysis['findings']
    result['scenarios'] = analysis['scenarios']
    if 'project-delivery:begin' not in agents:
        items.append(behavior.note('AGENTS_INSTRUCTIONS_MISSING', 'Instruções de entrega ausentes', 'AGENTS.md'))
    if 'package.json' in paths and 'nodeVersion' not in data:
        items.append(behavior.note('NODE_VERSION_MISSING', 'package.json na raiz sem nodeVersion no contrato', 'delivery.json'))
    if 'nodeVersion' in data and 'nodeUpdates' not in data:
        items.append(behavior.note('NODE_UPDATES_IMPLICIT', 'Defina nodeUpdates explicitamente (manual, patch ou minor)', 'delivery.json'))
    web = {o for c in data['components'] if c['profile'] == 'web' for o in c['outputs']}
    for output in sorted(set(options.get('containers', {})) - web):
        items.append(behavior.note('FLEET_OPTION_INVALID', f'containers.{output} não corresponde a uma saída web'))
    current = {}
    for component in data['components']:
        version = current[component['id']] = read('versions/'+component['id']+'.txt').strip()
        try:
            published(repo, component, version, options.get('containers',{}), len(data['components']) == 1)
        except Exception as error:
            items.append(behavior.note('RELEASE_INVALID', f"{component['id']} {version} - {error}",
                                       component=component['id'], version=version))
    try:
        items += installations.audit(repo, options.get('installation'), data, current, now)
    except Exception as error:
        items.append(installations.note('INSTALL_QUERY_FAILED', f'Conferência das instalações interrompida: {error}'))
    committed = datetime.fromisoformat(meta['commit']['committer']['date'].replace('Z', '+00:00'))
    found, result['run'] = ci(repo, head, default, analysis['required'], committed, now, grace)
    items += found
    return dict(result, items=items)


def inspect_repo(repo, config, pin):
    """Compatível com a API anterior: lista os motivos das falhas do repositório."""
    result = audit_repo(repo, config, legacy_pins(pin))
    return [describe(i) for i in result['items'] if CODES[i['code']] == 'failure']


def local_builds():
    rows = command('podman','events','--since','168h','--stream=false','--filter','type=image',
                   '--filter','event=build','--format','json')
    return [{'image':e['Name'], 'time':e['Time']} for e in map(json.loads, rows.splitlines())]


def load_fleet(path):
    """Lê e valida o inventário. Erros de configuração global levantam ValueError."""
    config = json.loads(Path(path).read_text(encoding='utf-8'), object_pairs_hook=delivery.unique_object)
    if not isinstance(config, dict):
        raise ValueError('O inventário da frota deve ser um objeto JSON')
    unknown = sorted(set(config) - FLEET_KEYS)
    if unknown:
        raise ValueError('Chave desconhecida no inventário: ' + ', '.join(unknown))
    pins = policy.from_fleet(config)
    if not isinstance(config.get('projects'), dict) or not config['projects']:
        raise ValueError('projects deve mapear ao menos um repositório')
    if not isinstance(config.get('podman', False), bool):
        raise ValueError('podman deve ser booleano')
    if 'monitorFrom' in config:
        moment = config['monitorFrom']
        if not isinstance(moment, str) or datetime.fromisoformat(moment).tzinfo is None:
            raise ValueError('monitorFrom deve ser ISO 8601 com fuso')
    grace = config.get('ciGraceMinutes', GRACE)
    if isinstance(grace, bool) or not isinstance(grace, int) or not 0 < grace <= 1440:
        raise ValueError('ciGraceMinutes deve ser inteiro entre 1 e 1440')
    return config, pins


def summary(name, options, outcome):
    items = structured(outcome.get('items', []), name)
    failures = [i for i in items if i['severity'] == 'failure']
    warnings = [i for i in items if i['severity'] == 'warning']
    pending = options.get('pending') is True if isinstance(options, dict) else False
    status = 'failure' if failures else 'warning' if warnings else 'ok'
    return {'status': status, 'pending': pending,
            **{k: outcome[k] for k in ('branch', 'sha', 'run', 'drafts', 'scenarios') if outcome.get(k) is not None},
            'failures': failures, 'warnings': warnings}


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('fleet',type=Path)
    args = parser.parse_args(argv)
    now = policy.utc()
    try:
        config, pins = load_fleet(args.fleet)
    except (OSError, ValueError) as error:
        print(json.dumps({'error': finding('CONFIG_INVALID', str(error))}, indent=2, ensure_ascii=False))
        print(f'Configuração da frota inválida: {error}', file=sys.stderr)
        return 2
    grace = timedelta(minutes=config.get('ciGraceMinutes', GRACE))
    report = {'pin': pins.target.sha, 'workflow': pins.summary(now), 'generated': policy.iso(now),
              'projects': {}, 'results': {}, 'builds': []}
    failing = set()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        tasks = {}
        for name, options in config['projects'].items():
            errors = ([] if REPO.fullmatch(name) else ['Nome de repositório inválido']) + option_errors(options)
            if errors:
                tasks[name] = {'items': [behavior.note('FLEET_OPTION_INVALID', e) for e in errors]}
            else:
                tasks[name] = pool.submit(audit_repo, name, options, pins, now, grace)
        for name, task in tasks.items():
            try:
                outcome = task if isinstance(task, dict) else task.result()
            except Exception as error:
                outcome = {'items': [behavior.note('PROJECT_ERROR', str(error))]}
            options = config['projects'][name]
            row = report['results'][name] = summary(name, options, outcome)
            report['projects'][name] = [describe(i) for i in row['failures']]
            invalid = any(i['code'] == 'FLEET_OPTION_INVALID' for i in row['failures'])
            if row['failures'] and (invalid or not row['pending']):
                failing.add(name)
    if config.get('podman'):
        report['builds'] = local_builds()
        report['new_builds'] = [e for e in report['builds']
                                if not config.get('monitorFrom') or datetime.fromisoformat(e['time']) > datetime.fromisoformat(config['monitorFrom'])]
    rows = report['results'].values()
    report['summary'] = {'failures': sum(len(r['failures']) for r in rows),
                         'warnings': sum(len(r['warnings']) for r in rows),
                         'failed': sorted(failing),
                         'pending': sorted(n for n, r in report['results'].items() if r['pending'])}
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return int(bool(failing or report.get('new_builds')))


if __name__ == '__main__':
    sys.exit(main())
