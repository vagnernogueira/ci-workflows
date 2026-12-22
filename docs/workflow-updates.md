# Atualização dos pins de ci-workflows

`scripts/workflow_updates.py` propõe por PR, em cada consumidor, a troca do SHA de ci-workflows em `.github/workflows/delivery.yml` para a versão homologada da frota. `scripts/compatibility.py` gera e valida `delivery-compatibility.json`, o registro publicado na release central que diz com quem essa versão é compatível. O atualizador termina ao relatar os PRs e as verificações. Não faz merge, tag, release nem deploy.

## Política da frota

O alvo e as versões aceitas vêm de `fleet.workflow`, no mesmo inventário da auditoria (`~/.config/project-delivery/fleet.json`). O formato e a classificação dos pins são os de `scripts/policy.py`, que o atualizador reutiliza.

```json
{
  "workflow": {
    "target": {"sha": "<40 hex>", "version": "v1.0.0"},
    "accepted": [{"sha": "<40 hex>", "version": "legacy", "until": "2027-01-31T00:00:00Z"}]
  },
  "projects": {"owner/app": {}, "owner/wip": {"pending": true}}
}
```

- `version` é um rótulo, como `legacy` ou `v1.0.0`. `until` é ISO 8601 em UTC e o pin vale enquanto o horário atual for anterior a ele.
- Só um alvo `vX.Y.Z` com release estável publicada gera PRs. Com um rótulo como `legacy` a execução é informativa: quem está no alvo fica `current`, quem está em pin aceito fica `waiting`.
- Releases estáveis mais novas que o alvo e ausentes da política aparecem em `unapproved`, com a indicação de registro publicado. Nenhum PR é aberto para elas.

## Registro de compatibilidade

| Campo | Conteúdo |
| --- | --- |
| `version`, `sha` | Tag `vX.Y.Z` estável e o SHA completo do commit marcado |
| `schemaVersions` | Versões de `delivery.json` aceitas, lidas do schema da revisão, hoje `[1]` |
| `skillCommit` | SHA completo de agent-skills com a skill project-delivery correspondente |
| `workflows` | Nomes de arquivo, como `validate.yml`, `release-cli.yml` e `release-web.yml` |
| `requirements.calls` | Por workflow, os inputs e secrets aceitos (`true` quando obrigatórios) e as permissões que o caller precisa conceder, derivados dos YAML da revisão |
| `requirements.callerChangeReview` | `true` só quando `validate.yml` dessa revisão roda a matriz de pacotes ou imagens em PR que muda o caller (etapa B) |
| `accepted` | Pins legados `{sha, version, until}` que podem migrar para esta versão, anteriores a ela |
| `evidence` | Links `https` com nome curto, como a execução do self-test e o PR piloto |

O validador recusa registro parcial, campo extra, chave JSON repetida, tipo ou valor fora do formato, SHA abreviado, versão RC, `accepted` igual ou posterior à versão e evidência sem `https`.

```sh
# MATRIX_RUN: execução de validate, nesta revisão, em que um PR que só troca o SHA do caller
# rodou os jobs node-review. Deixe vazio enquanto não houver essa prova.
review=()
if [ -n "${MATRIX_RUN:-}" ]; then
  review=(--caller-change-review --evidence "caller-review=$MATRIX_RUN")
fi
.venv/bin/python scripts/compatibility.py generate --version v1.0.0 --sha "$SHA" \
  --skill-commit "$SKILL" --skill-repo ~/agent-skills \
  --evidence self-test=https://github.com/vagnernogueira/ci-workflows/actions/runs/ID \
  --accepted "legacy=$LEGACY@2027-01-31T00:00:00Z" "${review[@]}" > delivery-compatibility.json
.venv/bin/python scripts/compatibility.py validate delivery-compatibility.json --version v1.0.0 --sha "$SHA" --git
```

