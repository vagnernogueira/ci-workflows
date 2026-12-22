# Instalações do VPS e releases

`scripts/installations.py` confere o que está instalado no VPS com a release da versão esperada. A conferência é somente leitura. Ela não executa binários, não reinicia serviços e não grava arquivos. O GitHub é consultado por GET, os metadados e o ZIP do pacote são baixados para a memória, e o estado vem de `systemctl --user show`, `podman inspect`, `/proc/<PID>/exe` e de hashes calculados localmente.

## Inventário

Cada projeto do `fleet.json` ganha o campo `installation`, uma lista de alvos. Use `[]` quando nada do projeto está instalado no host.

| Campo | Tipos | Uso |
|---|---|---|
| `type` | todos | `binary`, `package` ou `container` |
| `path` | binary, package | Arquivo ou diretório versionado, absoluto ou com `~/` |
| `artifact` | todos | Asset exato da release ou saída web do manifesto |
| `version` | todos | Versão esperada X.Y.Z; a tag é `tagPrefix` + versão |
| `component` | todos, opcional | Obrigatório quando o contrato tem mais de um componente |
| `service` | binary, opcional | Unidade systemd do usuário que executa o binário |
| `container` | container | Nome local do contêiner |
| `launcher` e `launcherExec` | package, opcionais e sempre juntos | Lançador e argumentos exatos da linha `exec`; `{path}` vale o diretório do pacote |
| `ignore` | package, opcional | Padrões fnmatch excluídos do lado instalado, como `.venv`, `__pycache__` e `*.pyc` |
| `packageOnly` | package, opcional | Membros do ZIP que não são instalados, como instaladores e `bundle.json` |
| `exception` | todos, opcional | `{"covers": "version", "reason": "...", "expires": "AAAA-MM-DD"}` |

Inventários antigos continuam válidos em modo informativo. Sem `installation`, o projeto recebe `INSTALL_UNREGISTERED`. Um alvo sem os campos obrigatórios do tipo recebe `INSTALL_INCOMPLETE` e não é conferido. Os dois códigos são avisos e não mudam o código de saída. Assim que o alvo fica completo, os desvios dele passam a ser falhas. Campo desconhecido ou valor malformado gera `INSTALL_INVALID`, que é falha.

## O que é conferido

Release da tag esperada, por alvo e uma vez por tag: a release existe e não é rascunho. O `delivery-release.json` e o `SHA256SUMS` são baixados e conferidos com o digest do asset. O manifesto precisa ter a tag, a versão e o SHA do commit da tag. Cada linha do `SHA256SUMS` precisa coincidir com o digest do asset. Para CLI, o artefato precisa estar em `outputs` e no `SHA256SUMS`.

- `binary`: o SHA-256 do arquivo instalado é comparado com o asset exato. Com `service`, a unidade precisa estar `active/running` com `MainPID`. O arquivo de `/proc/<PID>/exe` precisa ter o mesmo dispositivo e inode do instalado e não pode estar marcado como `(deleted)`. Quando diverge, o conteúdo em execução recebe hash para informar se ainda coincide com o asset. O `MainPID` é relido no fim; se mudou, a evidência é descartada com `INSTALL_EVIDENCE_UNSTABLE`.
- `package`: o ZIP é baixado para a memória e conferido. O `bundle.json` é obrigatório e precisa ter a tag e o commit da release. Os membros, menos `packageOnly`, são comparados com os arquivos instalados, menos `ignore`. A comparação aponta ausentes, extras e modificados. O lançador é conferido à parte: fora as linhas vazias e os comentários, ele precisa ter uma única instrução, `exec`, com os argumentos de `launcherExec` lidos por `shlex`. Os caminhos dentro do pacote referenciados pelo lançador precisam existir.
- `container`: o digest da imagem do contêiner precisa ser igual ao do manifesto, e o contêiner precisa estar em execução. Essa conferência não depende de teste HTTP.

A versão esperada é comparada com `versions/<componente>.txt` da revisão auditada. Se a diferença não tiver exceção, gera `INSTALL_VERSION_OUTDATED`. Uma exceção válida troca a falha pelo aviso `INSTALL_VERSION_EXCEPTED`, com justificativa e validade. A exceção vencida gera `INSTALL_EXCEPTION_EXPIRED`. A exceção sem atraso a cobrir gera o aviso `INSTALL_EXCEPTION_UNUSED`. A exceção cobre só a versão: integridade e disponibilidade são sempre conferidas. A validade inclui o dia de `expires`, em UTC.

## Códigos

A severidade de cada código é fixa e está em `installations.CODES`.

