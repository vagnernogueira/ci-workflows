# Contrato do consumidor

[Arquitetura](../ARCHITECTURE.md) · [README](../../README.md)

O [schema](../../schemas/delivery.schema.json) e o [validador](../../scripts/delivery.py) definem a entrada. O [caller de exemplo](../../examples/callers/delivery.yml) fica no consumidor após adaptação. Os alvos de empacotamento e teste descritos aqui pertencem ao Makefile desse consumidor.

Revise ao mudar o schema, os parâmetros dos alvos, a política de Node.js ou os inputs do caller.

## Contrato v1

O [schema canônico](../../schemas/delivery.schema.json) define delivery.json na raiz. Veja o [exemplo misto](../../examples/mixed/delivery.json) e a [matriz CLI](publicacao.md#cli). O validador também rejeita chaves JSON repetidas, IDs e prefixos duplicados. A branch deve coincidir com a padrão no GitHub. Use um ou mais componentes com prefixos distintos. Cada um declara de 1 a 100 saídas únicas.

| Perfil | Prefixo e tag de exemplo | Fonte de versão | Saídas |
| --- | --- | --- | --- |
| cli | `cli-v1.2.3` | versions/cli.txt contém 1.2.3 | tool.pyz e tool.tar.gz |
| web | `v2.0.0-rc.1` | versions/site.txt contém 2.0.0-rc.1 | backend e frontend |

A versão em versions/&lt;id&gt;.txt é X.Y.Z ou X.Y.Z-rc.N com N positivo, sem zeros à esquerda. O comprimento máximo da tag é 128. O arquivo deve ser regular e versionado. Para um projeto só CLI ou só web, mantenha um componente, remova o job do outro perfil no caller e ajuste os alvos do [Makefile consumidor](../../examples/mixed/Makefile). Um perfil único também aceita várias saídas.

## Interface de entrega

Execute `make help` para listar e documentar cada alvo público em uma linha `alvo - descrição`. Declare os alvos públicos na raiz e preserve as opções da tecnologia. A CI confere a saída e os alvos de cada perfil antes de `make check`.

No componente CLI, declare todos os arquivos em `outputs`. Com `"companions": {"tool.sha256":"tool", "skills.tar.gz":"tool"}` a matriz chama `package` uma vez para `tool` e testa cada arquivo no mesmo runner. Gere o arquivo complementar na mesma pasta DIST. A CI gera e confere o arquivo com sufixo .sha256 associado ao principal e cria SHA256SUMS para a release. Atribua runners apenas aos principais. Arquivos independentes continuam em jobs próprios.

No componente web, `"imageLayout":"root"` preserva ghcr.io/owner/repo quando há uma única imagem web. Por padrão, use o caminho por componente e saída. O caller pode enviar `packages-token` como secret para BuildKit (id GITHUB_TOKEN). Com o input `require-endpoints: true` envie também os secrets `frontend-http` e `frontend-ws`. Os endereços chegam como VITE_API_URL e VITE_WS_URL e ficam públicos no frontend. Nunca use credenciais nesses endereços. O job de publicação web requer packages write e contents write.

## Acesso e revisão fixa

1. A origem pública permite chamadas de repositórios públicos e privados. Confira as [regras de acesso do GitHub](https://docs.github.com/en/actions/reference/workflows-and-actions/reusing-workflow-configurations#access-to-reusable-workflows). A visibilidade dos pacotes GHCR deve ser verificada separadamente.
2. No consumidor, permita o uso deste repositório e das actions de checkout e artefatos. Para web, confira se o repositório tem acesso ao pacote GHCR e se a política permite publicar pacotes. Use o GITHUB_TOKEN do próprio consumidor. Nenhum PAT, segredo de VPS ou secrets: inherit é necessário.
3. Escolha um commit revisado que já exista no remoto de ci-workflows. Confira o SHA completo com git rev-parse e a presença dos workflows nessa revisão. No [caller](../../examples/callers/delivery.yml), substitua todas as ocorrências de SHA_PLACEHOLDER pelos mesmos 40 dígitos hexadecimais. Ajuste branches à branch padrão. Instale o resultado no consumidor em .github/workflows/delivery.yml. Para atualizar, revise a diferença e troque as três referências juntas. Veja [reutilização de workflows](https://docs.github.com/en/actions/how-tos/reuse-automations/reuse-workflows).
4. Proteja a branch padrão, as tags e os arquivos de CI contra alterações não revisadas. Restrinja quem pode criar, mover e remover tags. O caller da revisão marcada define as permissões máximas. Antes da adoção, valide acesso em um repositório de teste isolado usando workflow_dispatch. Uma RC real requer autorização própria.

Exemplo de renderização local para inspeção, no checkout revisado de ci-workflows, após disponibilizar a revisão no GitHub.

```sh
sha=$(git rev-parse HEAD)
git show "$sha:examples/callers/delivery.yml" | sed "s/SHA_PLACEHOLDER/$sha/g"
```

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

PRs que adotam Node, mudam a versão ou a política ou alteram `.github/workflows/delivery.yml` executam `make check` e a matriz de pacotes nativos ou de imagens locais com os testes definidos no Makefile. Use `with.all-node-prs: true` em `validate` para executar essa matriz em todos os PRs Node. A remoção de `nodeVersion` é recusada, salvo migração explícita com o sinal temporário `allow-node-removal` no caller, retirado após a integração. Veja o [guia da revisão Node](../node-review.md). Para imagens que consomem pacotes privados, disponibilize `packages-token` em `validate` somente em PRs internos confiáveis. As imagens e os pacotes desses testes ficam nos runners. A publicação permanece exclusiva das tags.
