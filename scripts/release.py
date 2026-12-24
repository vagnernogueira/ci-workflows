"""Operações sem checkout do consumidor. Apenas biblioteca padrão e CLIs do runner."""
import hashlib
import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

# A retomada vale enquanto os artefatos de build existem: retention-days 2 em workflows/release.yml.
WINDOW = timedelta(days=2)
EVIDENCE = Path('evidence')
PERSISTED = Path('evidence-run')
IDENTITY = ('schema', 'repository', 'run', 'tag', 'sha', 'plan', 'manifest', 'assets', 'images')
BOT = 'github-actions[bot]'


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
        require(folder.is_dir() and not folder.is_symlink(), 'Pasta inválida')
        present = {p.name for p in folder.iterdir()}
        expected_files = set(names) | {'SHA256SUMS'}
        alias = primary[:-4] if primary.endswith('.exe') else None
        restore = (plan['profile'] == 'cli' and alias in links and links[alias] == primary
                   and present == expected_files - {alias})
        require(restore or present == expected_files, 'Conteúdo inesperado')
        sums = folder / 'SHA256SUMS'
        require(sums.is_file() and not sums.is_symlink(), 'Lista inválida')
        lines = sums.read_text().splitlines()
        require(len(lines) == len(names), 'Hash divergente')
        for name in names:
            payload = folder / name
            if restore and name == alias:
                # O principal já passou pela validação e o SHA é conferido nos dois nomes.
                source = files[primary]
                digest = sha256(source)
                require(any(f'{digest} {mark}{alias}' in lines for mark in ' *'),
                        'Hash divergente no alias')
                with source.open('rb') as src, payload.open('xb') as dst:
                    shutil.copyfileobj(src, dst)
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


def latest(plan, releases, drafts=False):
    """Decide se a versão move latest e aliases. Com drafts, rascunhos também contam como mais novos."""
    if plan['action'] != 'release' or not plan['single']:
        return False
    version = tuple(map(int, plan['version'].split('.')))
    for release in releases:
        if release['prerelease'] or (release['draft'] and not drafts):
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


def check_event(plan):
    env = os.environ
    require(env['GITHUB_EVENT_NAME'] == 'push' and env['GITHUB_REF'] == 'refs/tags/' + plan['tag']
            and env['GITHUB_SHA'] == plan['sha'], 'Evento ou SHA divergente')


def releases():
    pages = api('releases?per_page=100', '--paginate', '--slurp')
    return [item for page in pages for item in page]


def assets(endpoint):
    pages = api(endpoint + '/assets?per_page=100', '--paginate', '--slurp')
    return [asset for page in pages for asset in page]


def now():
    return datetime.now(timezone.utc)


def evidence_name(run, attempt):
    return f'evidence-{run}-{attempt}.json'


def marker(run, attempt, raw):
    return (f'<!-- delivery-evidence run={run} attempt={attempt} '
            f'sha256={hashlib.sha256(raw).hexdigest()} -->')


def prepare(plan):
    """Monta os arquivos da release e grava a evidência desta tentativa, sem escrever no GitHub."""
    env = os.environ
    check_event(plan)
    dist = Path('release')
    dist.mkdir()
    manifest = dict(plan, run=f"{env['GITHUB_SERVER_URL']}/{env['GITHUB_REPOSITORY']}/actions/runs/{env['GITHUB_RUN_ID']}")
    images = {}
    if plan['profile'] == 'web':
        images = json.loads(env['IMAGES'])
        check_images(plan, images)
        manifest['images'] = images
    else:
        require(Path('incoming').is_dir(), 'Artefatos de build ausentes ou expirados')
        for name, path in artifacts(plan).items():
            shutil.copyfile(path, dist / name)
    (dist / 'delivery-release.json').write_text(json.dumps(manifest, indent=2) + '\n')
    sums = {path.name: sha256(path) for path in sorted(dist.iterdir())}
    checksum = dist / 'SHA256SUMS'
    checksum.write_text(''.join(f'{digest}  {name}\n' for name, digest in sums.items()))
    sums[checksum.name] = sha256(checksum)
    live_tag(plan)
    record = {'schema': 1, 'repository': env['GITHUB_REPOSITORY'], 'run': env['GITHUB_RUN_ID'],
              'attempt': int(env['GITHUB_RUN_ATTEMPT']), 'created': now().isoformat(timespec='seconds'),
              'tag': plan['tag'], 'sha': plan['sha'], 'plan': plan, 'manifest': manifest,
              'assets': sums, 'images': images, 'latest': latest(plan, releases())}
    EVIDENCE.mkdir()
    path = EVIDENCE / evidence_name(record['run'], record['attempt'])
    path.write_text(json.dumps(record, indent=2) + '\n')


def persisted(run):
    """Lê as evidências desta execução que o Actions devolveu, uma por tentativa."""
    found = {}
    files = [path for path in PERSISTED.rglob('*') if not path.is_dir()] if PERSISTED.is_dir() else []
    for path in files:
        match = re.fullmatch(r'evidence-([0-9]+)-([1-9][0-9]*)\.json', path.name)
        require(match and match[1] == run and path.is_file() and not path.is_symlink(),
                'Evidência inesperada')
        raw = path.read_bytes()
        record = json.loads(raw)
        attempt = int(match[2])
        require(attempt not in found and record['run'] == run and record['attempt'] == attempt,
                'Evidência inconsistente')
        found[attempt] = raw, record
    return found


