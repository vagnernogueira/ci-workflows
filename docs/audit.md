# Auditoria da frota

`make audit FLEET=/caminho/fleet.json` inspeciona cada consumidor pelo GitHub com `gh` autenticado para leitura. Nada do consumidor é baixado para execução: contrato, Makefile, AGENTS.md e workflows são lidos pelo conteúdo da revisão da branch padrão. O relatório JSON sai na saída padrão.

## Inventário

```json
{
  "podman": true,
  "monitorFrom": "2026-12-21T11:21:46-03:00",
  "ciGraceMinutes": 30,
  "workflow": {
    "target": {"sha": "7a4e8f142a06b9796cf9f5180f28ba83dec7abbd", "version": "legacy"},
    "accepted": []
  },
  "projects": {
    "owner/app": {"containers": {"site": "app"}},
    "owner/cli": {"pending": true}
  }
}
```

| Chave | Regra |
| --- | --- |
| `workflow` | Obrigatória. Política de referências de ci-workflows, descrita abaixo |
| `projects` | Obrigatória. Mapa `owner/repo` → opções, com ao menos um projeto |
| `podman` | Booleano opcional. Pesquisa os builds locais dos últimos sete dias |
| `monitorFrom` | ISO 8601 com fuso. Separa builds anteriores à ativação |
| `ciGraceMinutes` | Inteiro de 1 a 1440, padrão 30. Tolerância para a execução da CI aparecer |

Chave desconhecida, JSON com chave repetida ou política inválida interrompem a auditoria com o erro central `CONFIG_INVALID` e código de saída 2, antes de qualquer consulta.

Opções por projeto: `pending` (booleano), `containers` (saída web → nome do contêiner local) e `installation` (alvos instalados no VPS, descritos em [instalações](installations.md)). Opção desconhecida, tipo errado, nome de contêiner fora de `[A-Za-z0-9][A-Za-z0-9_.-]*` ou saída que não pertence a um componente web geram `FLEET_OPTION_INVALID` no projeto. Projeto com opção inválida não é consultado e conta como falha mesmo com `pending`. O conteúdo de `installation` é validado pela conferência das instalações, que relata `INSTALL_INVALID` e segue a regra de `pending`.

## Política de referências

O auditor não lê a main de ci-workflows. A referência aprovada vem de `workflow`:

- `target`: `{sha, version}` com SHA completo de 40 dígitos minúsculos e rótulo de versão.
- `accepted`: lista de `{sha, version, until}` para versões anteriores ainda aceitas. `until` é ISO 8601 em UTC, como `2027-01-31T00:00:00Z`.

SHAs e versões não se repetem entre alvo e aceitas. A validação e a classificação ficam em [scripts/policy.py](../scripts/policy.py) (`load`, `from_fleet`, `classify`, `check_refs`), sem dependências externas, para reúso por outras rotinas.

| Referência do caller | Resultado |
| --- | --- |
| Igual a `target.sha` | Conforme |
| Em `accepted` antes de `until` | Aviso `PIN_ACCEPTED`, com a atualização disponível |
| Em `accepted` a partir de `until` | Falha `PIN_EXPIRED` |
| Qualquer outra, inclusive branch, tag ou SHA adulterado | Falha `PIN_UNKNOWN` |
| Jobs do mesmo caller em referências diferentes | Falha `PIN_DIVERGENT` |

## Transição de versões

1. Antes da primeira atualização do checkout operacional, acrescente ao inventário local a política inicial com `target` = `7a4e8f142a06b9796cf9f5180f28ba83dec7abbd` e `version` = `legacy`, sem aceitas. Esse é o legado aceito até a primeira homologação.
2. Troque o leitor e a configuração na mesma janela: atualize `~/ci-workflows` para a revisão com esta auditoria e grave o inventário com `workflow` antes da próxima execução do timer. Não execute o auditor antigo contra a nova main, pois ele compara os consumidores com o último commit da main.
3. Faça a primeira comparação em paralelo antes de ativar alertas: rode o auditor novo com um inventário temporário em `~/tmp/<tarefa>/` e compare com a saída vigente, por exemplo de `journalctl --user -u project-delivery-audit.service`.
4. Na homologação de uma nova revisão, mova o alvo e mantenha a anterior aceita com prazo:

