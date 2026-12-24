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
for file in "${files[@]}"; do
  if [[ "$file" == "$OUTPUT.sha256" ]]; then
    if [[ "$RUNNER_OS" == macOS ]]; then
      (cd "$DIST" && shasum -a 256 "$OUTPUT" > "$file")
    else
      (cd "$DIST" && sha256sum "$OUTPUT" > "$file")
    fi
  fi
  make test-package COMPONENT="$COMPONENT" VERSION="$VERSION" OUTPUT="$file" DIST="$DIST"
done''',
    'web': '''args=()
if [[ -n "${NODE_VERSION:-}" ]]; then
  args+=(--build-arg "NODE_VERSION=$NODE_VERSION")
fi
if [[ -n "$PACKAGES_TOKEN" ]]; then
  args+=(--secret "id=GITHUB_TOKEN,env=PACKAGES_TOKEN")
fi
if [[ "$REQUIRE_ENDPOINTS" == true ]]; then
  test -n "$VITE_API_URL" && test -n "$VITE_WS_URL" || exit 1
  args+=(--build-arg VITE_API_URL --build-arg VITE_WS_URL)
fi
docker build "${args[@]}" --label "org.opencontainers.image.revision=$GITHUB_SHA" --label "org.opencontainers.image.version=$GITHUB_REF_NAME" --label "org.opencontainers.image.source=$GITHUB_SERVER_URL/$GITHUB_REPOSITORY" -f "Dockerfile.$OUTPUT" -t local:test .
docker save local:test -o "$DIST/$OUTPUT"''',
}
# Toda saída e companheiro precisa ser arquivo regular, não vazio e sem link simbólico.
FILES = '''for file in "${files[@]}"; do
  if [[ -L "$DIST/$file" || ! -f "$DIST/$file" || ! -s "$DIST/$file" ]]; then
    echo "::error::Arquivo ausente, vazio, link ou não regular: $file"
    exit 1
  fi
done'''


# A cópia de compatibilidade já foi testada e seu hash permanece em SHA256SUMS.
DEDUPLICATE = '''for file in "${files[@]}"; do
  if [[ "$OUTPUT" == "$file.exe" ]] && cmp -s -- "$OUTPUT" "$file"; then
    rm -- "$file"
  fi
done'''


def insert(source, label, content):
    marker = '# @' + label
    line, = [line for line in source.splitlines() if line.strip() == marker]
    return source.replace(line, indent(content.rstrip(), line.split('#')[0]))


def setup_node(template, source='validate'):
    node = (TEMPLATES / 'setup-node.yml').read_text().replace('@source', source)
    return insert(template, 'node', node)


def render():
    schema = json.dumps(json.loads(Path('schemas/delivery.schema.json').read_text()))
    validator = f'SCHEMA = {schema!r}\n' + Path('scripts/delivery.py').read_text()
    validate = insert((TEMPLATES / 'validate.yml').read_text(), 'validator', validator)
    validate = setup_node(insert(validate, 'goals', Path('scripts/goals.py').read_text()), 'contract')
    review = setup_node((TEMPLATES / 'node-review.yml').read_text(), 'contract')
    review = insert(insert(review, 'build', BUILD['cli']), 'files', FILES)
    yield 'validate', insert(validate, 'review', review)
    code = Path('scripts/release.py').read_text()
    web = insert((TEMPLATES / 'web-jobs.yml').read_text(), 'download', DOWNLOAD)
    web = insert(setup_node(web), 'stage', code.split('def api(')[0] + "stage(json.loads(os.environ['PLAN']))")
    for profile in BUILD:
        is_web = profile == 'web'
        source = setup_node((TEMPLATES / 'release.yml').read_text())
        source = insert(source, 'secrets', """inputs:
  require-endpoints:
    type: boolean
    default: false
secrets:
  packages-token:
    required: false
  frontend-http:
    required: false
  frontend-ws:
    required: false""" if is_web else '')
        source = insert(source, 'buildenv', """PACKAGES_TOKEN: ${{ secrets.packages-token }}
VITE_API_URL: ${{ secrets.frontend-http }}
VITE_WS_URL: ${{ secrets.frontend-ws }}
REQUIRE_ENDPOINTS: ${{ inputs.require-endpoints }}""" if is_web else '')
        source = insert(source, 'packages', 'packages: write' if is_web else '')
        source = insert(source, 'login', """- env:
    GH_TOKEN: ${{ github.token }}
  run: echo "$GH_TOKEN" | docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin""" if is_web else '')
        source = insert(source, 'build', BUILD[profile])
        source = insert(source, 'files', FILES)
        source = insert(source, 'deduplicate', '' if is_web else DEDUPLICATE)
        source = insert(source, 'download', '' if is_web else DOWNLOAD)
        source = insert(source, 'images', 'IMAGES: ${{ needs.stage.outputs.images }}' if is_web else '')
        source = insert(source, 'webjobs', web if is_web else '')
        source = insert(source, 'prepare', code + "\nprepare(json.loads(os.environ['PLAN']))")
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