Rode no checkout de ci-workflows. `generate` confere que o SHA existe e que uma tag local de mesma versão aponta para ele. `--git` refaz a derivação a partir da revisão e recusa divergências. `--caller-change-review` não pode ser derivado da revisão: só entra com a prova da matriz, que fica registrada em `evidence` como `caller-review`. Antes de publicar, confira esse link e `requirements.callerChangeReview`. Sem a prova o campo fica `false` e os consumidores Node ficam `blocked`, salvo `with.all-node-prs: true`. O registro vai como asset da release `vX.Y.Z`. O atualizador só o aceita se a release for estável, o digest informado pelo GitHub conferir com o download, a tag apontar para `workflow.target.sha` e os rótulos coincidirem com os da política.

## Prévia e PRs

```sh
make workflow-updates FLEET="$HOME/.config/project-delivery/fleet.json"
make workflow-updates FLEET=... REPOS="owner/llama-cli owner/skillctl"
make workflow-prs FLEET=... REPOS="owner/llama-cli"
.venv/bin/python scripts/workflow_updates.py "$FLEET" --record delivery-compatibility.json
```

A prévia é o padrão e cobre todo o inventário, exceto projetos `pending`. `--apply` exige ao menos um `--repo` e abre PRs só nesses projetos. `--record` usa um registro local e vale apenas na prévia.

| Status | Significado |
| --- | --- |
| `current` | Todas as referências já estão no alvo |
| `planned` | Proposta pronta na prévia, com branch, título, referências, `comments` (`updated` e `added`) e verificação esperada |
| `created` | Branch enviada e PR aberto, com as verificações iniciais |
| `open` | Já existe PR automático aberto, inclusive de outro alvo (`proposal`). Nada é duplicado |
| `declined` | O último PR do alvo foi fechado sem merge. A recusa é respeitada |
| `reverted` | O último PR do alvo foi integrado e o pin voltou depois, fora do atualizador. Sem nova proposta até decisão do operador |
| `migrate` | Contrato, interface ou SHA de origem desconhecido. Encaminhe à skill `project-delivery` |
| `blocked` | A CI não validaria a troca (veja abaixo) |
| `waiting` | Alvo sem release homologada |
| `pending`, `error` | Projeto pendente no inventário ou falha local. As demais entradas seguem |

Saídas: 0 sem erro de projeto, 1 com algum `error`, 2 inventário ou política ilegível, 3 registro indisponível ou divergente. Erros por projeto aparecem em `reason`. Achados da política vêm em `findings` com os códigos de `policy.py`.

## Regras da proposta

1. Todas as referências centrais do caller precisam usar o mesmo SHA completo. O pin precisa estar em `accepted` dentro do prazo e no `accepted` do registro alvo, também no prazo. A exceção é a reversão: um pin aceito com versão maior que o alvo volta para o alvo sem depender do registro antigo.
2. `delivery.json` deve ser válido no contrato v1, ter a branch padrão e um `schemaVersion` de `schemaVersions`. O Makefile precisa expor a interface de cada perfil, com a mesma checagem da auditoria.
3. O caller precisa chamar exatamente uma vez `validate.yml` e o release de cada perfil declarado no contrato, como na auditoria de `behavior.py`. Chamada repetida, release de perfil sem componente e workflow fora do registro vão para migração. Cada chamada passa apenas inputs e secrets conhecidos (incluindo os obrigatórios), sem `secrets: inherit`, e concede as permissões de `requirements.calls`. Jobs que não chamam ci-workflows ficam intactos.
4. Todo pin proposto termina com o comentário gerenciado `# vX.Y.Z` da versão alvo. Um comentário existente nesse formato precisa corresponder à versão de origem e só a versão muda (`comments.updated`). Uma linha sem comentário recebe ` # vX.Y.Z` logo após o SHA ou a aspa final, antes dos espaços e do fim de linha originais (`comments.added`). É o caso da primeira migração dos callers legados. Um comentário de terceiros na linha do pin não é alterado: como a posição da versão fica ambígua, a proposta vai para migração. Um comentário que cite versão fora do formato também vai, mesmo sem troca. Repetir a prévia sobre o resultado dá `current`. A versão seguinte só atualiza os comentários, sem duplicá-los.
5. Só os 40 caracteres do SHA e os comentários gerenciados mudam. O YAML resultante deve ser igual ao original com as referências trocadas, e cada linha central precisa terminar com o SHA e a versão do alvo. Fim de linha (inclusive CRLF), aspas, espaços, modo do arquivo, comentários de outras linhas e jobs próprios (relatados em `exceptions`) ficam como estão.