```json
"workflow": {
  "target": {"sha": "<novo SHA>", "version": "v1.0.0"},
  "accepted": [{"sha": "7a4e8f142a06b9796cf9f5180f28ba83dec7abbd", "version": "legacy", "until": "2027-01-31T00:00:00Z"}]
}
```

Durante o prazo, consumidores na versão anterior aparecem com aviso e sem falha, inclusive em transição parcial. Para reverter, volte o alvo para a versão anterior e, se necessário, deixe a nova em `accepted` com prazo. Commits só de documentação na main de ci-workflows não mudam o resultado, porque o alvo só muda pelo inventário. Remova entradas vencidas depois da migração.

## Comportamento dos workflows

O auditor lê todos os `.yml` e `.yaml` diretamente em `.github/workflows/` no SHA analisado. O carregador seguro preserva `on` como texto, reconhece apenas `true` e `false` como booleanos, mantém expressões como texto e recusa chaves repetidas e mesclagem `<<`.

Condições interpretadas: literais, `github.event_name`, `github.ref`, `github.ref_type`, `github.ref_name`, `github.event.deleted`, `github.event.created`, `github.repository`, `github.event.pull_request.head.repo.full_name`, `github.event.pull_request.head.repo.fork`, `github.base_ref`, `github.head_ref`, `needs.<job>.result`, `secrets.*` como valor, operadores `! == != < <= > >= && ||`, `success()`, `always()`, `failure()`, `cancelled()`, `contains`, `startsWith` e `endsWith`. As comparações de texto ignoram maiúsculas, como no GitHub. Sem função de status, o job exige o sucesso dos needs. Qualquer outra construção gera `WF_CONDITION_UNKNOWN` com arquivo e job, sem aprovação.

Filtros de `push` e `pull_request` seguem os padrões do GitHub (`*`, `**`, `?`, `+`, `[]`, `!`). A cobertura de tags é testada com versões estáveis e RC de cada prefixo, então filtros equivalentes como `v*` e `**` são aceitos.

| Cenário | Exigência |
| --- | --- |
| PR interno e de fork, push na branch padrão, `workflow_dispatch` | Um job alcançável chama `validate.yml` |
| Push de tag estável e RC por componente | Um job alcançável chama `release-<perfil>.yml` |
| Exclusão de tag, tag inválida, push em outra branch, dispatch sobre tag | Nenhuma publicação |

O publicador compartilhado só publica com tag válida do perfil, como faz o workflow reutilizável, que mantém a validação final de versão e ancestralidade. Jobs locais alcançados em tag precisam anteceder o publicador por `needs`.

Outras verificações: referência fixada pela política, `validate.yml` e um release por perfil do contrato, inputs e secrets previstos, `packages-token` de `validate` somente em PR interno, `require-endpoints` com `frontend-http` e `frontend-ws`, permissões efetivas mínimas (`contents: read` na validação, `contents: write` no CLI, mais `packages: write` no web) e permissões explícitas em workflows disparados por eventos.

Cada job local de `delivery.yml` exige `- delivery-exception nome-do-job - motivo técnico` fora do bloco gerenciado do AGENTS.md. A exceção não libera escrita. Workflows locais chamados são analisados com as permissões do chamador; ações locais compostas são inspecionadas. Escrita em job local, ação ou comando de publicação, workflow externo, ação local não composta, `secrets: inherit` e chamada a `release-*.yml` fora de `delivery.yml` ficam para revisão. Sem delivery.json, apenas esses caminhos de escrita são inspecionados.

Formas preservadas: job local reutilizável antes do publicador (`compatibility` → `cli` com `tests.yml`), teste de frontend antes da imagem (`frontend` → `web`) com endpoints e escopo dos secrets, e `all-node-prs` em `validate`. Os inputs aceitos em `validate.yml` são `all-node-prs` e `allow-node-removal`; em `release-web.yml`, `require-endpoints`.

## Execução na CI

Para cada projeto com contrato, o auditor lê a branch padrão real do repositório, compara com `branch` do contrato (`CONTRACT_BRANCH_MISMATCH`) e consulta as execuções de `delivery.yml` por evento `push`, essa branch e o SHA exato. Usa a execução mais recente e os jobs da última tentativa.

