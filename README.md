# ci-workflows

Workflows reutilizáveis para projetos mantidos no GitHub.com. A [skill project-delivery](https://github.com/vagnernogueira/agent-skills/tree/main/skills/project-delivery) prepara e diagnostica o consumidor. A validação na CI funciona independentemente da instalação da skill.

## Uso local

Use Linux com Make, Git, Python 3.11+ com venv e Go com suporte a download de toolchains. O validador isolado também funciona em Python 3.10 com jsonschema 4.18+. O setup instala as dependências Python em .venv e actionlint no diretório de binários do Go.

```sh
make setup
make check
make dev
make build-local
make release-plan TAG=cli-v1.2.3
.venv/bin/python scripts/delivery.py validate examples/mixed/delivery.json
.venv/bin/python scripts/delivery.py plan examples/mixed/delivery.json v2.0.0-rc.1
```

O comando validate verifica o contrato. O comando plan seleciona um componente sem consultar Git ou criar uma tag. A verificação de histórico e versão ocorre no workflow. O alvo check executa actionlint, compara os arquivos gerados com as fontes e roda testes isolados. O exemplo de build local gera examples/mixed/dist/tool.pyz.

## Acesso e revisão fixa

1. A origem pública permite chamadas de repositórios públicos e privados. Confira as [regras de acesso do GitHub](https://docs.github.com/en/actions/reference/workflows-and-actions/reusing-workflow-configurations#access-to-reusable-workflows). A visibilidade dos pacotes GHCR deve ser verificada separadamente.
2. No consumidor, permita o uso deste repositório e das actions de checkout e artefatos. Para web, confira se o repositório tem acesso ao pacote GHCR e se a política permite publicar pacotes. Use o GITHUB_TOKEN do próprio consumidor. Nenhum PAT, segredo de VPS ou secrets: inherit é necessário.
3. Escolha um commit revisado que já exista no remoto de ci-workflows. Confira o SHA completo com git rev-parse e a presença dos workflows nessa revisão. No [caller](examples/callers/delivery.yml), substitua todas as ocorrências de SHA_PLACEHOLDER pelos mesmos 40 dígitos hexadecimais. Ajuste branches à branch padrão. Instale o resultado no consumidor em .github/workflows/delivery.yml. Para atualizar, revise a diferença e troque as três referências juntas. Veja [reutilização de workflows](https://docs.github.com/en/actions/how-tos/reuse-automations/reuse-workflows).
4. Proteja a branch padrão, as tags e os arquivos de CI contra alterações não revisadas. Restrinja quem pode criar, mover e remover tags. O caller da revisão marcada define as permissões máximas. Antes da adoção, valide acesso em um repositório de teste isolado usando workflow_dispatch. Uma RC real requer autorização própria.

Exemplo de renderização local para inspeção, no checkout revisado de ci-workflows, após disponibilizar a revisão no GitHub.

```sh
sha=$(git rev-parse HEAD)
git show "$sha:examples/callers/delivery.yml" | sed "s/SHA_PLACEHOLDER/$sha/g"
```

## Contrato v1

O [schema canônico](schemas/delivery.schema.json) define delivery.json na raiz. Veja o [exemplo misto](examples/mixed/delivery.json) e a opção runners para CLI abaixo. O validador também rejeita chaves JSON repetidas, IDs e prefixos duplicados. A branch deve coincidir com a padrão no GitHub. Use um ou mais componentes com prefixos distintos. Cada um declara de 1 a 100 saídas únicas.

| Perfil | Prefixo e tag de exemplo | Fonte de versão | Saídas |
| --- | --- | --- | --- |
| cli | `cli-v1.2.3` | versions/cli.txt contém 1.2.3 | tool.pyz e tool.tar.gz |
| web | `v2.0.0-rc.1` | versions/site.txt contém 2.0.0-rc.1 | backend e frontend |

A versão em versions/&lt;id&gt;.txt é X.Y.Z ou X.Y.Z-rc.N com N positivo, sem zeros à esquerda. O comprimento máximo da tag é 128. O arquivo deve ser regular e versionado. Para um projeto só CLI ou só web, mantenha um componente, remova o job do outro perfil no caller e ajuste os alvos do [Makefile consumidor](examples/mixed/Makefile). Um perfil único também aceita várias saídas.

## Eventos e permissões

Os três workflows usam workflow_call sem inputs obrigatórios nem secrets adicionais. validate.yml expõe plan em JSON. A revisão de código vem do evento GitHub, nunca de uma entrada manual.

| Evento | Comportamento |
| --- | --- |
| PR, inclusive Dependabot | Valida o contrato e roda make check na revisão do PR com leitura |
| Push na branch padrão | Valida também commits diretos |
| workflow_dispatch, inclusive sobre tag | Apenas validação |
| Push de tag | Cada workflow de release invoca validate.yml na mesma revisão e só o perfil selecionado constrói |
| Remoção de tag | Ignorada pelo caller |

A validação da tag busca o histórico, compara HEAD, commit da tag e SHA do evento e confirma ancestralidade na branch padrão. Cada release aguarda o próprio make check, inclusive se o push da branch ainda estiver rodando. Em projeto misto ambos os perfis repetem a validação. Os jobs com código do consumidor têm leitura. Apenas o estágio de imagens escreve pacotes e apenas o publicador escreve releases. Nenhum dos dois faz checkout do consumidor.

### CLI

Cada arquivo tem uma entrada na matriz. O padrão é ubuntu-24.04. Implemente make package e make test-package com COMPONENT, VERSION, OUTPUT e DIST. O primeiro gera exatamente DIST/OUTPUT e o segundo testa o pacote. O exemplo empacota Python com zipapp e tar e testa a ajuda em diretório temporário. Para binários, implemente compilação cruzada e testes apropriados ao destino. Para wheels e dependências específicas de ABI, prepare por plataforma o pacote instalável e valide em ambiente limpo.

Para compilar e testar nativamente, inclua no componente CLI um mapa opcional de arquivo para runner hospedado. Cada chave deve existir em outputs. Apenas ubuntu-24.04, windows-2025 e macos-15 são aceitos. O perfil web permanece em Ubuntu.

```json
{
  "id": "cli", "profile": "cli", "tagPrefix": "cli-v",
  "outputs": ["tool-linux", "tool.exe", "tool-macos"],
  "runners": {"tool.exe": "windows-2025", "tool-macos": "macos-15"}
}
```

Os dois alvos Make rodam no sistema escolhido. Use nomes distintos por destino e ferramentas disponíveis nesse runner. No Windows, DIST usa barras normais com letra de unidade. Para receitas POSIX, selecione `SHELL := bash.exe` no Makefile do Windows. A validação geral e a publicação continuam em Ubuntu.

O workflow calcula SHA-256 por arquivo, baixa o conjunto, verifica nomes, quantidade e hashes e acrescenta delivery-release.json e SHA256SUMS. Use arquivos compactados se precisar preservar permissões de execução.

### Web

Cada saída usa Dockerfile.&lt;output&gt; com contexto na raiz. A matriz exporta imagens em arquivos Docker. Depois da conferência do conjunto, skopeo envia candidatos para ghcr.io/owner/repo/id/output com tag run-ID-TENTATIVA. Um job de leitura baixa cada imagem por digest e executa make test-image com COMPONENT, VERSION, OUTPUT e IMAGE. O teste deve usar a referência recebida.

A promoção é a publicação de **um manifesto completo** na GitHub Release. delivery-release.json contém componente, versão, SHA, URL da execução e mapa de imagens por digest. A CI promove os digests testados para a tag da versão. Em componente único estável mais recente, atualiza também major, minor e latest. A troca de aliases entre imagens não é atômica. Para consumir o conjunto, use o manifesto. Uma falha pode deixar candidatos no GHCR. Preserve os digests referenciados por releases ao aplicar políticas de limpeza.

### Publicação e recuperação

O publicador confere a tag no GitHub antes de criar o rascunho e novamente antes da promoção. Compara os digests de todos os assets enviados com os locais. Uma RC é pré-release. Apenas uma versão estável de projeto com componente único e superior às estáveis anteriores do mesmo prefixo pode mover o latest da GitHub Release. Em projetos mistos use sempre a tag explícita. A publicação é serializada por repositório.

No consumidor, espere a publicação terminar antes de alterar .github/workflows/ na branch padrão, inclusive ao atualizar o SHA do caller. Se a revisão marcada acrescenta ou modifica workflows em relação à branch padrão, a [API de releases](https://docs.github.com/en/rest/releases/releases#create-a-release) pode recusar a criação ou atualização com 403 ou 404. O GITHUB_TOKEN não pode receber permissão de escrita em workflows. Confira a diferença com `git diff origin/main <tag> -- .github/workflows/` e inspecione eventuais rascunhos. Se a configuração avançou, prepare uma nova RC na revisão atual e mantenha a tag anterior intacta.

Antes de qualquer escrita na release, o publicador grava e persiste como artefato do Actions a evidência da tentativa, com plano, manifesto, hashes dos assets e digests das imagens. O rascunho leva um marcador com run, tentativa original e hash dessa evidência. Uma publicação interrompida só é retomada ao reexecutar os jobs com falha da execução original da tag, dentro de 48 horas e enquanto os artefatos de build existirem: a tentativa confere evidência, marcador, autor `github-actions[bot]`, `target_commitish` e assets, envia só o que falta e promove. Release publicada, outra execução, rascunho sem marcador, tag movida ou recompilação bloqueiam sem apagar nem substituir nada. Siga o [guia de retomada](docs/recovery.md) e não use "Re-run all jobs".

## VPS

O [exemplo de operação](examples/mixed/vps.py) é independente da CI. No diretório do exemplo adaptado ao consumidor, o operador usa gh autenticado para leitura da release e Docker com acesso de leitura ao GHCR e Compose v2. O comando `make run REPO=conta/projeto VERSION=2.0.0` altera serviços. Ele confere o checksum e a identidade do manifesto, exige os dois digests, baixa ambas as imagens e então aplica o Compose com espera pelos healthchecks. O exemplo usa portas locais 18000 e 18001 e projeto delivery-example. Ajuste o isolamento antes de operar.

Use `make status` para inspecionar e `make rollback REPO=conta/projeto VERSION=1.9.0` para reaplicar uma versão anterior publicada e compatível. O Compose não garante reversão automática nem desfaz migrações de dados. Checksum verifica integridade e pressupõe confiança no repositório de origem.

## Manutenção

Edite scripts/, schemas/ e os templates em workflows/. Execute `make render` e `make check`. Versione também os YAML gerados em .github/workflows/. A incorporação do código Python fixa o validador com o workflow e evita buscar scripts privados durante a execução. self-test.yml valida este repositório em PR e push na main.

Os testes locais usam Git temporário, pacotes reais do exemplo e simulações de GitHub, GHCR e Compose. A execução hospedada, o acesso entre repositórios, o push de imagens e uma publicação de ponta a ponta dependem de ensaio autorizado.

## Interface de entrega

Execute `make help` para listar e documentar cada alvo público em uma linha `alvo - descrição`. Declare os alvos públicos na raiz e preserve as opções da tecnologia. A CI confere a saída e os alvos de cada perfil antes de `make check`.

No componente CLI, declare todos os arquivos em `outputs`. Com `"companions": {"tool.sha256":"tool", "skills.tar.gz":"tool"}` a matriz chama `package` uma vez para `tool` e testa cada arquivo no mesmo runner. Gere o arquivo complementar na mesma pasta DIST. A CI gera e confere o arquivo com sufixo .sha256 associado ao principal e cria SHA256SUMS para a release. Atribua runners apenas aos principais. Arquivos independentes continuam em jobs próprios.

No componente web, `"imageLayout":"root"` preserva ghcr.io/owner/repo quando há uma única imagem web. Por padrão, use o caminho por componente e saída. O caller pode enviar `packages-token` como secret para BuildKit (id GITHUB_TOKEN). Com o input `require-endpoints: true` envie também os secrets `frontend-http` e `frontend-ws`. Os endereços chegam como VITE_API_URL e VITE_WS_URL e ficam públicos no frontend. Nunca use credenciais nesses endereços. O job de publicação web requer packages write e contents write.

## Governança

Veja a [economia de cota e limpeza de temporários](docs/artifacts.md) para a prévia, a conferência de releases e o serviço do VPS.

Execute `make audit FLEET=/caminho/fleet.json` com gh autenticado para leitura dos repositórios. O auditor inspeciona a revisão remota sem executar código dos projetos. A [documentação da auditoria](docs/audit.md) descreve o inventário, a política de referências, a transição de versões, os cenários dos workflows, a verificação da CI e os códigos do relatório. Exemplo de configuração local:

```json
{"podman":true,"workflow":{"target":{"sha":"7a4e8f142a06b9796cf9f5180f28ba83dec7abbd","version":"legacy"},"accepted":[]},"projects":{"owner/app":{"containers":{"site":"app"}},"owner/cli":{"pending":true}}}
```

Registre cada novo projeto no inventário. A política `workflow` define o SHA aprovado e versões anteriores aceitas com prazo; sem ela, a auditoria termina com erro de configuração. O mapa containers associa cada saída web ao nome local. Use pending durante a migração e remova ao adotar. O relatório JSON separa falhas e avisos com códigos estáveis e destaca alvos, ajuda, contrato, pins, comportamento dos workflows, execução da CI no SHA, jobs locais, versões, tags, SHA, hashes fornecidos pelo GitHub, manifesto, imagens, contêineres mapeados e rascunhos. Para cada job especializado, documente `- delivery-exception nome-do-job - motivo técnico detalhado` fora do bloco gerenciado em AGENTS.md. O código de saída 1 indica desvio, erro de consulta ou build Podman a investigar; o código 2 indica inventário inválido. Pendências planejadas permanecem visíveis.

No VPS com checkout em ~/ci-workflows, use `make setup`, configure ~/.config/project-delivery/fleet.json e instale as duas unidades em systemd/ no gerenciador do usuário. Ative com `systemctl --user enable --now project-delivery-audit.timer`. Consulte `journalctl --user -u project-delivery-audit.service`. O timer verifica diariamente às 07h15 de São Paulo. A opção podman pesquisa os eventos disponíveis da conta nos últimos sete dias. Para separar histórico anterior à ativação, defina monitorFrom em ISO 8601 com fuso. Eventos não provam qual projeto iniciou o build. Confira o ID da imagem antes de atribuir responsabilidade. Não há correção, publicação nem reinício automático.

### Guias e alvos vigentes

| Assunto | Guia | Alvos |
| --- | --- | --- |
| Auditoria da frota, política de pins e transição de versões | [docs/audit.md](docs/audit.md) | `make audit FLEET=...` |
| Instalações do VPS comparadas com as releases | [docs/installations.md](docs/installations.md) | `make audit FLEET=...` (campo `installation`) |
| Pins de ci-workflows nos consumidores e registro de compatibilidade | [docs/workflow-updates.md](docs/workflow-updates.md) | `make workflow-updates FLEET=... [REPOS=...]`, `make workflow-prs FLEET=... REPOS=...` |
| Atualização de Node.js, matriz de PRs e `allow-node-removal` | [docs/node-review.md](docs/node-review.md) | `make node-updates FLEET=...`, `make node-prs FLEET=...`, `make install-node-updates` |
| Monitoramento das rotinas e avisos | [docs/monitoring.md](docs/monitoring.md) | `make monitor-status`, `make monitor-check`, `make monitor-receiver`, `make install-monitor` |
| Retomada de publicação por tag | [docs/recovery.md](docs/recovery.md) | Reexecução dos jobs com falha no Actions |

As prévias (`audit`, `node-updates`, `workflow-updates`, `monitor-status`) só leem. Os alvos `node-prs` e `workflow-prs` abrem PRs nos consumidores, e os alvos `install-*` alteram unidades do systemd do usuário. Use todos eles a partir do checkout `~/ci-workflows` sincronizado com a main.

### Cota do GitHub Actions

No VPS, use `make install-usage` na main limpa e sincronizada. O serviço `project-usage` consulta apenas os repositórios privados do titular autenticado em `gh` no GitHub.com. Usa somente leitura, sem executar Actions, alterar orçamentos ou enviar mensagens. Acompanhe com `systemctl --user status project-usage.timer` e `journalctl --user -u project-usage.service`. Para interromper, use `systemctl --user disable --now project-usage.timer`.

Confira `make usage` toda semana e antes de publicar uma série de versões. O serviço amostra os artefatos ativos a cada hora. Atualiza o custo estimado dos jobs no início de cada semana e de cada mês em UTC. O estado em `~/.local/state/project-usage/usage.json` guarda só contagens, horários, titular e totais do mês observado. Em caso de falha na coleta, confira a data da última amostra e os registros do serviço.

- Revise o ritmo das entregas ao atingir 0,35 GB-mês projetados ou US$ 9 em execução. O campo `review` sinaliza esses limites internos. No [painel da conta](https://github.com/settings/billing), confira os valores efetivos e preserve o bloqueio do excedente pago e os avisos de 90% e 100%. Ao detectar recusa por cota, suspenda uploads e siga o procedimento de project-delivery.
- `sampled_gb_month` soma o tamanho observado em cada hora e divide pelas horas do mês. `projected_gb_month` acrescenta a projeção do tamanho atual até o fim do mês. `missing_hours` conta horas passadas sem amostra. Os totais são parciais, especialmente no primeiro mês. Podem faltar arquivos entre amostras, Packages e dados anteriores à instalação.
- `compute.estimated_usd` usa as [tarifas de runners padrão](https://docs.github.com/en/billing/reference/actions-runner-pricing) de dezembro de 2026 e arredonda cada job alocado e concluído ao minuto superior. Conta tentativas pelo início do job, inclusive reexecuções, e exclui a execução dinâmica do Dependabot. Confira `unknown_jobs`, alterações de tarifa e execuções excluídas ao comparar com a fatura.

### Registro de compatibilidade e primeira homologação

Cada versão homologada de ci-workflows é uma tag estável `vX.Y.Z` cuja release traz o asset `delivery-compatibility.json`. O registro diz com que contrato, skill project-delivery, workflows, inputs, secrets e permissões a versão é compatível, e quais pins legados podem migrar para ela até um prazo. `scripts/compatibility.py` gera e valida o registro, e `scripts/workflow_updates.py` só propõe PRs para um alvo com registro publicado e conferido. Os campos estão em [docs/workflow-updates.md](docs/workflow-updates.md#registro-de-compatibilidade).

A primeira homologação sai do pin `legacy` (`7a4e8f142a06b9796cf9f5180f28ba83dec7abbd`), usado pelos seis consumidores atuais:

1. Integre a revisão candidata na main e confirme o self-test nela. Anote o SHA completo.
2. Gere e valide o registro sem escrever no GitHub. `--caller-change-review` só entra com a prova: `MATRIX_RUN` é a execução, nesta revisão, em que um PR que só troca o SHA do caller rodou os jobs `node-review`. Sem essa prova o campo fica `false` e os consumidores Node ficam `blocked`, salvo `with.all-node-prs: true`.

   ```sh
   review=()
   if [ -n "${MATRIX_RUN:-}" ]; then
     review=(--caller-change-review --evidence "caller-review=$MATRIX_RUN")
   fi
   .venv/bin/python scripts/compatibility.py generate --version v1.0.0 --sha "$SHA" \
     --skill-commit "$SKILL" --skill-repo ~/agent-skills \
     --accepted "legacy=7a4e8f142a06b9796cf9f5180f28ba83dec7abbd@2027-01-31T00:00:00Z" \
     --evidence self-test=https://github.com/vagnernogueira/ci-workflows/actions/runs/ID \
     "${review[@]}" > "$HOME/tmp/homologacao/delivery-compatibility.json"
   .venv/bin/python scripts/compatibility.py validate "$HOME/tmp/homologacao/delivery-compatibility.json" \
     --version v1.0.0 --sha "$SHA" --git
   ```

3. Confira a aplicabilidade antes de publicar: rode a prévia com o registro local e uma cópia temporária do inventário cujo `workflow` já aponte para o alvo novo, sem tocar o inventário real.

   ```sh
   .venv/bin/python scripts/workflow_updates.py "$HOME/tmp/homologacao/fleet.json" \
     --record "$HOME/tmp/homologacao/delivery-compatibility.json"
   ```

4. Com autorização própria, crie a tag `v1.0.0` no SHA e publique a release estável com o registro como asset.
5. No inventário real, mova `workflow.target` para `{"sha": "$SHA", "version": "v1.0.0"}` e mantenha `legacy` em `accepted` com `until` `2027-01-31T00:00:00Z`. Atualize as cópias instaladas com `make install-node-updates` e `make install-monitor`.
6. Rode `make workflow-updates`. Abra os PRs em ondas com `make workflow-prs REPOS=...`: primeiro llama-cli, skillctl e logzord, depois xticket, aave-cli e coingecko-cli, só após a CI completa do piloto.
7. Aceite com uma segunda prévia sem duplicatas (`open` ou `current`) e `make audit` sem achados. Depois do prazo, remova `legacy` de `accepted`.

## Node.js por repositório

Para projetos Node, acrescente `"nodeVersion": "24.24.0"` na raiz de delivery.json, ao lado de branch. Escolha a versão exata X.Y.Z compatível com o projeto e os runners. O intervalo engines.node do package.json continua descrevendo o suporte aos usuários. Repositórios sem Node omitem nodeVersion. A auditoria aponta package.json na raiz sem essa escolha.

O plano validado leva a versão a make check, package, test-package, build web e test-image, inclusive em Windows e macOS. O workflow usa actions/setup-node fixado por SHA, desativa o cache automático e confere process.versions.node antes de executar o projeto. A versão entra no manifesto da nova release. O job de publicação não instala ferramentas do projeto. Para atualizar, altere o contrato em uma revisão validada, sem editar os YAML gerados nem instalar um segundo Node no Makefile.

No Dockerfile, declare ARG NODE_VERSION para receber o valor de build. O projeto decide como selecionar a imagem de runtime. Jobs extras que precisam de Node devem ler o mesmo campo. Para reproduzir localmente, use `nvm install "$(node -p 'require("./delivery.json").nodeVersion')"` antes de make check.

### Atualizações automáticas do Node.js

Em projetos Node, registre também a política na raiz do contrato. Exemplo de campos de `delivery.json` para acompanhar a série 24.

```json
{
  "nodeVersion": "24.24.0",
  "nodeUpdates": "minor"
}
```

| nodeUpdates | Versões propostas |
| --- | --- |
| `minor` | Correções e novas versões secundárias dentro do mesmo major |
| `patch` | Somente correções dentro do mesmo major e minor |
| `manual` | Nenhum PR automático |

A omissão equivale a `manual` por compatibilidade, mas a auditoria solicita uma escolha explícita. Sem Node, omita os dois campos. A troca de major requer uma decisão no projeto. O robô não atualiza npm, Bun, dependências ou o runtime interno de Actions.

O serviço consulta [Node.js](https://nodejs.org/dist/index.json) e o [manifesto do setup-node](https://github.com/actions/node-versions/blob/main/versions-manifest.json). Escolhe a maior versão estável permitida que esteja disponível nas plataformas necessárias. Lê a branch padrão pelo GitHub, ignora entradas `pending` e altera apenas `nodeVersion` em `automation/node-X.Y.Z`. Considera só PRs automáticos do próprio repositório para a branch padrão. Aguarda o PR aberto anterior, respeita o fechamento sem integração da mesma versão e volta a propor uma versão integrada e depois revertida, sinalizando a reversão. Uma branch existente com histórico diferente nunca é sobrescrita: a proposta usa `automation/node-X.Y.Z-<base>`. Nenhuma ação de merge, tag ou deploy faz parte do serviço.

PRs que adotam Node, mudam a versão ou a política ou alteram `.github/workflows/delivery.yml` executam `make check` e a matriz de pacotes nativos ou de imagens locais com os testes definidos no Makefile. Use `with.all-node-prs: true` em `validate` para executar essa matriz em todos os PRs Node. A remoção de `nodeVersion` é recusada, salvo migração explícita com o sinal temporário `allow-node-removal` no caller, retirado após a integração. Veja o [guia da revisão Node](docs/node-review.md). Para imagens que consomem pacotes privados, disponibilize `packages-token` em `validate` somente em PRs internos confiáveis. As imagens e os pacotes desses testes ficam nos runners. A publicação permanece exclusiva das tags.

### Operação no VPS

Use o mesmo inventário da auditoria em `~/.config/project-delivery/fleet.json`. A identidade de `gh` no host precisa de leitura dos repositórios e escrita de conteúdo e PRs nos adotantes automáticos. PRs dessa identidade disparam a CI normal. Não instale outro atualizador do mesmo campo. O serviço não executa código dos consumidores.

```sh
cd ~/ci-workflows
make node-updates FLEET="$HOME/.config/project-delivery/fleet.json"  # prévia
make install-node-updates  # após sincronizar main, preparar .venv e validar a revisão
systemctl --user start project-node-updates.service
journalctl --user -u project-node-updates.service -n 60
systemctl --user list-timers project-node-updates.timer
```

O instalador copia a revisão para `~/.local/share/project-node-updates`. Reinstale após mudanças no serviço, no validador ou no schema. O timer persistente executa diariamente às 06h15 de São Paulo. Mantenha a sessão de usuário systemd disponível após logout. Para pausar a frota, use `systemctl --user disable --now project-node-updates.timer`. Para um só projeto, escolha `manual` no contrato. `make node-prs FLEET=...` aplica a rotina sob demanda, inclusive em um inventário isolado. Falhas e opções inválidas de um projeto são registradas e a execução termina com código 1, sem impedir a verificação dos demais. Inventário ilegível termina com código 2 e fontes globais indisponíveis com 3.
