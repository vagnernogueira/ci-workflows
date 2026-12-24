# Retomada de publicação por tag

Este guia cobre uma publicação interrompida no job `publish` de release-cli.yml ou release-web.yml. A retomada acontece só na reexecução da execução original do push da tag, com o mesmo run ID e uma tentativa maior. Um novo push da mesma tag, um workflow_dispatch ou outra execução nunca retomam o rascunho.

Durante a retomada, nada é apagado nem substituído automaticamente. A [limpeza de temporários](artifacts.md) só atua depois da publicação conferida e da execução bem-sucedida. Na retomada, assets, rascunhos, tags de versão no GHCR, aliases, latest e artefatos do Actions ficam como estão. A limpeza de rascunhos antigos é uma decisão separada. O inventário de rascunhos fica com a auditoria.

## Evidência original

Antes de qualquer escrita na release, o job `publish` executa três passos.

1. **Prepare release evidence** confere evento, tag e SHA, monta release/ a partir dos artefatos de build da execução e grava `evidence/evidence-<run>-<tentativa>.json`. Ele só lê do GitHub.
2. **Persist evidence before release writes** envia o arquivo como artefato `delivery-evidence-<run>-<tentativa>`, com retenção de 30 dias e sem sobrescrita.
3. **Read persisted evidence of this run** baixa todas as evidências da execução. A publicação só continua se a evidência da tentativa atual voltar do Actions byte a byte.

A evidência contém repositório, run, tentativa, horário UTC, tag, SHA, plano validado, o manifesto delivery-release.json, o SHA-256 de cada asset (inclusive manifesto e SHA256SUMS), os digests das imagens web e a decisão de latest. O job de escrita não faz checkout nem executa código do projeto. Ele usa só os artefatos da execução e o plano do validate.

A evidência original é a de menor tentativa na execução. Cada tentativa seguinte precisa reproduzir os mesmos campos de identidade: repositório, run, tag, SHA, plano, manifesto, hashes e imagens. Tentativa, horário e decisão de latest podem mudar. Reconstruir manifesto e SHA256SUMS não basta: a tentativa só envia arquivos cujos hashes coincidem com os da evidência original.

O rascunho criado pelo workflow leva no corpo um marcador oculto, que permanece na release publicada.

```text
<!-- delivery-evidence run=<run> attempt=<tentativa original> sha256=<hash da evidência original> -->
```

## Janela de retomada

| Item | Prazo |
| --- | --- |
| Evidência original | 48 horas após sua gravação (`WINDOW` em scripts/release.py). Depois disso o publicador recusa com "Prova expirada" |
| Artefatos de build (`cli-*`, `web-*`) | 2 dias a partir do upload de cada build, sem sobrescrita |
| Artefatos de evidência | 30 dias, para que um bloqueio após a janela seja explícito e analisável |
| Reexecução no Actions | Até 30 dias após a execução inicial e até 50 tentativas, conforme a [documentação do GitHub](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/re-run-workflows-and-jobs) |

Na CLI, os binários são enviados antes da evidência. A retomada termina, na prática, quando o primeiro artefato de build expira, mesmo dentro das 48 horas. Nesse caso o passo de preparação recusa com "Artefatos de build ausentes ou expirados" ou "Matriz incompleta ou inesperada", sem gravar evidência nem escrever na release. No perfil web o publish não baixa artefatos de build, porque as imagens candidatas ficam no GHCR por digest. Nele vale a janela de 48 horas. Se a política do repositório limitar a retenção de artefatos abaixo de 30 dias, a evidência pode sumir antes, e o rascunho deixa de ter vínculo verificável.

## Procedimento

Use um `gh` autenticado com leitura de Actions e releases do consumidor. Substitua `OWNER/REPO`, `TAG`, `RUN` e `JOB`.

1. Localize a execução original da tag e confira evento, SHA, tentativa e conclusão.

   ```sh
   gh run list -R OWNER/REPO --event push --limit 50 \
     --json databaseId,headBranch,headSha,attempt,conclusion,createdAt \
     --jq '.[] | select(.headBranch == "TAG")'
   gh run view RUN -R OWNER/REPO --json event,headBranch,headSha,attempt,conclusion,jobs
   ```

