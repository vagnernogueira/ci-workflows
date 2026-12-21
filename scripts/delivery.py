"""Contrato v1 e seleção da revisão. O gerador incorpora este módulo na CI."""
import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import jsonschema

NUMBER = r"(?:0|[1-9][0-9]*)"
VERSION = rf"{NUMBER}\.{NUMBER}\.{NUMBER}(?:-rc\.[1-9][0-9]*)?"


def unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Chave JSON repetida")
    return obj


def read_contract(path):
    schema = json.loads(SCHEMA) if 'SCHEMA' in globals() else json.loads(
        (Path(__file__).resolve().parents[1] / 'schemas/delivery.schema.json').read_text())
    data = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=unique_object)
    jsonschema.Draft202012Validator(schema).validate(data)
    for field in ('id', 'tagPrefix'):
        values = [c[field] for c in data['components']]
        if len(set(values)) != len(values):
            raise ValueError(f'{field} repetido')
    for component in data['components']:
        if set(component.get('runners', {})) - set(component['outputs']):
            raise ValueError('Runner sem saída correspondente')
        outputs = component["outputs"]
        links = component.get("companions", {})
        if (not isinstance(links, dict) or any(
                child not in outputs or parent not in outputs or parent in links
                or child in component.get("runners", {}) for child, parent in links.items())):
            raise ValueError("Companheiro sem saída principal independente ou com runner próprio")
        if len({x.lower() for x in outputs}) != len(outputs):
            raise ValueError("Saídas ambíguas")
        if component.get("imageLayout") == "root" and (
                len(outputs) != 1 or sum(c["profile"] == "web" for c in data["components"]) != 1):
            raise ValueError("O caminho raiz exige uma única imagem web")
    return data


def runtime(data):
    return {'nodeVersion': data['nodeVersion']} if 'nodeVersion' in data else {}


def plan(data, tag):
    matches = [c for c in data['components']
               if re.fullmatch(c['tagPrefix'] + VERSION, tag)]
    if len(matches) != 1 or len(tag) > 128:
        raise ValueError('Tag inválida ou sem componente único')
    component = matches[0]
    version = tag[len(component['tagPrefix']):]
    runners = component.get('runners', {})
    matrix = [{'output': name, 'runner': runners.get(name, 'ubuntu-24.04')}
              for name in component['outputs'] if name not in component.get('companions', {})]
    return {**runtime(data), **component, 'matrix': matrix, 'tag': tag, 'version': version,
            'action': 'prerelease' if '-rc.' in version else 'release'}


def git(*args):
    return subprocess.check_output(['git', *args], text=True).strip()


def verify(data, event, ref, sha, default):
    if default != data['branch'] or not re.fullmatch('[0-9a-f]{40}', sha) or git('rev-parse', 'HEAD') != sha:
        raise ValueError('Branch padrão ou SHA divergente')
    if event in ('pull_request', 'workflow_dispatch') or (
            event == 'push' and ref == 'refs/heads/' + default):
        return {**runtime(data), 'action': 'validate', 'sha': sha}
    if event != 'push' or not ref.startswith('refs/tags/'):
        raise ValueError('Evento inesperado')
    result = plan(data, ref[10:])
    if git('rev-parse', ref + '^{commit}') != sha:
        raise ValueError('SHA da tag divergente')
    git('merge-base', '--is-ancestor', sha, 'refs/remotes/origin/' + default)
    path = Path('versions', result['id'] + '.txt')
    if path.resolve() != path.absolute() or path.read_text().strip() != result['version']:
        raise ValueError('Versão divergente')
    return {**result, 'sha': sha, 'single': len(data['components']) == 1}


def node_review(data, previous, always=False):
    if not data.get('nodeVersion') or (not always and
            all(data.get(k) == previous.get(k) for k in ('nodeVersion', 'nodeUpdates'))):
        return {}
    rows = []
    for component in data['components']:
        path = Path('versions', component['id'] + '.txt')
        if path.resolve() != path.absolute():
            raise ValueError('Unsafe version file')
        version = path.read_text().strip()
        group = plan(data, component['tagPrefix'] + version)
        for job in group['matrix']:
            extra = [key for key, primary in component.get('companions', {}).items()
                     if primary == job['output']]
            rows.append(dict(job, component=component['id'], profile=component['profile'],
                             version=version, companions='\n'.join(extra)))
    return {'review': rows}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=['validate', 'plan', 'ci'])
    parser.add_argument('file', type=Path)
    parser.add_argument('tag', nargs='?')
    args = parser.parse_args()
    data = read_contract(args.file)
    if args.command == 'ci':
        env = os.environ
        result = verify(data, env['GITHUB_EVENT_NAME'], env['GITHUB_REF'],
                        env['GITHUB_SHA'], env['DEFAULT_BRANCH'])
        if env['GITHUB_EVENT_NAME'] == 'pull_request' and data.get('nodeVersion'):
            base = env['PR_BASE']
            if not re.fullmatch('[0-9a-f]{40}', base):
                raise ValueError('Invalid PR base')
            previous = json.loads(git('show', base + ':delivery.json')) if git(
                'ls-tree', '--name-only', base, '--', 'delivery.json') else {}
            result.update(node_review(data, previous, env.get('ALL_NODE_PRS') == 'true'))
        with open(env['GITHUB_OUTPUT'], 'a') as out:
            print('plan=' + json.dumps(result, separators=(',', ':')), file=out)
    elif args.command == 'plan' and args.tag:
        print(json.dumps(plan(data, args.tag)))
    elif args.command == 'validate' and args.tag is None:
        print('delivery.json válido')
    else:
        parser.error('Informe uma tag somente para plan')


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, subprocess.CalledProcessError, jsonschema.ValidationError) as error:
        sys.exit(f'Entrega recusada: {error}')
