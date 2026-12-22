"""Conferência somente leitura das instalações do VPS com as releases publicadas.

Nunca executa binários instalados, não reinicia serviços e não grava arquivos: consulta o GitHub
por GET, baixa metadados para a memória, calcula hashes e lê o estado de systemd, podman e /proc.
"""
import argparse
import base64
from datetime import date, datetime, timezone
import fnmatch
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import zipfile

if __package__:
    from . import delivery
else:
    import delivery

# Códigos estáveis. A severidade de cada código é fixa; warning é informativo.
CODES = {
    'INSTALL_UNREGISTERED': 'warning',
    'INSTALL_INCOMPLETE': 'warning',
    'INSTALL_INVALID': 'failure',
    'INSTALL_QUERY_FAILED': 'failure',
    'INSTALL_RELEASE_INVALID': 'failure',
    'INSTALL_MISSING': 'failure',
    'INSTALL_CONTENT_MISMATCH': 'failure',
    'INSTALL_CONTENT_MISSING': 'failure',
    'INSTALL_CONTENT_EXTRA': 'failure',
    'INSTALL_LAUNCHER_MISMATCH': 'failure',
    'INSTALL_SERVICE_INACTIVE': 'failure',
    'INSTALL_PROCESS_STALE': 'failure',
    'INSTALL_EVIDENCE_UNSTABLE': 'failure',
    'INSTALL_VERSION_OUTDATED': 'failure',
    'INSTALL_VERSION_EXCEPTED': 'warning',
    'INSTALL_EXCEPTION_EXPIRED': 'failure',
    'INSTALL_EXCEPTION_UNUSED': 'warning',
}
TYPES = {
    'binary': {'type', 'path', 'artifact', 'version'},
    'package': {'type', 'path', 'artifact', 'version'},
    'container': {'type', 'artifact', 'version', 'container'},
}
OPTIONAL = {
    'binary': {'component', 'service', 'exception'},
    'package': {'component', 'launcher', 'launcherExec', 'ignore', 'packageOnly', 'exception'},
    'container': {'component', 'exception'},
}
UNIT = re.compile(r'[A-Za-z0-9@._:-]+\.service')
CONTAINER = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}')
ARTIFACT = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]*')
DIGEST = re.compile(r'sha256:[a-f0-9]{64}')
SUMS_LINE = re.compile(r'([a-f0-9]{64}) [ *](\S+)')


def note(code, reason, **context):
    return {'code': code, 'severity': CODES[code], 'reason': reason,
            **{k: v for k, v in context.items() if v is not None}}


def failures(items):
    return [i for i in items if i['severity'] == 'failure']


def digest(payload):
    return 'sha256:' + hashlib.sha256(payload).hexdigest()


def digest_file(path):
    value = hashlib.sha256()
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            value.update(block)
    return 'sha256:' + value.hexdigest()


class Host:
    """Acesso somente leitura ao GitHub e ao host. Os testes substituem estes métodos."""
    proc = Path('/proc')

    def run(self, *args, binary=False):
        return subprocess.check_output(args, timeout=90, text=not binary)

    def api(self, repo, path):
        return json.loads(self.run('gh', 'api', '--method', 'GET', f'repos/{repo}/{path}'))

    def download(self, repo, tag, name):
        return self.run('gh', 'release', 'download', tag, '-R', repo, '-p', name, '-O', '-', binary=True)

    def unit(self, name):
        rows = self.run('systemctl', '--user', 'show', name, '--no-pager',
                        '-p', 'ActiveState', '-p', 'SubState', '-p', 'MainPID')
        return dict(line.split('=', 1) for line in rows.splitlines() if '=' in line)

    def container(self, name):
        """Devolve (digest da imagem, em execução) ou None se o contêiner não existe."""
        try:
            row = self.run('podman', 'inspect', '--type', 'container',
                           '--format', '{{.ImageDigest}} {{.State.Running}}', name)
        except subprocess.CalledProcessError:
            return None
        image, _, running = row.strip().partition(' ')
        return image, running == 'true'

    def path(self, value):
        return Path(os.path.expanduser(value))


def label(target):
    return target.get('path') or target.get('container') or target.get('artifact') or '?'


