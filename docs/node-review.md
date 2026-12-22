# Revisão de Node.js em PRs

Este documento descreve a matriz de PRs Node de `validate.yml`, o sinal temporário `allow-node-removal` e o comportamento do serviço `scripts/node_updates.py`.

## Quando a matriz roda

Em todo `pull_request`, o validador lê o `delivery.json` da base do PR (`github.event.pull_request.base.sha`), mesmo que o contrato atual omita Node. A base é a referência para todas as decisões abaixo.

| Situação no PR | Resultado |
| --- | --- |
| Adoção: a base não tem `nodeVersion` ou não tem `delivery.json` | Matriz |
| Troca de `nodeVersion` ou de `nodeUpdates` | Matriz |
| Mudança em `.github/workflows/delivery.yml`, inclusive troca do SHA fixado, sem mudança de Node | Matriz |
| `with.all-node-prs: true` no job `validate` | Matriz em todos os PRs Node |
| Projeto sem Node na base e no PR | Sem matriz, sem erro |
| Remoção de `nodeVersion` sem sinal | Recusada |
| Remoção com `allow-node-removal` válido | Matriz sem Node como teste substituto |

A matriz preserva as especializações do contrato. Cada saída principal roda no runner declarado em `runners` (padrão `ubuntu-24.04`), os companheiros de `companions` são gerados e testados no job da saída principal, e o perfil web constrói e testa a imagem local com `make test-image`. Na matriz nativa do llama-cli isso resulta em três jobs: `llama-linux-x64` em Ubuntu com `.sha256` e `skills.tar.gz`, `llama-darwin-arm64` em macOS e `llama-win-x64.exe` em Windows com seus companheiros.

A matriz não publica. O job `node-review` tem somente `contents: read`, não envia artefatos, não faz login no GHCR e não cria releases. Pacotes e imagens ficam no runner. A publicação continua reservada ao push de tag.

## Conferência dos arquivos gerados

`scripts/render.py` define em `FILES` uma única checagem, incorporada em `node-review` e no build de `release-cli.yml` e `release-web.yml`. Toda saída e todo companheiro em `DIST` precisa ser arquivo regular, não vazio e sem link simbólico. Diretório, arquivo vazio, ausente ou link falham com `Arquivo ausente, vazio, link ou não regular: <nome>`, antes do cálculo de SHA256SUMS. O trecho usa apenas bash compatível com Linux, macOS (bash 3.2) e Git Bash no Windows. Altere a regra só em `FILES` e regenere com `make render`.

## Remoção de Node: `allow-node-removal`

Remover `nodeVersion` desativa o `setup-node` e a matriz de PRs Node. Por isso a remoção implícita é recusada. Para uma migração explícita, por exemplo de um projeto que deixou de usar Node:

1. No mesmo PR que remove `nodeVersion` e `nodeUpdates`, acrescente ao job `validate` do caller o sinal com a justificativa.

   ```yaml
   validate:
     uses: vagnernogueira/ci-workflows/.github/workflows/validate.yml@<SHA>
     with:
       allow-node-removal: 'Projeto migrou para Python; make check e a matriz nativa cobrem os pacotes'
   ```

2. Retire `all-node-prs` do caller no mesmo PR. O sinal é recusado se `all-node-prs` continuar `true`.
3. Garanta testes substitutos em `make check`, `make test-package` ou `make test-image`. Com o sinal aceito, a matriz roda sem Node sobre o contrato novo e prova que os pacotes ou imagens continuam sendo gerados e testados.
4. Revise a justificativa no PR. Ela precisa ter de 20 a 500 caracteres em uma linha e aparece em `nodeRemoval` no plano.
5. Depois de integrar, remova o sinal em um PR seguinte. Com a base já sem `nodeVersion`, o sinal deixa de ser comprovado pela base e o validador recusa todo PR que o mantenha.

O sinal só é aceito quando a base tem `nodeVersion` e o PR não tem. Em qualquer outro caso, como projeto que nunca teve Node, contrato que ainda declara Node ou base sem `delivery.json`, ele é recusado como indevido. Push na branch padrão e `workflow_dispatch` não comparam base e ignoram o sinal.

A execução local de `migrate` pela skill project-delivery por si só é invisível à CI. O que conta é o PR com o contrato alterado e o sinal no caller.

## Propostas automáticas (`node_updates.py`)

O histórico considerado tem somente PRs com origem no próprio repositório, branch automática `automation/node-X.Y.Z` (ou `automation/node-X.Y.Z-<12 hex>`) e base igual à branch padrão. A listagem é paginada e ordenada do PR mais recente ao mais antigo. PRs de forks, de outras branches ou para outra base são ignorados.

- Um PR automático aberto bloqueia nova proposta.
- O PR mais recente da versão alvo fechado sem merge recusa somente essa versão. Uma versão mais nova pode ser proposta.
- Se o PR mais recente da versão alvo foi integrado e o contrato voltou para uma versão anterior, a elegibilidade é recalculada e uma nova proposta é aberta. O resultado e o corpo do PR trazem `reverted` com o PR anterior.
- Uma branch existente é reutilizada apenas quando contém exatamente a proposta atual: um commit com o título esperado sobre a branch padrão atual que altera somente `delivery.json`. Caso contrário ela não é tocada e a proposta usa `automation/node-X.Y.Z-<12 primeiros hex da base>`, informada em `branch` e `skipped`. Se também essa branch tiver histórico incompatível, o projeto termina com erro para inspeção.

### Diagnóstico da frota

| Situação | Saída | Código |
| --- | --- | --- |
| Inventário ilegível (arquivo ausente, JSON inválido, `projects` ausente ou não objeto) | `{"inventory": "unreadable"}` | 2 |
| Fontes globais indisponíveis (índice do Node.js ou manifesto do setup-node) | `{"sources": "unavailable", "projects": ...}` | 3 |
| Opções nulas, de tipo inválido ou `pending` não booleano | `status: error` no projeto, os demais seguem | 1 |
| Falha local de um projeto | `status: error` no projeto, os demais seguem | 1 |

A prévia é `make node-updates FLEET=...`, sem escrita. O serviço instalado executa a cópia em `~/.local/share/project-node-updates` com `--apply`.