2. Confira a tag viva e o rascunho: marcador, autor, `target_commitish` e estado dos assets.

   ```sh
   gh api repos/OWNER/REPO/commits/refs/tags/TAG --jq .sha
   gh api repos/OWNER/REPO/releases --paginate --jq '.[] | select(.tag_name == "TAG") |
     {id, draft, prerelease, author: .author.login, target_commitish, body,
      assets: [.assets[] | {name, state, digest}]}'
   ```

3. Confira as evidências e os artefatos da execução, com datas de expiração.

   ```sh
   gh api repos/OWNER/REPO/actions/runs/RUN/artifacts --paginate \
     --jq '.artifacts[] | {name, digest, created_at, expires_at, expired}'
   ```

4. Reexecute somente os jobs com falha da execução original. O build não roda de novo e o publish reutiliza os artefatos e as saídas das tentativas anteriores.

   ```sh
   gh run rerun RUN -R OWNER/REPO --failed
   # ou somente o job publish, se ele for o único com falha
   gh run rerun RUN -R OWNER/REPO --job JOB
   ```

   Não use "Re-run all jobs". Com os artefatos ainda válidos, o build falha ao tentar reenviar um nome existente. Depois da expiração, a nova compilação gera outros hashes, e a publicação bloqueia por divergência com a evidência original. Recompilar não prova identidade.

5. Confira o resultado: release publicada, assets com os digests da evidência, `sha256sum -c SHA256SUMS` sobre os arquivos baixados e, no perfil web, as tags de versão no GHCR apontando para os digests do manifesto.

## O que a reexecução confere

1. Evento push da tag, `GITHUB_REF` e `GITHUB_SHA` iguais ao plano.
2. Artefatos de build completos e com hashes conferidos (CLI) ou digests das imagens (web).
3. Tag viva no GitHub apontando para o SHA, antes de gravar a evidência, antes do rascunho, depois dos envios e depois da promoção.
4. Evidência da tentativa devolvida pelo Actions sem alteração.
5. Evidência original da execução com a mesma identidade, dentro da janela, e arquivos em release/ com exatamente os hashes dela.
6. No máximo uma release com a tag, ainda em rascunho, com o marcador desta execução e da evidência original, autor `github-actions[bot]`, nome e pré-release corretos. O rascunho só é retomado em tentativa posterior à evidência original.
7. `target_commitish` igual ao SHA da tag. Se o GitHub devolver um branch, ele precisa ser o branch padrão e conter o SHA segundo a API compare. Outro SHA ou branch é recusado.
8. Assets já presentes: nenhum fora da evidência, todos em estado `uploaded` e com digest igual ao registrado.
9. Envio só dos ausentes, na ordem da evidência, com SHA256SUMS por último. Depois, nova conferência do conjunto completo.
10. Releitura imediatamente antes de promover: assets e digests, tag, lista de releases e rascunho (mesmo ID, ainda rascunho, marcador, canal, autor e `target_commitish`).
11. No perfil web, promoção dos digests da evidência. A tag de versão no GHCR precisa estar ausente ou já apontar para o mesmo digest.
12. No perfil web, depois da promoção e antes de publicar, a mesma releitura do item 10. Se algo mudou, ou se a decisão de mover latest deixou de valer, o job para sem publicar.
13. Publicação do rascunho, com `make_latest` conforme a decisão abaixo.

## Estados cobertos

| Interrupção | Estado deixado | Reexecução dos jobs com falha |
| --- | --- | --- |
| Antes da evidência | Nada no GitHub | Publicação normal |
| Evidência gravada, sem rascunho | Artefato de evidência | Cria o rascunho vinculado à evidência original e segue |
| Rascunho sem assets | Rascunho com marcador | Envia todos os assets |
| Envio parcial | Parte dos assets | Envia só os ausentes |
| Promoção parcial no GHCR | Assets completos e parte das tags de versão | Completa a promoção e mantém as tags que já apontam para o digest |
| Promoção concluída, rascunho não publicado | Tudo promovido | Reaplica as tags com os mesmos digests e publica |
| Release publicada | Nada a retomar | Recusa com "Release já publicada" |