def original_evidence():
    """Devolve a primeira evidência persistida desta execução, conferida com a tentativa atual."""
    env = os.environ
    run, attempt = env['GITHUB_RUN_ID'], int(env['GITHUB_RUN_ATTEMPT'])
    found = persisted(run)
    local = (EVIDENCE / evidence_name(run, attempt)).read_bytes()
    require(attempt in found and found[attempt][0] == local, 'Evidência da tentativa não persistida')
    first = min(found)
    raw, original = found[first]
    current = found[attempt][1]
    require(original['repository'] == env['GITHUB_REPOSITORY'] and
            all(original.get(key) == current[key] for key in IDENTITY), 'Evidência divergente da original')
    require(now() - datetime.fromisoformat(original['created']) <= WINDOW, 'Prova expirada')
    files = {path.name: sha256(path) for path in Path('release').iterdir()}
    require(files == original['assets'], 'Arquivos divergentes da evidência')
    return first, raw, original


def check_draft(plan, draft, note):
    """Confere que o rascunho foi criado por esta execução a partir da evidência original."""
    require(note in (draft.get('body') or '').splitlines(),
            'Rascunho sem vínculo com a evidência original desta execução')
    require((draft.get('author') or {}).get('login') == BOT, 'Rascunho não criado pelo workflow')
    require(draft['name'] == plan['tag'] and draft['prerelease'] == (plan['action'] == 'prerelease'),
            'Rascunho divergente')
    target = draft.get('target_commitish') or ''
    if re.fullmatch('[0-9a-f]{40}', target):
        require(target == plan['sha'], 'target_commitish divergente')
    else:
        require(target == os.environ['DEFAULT_BRANCH'] and
                api(f"compare/{plan['sha']}...{target}")['status'] in ('ahead', 'identical'),
                'target_commitish sem vínculo verificável')


def confirm(plan, draft, note, original, attempt):
    """Relê assets, tag, rascunho e releases. Devolve a decisão de latest sem regressão."""
    sums = original['assets']
    items = assets('releases/' + str(draft['id']))
    require(len(items) == len(sums) and all(item['state'] == 'uploaded' for item in items),
            'Assets incompletos')
    uploaded = {asset['name']: asset.get('digest') for asset in items}
    require(uploaded == {name: 'sha256:' + digest for name, digest in sums.items()},
            'Assets enviados divergentes')
    live_tag(plan)
    listed = releases()
    same = [item for item in listed if item['tag_name'] == plan['tag']]
    require([item['id'] for item in same] == [draft['id']] and same[0]['draft'],
            'Rascunho alterado durante a publicação')
    check_draft(plan, same[0], note)
    others = [item for item in listed if item['id'] != draft['id']]
    return original['latest'] and latest(plan, others, drafts=attempt > 1)


def publish(plan):
    """Cria o rascunho ou retoma o desta execução, envia só o que falta e promove após conferir."""
    env = os.environ
    check_event(plan)
    run, attempt = env['GITHUB_RUN_ID'], int(env['GITHUB_RUN_ATTEMPT'])
    first, raw, original = original_evidence()
    tag, sums, note = plan['tag'], original['assets'], marker(run, first, raw)
    live_tag(plan)
    same = [item for item in releases() if item['tag_name'] == tag]
    require(len(same) <= 1, 'Mais de uma release para a tag')
    if same:
        draft = same[0]
        require(draft['draft'], 'Release já publicada')
    else:
        draft = api('releases', '--method', 'POST', body={
            'tag_name': tag, 'target_commitish': plan['sha'], 'name': tag, 'body': note,
            'draft': True, 'prerelease': plan['action'] == 'prerelease', 'make_latest': 'false'})
    check_draft(plan, draft, note)
    require(not same or first < attempt, 'Rascunho existente fora de reexecução')
    endpoint = 'releases/' + str(draft['id'])
    present = {asset['name']: asset for asset in assets(endpoint)}
    for name, asset in present.items():
        require(name in sums, 'Arquivo extra no rascunho')
        require(asset['state'] == 'uploaded' and asset.get('digest') == 'sha256:' + sums[name],
                'Asset divergente ou incompleto no rascunho')
    for name in sums:
        if name not in present:
            subprocess.run(['gh', 'api', '--method', 'POST', '-H', 'Content-Type: application/octet-stream',
                            '--input', str(Path('release', name)), '--silent',
                            draft['upload_url'].split('{')[0] + '?name=' + name], check=True)
    move = confirm(plan, draft, note, original, attempt)
    if plan['profile'] == 'web':
        promote(plan, original['images'], move)
        # A promoção não é atômica: nada é publicado se o estado mudou enquanto ela rodava.
        require(confirm(plan, draft, note, original, attempt) or not move,
                'Decisão de latest alterada durante a promoção')
    api(endpoint, '--method', 'PATCH', body={
        'draft': False, 'make_latest': 'true' if move else 'false'})