| Situação | Código |
| --- | --- |
| Execução concluída com sucesso e jobs obrigatórios verdes | Conforme |
| Sem execução dentro da tolerância | `CI_RUN_PENDING` (aviso) |
| Execução em curso | `CI_RUN_IN_PROGRESS` (aviso) |
| Sem execução após a tolerância, inclusive com CI verde apenas em SHA antigo | `CI_RUN_MISSING` |
| Falha, tempo esgotado ou outra conclusão | `CI_RUN_FAILED` |
| Cancelamento | `CI_RUN_CANCELLED` |
| Job obrigatório ausente, pulado ou sem sucesso | `CI_JOB_MISSING`, `CI_JOB_SKIPPED`, `CI_JOB_FAILED` |
| Erro da consulta | `CI_QUERY_FAILED` |

Jobs obrigatórios no push: `validate / contract`, `validate / check` e os jobs locais alcançáveis nesse cenário, com cada instância de matriz. `validate / node-review` só roda em PR e não é exigido. A tolerância conta a partir da data do commit; um commit antigo enviado agora pode aparecer como ausente até a execução ser registrada.

Árvore Git truncada pela API é completada com as listagens da raiz, de `.github/workflows` e de `versions`. Se essas listagens falharem, o projeto recebe `TREE_INCOMPLETE` e não é analisado.

## Rascunhos

`drafts` lista os rascunhos de release de cada projeto com `tag`, `tag_sha`, `target_commitish`, `name`, `created_at`, `age_days` (dias completos desde a criação), nomes dos `assets` e `url`. O SHA vem da resolução da tag no GitHub, separado de `target_commitish`. Sem tag ou com tag inexistente, `tag_sha` fica nulo e `tag_sha_unavailable` informa o motivo. O inventário é informativo: não gera aviso nem falha e não interrompe a frota. Falha na listagem gera o aviso `DRAFTS_QUERY_FAILED`.

## Relatório

```json
{
  "pin": "<target.sha>",
  "workflow": {"target": {"sha": "...", "version": "legacy"}, "accepted": []},
  "generated": "2026-12-21T12:00:00Z",
  "projects": {"owner/app": ["motivo da falha"]},
  "results": {
    "owner/app": {
      "status": "ok | warning | failure", "pending": false, "branch": "main", "sha": "...",
      "run": "https://github.com/...", "drafts": [], "scenarios": {},
      "failures": [{"code": "WF_UNREACHABLE", "severity": "failure", "reason": "...", "repo": "owner/app",
                    "file": ".github/workflows/delivery.yml", "job": "cli", "scenario": "tag_stable:cli"}],
      "warnings": []
    }
  },
  "summary": {"failures": 1, "warnings": 0, "failed": ["owner/app"], "pending": []},
  "builds": [], "new_builds": []
}
```

`pin` e `projects` mantêm a forma anterior: `projects` lista apenas o texto das falhas. Cada achado estruturado traz código estável, severidade fixa e, quando houver, `repo`, `file`, `job`, `scenario`, `ref`, `version`, `component` e `url`. `scenarios` mostra, por cenário, se o workflow dispara, os jobs alcançados e os perfis publicados.

| Código de saída | Significado |
| --- | --- |
| 0 | Sem falhas; avisos possíveis |
| 1 | Falha em projeto não pendente, opção inválida ou build Podman novo |
| 2 | `CONFIG_INVALID`: inventário ausente, ilegível ou inválido |

A frota é sempre percorrida inteira; o código 1 agrega os desvios.

### Códigos

