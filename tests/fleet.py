"""Formas dos seis consumidores e do projeto misto, com nomes neutros, para os testes da auditoria."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LEGACY = '7a4e8f142a06b9796cf9f5180f28ba83dec7abbd'
NEXT = '0123456789abcdef0123456789abcdef01234567'
CALLER = '.github/workflows/delivery.yml'
AGENTS = """<!-- project-delivery:begin sha256=0 -->
- Registre a justificativa de cada job local fora deste bloco com `- delivery-exception nome-do-job - motivo técnico`.
<!-- project-delivery:end -->
"""
HEAD = """name: Delivery
on:
  pull_request:
  push:
    branches: ['main']
    tags: [TAGS]
  workflow_dispatch:

permissions:
  contents: read

jobs:
  validate:
    if: github.ref_type != 'tag' || github.event_name != 'push'
    uses: vagnernogueira/ci-workflows/.github/workflows/validate.yml@SHA
"""
CLI = """  cli:
    if: github.event_name == 'push' && github.ref_type == 'tag' && !github.event.deleted
    permissions:
      contents: write
    uses: vagnernogueira/ci-workflows/.github/workflows/release-cli.yml@SHA
"""
TESTS = """name: Testes
on: workflow_call
permissions:
  contents: read
jobs:
  cli:
    strategy:
      matrix:
        os: [windows-latest, ubuntu-latest]
    runs-on: ${{ matrix.os }}
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
        with:
          persist-credentials: false
      - run: python -B -m unittest discover -s tests -v
  inventory:
    runs-on: windows-latest
    steps:
      - run: python -B -m unittest discover -s tests -p test_cli.py -v
"""
FRONTEND = """    secrets:
      packages-token: ${{ github.event_name == 'pull_request' && github.event.pull_request.head.repo.full_name == github.repository && secrets.GH_PACKAGES_TOKEN || '' }}

  frontend:
    if: ${{ !github.event.deleted }}
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
        with:
          ref: ${{ github.sha }}
          persist-credentials: false
      - run: npm ci
        env:
          GITHUB_TOKEN: ${{ secrets.GH_PACKAGES_TOKEN }}
      - run: make check-frontend

  web:
    needs: frontend
    if: github.event_name == 'push' && github.ref_type == 'tag' && !github.event.deleted
    permissions:
      contents: write
      packages: write
    uses: vagnernogueira/ci-workflows/.github/workflows/release-web.yml@SHA
    with:
      require-endpoints: true
    secrets:
      packages-token: ${{ secrets.GH_PACKAGES_TOKEN }}
      frontend-http: ${{ secrets.FRONTEND_HTTP_URL }}
      frontend-ws: ${{ secrets.FRONTEND_WS_URL }}
"""


def cli_contract(*outputs, **extra):
    return {'schemaVersion': 1, 'nodeVersion': '24.24.0', 'nodeUpdates': 'minor', 'branch': 'main',
            'components': [dict({'id': 'cli', 'profile': 'cli', 'tagPrefix': 'v', 'outputs': list(outputs)}, **extra)]}


def project(caller, data, agents=AGENTS, **files):
    return {'files': {CALLER: caller, **files}, 'data': data, 'agents': agents}


def shapes(sha=LEGACY):
    """Seis consumidores da frota e o exemplo misto, todos conformes na referência sha."""
    head = HEAD.replace('SHA', sha)
    cli = CLI.replace('SHA', sha)
    tests = head.replace('TAGS', "'v*'") + """  compatibility:
    uses: ./.github/workflows/tests.yml
""" + cli.replace('  cli:\n', '  cli:\n    needs: compatibility\n')
    mixed = (ROOT / 'examples/callers/delivery.yml').read_text().replace('SHA_PLACEHOLDER', sha)
    native = cli_contract('tool-linux-x64', 'tool-linux-x64.sha256', 'tool-win-x64.exe',
                          'tool-darwin-arm64', companions={'tool-linux-x64.sha256': 'tool-linux-x64'},
                          runners={'tool-win-x64.exe': 'windows-2025', 'tool-darwin-arm64': 'macos-15'})
    return {
        'owner/cli-tests': project(
            tests, {'schemaVersion': 1, 'branch': 'main', 'components': [
                {'id': 'cli', 'profile': 'cli', 'tagPrefix': 'v', 'outputs': ['tool.zip']}]},
            AGENTS + '\n- delivery-exception compatibility - Testa o inventário no Windows entre versões de Python.\n',
            **{'.github/workflows/tests.yml': TESTS}),
        'owner/cli-companion': project(head.replace('TAGS', "'v*'") + cli, cli_contract(
            'tool-linux-x64', 'tool-linux-x64.sha256', companions={'tool-linux-x64.sha256': 'tool-linux-x64'})),
        'owner/web-endpoints': project(
            head.replace('TAGS', "'v*'") + FRONTEND.replace('SHA', sha),
            {'schemaVersion': 1, 'nodeVersion': '24.24.0', 'nodeUpdates': 'minor', 'branch': 'main',
             'components': [{'id': 'site', 'profile': 'web', 'tagPrefix': 'v', 'outputs': ['site'],
                             'imageLayout': 'root'}]},
            AGENTS + '\n- delivery-exception frontend - O pacote privado exige autenticação para testar o frontend.\n'),
        'owner/cli-native': project(head.replace('TAGS', "'**'") + cli, native),
        'owner/cli-native-alt': project(head.replace('TAGS', "'**'") + cli, native),
        'owner/cli-all-node-prs': project(
            head.replace('TAGS', "'**'") + '    with:\n      all-node-prs: true\n' + cli, native),
        'owner/mixed': project(mixed, json.loads((ROOT / 'examples/mixed/delivery.json').read_text())),
    }


SIX = ['owner/cli-tests', 'owner/cli-companion', 'owner/web-endpoints', 'owner/cli-native',
       'owner/cli-native-alt', 'owner/cli-all-node-prs']


def jobs(name, conclusion='success'):
    """Jobs da última tentativa no push da branch padrão para cada forma."""
    rows = [('validate / contract', conclusion), ('validate / check', conclusion),
            ('validate / node-review', 'skipped')]
    if name == 'owner/cli-tests':
        rows += [('compatibility / cli (windows-latest)', 'success'), ('compatibility / cli (ubuntu-latest)', 'success'),
                 ('compatibility / inventory', 'success'), ('cli', 'skipped')]
    elif name == 'owner/web-endpoints':
        rows += [('frontend', 'success'), ('web', 'skipped')]
    elif name == 'owner/mixed':
        rows += [('cli', 'skipped'), ('web', 'skipped')]
    else:
        rows.append(('cli', 'skipped'))
    return [{'name': n, 'status': 'completed', 'conclusion': c, 'html_url': f'https://github.com/x/job/{i}'}
            for i, (n, c) in enumerate(rows)]