def validate(installation):
    """Valida o campo installation. Devolve (alvos completos, achados de cadastro)."""
    if installation is None:
        return [], [note('INSTALL_UNREGISTERED', 'Instalações não cadastradas: conferência informativa')]
    if not isinstance(installation, list):
        return [], [note('INSTALL_INVALID', 'installation deve ser uma lista de alvos')]
    ready, items = [], []
    for index, target in enumerate(installation):
        where = f'installation[{index}]'
        if not isinstance(target, dict):
            items.append(note('INSTALL_INVALID', f'{where} deve ser um objeto', target=where))
            continue
        kind = target.get('type')
        if kind not in TYPES:
            code = 'INSTALL_INCOMPLETE' if kind is None else 'INSTALL_INVALID'
            items.append(note(code, f'{where}: type deve ser binary, package ou container', target=where))
            continue
        errors = [f'campo desconhecido {k}' for k in sorted(set(target) - TYPES[kind] - OPTIONAL[kind])]
        errors += field_errors(target)
        name = f'{where} {label(target)}'
        if errors:
            items.append(note('INSTALL_INVALID', f'{name}: ' + '; '.join(errors), target=label(target)))
            continue
        missing = sorted(TYPES[kind] - set(target))
        if missing:
            items.append(note('INSTALL_INCOMPLETE', f'{name}: cadastro incompleto, falta ' + ', '.join(missing)
                              + '; conferência informativa', target=label(target)))
            continue
        ready.append(target)
    return ready, items


def field_errors(target):
    errors = []
    def text(key, pattern=None):
        value = target.get(key)
        if key in target and (not isinstance(value, str) or not value
                              or pattern is not None and not pattern.fullmatch(value)):
            errors.append(f'{key} inválido')
    for key in ('path', 'launcher'):
        text(key)
        value = target.get(key)
        if isinstance(value, str) and value and not (value.startswith('/') or value.startswith('~/')):
            errors.append(f'{key} deve ser absoluto ou começar com ~/')
    text('artifact', ARTIFACT)
    text('version', re.compile(delivery.VERSION))
    text('component', ARTIFACT)
    text('service', UNIT)
    text('container', CONTAINER)
    for key in ('ignore', 'packageOnly'):
        value = target.get(key, [])
        if (not isinstance(value, list) or not all(isinstance(v, str) and v and not v.startswith('/')
                                                   and '..' not in v.split('/') for v in value)):
            errors.append(f'{key} deve listar caminhos relativos')
    if ('launcher' in target) != ('launcherExec' in target):
        errors.append('launcher e launcherExec devem ser informados juntos')
    command = target.get('launcherExec', ['?'])
    if not isinstance(command, list) or not command or not all(isinstance(v, str) and v for v in command):
        errors.append('launcherExec deve listar os argumentos da linha exec')
    if 'exception' in target:
        errors += exception_errors(target['exception'])
    return errors


def exception_errors(value):
    if not isinstance(value, dict) or set(value) != {'covers', 'reason', 'expires'}:
        return ['exception exige somente covers, reason e expires']
    errors = []
    if value['covers'] != 'version':
        errors.append('exception.covers aceita apenas version')
    if not isinstance(value['reason'], str) or not re.fullmatch(r'\S.{10,}', value['reason'].strip()):
        errors.append('exception.reason exige justificativa com mais de dez caracteres')
    try:
        date.fromisoformat(value['expires'])
    except (TypeError, ValueError):
        errors.append('exception.expires deve ser AAAA-MM-DD')
    return errors


class Release:
    """Release da tag esperada, conferida contra manifesto, SHA da tag e SHA256SUMS."""

    def __init__(self, host, repo, tag, version):
        self.host, self.repo, self.tag = host, repo, tag
        self.sha = host.api(repo, 'commits/refs/tags/' + tag)['sha']
        info = host.api(repo, 'releases/tags/' + tag)
        if info.get('draft') or info.get('tag_name') != tag:
            raise ValueError(f'release {tag} ausente ou em rascunho')
        self.assets = {a['name']: a.get('digest') for a in info.get('assets', []) if a.get('state') == 'uploaded'}
        self.manifest = json.loads(self.fetch('delivery-release.json'))
        if (self.manifest.get('tag'), self.manifest.get('version'), self.manifest.get('sha')) != (tag, version, self.sha):
            raise ValueError(f'manifesto de {tag} diverge da tag, versão ou SHA')
        self.sums = {}
        for line in self.fetch('SHA256SUMS').decode().splitlines():
            match = SUMS_LINE.fullmatch(line.strip())
            if not match:
                raise ValueError(f'SHA256SUMS de {tag} malformado')
            self.sums[match[2]] = 'sha256:' + match[1]
        for name, value in self.sums.items():
            if self.assets.get(name) != value:
                raise ValueError(f'SHA256SUMS de {tag} diverge do asset {name}')

    def fetch(self, name):
        expected = self.assets.get(name)
        if not expected or not DIGEST.fullmatch(expected):
            raise ValueError(f'asset {name} ausente ou sem digest em {self.tag}')
        payload = self.host.download(self.repo, self.tag, name)
        if digest(payload) != expected:
            raise ValueError(f'hash inválido em {name} de {self.tag}')
        return payload

    def asset(self, name):
        """Digest do artefato CLI, exigido no manifesto, na release e no SHA256SUMS."""
        if name not in self.manifest.get('outputs', []) or name not in self.sums:
            raise ValueError(f'{name} fora do manifesto ou do SHA256SUMS de {self.tag}')
        return self.sums[name]

    def image(self, name):
        ref = self.manifest.get('images', {}).get(name, '')
        _, _, value = ref.partition('@')
        if not DIGEST.fullmatch(value):
            raise ValueError(f'imagem {name} sem digest no manifesto de {self.tag}')
        return value


