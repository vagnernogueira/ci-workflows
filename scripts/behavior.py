"""Leitura estática dos workflows do consumidor e simulação dos eventos do contrato.

Nada do consumidor é executado. O YAML usa um carregador seguro com booleanos YAML 1.2, preserva
`on` como texto e recusa chaves repetidas. As condições passam por um subconjunto fechado da
linguagem de expressões do GitHub Actions; o que fica fora dele é marcado para revisão.
"""
from dataclasses import dataclass, field
import math
import re

import yaml

if __package__:
    from . import delivery, policy
else:
    import delivery
    import policy

PREFIX = 'vagnernogueira/ci-workflows/.github/workflows/'
WORKFLOWS = '.github/workflows/'
CALLER = WORKFLOWS + 'delivery.yml'
EVENTS = ('pull_request', 'push', 'workflow_dispatch')
SAMPLES = ('1.2.3', '10.20.30', '1.2.3-rc.1', '0.10.0-rc.12')
PR_TYPES = {'opened', 'synchronize', 'reopened'}
STATUS = {'success', 'always', 'failure', 'cancelled'}
SCOPES = ('actions', 'attestations', 'checks', 'contents', 'deployments', 'discussions', 'id-token',
          'issues', 'models', 'packages', 'pages', 'pull-requests', 'repository-projects',
          'security-events', 'statuses')
LEVEL = {'none': 0, 'read': 1, 'write': 2}
# Jobs de validate.yml obrigatórios fora de PR. node-review só roda em PR e fica fora da lista.
VALIDATE_JOBS = ('contract', 'check')
CALLS = {
    'validate.yml': {'inputs': {'all-node-prs', 'allow-node-removal'}, 'secrets': {'packages-token'},
                     'need': {'contents': 'read'}},
    'release-cli.yml': {'inputs': set(), 'secrets': set(), 'need': {'contents': 'write'}},
    'release-web.yml': {'inputs': {'require-endpoints'},
                        'secrets': {'packages-token', 'frontend-http', 'frontend-ws'},
                        'need': {'contents': 'write', 'packages': 'write'}},
}
PUBLISH_ACTIONS = re.compile(
    r'(?:softprops/action-gh-release|ncipollo/release-action|actions/create-release|'
    r'actions/upload-release-asset|svenstaro/upload-release-action|goreleaser/goreleaser-action|'
    r'docker/build-push-action|redhat-actions/push-to-registry|pypa/gh-action-pypi-publish|'
    r'js-devtools/npm-publish|peter-evans/create-pull-request|stefanzweifel/git-auto-commit-action|'
    r'endbug/add-and-commit|ad-m/github-push-action|actions/deploy-pages|peaceiris/actions-gh-pages|'
    r'cloudflare/wrangler-action|appleboy/(?:ssh|scp)-action)(?:@|$)', re.I)
PUBLISH_RUN = re.compile(
    r'\b(?:gh\s+(?:release\s+(?:create|upload|edit|delete)|pr\s+(?:create|merge)|workflow\s+run|'
    r'secret\s+set|api\b[^\n]*(?:\s(?:-X|--method)\s*["\']?(?:POST|PUT|PATCH|DELETE)|'
    r'\s(?:-f|-F|--field|--raw-field|--input)\s))|git\s+push|(?:npm|pnpm|yarn|bun)\s+publish|'
    r'(?:docker|podman|buildah)\s+push|docker\s+buildx\s+build\b[^\n]*--push|skopeo\s+copy|'
    r'twine\s+upload|cargo\s+publish|gem\s+push|'
    r'curl\b[^\n]*(?:-X|--request)\s*["\']?(?:POST|PUT|PATCH|DELETE)|scp\s|rsync\s)', re.I)


class WorkflowError(ValueError):
    """Arquivo de workflow ilegível."""


class Unknown(Exception):
    """Construção fora do subconjunto interpretado."""


class Undetermined(Unknown):
    """Depende de um job cujo estado já é indeterminado."""


def note(code, reason, file=None, job=None, **extra):
    return {'code': code, 'reason': reason, 'file': file, 'job': job,
            **{k: v for k, v in extra.items() if v is not None}}


# YAML -----------------------------------------------------------------------------------------

class Loader(yaml.SafeLoader):
    """Carregador seguro: booleanos YAML 1.2, sem mesclagem e sem chaves repetidas."""

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            if key_node.tag == 'tag:yaml.org,2002:merge':
                raise yaml.constructor.ConstructorError(None, None, 'mesclagem << não suportada',
                                                        key_node.start_mark)
            key = self.construct_object(key_node, deep=True)
            try:
                repeated = key in seen
            except TypeError:
                raise yaml.constructor.ConstructorError(None, None, 'chave inválida',
                                                        key_node.start_mark) from None
            if repeated:
                raise yaml.constructor.ConstructorError(None, None, f'chave repetida {key!r}',
                                                        key_node.start_mark)
            seen.add(key)
        return super().construct_mapping(node, deep)


Loader.yaml_implicit_resolvers = {
    first: [(tag, rx) for tag, rx in rules if tag != 'tag:yaml.org,2002:bool']
    for first, rules in yaml.SafeLoader.yaml_implicit_resolvers.items()}
Loader.add_implicit_resolver('tag:yaml.org,2002:bool',
                             re.compile(r'^(?:true|True|TRUE|false|False|FALSE)$'), list('tTfF'))


