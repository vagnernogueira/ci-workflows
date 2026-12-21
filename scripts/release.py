"""Operações sem checkout do consumidor. Apenas biblioteca padrão e CLIs do runner."""
import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def artifacts(plan):
    root = Path('incoming')
    links = plan.get('companions', {})
    groups = {name: [name] for name in plan['outputs'] if name not in links}
    for child, parent in links.items():
        groups[parent].append(child)
    expected = {plan['profile'] + '-' + name for name in groups}
    if len(expected) > 1:
        require({p.name for p in root.iterdir()} == expected, 'Matriz incompleta ou inesperada')
    files = {}
    for primary, names in groups.items():
        folder = root if len(expected) == 1 else root / (plan['profile'] + '-' + primary)
        require(not folder.is_symlink() and
                {p.name for p in folder.iterdir()} == set(names) | {'SHA256SUMS'},
                'Conteúdo inesperado')
        sums = folder / 'SHA256SUMS'
        require(sums.is_file() and not sums.is_symlink(), 'Lista inválida')
        lines = sums.read_text().splitlines()
        require(len(lines) == len(names), 'Hash divergente')
        for name in names:
            payload = folder / name
            require(payload.is_file() and not payload.is_symlink() and payload.stat().st_size,
                    'Arquivo inválido')
            digest = sha256(payload)
            require(any(f'{digest} {mark}{name}' in lines for mark in ' *'), 'Hash divergente')
            files[name] = payload
    for name, parent in links.items():
        if name == parent + '.sha256':
            require(files[name].read_text().strip() in
                    (sha256(files[parent]) + mark + parent for mark in ('  ', ' *')),
                    'Hash individual divergente')
    return files


def image_repo(plan, name):
    if plan.get("imageLayout") == "root":
        return "ghcr.io/" + os.environ["GITHUB_REPOSITORY"].lower()
    return f"ghcr.io/{os.environ['GITHUB_REPOSITORY'].lower()}/{plan['id']}/{name}"


def check_images(plan, images):
    require(set(images) == set(plan['outputs']), 'Conjunto de imagens incorreto')
    for name, ref in images.items():
        repo = image_repo(plan, name)
        require(re.fullmatch(re.escape(repo) + r'@sha256:[0-9a-f]{64}', ref), 'Digest inválido')


def stage(plan):
    files = artifacts(plan)
    images = {}
    for name, path in files.items():
        repo = image_repo(plan, name)
        candidate = 'run-' + os.environ['GITHUB_RUN_ID'] + '-' + os.environ['GITHUB_RUN_ATTEMPT']
        subprocess.run(['skopeo', 'copy', '--digestfile', 'digest',
                        f'docker-archive:{path}', f'docker://{repo}:{candidate}'], check=True)
        images[name] = repo + '@' + Path('digest').read_text().strip()
    check_images(plan, images)
    with open(os.environ['GITHUB_OUTPUT'], 'a') as out:
        print('images=' + json.dumps(images, separators=(',', ':')), file=out)


def api(endpoint, *args, body=None):
    cmd = ['gh', 'api', 'repos/' + os.environ['GITHUB_REPOSITORY'] + '/' + endpoint, *args]
    if body is not None:
        cmd.extend(['--input', '-'])
    return json.loads(subprocess.check_output(cmd, text=True,
                      input=json.dumps(body) if body is not None else None))


def live_tag(plan):
    commit = api('commits/refs/tags/' + plan['tag'])
    require(commit['sha'] == plan['sha'], 'Tag alterada')


def latest(plan, releases):
    if plan['action'] != 'release' or not plan['single']:
        return False
    version = tuple(map(int, plan['version'].split('.')))
    for release in releases:
        if release['draft'] or release['prerelease']:
            continue
        match = re.fullmatch(re.escape(plan['tagPrefix']) + r'([0-9]+\.[0-9]+\.[0-9]+)',
                             release['tag_name'])
        if match and tuple(map(int, match[1].split('.'))) >= version:
            return False
    return True