def audit(repo, installation, data, current, now=None, host=None):
    """Confere as instalações de um projeto.

    installation: valor do campo por projeto no inventário (None em inventários antigos).
    data: contrato delivery.json da revisão auditada. current: {componente: versão em versions/}.
    Devolve achados {'code', 'severity', 'reason', 'target', ...}.
    """
    host = host or Host()
    today = (now or datetime.now(timezone.utc)).date()
    targets, items = validate(installation)
    components = {c['id']: c for c in (data or {}).get('components', [])}
    releases = {}
    for target in targets:
        name = label(target)
        cid = target.get('component') or (next(iter(components)) if len(components) == 1 else None)
        if cid not in components:
            items.append(note('INSTALL_INVALID', f'{name}: component ausente ou desconhecido no contrato', target=name))
            continue
        items += version_policy(target, name, current.get(cid), today)
        tag = components[cid]['tagPrefix'] + target['version']
        try:
            if tag not in releases:
                releases[tag] = Release(host, repo, tag, target['version'])
            release = releases[tag]
        except (subprocess.SubprocessError, OSError, KeyError, TypeError) as error:
            release = None
            items.append(note('INSTALL_QUERY_FAILED', f'{name}: falha ao consultar {tag}: {error}', target=name))
        except ValueError as error:
            release = None
            items.append(note('INSTALL_RELEASE_INVALID', f'{name}: {error}', target=name))
        check = {'binary': binary, 'package': package, 'container': container}[target['type']]
        try:
            items += check(host, target, name, release)
        except OSError as error:
            items.append(note('INSTALL_QUERY_FAILED', f'{name}: leitura local falhou: {error}', target=name))
    return items


def version_policy(target, name, current, today):
    """Versão atrasada e exceção. A exceção cobre só a versão, nunca integridade ou disponibilidade."""
    items = []
    exception = target.get('exception')
    expires = exception and date.fromisoformat(exception['expires'])
    if expires and expires < today:
        items.append(note('INSTALL_EXCEPTION_EXPIRED', f'{name}: exceção de versão vencida em {expires}',
                          target=name, expires=str(expires)))
    if current is None or current == target['version']:
        if expires and expires >= today:
            items.append(note('INSTALL_EXCEPTION_UNUSED', f'{name}: exceção de versão sem atraso a cobrir',
                              target=name, expires=str(expires)))
        return items
    reason = f"{name}: versão esperada {target['version']} difere da versão atual {current}"
    if expires and expires >= today:
        items.append(note('INSTALL_VERSION_EXCEPTED', f"{reason}; exceção até {expires}: {exception['reason']}",
                          target=name, expected=target['version'], current=current, expires=str(expires)))
    else:
        items.append(note('INSTALL_VERSION_OUTDATED', reason, target=name, expected=target['version'], current=current))
    return items


def binary(host, target, name, release):
    items = []
    path = host.path(target['path'])
    expected = None
    if release:
        try:
            expected = release.asset(target['artifact'])
        except ValueError as error:
            items.append(note('INSTALL_RELEASE_INVALID', f'{name}: {error}', target=name))
    if not path.is_file():
        items.append(note('INSTALL_MISSING', f'{name}: arquivo instalado ausente', target=name))
    elif expected and digest_file(path) != expected:
        items.append(note('INSTALL_CONTENT_MISMATCH',
                          f"{name}: SHA-256 diverge de {target['artifact']} em {release.tag}", target=name))
    if 'service' in target:
        items += service(host, target['service'], path, name, expected)
    return items