def load(text):
    try:
        data = yaml.load(text, Loader=Loader)  # noqa: S506 - Loader deriva de SafeLoader
    except yaml.YAMLError as error:
        raise WorkflowError('YAML inválido: ' + ' '.join(str(error).split())) from None
    if not isinstance(data, dict) or not isinstance(data.get('jobs'), dict):
        raise WorkflowError('Workflow sem jobs')
    return data


def triggers(doc):
    if 'on' not in doc:
        return {}
    raw = doc['on']
    if isinstance(raw, str):
        return {raw: None}
    if isinstance(raw, list) and all(isinstance(e, str) for e in raw):
        return dict.fromkeys(raw)
    if isinstance(raw, dict) and all(isinstance(e, str) for e in raw):
        return raw
    raise Unknown('on em formato desconhecido')


# Expressões ----------------------------------------------------------------------------------

@dataclass(frozen=True)
class Secret:
    name: str


TOKEN = re.compile(r"""\s*(?:(?P<num>\d+(?:\.\d+)?)|(?P<str>'(?:[^']|'')*')|
    (?P<op>==|!=|<=|>=|&&|\|\||[!<>(),\[\].])|(?P<id>[A-Za-z_][A-Za-z0-9_-]*))""", re.X)


def tokenize(text):
    tokens, pos, text = [], 0, text.rstrip()
    while pos < len(text):
        match = TOKEN.match(text, pos)
        if not match or match.end() == pos:
            raise Unknown('sintaxe fora do subconjunto: ' + text[pos:pos + 20])
        tokens.append((match.lastgroup, match[match.lastgroup]))
        pos = match.end()
    return tokens


class Parser:
    def __init__(self, text):
        self.tokens, self.i = tokenize(text), 0

    def peek(self):
        return self.tokens[self.i] if self.i < len(self.tokens) else (None, None)

    def take(self, value=None):
        token = self.peek()
        if token[0] is None or (value is not None and token[1] != value):
            raise Unknown('expressão incompleta')
        self.i += 1
        return token

    def parse(self):
        node = self.either()
        if self.i != len(self.tokens):
            raise Unknown('expressão com sobra')
        return node

    def either(self):
        node = self.both()
        while self.peek() == ('op', '||'):
            self.take()
            node = ('or', node, self.both())
        return node

    def both(self):
        node = self.compare()
        while self.peek() == ('op', '&&'):
            self.take()
            node = ('and', node, self.compare())
        return node

    def compare(self):
        node = self.unary()
        if self.peek()[0] == 'op' and self.peek()[1] in ('==', '!=', '<', '<=', '>', '>='):
            node = ('cmp', self.take()[1], node, self.unary())
        return node

    def unary(self):
        if self.peek() == ('op', '!'):
            self.take()
            return ('not', self.unary())
        return self.primary()

    def primary(self):
        kind, value = self.take()
        if kind == 'num':
            return ('lit', float(value) if '.' in value else int(value))
        if kind == 'str':
            return ('lit', value[1:-1].replace("''", "'"))
        if (kind, value) == ('op', '('):
            node = self.either()
            self.take(')')
            return node
        if kind != 'id':
            raise Unknown('expressão inesperada')
        if value.lower() in ('true', 'false', 'null'):
            return ('lit', {'true': True, 'false': False}.get(value.lower()))
        if self.peek() == ('op', '('):
            self.take()
            args = []
            while self.peek() != ('op', ')'):
                args.append(self.either())
                if self.peek() != ('op', ')'):
                    self.take(',')
            self.take(')')
            return ('call', value.lower(), args)
        parts = [value.lower()]
        while self.peek() in (('op', '.'), ('op', '[')):
            if self.take()[1] == '.':
                kind, name = self.take()
                if kind != 'id':
                    raise Unknown('propriedade desconhecida')
                parts.append(name.lower())
            else:
                kind, name = self.take()
                if kind != 'str':
                    raise Unknown('índice dinâmico')
                parts.append(name[1:-1].lower())
                self.take(']')
        return ('ref', tuple(parts))


def truthy(value):
    if isinstance(value, Secret):
        return True
    if isinstance(value, float) and math.isnan(value):
        return False
    return value not in (None, False, 0, '')