| Código | Severidade | Situação |
|---|---|---|
| `INSTALL_UNREGISTERED`, `INSTALL_INCOMPLETE` | warning | Cadastro antigo ou incompleto |
| `INSTALL_VERSION_EXCEPTED`, `INSTALL_EXCEPTION_UNUSED` | warning | Exceção de versão válida |
| `INSTALL_INVALID` | failure | Inventário malformado |
| `INSTALL_QUERY_FAILED` | failure | GitHub, systemd ou podman sem resposta |
| `INSTALL_RELEASE_INVALID` | failure | Manifesto, SHA, SHA256SUMS, asset ou `bundle.json` divergente |
| `INSTALL_MISSING` | failure | Arquivo, diretório, lançador ou contêiner ausente |
| `INSTALL_CONTENT_MISMATCH`, `INSTALL_CONTENT_MISSING`, `INSTALL_CONTENT_EXTRA` | failure | Conteúdo instalado diverge do asset |
| `INSTALL_LAUNCHER_MISMATCH` | failure | Linha `exec` diverge de `launcherExec` |
| `INSTALL_SERVICE_INACTIVE` | failure | Unidade ou contêiner parado |
| `INSTALL_PROCESS_STALE` | failure | Processo executa arquivo substituído em disco |
| `INSTALL_EVIDENCE_UNSTABLE` | failure | PID trocado ou ilegível durante a leitura |
| `INSTALL_VERSION_OUTDATED`, `INSTALL_EXCEPTION_EXPIRED` | failure | Versão atrasada sem exceção válida |

## Uso

O auditor chama a conferência em cada projeto com contrato. O relatório ganha `installations.<repo>` com os achados estruturados, e as falhas entram também na lista de texto do projeto. Projetos `pending` seguem a regra atual e não derrubam o código de saída.

Para conferir só as instalações, com a mesma identidade `gh` da auditoria:

```sh
python scripts/installations.py "$HOME/.config/project-delivery/fleet.json" [--project owner/repo]
```

## Cadastro proposto para o VPS

Os seis alvos abaixo passaram sem achados no ensaio de 2026-12-21. O ensaio usou um inventário temporário fora do inventário real.

```json
"vagnernogueira/skillctl": {"installation": [{
  "type": "package", "path": "~/.local/share/skillctl/v1.2.1", "artifact": "skillctl.zip", "version": "1.2.1",
  "launcher": "~/.local/bin/skillctl",
  "launcherExec": ["{path}/.venv/bin/python", "-I", "-B", "{path}/skillctl.py", "$@"],
  "ignore": [".venv", "__pycache__", "*.pyc"],
  "packageOnly": ["install.py", "install.sh", "install.ps1", "README.md", "bundle.json"]}]},
"vagnernogueira/xticket": {"installation": [{
  "type": "binary", "path": "~/.local/bin/xticket", "artifact": "xticket-linux-x64", "version": "0.1.9",
  "service": "xticket.service"}]},
"vagnernogueira/logzord": {"containers": {"logzord": "logzord"}, "installation": [{
  "type": "container", "artifact": "logzord", "version": "1.2.61", "container": "logzord"}]},
"vagnernogueira/coingecko-cli": {"installation": [{"type": "binary", "path": "~/.local/bin/coingecko", "artifact": "coingecko-linux-x64", "version": "0.4.6"}]},
"vagnernogueira/aave-cli": {"installation": [{"type": "binary", "path": "~/.local/bin/aave", "artifact": "aave-linux-x64", "version": "0.1.33"}]},
"vagnernogueira/llama-cli": {"installation": [{"type": "binary", "path": "~/.local/bin/llama", "artifact": "llama-linux-x64", "version": "0.9.4"}]}
```

No pacote do skillctl, o ZIP tem 25 membros. Os cinco de `packageOnly` não são instalados, e os 20 restantes são comparados com o diretório versionado. O ambiente virtual e os caches ficam fora da comparação, e o lançador é conferido à parte. Atualize `version` e `path` na mesma revisão em que o novo pacote for instalado.

## Integração com o novo leitor do auditor

O auditor está sendo reescrito em paralelo, com achados estruturados, `CODES` de severidade fixa e validação estrita das opções por projeto. Hoje o novo leitor rejeita `installation` como opção desconhecida. Ao integrar as duas mudanças:

1. Em `audit.py`, importe `installations` junto de `behavior`, `delivery`, `goals` e `policy`.
2. Some `**installations.CODES` ao dicionário `CODES`.
3. Acrescente `'installation'` a `PROJECT_OPTIONS`. Opcionalmente, em `option_errors`, use `installations.validate(options.get('installation'))[1]` para relatar `INSTALL_INVALID` antes de consultar o GitHub.
4. Em `audit_repo`, guarde `current[component['id']] = version` no laço de `published` e, depois do laço, faça `items += installations.audit(repo, options.get('installation'), data, current, now)`. Os itens já trazem `code`, `severity` e `reason`, e o contexto extra fica em `target`, `files`, `unit`, `pid`, `expected`, `current` e `expires`. `structured` e `summary` passam a separá-los em falhas e avisos sem outra mudança.
5. Descarte a integração mínima desta etapa: o parâmetro `installed` de `inspect_repo` e a chave `installations` do relatório.