def service(host, unit, path, name, expected):
    """Unidade ativa cujo processo principal executa o mesmo arquivo instalado."""
    where = f'{name} ({unit})'
    try:
        state = host.unit(unit)
    except (subprocess.SubprocessError, OSError) as error:
        return [note('INSTALL_QUERY_FAILED', f'{where}: falha ao consultar a unidade: {error}', target=name)]
    pid = state.get('MainPID', '0')
    if state.get('ActiveState') != 'active' or state.get('SubState') != 'running' or pid in ('', '0'):
        return [note('INSTALL_SERVICE_INACTIVE', f"{where}: unidade {state.get('ActiveState', '?')}/"
                     f"{state.get('SubState', '?')} sem processo principal", target=name, unit=unit)]
    items = []
    exe = host.proc / pid / 'exe'
    try:
        link = os.readlink(exe)
        running = os.stat(exe)
        installed = os.stat(path) if path.is_file() else None
        same = installed is not None and (running.st_dev, running.st_ino) == (installed.st_dev, installed.st_ino)
        if link.endswith(' (deleted)') or not same:
            content = digest_file(exe)
            match = 'coincide com' if content == expected else 'diverge de'
            items.append(note('INSTALL_PROCESS_STALE', f'{where}: PID {pid} executa arquivo diferente do instalado '
                              f'({link}); conteúdo em execução {match} o asset esperado', target=name, unit=unit, pid=pid))
    except OSError as error:
        items.append(note('INSTALL_EVIDENCE_UNSTABLE', f'{where}: PID {pid} ilegível durante a leitura: {error}',
                          target=name, unit=unit, pid=pid))
    try:
        after = host.unit(unit).get('MainPID')
    except (subprocess.SubprocessError, OSError) as error:
        after = f'indisponível ({error})'
    if after != pid:
        items.append(note('INSTALL_EVIDENCE_UNSTABLE', f'{where}: PID trocado de {pid} para {after} durante a leitura',
                          target=name, unit=unit, pid=pid))
    return items


def ignored(relative, patterns):
    return any(fnmatch.fnmatch(part, p) for part in relative.split('/') for p in patterns) or any(
        fnmatch.fnmatch(relative, p) for p in patterns)


def package(host, target, name, release):
    """Pacote ZIP extraído em diretório versionado e lançador conferidos separadamente."""
    items = []
    root = host.path(target['path'])
    if 'launcher' in target:
        items += launcher(host, target, root, name)
    if not root.is_dir():
        return items + [note('INSTALL_MISSING', f'{name}: diretório instalado ausente', target=name)]
    if not release:
        return items
    ignore = target.get('ignore', [])
    try:
        payload = release.fetch(target['artifact'])
        if release.asset(target['artifact']) != digest(payload):
            raise ValueError(f"{target['artifact']} diverge do SHA256SUMS")
        archive = zipfile.ZipFile(io.BytesIO(payload))
        members = {i.filename: i for i in archive.infolist() if not i.is_dir()}
        if 'bundle.json' not in members:
            raise ValueError(f"{target['artifact']} sem bundle.json")
        info = json.loads(archive.read(members['bundle.json']))
        if not isinstance(info, dict) or (info.get('tag'), info.get('commit')) != (release.tag, release.sha):
            raise ValueError(f'bundle.json diverge da tag ou do commit de {release.tag}')
    except (zipfile.BadZipFile, json.JSONDecodeError) as error:
        return items + [note('INSTALL_RELEASE_INVALID', f"{name}: {target['artifact']} ilegível: {error}", target=name)]
    except ValueError as error:
        return items + [note('INSTALL_RELEASE_INVALID', f'{name}: {error}', target=name)]
    except (subprocess.SubprocessError, OSError) as error:
        return items + [note('INSTALL_QUERY_FAILED', f"{name}: falha ao baixar {target['artifact']}: {error}",
                             target=name)]
    expected = {n: i for n, i in members.items() if n not in target.get('packageOnly', []) and not ignored(n, ignore)}
    installed = set()
    for folder, dirs, files in os.walk(root):
        base = Path(folder).relative_to(root).as_posix()
        dirs[:] = [d for d in dirs if not ignored(f'{base}/{d}'.removeprefix('./'), ignore)]
        for file in files:
            relative = f'{base}/{file}'.removeprefix('./')
            if not ignored(relative, ignore):
                installed.add(relative)
    missing = sorted(set(expected) - installed)
    extra = sorted(installed - set(expected))
    def differs(member):
        try:
            return digest(archive.read(expected[member])) != digest_file(root / member)
        except OSError:
            return True
    changed = sorted(n for n in set(expected) & installed if differs(n))
    if missing:
        items.append(note('INSTALL_CONTENT_MISSING', f'{name}: ausentes ' + ', '.join(missing), target=name, files=missing))
    if extra:
        items.append(note('INSTALL_CONTENT_EXTRA', f'{name}: extras ' + ', '.join(extra), target=name, files=extra))
    if changed:
        items.append(note('INSTALL_CONTENT_MISMATCH', f'{name}: modificados ' + ', '.join(changed),
                          target=name, files=changed))
    return items