Sem rascunho e sem evidência anterior na execução, por exemplo quando a evidência foi apagada à mão, a tentativa atual passa a ser a original. Nada foi escrito na release, os artefatos da execução não podem ser substituídos enquanto existem e a tag de versão no GHCR só aceita o mesmo digest. Se a evidência anterior existe, qualquer recompilação bloqueia, mesmo sem rascunho.

## Aliases e latest

Na tentativa 1 vale a regra geral: só uma versão estável de componente único, superior às estáveis publicadas do mesmo prefixo, move major, minor e latest no GHCR e o latest da GitHub Release.

Em reexecução, aliases e latest só se movem se a evidência original decidiu movê-los e se, na releitura antes da promoção, nenhuma outra release ou rascunho do mesmo prefixo tiver versão estável igual ou superior. Caso contrário, a reexecução promove só a tag de versão e publica sem latest. Aliases movidos por uma tentativa anterior não são revertidos.

A troca de aliases não é atômica. Se outra versão estável igual ou superior do mesmo prefixo surgir enquanto a promoção web move os aliases, o job recusa com "Decisão de latest alterada durante a promoção" e não publica. Os aliases já movidos ficam como estão. A reexecução dos jobs com falha promove então só a tag de versão e publica sem latest. Na reexecução, rascunhos mais novos também contam.

## Bloqueios

Todos os bloqueios encerram o job antes da escrita seguinte e preservam o que já existe. Decida manualmente fora do workflow. Remover um rascunho ou asset é uma decisão humana separada. Depois dela, a publicação exige reexecução dentro da janela ou uma nova versão.

| Mensagem | Causa provável |
| --- | --- |
| Evento ou SHA divergente | Execução que não é o push original da tag |
| Tag alterada | A tag foi movida ou removida. Mantenha a release como está e prepare outra versão |
| Artefatos de build ausentes ou expirados, Matriz incompleta ou inesperada | Binários expirados ou incompletos. Não recompile na mesma execução |
| Evidência da tentativa não persistida | Upload ou download do artefato de evidência falhou. Reexecute os jobs com falha |
| Evidência divergente da original, Arquivos divergentes da evidência | Recompilação, plano diferente ou arquivos alterados entre os passos |
| Prova expirada | Passaram mais de 48 horas desde a evidência original |
| Mais de uma release para a tag | Rascunhos duplicados |
| Release já publicada | Não há o que retomar |
| Rascunho sem vínculo com a evidência original desta execução | Rascunho de outra execução, criado à mão, com marcador removido ou cuja evidência original não existe mais. Inclui os rascunhos anteriores a este mecanismo |
| Rascunho existente fora de reexecução | Rascunho vinculado encontrado na mesma tentativa que gravou a evidência |
| Rascunho não criado pelo workflow, Rascunho divergente | Autor, nome ou pré-release diferentes do esperado |
| target_commitish divergente, target_commitish sem vínculo verificável | O GitHub devolveu outro SHA ou um branch que não é o padrão ou não contém o SHA |
| Arquivo extra no rascunho | Asset fora da evidência |
| Asset divergente ou incompleto no rascunho | Digest diferente ou envio interrompido em estado diferente de `uploaded` |
| Assets incompletos, Assets enviados divergentes | O conjunto de assets não coincide com a evidência, antes ou depois da promoção |
| Rascunho alterado durante a publicação | O rascunho foi publicado, trocado ou duplicado durante os envios ou a promoção |
| Decisão de latest alterada durante a promoção | Surgiu versão estável igual ou superior enquanto os aliases eram movidos. Reexecute os jobs com falha para publicar sem latest |
| Tag GHCR divergente, Promoção divergente | A tag de versão aponta para outro digest ou a promoção não confirmou o digest |

## Limites

Os ensaios de interrupção antes do envio, após envio parcial e após promoção parcial no GHCR usam simulações de GitHub, GHCR e Actions em tests/test_delivery.py. Um ensaio hospedado de ponta a ponta exige autorização própria. O caller não precisa de permissão nova: upload e download de artefatos usam o token do runner.