### Validação do PR só de SHA

Por padrão, um PR que só muda o SHA não dispara a matriz Node.

| Consumidor | Condição | Resultado |
| --- | --- | --- |
| Com `nodeVersion` | `callerChangeReview: true` no registro | `matrix` |
| Com `nodeVersion` | `with.all-node-prs: true` no job `validate` do caller | `matrix` |
| Com `nodeVersion` | Nenhuma das duas | `blocked`, sem PR |
| Sem Node | Não há matriz de PR | `check`: `make check` no PR, pacotes e imagens na próxima RC |

As verificações relatadas contam as execuções `node-review`. Os jobs só têm leitura e não publicam.

### Branches, concorrência e repetição

- Há no máximo um PR automático aberto por consumidor, em `automation/ci-workflows-vX.Y.Z`, do próprio repositório e com base na branch padrão. PRs de fork ou para outra base não contam.
- Uma branch existente só é reutilizada se tiver um único commit com o título esperado sobre a base atual e a mesma árvore. Caso contrário a proposta usa `automation/ci-workflows-vX.Y.Z-<12 hex da base>` e lista a anterior em `skipped`. Se as duas divergirem, o projeto termina com erro para inspeção.
- Antes de escrever, o atualizador confere de novo a branch padrão e relê o histórico de PRs automáticos com a mesma política da primeira leitura. Se a base avançou, nada é enviado. Se no intervalo surgiu um PR aberto, uma recusa ou um merge do alvo, o resultado é `open`, `declined` ou `reverted` com `changed: true`, sem push nem PR. O push não usa `+` nem `--force`, então uma branch criada por terceiros nesse intervalo é recusada pelo servidor. Se o push já ocorreu e a criação do PR falhou, a próxima execução reutiliza a branch.
- PRs abertos de pessoas que também alteram o caller aparecem em `concurrent` e no corpo do PR.

## Segurança

- Conteúdo é lido e gravado só por Git SSH (`protocol.allow=never` com `protocol.ssh.allow=always`), em repositório vazio temporário: fetch raso da branch padrão, leitura dos blobs, nova árvore por índice temporário, `commit-tree` e push. Não há checkout, hooks (`core.hooksPath=/dev/null`), fsmonitor, filtros nem assinatura interativa. O `gh` do VPS, sem escopo `workflow`, basta, porque a API serve apenas para metadados, PRs, verificações e o download do registro.
- Nenhum arquivo do consumidor é executado. O YAML usa carregador seguro e o contrato é validado em memória.
- Os temporários seguem `TMPDIR`. No VPS, aponte-o para uma subpasta de `~/tmp`.

## Ondas e aceite

1. Comece por llama-cli, skillctl e Logzord. Passe para xticket, aave-cli e coingecko-cli só depois da CI completa no PR piloto e do push pós-integração revisado.
2. Aceite: uma segunda prévia sem diferenças nem duplicatas (`open` ou `current`), exceções preservadas e as seis referências verificadas.
3. Em regressão, pare de rodar `--apply` e volte `workflow.target` para o SHA anterior aceito, mantendo o SHA regressivo em `accepted` com prazo. A prévia passa a propor a reversão (`(reversão)` no título). Abra os PRs e confira a nova CI. Se o anterior for um rótulo sem release, como `legacy`, reverta manualmente o PR integrado.