def launcher(host, target, root, name):
    """Lançador sem executar: a única instrução deve ser exec com os argumentos de launcherExec."""
    where = target['launcher']
    try:
        text = host.path(where).read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError) as error:
        return [note('INSTALL_MISSING', f'{where}: lançador ilegível: {error}', target=name)]
    lines = [line.strip() for line in text.splitlines()]
    commands = [line for line in lines if line and not line.startswith('#')]
    expected = [arg.replace('{path}', str(root).rstrip('/')) for arg in target['launcherExec']]
    try:
        actual = shlex.split(commands[0], comments=True) if len(commands) == 1 else None
    except ValueError:
        actual = None
    if not actual or actual[0] != 'exec' or actual[1:] != expected:
        return [note('INSTALL_LAUNCHER_MISMATCH', f'{where}: linha de execução diverge de exec '
                     + shlex.join(expected), target=name)]
    absent = [arg for arg in expected if arg.startswith(str(root).rstrip('/') + '/') and not os.path.exists(arg)]
    if absent:
        return [note('INSTALL_LAUNCHER_MISMATCH', f'{where}: lançador referencia ausentes ' + ', '.join(absent),
                     target=name)]
    return []


def container(host, target, name, release):
    """Digest e execução do contêiner, independentes de testes HTTP."""
    try:
        state = host.container(target['container'])
    except (subprocess.SubprocessError, OSError) as error:
        return [note('INSTALL_QUERY_FAILED', f'{name}: falha ao inspecionar o contêiner: {error}', target=name)]
    if state is None:
        return [note('INSTALL_MISSING', f'{name}: contêiner inexistente', target=name)]
    image, running = state
    items = []
    if release:
        try:
            expected = release.image(target['artifact'])
            if image != expected:
                items.append(note('INSTALL_CONTENT_MISMATCH', f'{name}: imagem {image} diverge de {expected} em '
                                  f'{release.tag}', target=name))
        except ValueError as error:
            items.append(note('INSTALL_RELEASE_INVALID', f'{name}: {error}', target=name))
    if not running:
        items.append(note('INSTALL_SERVICE_INACTIVE', f'{name}: contêiner parado', target=name))
    return items


def contract(host, repo):
    """Contrato e versões da revisão HEAD lidos pelo GitHub, sem checkout."""
    head = host.api(repo, 'commits/HEAD')['sha']
    def read(path):
        item = host.api(repo, f'contents/{path}?ref={head}')
        return base64.b64decode(item['content']).decode()
    data = json.loads(read('delivery.json'), object_pairs_hook=delivery.unique_object)
    return data, {c['id']: read(f"versions/{c['id']}.txt").strip() for c in data['components']}


def main(argv=None):
    parser = argparse.ArgumentParser(description='Confere instalações do inventário sem alterar o host')
    parser.add_argument('fleet', type=Path)
    parser.add_argument('--project', action='append', help='Limita a conferência ao repositório indicado')
    args = parser.parse_args(argv)
    config = json.loads(args.fleet.read_text(encoding='utf-8'), object_pairs_hook=delivery.unique_object)
    host, report, failed = Host(), {}, False
    for repo, options in config['projects'].items():
        if args.project and repo not in args.project:
            continue
        try:
            data, current = contract(host, repo) if options.get('installation') is not None else (None, {})
            items = audit(repo, options.get('installation'), data, current, host=host)
        except Exception as error:
            items = [note('INSTALL_QUERY_FAILED', f'contrato ilegível: {error}')]
        report[repo] = {'status': 'failure' if failures(items) else 'warning' if items else 'ok', 'items': items}
        failed |= bool(failures(items)) and not options.get('pending')
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return int(failed)


if __name__ == '__main__':
    sys.exit(main())