| Código | Severidade | Significado |
| --- | --- | --- |
| `CONFIG_INVALID` | falha | Inventário ou política inválidos (erro central) |
| `FLEET_OPTION_INVALID` | falha | Nome ou opção de projeto inválida |
| `PROJECT_ERROR` | falha | Erro inesperado ao consultar o projeto |
| `TREE_INCOMPLETE` | falha | Árvore truncada sem listagem de workflows |
| `CONTRACT_MISSING` | falha | Sem delivery.json |
| `CONTRACT_INVALID` | falha | delivery.json recusado pelo validador |
| `CONTRACT_BRANCH_MISMATCH` | falha | `branch` do contrato difere da branch padrão |
| `MAKE_INTERFACE` | falha | Alvos ou ajuda do Makefile incompletos |
| `AGENTS_INSTRUCTIONS_MISSING` | falha | Bloco gerenciado ausente no AGENTS.md |
| `NODE_VERSION_MISSING` | falha | package.json na raiz sem `nodeVersion` |
| `NODE_UPDATES_IMPLICIT` | falha | `nodeVersion` sem `nodeUpdates` |
| `RELEASE_INVALID` | falha | Release publicada divergente do contrato |
| `DRAFTS_QUERY_FAILED` | aviso | Rascunhos não consultados |
| `PIN_ACCEPTED` | aviso | Versão anterior aceita; atualização disponível |
| `PIN_EXPIRED` | falha | Versão aceita com prazo vencido |
| `PIN_UNKNOWN` | falha | Referência fora da política |
| `PIN_DIVERGENT` | falha | Referências diferentes no mesmo caller |
| `WF_MISSING` | falha | delivery.yml ausente |
| `WF_YAML_INVALID` | falha | YAML ilegível, chave repetida ou job inválido |
| `WF_REQUIRED_MISSING` | falha | Falta `validate.yml` ou o release de um perfil |
| `WF_DUPLICATE_CALL` | falha | Workflow compartilhado chamado mais de uma vez |
| `WF_CALL_UNKNOWN` | falha | Workflow compartilhado desconhecido |
| `WF_CALL_INVALID` | falha | Input não previsto ou `with`/`secrets` inválidos |
| `WF_PROFILE_EXTRA` | falha | Release de perfil ausente no contrato |
| `WF_EXCEPTION_MISSING` | falha | Job local sem `delivery-exception` |
| `WF_EVENT_UNEXPECTED` | falha | Evento fora de PR, push e dispatch em delivery.yml |
| `WF_EVENT_MISSING` | falha | Evento exigido ausente ou workflow sem `on` |
| `WF_FILTER_BRANCH` | falha | Filtro não alcança a branch padrão |
| `WF_FILTER_TAG` | falha | Filtro não cobre tags estáveis ou RC do prefixo |
| `WF_FILTER_PATHS` | falha | Filtro de caminhos deixa commits sem validação |
| `WF_FILTER_EVENT` | falha | `pull_request.types` sem opened, synchronize e reopened |
| `WF_FILTER_UNKNOWN` | falha | Filtro ou `on` fora do subconjunto |
| `WF_CONDITION_UNKNOWN` | falha | Condição para revisão |
| `WF_NEEDS_UNKNOWN` | falha | `needs` inexistente, inválido ou em ciclo |
| `WF_UNREACHABLE` | falha | Job exigido não alcançado no cenário |
| `WF_PUBLISH_UNGATED` | falha | Publicador não aguarda job local alcançado em tag |
| `WF_PERMISSIONS_BROAD` | falha | Escrita além do necessário ou permissões implícitas |
| `WF_PERMISSIONS_MISSING` | falha | Job compartilhado sem a permissão exigida |
| `WF_LOCAL_WRITE` | falha | Job local com escrita |
| `WF_PUBLISH_PATH` | falha | Ação ou comando de escrita ou publicação |
| `WF_PARALLEL_PUBLISHER` | falha | Release compartilhado fora de delivery.yml |
| `WF_LOCAL_CALL_MISSING` | falha | Workflow ou ação local ausente |
| `WF_LOCAL_ACTION_REVIEW` | falha | Ação local não composta |
| `WF_EXTERNAL_CALL` | falha | Workflow externo não inspecionável |
| `WF_SECRETS_INHERIT` | falha | `secrets: inherit` |
| `WF_SECRET_SCOPE` | falha | Secret não previsto ou fora do escopo |
| `WF_ENDPOINTS_MISSING` | falha | `require-endpoints` sem os dois endereços |
| `CI_RUN_PENDING` | aviso | Execução ainda não registrada |
| `CI_RUN_IN_PROGRESS` | aviso | Execução em curso |
| `CI_RUN_MISSING` | falha | Sem execução no SHA após a tolerância |
| `CI_RUN_FAILED` | falha | Execução sem sucesso |
| `CI_RUN_CANCELLED` | falha | Execução cancelada |
| `CI_JOB_MISSING` | falha | Job obrigatório ausente |
| `CI_JOB_SKIPPED` | falha | Job obrigatório pulado |
| `CI_JOB_FAILED` | falha | Job obrigatório sem sucesso |
| `CI_QUERY_FAILED` | falha | Erro ao consultar execuções |

Os códigos `INSTALL_*` da conferência das instalações estão em [instalações](installations.md). Sem `installation`, o projeto com contrato recebe o aviso `INSTALL_UNREGISTERED`, sem mudar o código de saída.

Builds Podman novos aparecem em `new_builds` e resultam em código 1.
