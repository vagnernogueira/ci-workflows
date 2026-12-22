"""Read-only audit. Never checkout or execute files from monitored repositories."""
import argparse
from datetime import datetime
import base64
import concurrent.futures
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import yaml

if __package__:
    from . import delivery, goals, installations
else:
    import delivery, goals, installations, release


def command(*args):
    return subprocess.check_output(args, timeout=90, text=True)


def api(repo, path):
    return json.loads(command('gh', 'api', f'repos/{repo}/{path}'))


def source(repo, sha, path):
    item = api(repo, f'contents/{path}?ref={sha}')
    return base64.b64decode(item['content']).decode()


def interface(data, make, caller, agents, pin):
    findings = []
    profiles = {c['profile'] for c in data['components']}
    try:
        goals.check_goals(make, profiles)
    except ValueError as error:
        findings.append(str(error))
    if not caller:
        return findings + ['Workflow delivery.yml ausente']
    jobs = yaml.safe_load(caller)['jobs']
    used = {}
    prefix = 'vagnernogueira/ci-workflows/.github/workflows/'
    for name, job in jobs.items():
        uses = job.get('uses', '')
        if uses.startswith(prefix):
            workflow, _, ref = uses[len(prefix):].partition('@')
            used[workflow] = ref
            if ref != pin:
                findings.append(f'{name} usa referência divergente {ref}')
        elif not re.search(r'^- delivery-exception ' + re.escape(name) + r' - \S.{10,}$', agents, re.M):
            findings.append(f'{name} sem justificativa em AGENTS.md')
    for required in ['validate.yml', *('release-'+p+'.yml' for p in sorted(profiles))]:
        if required not in used:
            findings.append(required+' ausente')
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


def inspect_repo(repo, config, pin, installed=None):
    head = api(repo, 'commits/HEAD')['sha']
    paths = {item['path'] for item in api(repo, 'git/trees/'+head+'?recursive=1')['tree']}
    def read(file):
        return source(repo, head, file) if file in paths else ''
    if 'delivery.json' not in paths:
        findings = ['Sem delivery.json']
        try:
            goals.check_goals(read('Makefile'), set())
        except ValueError as error:
            findings.append(str(error))
        return findings
    with tempfile.TemporaryDirectory() as folder:
        f = Path(folder)/'delivery.json'
        f.write_text(read('delivery.json'))
        data = delivery.read_contract(f)
    findings = interface(data, read('Makefile'), read('.github/workflows/delivery.yml'), read('AGENTS.md'),pin)
    if 'package.json' in paths and 'nodeVersion' not in data:
        findings.append('package.json na raiz sem nodeVersion no contrato')
    if 'nodeVersion' in data and 'nodeUpdates' not in data:
        findings.append('Defina nodeUpdates explicitamente (manual, patch ou minor)')
    current = {}
    for component in data['components']:
        version = current[component['id']] = read('versions/'+component['id']+'.txt').strip()
        try:
            published(repo, component, version, config.get('containers',{}), len(data['components']) == 1)
        except Exception as error:
            findings.append(f"{component['id']} {version} - {error}")
    items = installations.audit(repo, config.get('installation'), data, current)
    if installed is not None:
        installed.extend(items)
    return findings + [i['reason'] for i in installations.failures(items)]


def local_builds():
    rows = command('podman','events','--since','168h','--stream=false','--filter','type=image',
                   '--filter','event=build','--format','json')
    return [{'image':e['Name'], 'time':e['Time']} for e in map(json.loads, rows.splitlines())]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('fleet',type=Path)
    config = json.loads(parser.parse_args().fleet.read_text())
    pin = api('vagnernogueira/ci-workflows','commits/main')['sha']
    report = {'pin':pin, 'projects':{}, 'installations':{}, 'builds':[]}
    failed = False
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        tasks = {name:pool.submit(inspect_repo,name,options,pin,report['installations'].setdefault(name,[]))
                 for name,options in config['projects'].items()}
        for name, task in tasks.items():
            try:
                issues = task.result()
                if issues and not config['projects'][name].get('pending'):
                    failed = True
            except Exception as error:
                issues = [str(error)]
                failed = True
            report['projects'][name] = issues
    if config.get('podman'):
        report['builds'] = local_builds()
        report['new_builds'] = [e for e in report['builds']
                                if not config.get('monitorFrom') or datetime.fromisoformat(e['time']) > datetime.fromisoformat(config['monitorFrom'])]
        failed |= bool(report['new_builds'])
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return int(failed)


if __name__ == '__main__':
    sys.exit(main())