def inspect_digest(ref):
    result = subprocess.run(['docker', 'buildx', 'imagetools', 'inspect', ref],
                            capture_output=True, text=True)
    if result.returncode:
        require(re.search('not found|manifest unknown', result.stderr, re.I), 'Falha ao consultar GHCR')
        return None
    match = re.search(r'^Digest:\s+(sha256:[a-f0-9]{64})$', result.stdout, re.M)
    require(match, 'Digest ausente')
    return match[1]


def promote(plan, images, move_latest):
    check_images(plan, images)
    aliases = [plan['tag']]
    if move_latest:
        aliases += [plan['tag'].rsplit('.', 1)[0], plan['tag'].split('.')[0], 'latest']
    for ref in images.values():
        repo, digest = ref.split('@')
        require(inspect_digest(repo + ':' + aliases[0]) in (None, digest), 'Tag GHCR divergente')
    for alias in aliases:
        for ref in images.values():
            repo, digest = ref.split('@')
            target = repo + ':' + alias
            subprocess.run(['docker', 'buildx', 'imagetools', 'create', '--prefer-index=false',
                            '-t', target, ref], check=True)
            require(inspect_digest(target) == digest, 'Promoção divergente')


def publish(plan):
    env = os.environ
    require(env['GITHUB_EVENT_NAME'] == 'push' and env['GITHUB_REF'] == 'refs/tags/' + plan['tag']
            and env['GITHUB_SHA'] == plan['sha'], 'Evento ou SHA divergente')
    dist = Path('release')
    dist.mkdir()
    manifest = dict(plan, run=f"{env['GITHUB_SERVER_URL']}/{env['GITHUB_REPOSITORY']}/actions/runs/{env['GITHUB_RUN_ID']}")
    if plan['profile'] == 'web':
        images = json.loads(env['IMAGES'])
        check_images(plan, images)
        manifest['images'] = images
    else:
        for name, path in artifacts(plan).items():
            shutil.copyfile(path, dist / name)
    (dist / 'delivery-release.json').write_text(json.dumps(manifest, indent=2) + '\n')
    sums = {path.name: sha256(path) for path in sorted(dist.iterdir())}
    checksum = dist / 'SHA256SUMS'
    checksum.write_text(''.join(f'{digest}  {name}\n' for name, digest in sums.items()))
    sums[checksum.name] = sha256(checksum)

    live_tag(plan)
    pages = api('releases?per_page=100', '--paginate', '--slurp')
    releases = [item for page in pages for item in page]
    tag = plan['tag']
    require(all(item['tag_name'] != tag for item in releases), 'Release ou rascunho já existe')
    draft = api('releases', '--method', 'POST', body={
        'tag_name': tag, 'target_commitish': plan['sha'], 'name': tag,
        'draft': True, 'prerelease': plan['action'] == 'prerelease', 'make_latest': 'false'})
    endpoint = 'releases/' + str(draft['id'])
    for name in sums:
        subprocess.run(['gh', 'api', '--method', 'POST', '-H', 'Content-Type: application/octet-stream',
                        '--input', str(dist / name), '--silent',
                        draft['upload_url'].split('{')[0] + '?name=' + name], check=True)
    assets = api(endpoint + '/assets?per_page=100', '--paginate', '--slurp')
    items = [asset for page in assets for asset in page]
    require(len(items) == len(sums) and all(item['state'] == 'uploaded' for item in items),
            'Assets incompletos')
    uploaded = {asset['name']: asset['digest'] for asset in items}
    require(uploaded == {name: 'sha256:' + digest for name, digest in sums.items()},
            'Assets enviados divergentes')
    live_tag(plan)
    if plan['profile'] == 'web':
        promote(plan, images, latest(plan, releases))
        live_tag(plan)
    api(endpoint, '--method', 'PATCH', body={
        'draft': False, 'make_latest': 'true' if latest(plan, releases) else 'false'})