def number(value):
    if value is None:
        return 0.0
    if isinstance(value, (bool, int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip() or 0)
        except ValueError:
            return math.nan
    raise Unknown('comparação com valor indeterminado')


def text(value):
    if isinstance(value, Secret):
        raise Unknown('operação com secret')
    if value is None:
        return ''
    if isinstance(value, bool):
        return str(value).lower()
    return str(value)


def equal(left, right):
    if isinstance(left, Secret) or isinstance(right, Secret):
        raise Unknown('comparação com secret')
    if isinstance(left, str) and isinstance(right, str):
        return left.casefold() == right.casefold()
    return number(left) == number(right)


class Context:
    """Valores conhecidos do cenário e estados dos needs (True, False ou None indeterminado)."""

    def __init__(self, values, nulls=(), needs=None):
        self.values, self.nulls, self.needs = values, nulls, needs or {}

    def success(self):
        states = list(self.needs.values())
        if False in states:
            return False
        return None if None in states else True

    def ref(self, parts):
        if parts[0] == 'secrets' and len(parts) == 2:
            return Secret(parts[1])
        if parts[0] == 'needs' and len(parts) == 3 and parts[2] == 'result' and parts[1] in self.needs:
            state = self.needs[parts[1]]
            if state is None:
                raise Undetermined('needs indeterminado')
            return 'success' if state else 'skipped'
        path = '.'.join(parts)
        if path in self.values:
            return self.values[path]
        if any(path == n or path.startswith(n + '.') for n in self.nulls):
            return None
        raise Unknown('contexto não interpretado: ' + path)


def evaluate(node, ctx):
    kind = node[0]
    if kind == 'lit':
        return node[1]
    if kind == 'ref':
        return ctx.ref(node[1])
    if kind == 'not':
        return not truthy(evaluate(node[1], ctx))
    if kind in ('and', 'or'):
        left = evaluate(node[1], ctx)
        if truthy(left) == (kind == 'or'):
            return left
        return evaluate(node[2], ctx)
    if kind == 'cmp':
        op, left, right = node[1], evaluate(node[2], ctx), evaluate(node[3], ctx)
        if op in ('==', '!='):
            return equal(left, right) == (op == '==')
        if isinstance(left, str) and isinstance(right, str):
            left, right = left.casefold(), right.casefold()
        else:
            left, right = number(left), number(right)
        return {'<': left < right, '<=': left <= right, '>': left > right, '>=': left >= right}[op]
    name, args = node[1], node[2]
    if name in STATUS:
        if args:
            raise Unknown('função de status com argumentos')
        if name == 'always':
            return True
        if name in ('failure', 'cancelled'):
            return False
        state = ctx.success()
        if state is None:
            raise Undetermined('needs indeterminado')
        return state
    values = [evaluate(arg, ctx) for arg in args]
    if name == 'contains' and len(values) == 2:
        if isinstance(values[0], list):
            return any(equal(item, values[1]) for item in values[0])
        return text(values[1]).casefold() in text(values[0]).casefold()
    if name in ('startswith', 'endswith') and len(values) == 2:
        subject, part = text(values[0]).casefold(), text(values[1]).casefold()
        return subject.startswith(part) if name == 'startswith' else subject.endswith(part)
    raise Unknown('função não interpretada: ' + name)


def has_status(node):
    if node[0] == 'call':
        return node[1] in STATUS or any(has_status(arg) for arg in node[2])
    if node[0] == 'not':
        return has_status(node[1])
    if node[0] in ('and', 'or'):
        return has_status(node[1]) or has_status(node[2])
    return node[0] == 'cmp' and (has_status(node[2]) or has_status(node[3]))


def condition(raw):
    """Converte um if em árvore. Ausente equivale a success()."""
    if raw is None:
        return ('call', 'success', [])
    if isinstance(raw, (bool, int, float)):
        return ('lit', raw)
    if not isinstance(raw, str):
        raise Unknown('if em formato desconhecido')
    expression = raw.strip()
    match = re.fullmatch(r'\$\{\{(.*)\}\}', expression, re.S)
    if match and '${{' not in match[1] and '}}' not in match[1]:
        expression = match[1]
    elif '${{' in expression:
        raise Unknown('if mistura texto e ${{ }}')
    return Parser(expression).parse()


def decide(raw, ctx):
    """Avalia um if de job. Devolve True, False ou None quando indeterminado."""
    node = condition(raw)
    try:
        value = truthy(evaluate(node, ctx))
        problem = None
    except Unknown as error:
        value, problem = None, error
    if not has_status(node):
        state = ctx.success()
        if value is False or state is False:
            return False
        if state is None:
            return None
    if value is None and not isinstance(problem, Undetermined):
        raise problem
    return value


def resolve(raw, ctx):
    """Avalia um valor de with ou secrets. Devolve Secret se o resultado incluir um secret."""
    if not isinstance(raw, str) or '${{' not in raw:
        return raw
    parts = re.split(r'\$\{\{(.*?)\}\}', raw, flags=re.S)
    if len(parts) == 3 and not parts[0].strip() and not parts[2].strip():
        return evaluate(Parser(parts[1]).parse(), ctx)
    pieces = []
    for i, part in enumerate(parts):
        if i % 2:
            value = evaluate(Parser(part).parse(), ctx)
            if isinstance(value, Secret):
                return value
            pieces.append(text(value))
        else:
            pieces.append(part)
    return ''.join(pieces)


# Filtros --------------------------------------------------------------------------------------

def glob(pattern):
    out, i = [], 0
    while i < len(pattern):
        char = pattern[i]
        if pattern.startswith('**', i):
            out.append('.*')
            i += 2
            continue
        if char == '*':
            out.append('[^/]*')
        elif char in '?+':
            if not out:
                raise Unknown('filtro inválido: ' + pattern)
            out[-1] = '(?:' + out[-1] + ')' + char
        elif char == '[':
            end = pattern.find(']', i + 1)
            body = pattern[i + 1:end]
            if end < 0 or not re.fullmatch(r'(?:[A-Za-z0-9._]|[A-Za-z0-9]-[A-Za-z0-9])+', body):
                raise Unknown('filtro inválido: ' + pattern)
            out.append('[' + body + ']')
            i = end + 1
            continue
        elif char == '\\':
            if i + 1 == len(pattern):
                raise Unknown('filtro inválido: ' + pattern)
            out.append(re.escape(pattern[i + 1]))
            i += 2
            continue
        else:
            out.append(re.escape(char))
        i += 1
    return re.compile(''.join(out))


def matches(patterns, name):
    if isinstance(patterns, str):
        patterns = [patterns]
    if not isinstance(patterns, list) or not patterns or not all(isinstance(p, str) for p in patterns):
        raise Unknown('lista de filtros inválida')
    result = False
    for item in patterns:
        if item.startswith('!'):
            result = result and not glob(item[1:]).fullmatch(name)
        elif glob(item).fullmatch(name):
            result = True
    return result


@dataclass
class Scenario:
    name: str
    event: str
    ref: str
    deleted: bool = False
    fork: bool = False
    component: dict | None = None
    values: dict = field(default_factory=dict)
    nulls: tuple = ()

    def setup(self, repo, branch):
        v = {'github.event_name': self.event, 'github.ref': self.ref, 'github.repository': repo,
             'github.repository_owner': repo.split('/')[0],
             'github.event.repository.full_name': repo,
             'github.event.repository.default_branch': branch, 'github.base_ref': '', 'github.head_ref': ''}
        if self.ref.startswith('refs/tags/'):
            v.update({'github.ref_type': 'tag', 'github.ref_name': self.ref[10:]})
        elif self.ref.startswith('refs/heads/'):
            v.update({'github.ref_type': 'branch', 'github.ref_name': self.ref[11:]})
        else:
            v.update({'github.ref_type': 'branch', 'github.ref_name': self.ref[10:]})
        nulls = []
        if self.event == 'pull_request':
            head = ('fork-owner/' + repo.split('/')[1]) if self.fork else repo
            v.update({'github.base_ref': branch, 'github.head_ref': 'feature',
                      'github.event.pull_request.head.repo.full_name': head,
                      'github.event.pull_request.head.repo.fork': self.fork,
                      'github.event.pull_request.base.ref': branch,
                      'github.event.pull_request.base.repo.full_name': repo})
            nulls += ['github.event.deleted', 'github.event.created']
        else:
            nulls.append('github.event.pull_request')
        if self.event == 'push':
            v.update({'github.event.deleted': self.deleted,
                      'github.event.created': not self.deleted and self.ref.startswith('refs/tags/')})
        elif self.event != 'pull_request':
            nulls += ['github.event.deleted', 'github.event.created']
        self.values, self.nulls = v, tuple(nulls)
        return self

    @property
    def tag(self):
        return self.ref[10:] if self.event == 'push' and self.ref.startswith('refs/tags/') else None


def scenarios(data, repo):
    branch = data.get('branch', 'main')
    items = [Scenario('pull_request', 'pull_request', 'refs/pull/1/merge'),
             Scenario('pull_request_fork', 'pull_request', 'refs/pull/2/merge', fork=True),
             Scenario('push_branch', 'push', 'refs/heads/' + branch),
             Scenario('workflow_dispatch', 'workflow_dispatch', 'refs/heads/' + branch),
             Scenario('push_other_branch', 'push', 'refs/heads/' + branch + '-feature/x')]
    for component in data['components']:
        prefix, cid = component.get('tagPrefix', 'v'), component.get('id', component['profile'])
        items += [Scenario('tag_stable:' + cid, 'push', 'refs/tags/' + prefix + '1.2.3', component=component),
                  Scenario('tag_rc:' + cid, 'push', 'refs/tags/' + prefix + '1.2.3-rc.1', component=component),
                  Scenario('tag_delete:' + cid, 'push', 'refs/tags/' + prefix + '1.2.3', deleted=True),
                  Scenario('tag_invalid:' + cid, 'push', 'refs/tags/' + prefix + '1.2'),
                  Scenario('dispatch_tag:' + cid, 'workflow_dispatch', 'refs/tags/' + prefix + '1.2.3')]
    return [s.setup(repo, branch) for s in items]


def triggered(events, sc):
    """Indica se o evento do cenário dispara o workflow; levanta Unknown para filtros fora do subconjunto."""
    if sc.event not in events:
        return False
    config = events[sc.event] or {}
    if not isinstance(config, dict):
        raise Unknown('configuração de evento inválida')
    if sc.event == 'push':
        kind, name = ('tags', sc.ref[10:]) if sc.ref.startswith('refs/tags/') else ('branches', sc.ref[11:])
        other = 'branches' if kind == 'tags' else 'tags'
        own = [k for k in (kind, kind + '-ignore') if k in config]
        if len(own) > 1:
            raise Unknown(f'{kind} e {kind}-ignore juntos')
        if not own:
            return not any(k in config for k in (other, other + '-ignore'))
        return matches(config[kind], name) if own[0] == kind else not matches(config[own[0]], name)
    if sc.event == 'pull_request':
        base = sc.values['github.base_ref']
        if 'branches' in config and 'branches-ignore' in config:
            raise Unknown('branches e branches-ignore juntos')
        if 'branches' in config:
            return matches(config['branches'], base)
        if 'branches-ignore' in config:
            return not matches(config['branches-ignore'], base)
    return True


# Permissões -----------------------------------------------------------------------------------

def grants(raw):
    """Normaliza permissions em {escopo: nível}, sem os escopos none."""
    if raw == 'read-all':
        return dict.fromkeys(SCOPES, 'read')
    if raw == 'write-all':
        return dict.fromkeys(SCOPES, 'write')
    if isinstance(raw, dict) and all(isinstance(k, str) and v in LEVEL for k, v in raw.items()):
        return {k: v for k, v in raw.items() if v != 'none'}
    raise Unknown('permissions em formato desconhecido')


def effective(job, doc, cap=None):
    """Permissões efetivas do job. None significa as permissões implícitas do repositório.

    Em workflow chamado, cap são as permissões do job chamador, que limitam as declaradas."""
    if 'permissions' in job:
        own = grants(job['permissions'])
    elif 'permissions' in doc:
        own = grants(doc['permissions'])
    else:
        return cap
    if cap is None:
        return own
    return {k: min(v, cap[k], key=LEVEL.get) for k, v in own.items() if k in cap}


def writes(perms):
    return sorted(k for k, v in (perms or {}).items() if v == 'write')


# Análise --------------------------------------------------------------------------------------

def exceptions(agents):
    outside = re.sub(r'<!-- project-delivery:begin.*?<!-- project-delivery:end -->', '', agents, flags=re.S)
    return set(re.findall(r'^- delivery-exception (\S+) - \S.{10,}$', outside, re.M))


def kind(job):
    uses = job.get('uses')
    if not isinstance(uses, str):
        return 'local', None
    if uses.startswith(PREFIX):
        return 'shared', uses[len(PREFIX):].partition('@')
    if uses.startswith('./'):
        return 'call', uses[2:]
    return 'external', uses


def display(name, job):
    label = job.get('name')
    return label if isinstance(label, str) and '${{' not in label and label.strip() else name


class Analysis:
    def __init__(self, read, paths, data, agents, pins, now, repo, exists=None):
        self.read, self.paths, self.data, self.agents = read, paths, data, agents
        self.exists = exists or paths.__contains__
        self.pins, self.now, self.repo = pins, now, repo
        self.findings, self.docs, self.unknown, self.scanned, self.seen = [], {}, {}, set(), set()
        self.graphs, self.calls = {}, {}

    def add(self, code, reason, file=None, job=None, **extra):
        key = (code, reason, file, job)
        if key not in self.seen:
            self.seen.add(key)
            self.findings.append(note(code, reason, file, job, **extra))

    def doc(self, path):
        if path not in self.docs:
            try:
                self.docs[path] = load(self.read(path))
            except WorkflowError as error:
                self.docs[path] = None
                self.add('WF_YAML_INVALID', str(error), path)
        return self.docs[path]

    def graph(self, path, doc):
        """Ordem topológica e needs válidos de cada job, com achados estáticos registrados uma vez."""
        if path in self.graphs:
            return self.graphs[path]
        jobs, deps, broken = doc['jobs'], {}, set()
        for name, job in jobs.items():
            if not isinstance(job, dict):
                self.add('WF_YAML_INVALID', 'Job em formato inválido', path, str(name))
                broken.add(name)
                deps[name] = []
                continue
            needs = job.get('needs', [])
            needs = [needs] if isinstance(needs, str) else needs
            if not isinstance(needs, list) or not all(isinstance(n, str) for n in needs):
                self.add('WF_NEEDS_UNKNOWN', 'needs em formato inválido', path, name)
                broken.add(name)
                needs = []
            for missing in [n for n in needs if n not in jobs]:
                self.add('WF_NEEDS_UNKNOWN', f'needs aponta para job inexistente {missing}', path, name)
                broken.add(name)
            deps[name] = [n for n in needs if n in jobs]
        order, state = [], {}

        def visit(name, trail):
            if state.get(name) == 'done':
                return
            if state.get(name) == 'open':
                self.add('WF_NEEDS_UNKNOWN', 'Ciclo em needs: ' + ' → '.join(trail + [name]), path, name)
                broken.add(name)
                return
            state[name] = 'open'
            for dep in deps[name]:
                visit(dep, trail + [name])
            state[name] = 'done'
            order.append(name)
        for name in jobs:
            visit(name, [])
        self.graphs[path] = (order, deps, broken)
        return self.graphs[path]

    def simulate(self, path, doc, sc, gate=True):
        """Estado de cada job no cenário: True (roda), False (pulado) ou None (indeterminado)."""
        order, deps, broken = self.graph(path, doc)
        result = {}
        for name in order:
            job = doc['jobs'][name]
            if gate is False or name in broken:
                result[name] = False
                continue
            try:
                state = decide(job.get('if'), Context(sc.values, sc.nulls, {d: result[d] for d in deps[name]}))
            except Unknown as error:
                self.unknown.setdefault((path, name), str(error))
                state = None
            result[name] = None if gate is None and state is not False else state
        return result

    # Etapas estáticas ------------------------------------------------------------------------

    def scan_steps(self, path, name, steps, depth=0):
        if not isinstance(steps, list):
            return
        for step in steps:
            if not isinstance(step, dict):
                continue
            uses, run = step.get('uses'), step.get('run')
            if isinstance(uses, str) and PUBLISH_ACTIONS.search(uses):
                with_ = step.get('with') if isinstance(step.get('with'), dict) else {}
                if not (uses.lower().startswith('docker/build-push-action') and with_.get('push') in (None, False, 'false')):
                    self.add('WF_PUBLISH_PATH', f'Passo usa ação de publicação {uses.split("@")[0]}', path, name)
            if isinstance(uses, str) and uses.startswith('./'):
                self.local_action(path, name, uses[2:].rstrip('/'), depth)
            if run is not None and PUBLISH_RUN.search(str(run)):
                command = PUBLISH_RUN.search(str(run))[0].strip()
                self.add('WF_PUBLISH_PATH', f'Passo executa comando de escrita ou publicação: {command}', path, name)

    def local_action(self, path, name, folder, depth):
        candidates = [f'{folder}/action.yml', f'{folder}/action.yaml']
        found = next((c for c in candidates if self.exists(c)), None)
        if not found:
            self.add('WF_LOCAL_CALL_MISSING', f'Ação local ./{folder} sem action.yml', path, name)
            return
        if found in self.scanned or depth > 3:
            return
        self.scanned.add(found)
        try:
            action = yaml.load(self.read(found), Loader=Loader)  # noqa: S506
        except yaml.YAMLError as error:
            self.add('WF_YAML_INVALID', 'YAML inválido: ' + ' '.join(str(error).split()), found)
            return
        runs = action.get('runs') if isinstance(action, dict) else None
        if not isinstance(runs, dict) or runs.get('using') != 'composite':
            using = runs.get('using') if isinstance(runs, dict) else None
            self.add('WF_LOCAL_ACTION_REVIEW', f'Ação local ./{folder} ({using}) não inspecionável', path, name)
            return
        self.scan_steps(found, name, runs.get('steps'), depth + 1)

    def static(self, path, doc, cap=None, caller=False):
        """Permissões declaradas, caminhos de publicação e chamadas aninhadas de um arquivo."""
        try:
            events = triggers(doc)
        except Unknown as error:
            self.add('WF_FILTER_UNKNOWN', str(error), path)
            events = {}
        if 'on' not in doc:
            self.add('WF_EVENT_MISSING', 'Workflow sem on', path)
        standalone = any(e != 'workflow_call' for e in events)
        try:
            workflow_writes = writes(grants(doc['permissions'])) if 'permissions' in doc else []
        except Unknown as error:
            self.add('WF_PERMISSIONS_BROAD', str(error), path)
            workflow_writes = []
        if workflow_writes:
            self.add('WF_PERMISSIONS_BROAD', 'Permissões de escrita no nível do workflow: ' + ', '.join(workflow_writes), path)
        for name, job in doc['jobs'].items():
            if not isinstance(job, dict):
                continue
            category, target = kind(job)
            try:
                perms = effective(job, doc, cap)
            except Unknown as error:
                self.add('WF_PERMISSIONS_BROAD', str(error), path, name)
                continue
            if perms is None and (standalone or caller):
                self.add('WF_PERMISSIONS_BROAD', 'Permissões implícitas do repositório', path, name)
            if category == 'shared':
                if not caller and target[0] != 'validate.yml':
                    self.add('WF_PARALLEL_PUBLISHER' if target[0].startswith('release-') else 'WF_CALL_UNKNOWN',
                             f'Chamada a {target[0]} fora de delivery.yml', path, name)
                continue
            if writes(perms):
                self.add('WF_LOCAL_WRITE', 'Job local com escrita: ' + ', '.join(writes(perms)), path, name)
            if job.get('secrets') == 'inherit':
                self.add('WF_SECRETS_INHERIT', 'secrets: inherit expõe todos os secrets', path, name)
            if category == 'call':
                self.nested(path, name, target, perms)
            elif category == 'external':
                self.add('WF_EXTERNAL_CALL', f'Workflow externo não inspecionável {target}', path, name)
            else:
                self.scan_steps(path, name, job.get('steps'))

    def nested(self, path, name, target, cap):
        target = target.split('@')[0]
        if not target.startswith(WORKFLOWS) or target.count('/') != 2 or target not in self.paths:
            self.add('WF_LOCAL_CALL_MISSING', f'Workflow local ./{target} ausente', path, name)
            return
        doc = self.doc(target)
        if doc is None:
            return
        try:
            events = triggers(doc)
        except Unknown:
            events = {}
        if 'workflow_call' not in events:
            self.add('WF_LOCAL_CALL_MISSING', f'./{target} não declara workflow_call', path, name)
            return
        self.calls.setdefault(target, []).append((path, name))
        if (target, str(cap)) in self.scanned:
            return
        self.scanned.add((target, str(cap)))
        self.static(target, doc, cap)

    # Contrato do caller ----------------------------------------------------------------------

    def caller(self, doc):
        jobs = doc['jobs']
        profiles = {c['profile'] for c in self.data['components']}
        shared, refs, allowed = {}, {}, exceptions(self.agents)
        for name, job in jobs.items():
            if not isinstance(job, dict):
                continue
            category, target = kind(job)
            if category == 'shared':
                workflow, _, ref = target
                shared.setdefault(workflow, []).append(name)
                refs[name] = ref
            elif name not in allowed:
                self.add('WF_EXCEPTION_MISSING', f'{name} sem justificativa em AGENTS.md', CALLER, name)
        for item in policy.check_refs(self.pins, refs, self.now):
            self.add(item['code'], item['reason'], CALLER, item['job'], ref=item.get('ref'), version=item.get('version'))
        for required in ['validate.yml', *('release-' + p + '.yml' for p in sorted(profiles))]:
            if required not in shared:
                self.add('WF_REQUIRED_MISSING', required + ' ausente', CALLER)
        for workflow, names in shared.items():
            if workflow not in CALLS:
                for name in names:
                    self.add('WF_CALL_UNKNOWN', f'Workflow compartilhado desconhecido {workflow}', CALLER, name)
                continue
            if len(names) > 1:
                self.add('WF_DUPLICATE_CALL', f'{workflow} chamado por {", ".join(names)}', CALLER, names[1])
            if workflow.startswith('release-') and workflow[8:-4] not in profiles:
                self.add('WF_PROFILE_EXTRA', f'{workflow} sem componente desse perfil', CALLER, names[0])
            for name in names:
                self.shared_job(doc, name, jobs[name], workflow)
        self.static(CALLER, doc, caller=True)
        return shared

    def shared_job(self, doc, name, job, workflow):
        spec = CALLS[workflow]
        try:
            perms = effective(job, doc)
        except Unknown:
            return
        if perms is not None:
            extra = [k for k in writes(perms) if spec['need'].get(k) != 'write']
            if extra:
                self.add('WF_PERMISSIONS_BROAD', f'{workflow} recebe escrita além do necessário: ' + ', '.join(extra), CALLER, name)
            lacking = [k for k, v in spec['need'].items() if LEVEL[perms.get(k, 'none')] < LEVEL[v]]
            if lacking:
                self.add('WF_PERMISSIONS_MISSING', f'{workflow} sem permissão {", ".join(lacking)}', CALLER, name)
        inputs = job.get('with') or {}
        secrets = job.get('secrets') or {}
        if secrets == 'inherit':
            self.add('WF_SECRETS_INHERIT', 'secrets: inherit expõe todos os secrets', CALLER, name)
            secrets = {}
        if not isinstance(inputs, dict) or not isinstance(secrets, dict):
            self.add('WF_CALL_INVALID', 'with ou secrets em formato inválido', CALLER, name)
            return
        for key in sorted(set(inputs) - spec['inputs']):
            self.add('WF_CALL_INVALID', f'Input não previsto {key}', CALLER, name)
        for key in sorted(set(secrets) - spec['secrets']):
            self.add('WF_SECRET_SCOPE', f'Secret não previsto {key}', CALLER, name)
        endpoints = inputs.get('require-endpoints')
        if endpoints not in (None, False, 'false') and not {'frontend-http', 'frontend-ws'} <= set(secrets):
            self.add('WF_ENDPOINTS_MISSING', 'require-endpoints exige frontend-http e frontend-ws', CALLER, name)
        if workflow == 'validate.yml' and 'packages-token' in secrets:
            for sc in self.cases:
                if sc.name not in ('pull_request_fork', 'push_branch', 'workflow_dispatch'):
                    continue
                try:
                    value = resolve(secrets['packages-token'], Context(sc.values, sc.nulls))
                except Unknown as error:
                    self.unknown.setdefault((CALLER, name), 'secrets.packages-token: ' + str(error))
                    break
                if isinstance(value, Secret):
                    self.add('WF_SECRET_SCOPE', f'packages-token disponível fora de PR interno ({sc.name})',
                             CALLER, name, scenario=sc.name)

    # Cenários --------------------------------------------------------------------------------

    def publishes(self, workflow, sc):
        if not workflow.startswith('release-') or not sc.tag or sc.deleted:
            return False
        try:
            return delivery.plan(self.data, sc.tag)['profile'] == workflow[8:-4]
        except (ValueError, KeyError):
            return False

    def run_scenarios(self, doc, shared):
        jobs, branch = doc['jobs'], self.data.get('branch', 'main')
        try:
            events = triggers(doc)
        except Unknown:
            return {}, []
        for event in events:
            if event not in EVENTS:
                self.add('WF_EVENT_UNEXPECTED', f'Evento fora do contrato: {event}', CALLER)
        for event in ('pull_request', 'push'):
            config = events.get(event) or {}
            if isinstance(config, dict) and ({'paths', 'paths-ignore'} & set(config)):
                self.add('WF_FILTER_PATHS', f'Filtro de caminhos em {event} deixa commits sem validação', CALLER)
            if event == 'pull_request' and isinstance(config, dict) and 'types' in config:
                types = config['types'] if isinstance(config['types'], list) else [config['types']]
                if not PR_TYPES <= set(types):
                    self.add('WF_FILTER_EVENT', 'pull_request sem os tipos ' + ', '.join(sorted(PR_TYPES)), CALLER)
        validators = shared.get('validate.yml', [])
        report, required = {}, []
        for component in self.data['components'] if 'push' in events else []:
            missing = []
            for sample in SAMPLES:
                tag = component.get('tagPrefix', 'v') + sample
                try:
                    if not triggered(events, Scenario('sample', 'push', 'refs/tags/' + tag).setup(self.repo, branch)):
                        missing.append(tag)
                except Unknown as error:
                    self.add('WF_FILTER_UNKNOWN', str(error), CALLER)
            if missing:
                self.add('WF_FILTER_TAG', 'Filtro de tags não cobre ' + ', '.join(missing), CALLER)
        for sc in self.cases:
            try:
                fired = triggered(events, sc)
            except Unknown as error:
                self.add('WF_FILTER_UNKNOWN', str(error), CALLER)
                fired = None
            states = self.simulate(CALLER, doc, sc, gate=fired)
            nested = {}
            for name, job in jobs.items():
                category, target = kind(job) if isinstance(job, dict) else ('local', None)
                if category == 'call' and target.split('@')[0] in self.docs and self.docs[target.split('@')[0]]:
                    path = target.split('@')[0]
                    nested[name] = self.simulate(path, self.docs[path], sc, gate=states[name])
            reached = sorted(n for n, s in states.items() if s)
            publish = sorted({w[8:-4] for w, names in shared.items() if w in CALLS
                              for n in names if states.get(n) and self.publishes(w, sc)})
            report[sc.name] = {'triggered': fired, 'reached': reached, 'publishes': publish}
            if sc.name in ('pull_request', 'pull_request_fork', 'push_branch', 'workflow_dispatch'):
                self.expect(events, sc, fired, [states.get(n) for n in validators], validators, 'validate.yml')
            if sc.component is not None:
                workflow = 'release-' + sc.component['profile'] + '.yml'
                names = shared.get(workflow, [])
                self.expect(events, sc, fired, [states.get(n) for n in names], names, workflow)
                for name in [n for n in names if states.get(n)]:
                    self.gated(doc, name, states, sc)
            if sc.name == 'push_branch':
                required = self.required(jobs, states, nested)
        return report, required

    def expect(self, events, sc, fired, states, names, workflow):
        if fired is None or not names or None in states and True not in states:
            return
        if fired is False:
            if sc.event not in events:
                self.add('WF_EVENT_MISSING', f'{sc.event} ausente: {workflow} não roda em {sc.name}', CALLER, scenario=sc.name)
            elif not sc.tag:
                self.add('WF_FILTER_BRANCH', f'Filtro de {sc.event} não alcança a branch {self.data.get("branch", "main")}',
                         CALLER, scenario=sc.name)
        elif True not in states:
            self.add('WF_UNREACHABLE', f'{workflow} não é alcançado em {sc.name}', CALLER, names[0], scenario=sc.name)

    def gated(self, doc, publisher, states, sc):
        """Em tag, jobs locais alcançados precisam anteceder o publicador."""
        _, deps, _ = self.graph(CALLER, doc)

        def closure(start, edges):
            seen, stack = set(), list(start)
            while stack:
                name = stack.pop()
                if name not in seen:
                    seen.add(name)
                    stack.extend(edges(name))
            return seen
        ancestors = closure(deps[publisher], lambda n: deps[n])
        after = closure([n for n in deps if publisher in deps[n]], lambda n: [m for m in deps if n in deps[m]])
        for name, job in doc['jobs'].items():
            if (isinstance(job, dict) and kind(job)[0] != 'shared' and states.get(name)
                    and name not in ancestors | after):
                self.add('WF_PUBLISH_UNGATED', f'{publisher} não aguarda {name} em {sc.name}', CALLER, publisher,
                         scenario=sc.name)

    def required(self, jobs, states, nested):
        names = []
        for name, job in jobs.items():
            if not isinstance(job, dict) or not states.get(name):
                continue
            label = display(name, job)
            category, target = kind(job)
            if category == 'shared':
                if target[0] == 'validate.yml':
                    names += [f'{label} / {inner}' for inner in VALIDATE_JOBS]
            elif category == 'call' and name in nested:
                doc = self.docs[target.split('@')[0]]
                names += [f'{label} / {display(n, doc["jobs"][n])}' for n, s in nested[name].items() if s]
            elif category == 'local':
                names.append(label)
        return names

    def run(self):
        paths = sorted(p for p in self.paths if p.startswith(WORKFLOWS) and p.count('/') == 2
                       and p.endswith(('.yml', '.yaml')))
        self.cases = scenarios(self.data, self.repo) if self.data else []
        report, required, shared = {}, [], {}
        if self.data is None:
            self.calls[CALLER] = []
            paths = [p for p in paths if p != CALLER] + ([CALLER] if CALLER in self.paths else [])
            for path in paths:
                if self.doc(path) is not None:
                    self.static(path, self.docs[path])
            return {'findings': self.findings, 'scenarios': report, 'required': required}
        if CALLER not in self.paths:
            self.add('WF_MISSING', 'Workflow delivery.yml ausente', CALLER)
        else:
            doc = self.doc(CALLER)
            if doc is not None:
                shared = self.caller(doc)
                report, required = self.run_scenarios(doc, shared)
        for path in paths:
            if path != CALLER and path not in self.calls and self.doc(path) is not None:
                self.static(path, self.docs[path])
        for (path, job), reason in self.unknown.items():
            self.add('WF_CONDITION_UNKNOWN', f'Condição para revisão: {reason}', path, job)
        return {'findings': self.findings, 'scenarios': report, 'required': required}


def analyze(read, paths, data, agents, pins, now=None, repo='owner/repo', exists=None):
    """Analisa os workflows no SHA lido. read(path) devolve o texto e paths lista os arquivos.

    Sem contrato (data None), apenas os caminhos de escrita e publicação são inspecionados."""
    return Analysis(read, set(paths), data, agents, pins, now, repo, exists).run()


# Execução na CI -------------------------------------------------------------------------------

def select_run(runs, sha, branch):
    """Última execução de delivery.yml no push da branch padrão para o SHA exato."""
    found = [r for r in runs if r.get('head_sha') == sha and r.get('event') == 'push'
             and r.get('head_branch') == branch and str(r.get('path', '')).split('@')[0] == CALLER]
    return max(found, key=lambda r: (r.get('created_at') or '', r.get('id') or 0), default=None)


def check_run(run, jobs, required, commit_time, now, grace):
    """Achados da execução e dos jobs obrigatórios da última tentativa."""
    if run is None:
        if commit_time and now - commit_time < grace:
            return [note('CI_RUN_PENDING', 'Execução de delivery.yml ainda não registrada no SHA', CALLER)]
        return [note('CI_RUN_MISSING', 'Sem execução de delivery.yml no push da branch padrão para o SHA', CALLER)]
    url = run.get('html_url')
    if run.get('status') != 'completed':
        return [note('CI_RUN_IN_PROGRESS', f'Execução em curso ({run.get("status")})', CALLER, url=url)]
    found = []
    if run.get('conclusion') == 'cancelled':
        found.append(note('CI_RUN_CANCELLED', 'Execução cancelada', CALLER, url=url))
    elif run.get('conclusion') != 'success':
        found.append(note('CI_RUN_FAILED', f'Execução concluída com {run.get("conclusion")}', CALLER, url=url))
    for name in required:
        matched = [j for j in jobs if j.get('name') == name or str(j.get('name', '')).startswith(name + ' (')]
        if not matched:
            found.append(note('CI_JOB_MISSING', 'Job obrigatório ausente na última tentativa', CALLER, name, url=url))
        for job in matched:
            if job.get('conclusion') == 'skipped':
                found.append(note('CI_JOB_SKIPPED', 'Job obrigatório pulado', CALLER, job['name'], url=job.get('html_url')))
            elif job.get('conclusion') != 'success':
                found.append(note('CI_JOB_FAILED', f'Job obrigatório com {job.get("conclusion") or job.get("status")}',
                                  CALLER, job['name'], url=job.get('html_url')))
    return found
