"""Incorpora código confiável na revisão chamada, sem checkout privado adicional."""
import json
import sys
from pathlib import Path
from textwrap import indent

TEMPLATES = Path('workflows')
DOWNLOAD = """- uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8
  with:
    pattern: @profile-*
    path: incoming"""
BUILD = {
    'cli': '''make package COMPONENT="$COMPONENT" VERSION="$VERSION" OUTPUT="$OUTPUT" DIST="$DIST"
make test-package COMPONENT="$COMPONENT" VERSION="$VERSION" OUTPUT="$OUTPUT" DIST="$DIST"''',
    'web': '''docker build --label "org.opencontainers.image.source=$GITHUB_SERVER_URL/$GITHUB_REPOSITORY" -f "Dockerfile.$OUTPUT" -t local:test .
docker save local:test -o "$DIST/$OUTPUT"''',
}


def insert(source, label, content):
    marker = '# @' + label
    line, = [line for line in source.splitlines() if line.strip() == marker]
    return source.replace(line, indent(content.rstrip(), line.split('#')[0]))


def render():
    schema = json.dumps(json.loads(Path('schemas/delivery.schema.json').read_text()))
    validator = f'SCHEMA = {schema!r}\n' + Path('scripts/delivery.py').read_text()
    yield 'validate', insert((TEMPLATES / 'validate.yml').read_text(), 'validator', validator)
    code = Path('scripts/release.py').read_text()
    web = insert((TEMPLATES / 'web-jobs.yml').read_text(), 'download', DOWNLOAD)
    web = insert(web, 'stage', code.split('def api(')[0] + "stage(json.loads(os.environ['PLAN']))")
    for profile in BUILD:
        is_web = profile == 'web'
        source = (TEMPLATES / 'release.yml').read_text()
        source = insert(source, 'build', BUILD[profile])
        source = insert(source, 'download', '' if is_web else DOWNLOAD)
        source = insert(source, 'images', 'IMAGES: ${{ needs.stage.outputs.images }}' if is_web else '')
        source = insert(source, 'webjobs', web if is_web else '')
        source = insert(source, 'publish', code + "\npublish(json.loads(os.environ['PLAN']))")
        yield 'release-' + profile, source.replace('@profile', profile).replace(
            '@previous', 'stage, test' if is_web else 'build')


if __name__ == '__main__':
    for name, content in render():
        path = Path('.github/workflows') / (name + '.yml')
        content = '# Gerado por make render. Edite workflows/ e scripts/.\n' + content
        if '--check' in sys.argv:
            if path.read_text() != content:
                sys.exit(f'{path} desatualizado. Execute make render')
        else:
            path.write_text(content)
