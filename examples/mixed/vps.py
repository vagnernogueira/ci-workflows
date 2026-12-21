"""Exemplo para o operador do VPS. A CI nunca invoca este arquivo."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile


def images(directory, repo, version):
    manifest = directory / 'delivery-release.json'
    digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
    if (directory / 'SHA256SUMS').read_text() != f'{digest}  delivery-release.json\n':
        raise ValueError('Checksum do manifesto divergente')
    data = json.loads(manifest.read_text())
    if (data['tag'] != 'v' + version or data['version'] != version or data['id'] != 'site'
            or data['profile'] != 'web' or set(data['images']) != {'backend', 'frontend'}
            or not re.fullmatch('[0-9a-f]{40}', data['sha'])):
        raise ValueError('Manifesto incompatível')
    for role, ref in data['images'].items():
        expected = f'ghcr.io/{repo.lower()}/site/{role}@sha256:'
        if not re.fullmatch(re.escape(expected) + '[0-9a-f]{64}', ref):
            raise ValueError('Referência de imagem inválida')
    return {role.upper(): ref for role, ref in data['images'].items()}


def run(repo, version):
    if not re.fullmatch(r'(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}(?:-rc\.[1-9][0-9]*)?', version):
        raise ValueError('Versão inválida')
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(['gh', 'release', 'download', 'v' + version, '--repo', repo,
                        '--dir', tmp, '-p', 'delivery-release.json', '-p', 'SHA256SUMS'], check=True)
        env = {**os.environ, **images(Path(tmp), repo, version)}
    for args in (['pull'], ['up', '-d', '--no-build', '--pull', 'never', '--wait']):
        subprocess.run(['docker', 'compose', '-f', 'compose.yaml', *args], env=env, check=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('repo')
    parser.add_argument('version')
    args = parser.parse_args()
    run(args.repo, args.version)
