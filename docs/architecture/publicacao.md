# Publicação de CLI e web

[Arquitetura](../ARCHITECTURE.md) · [README](../../README.md)

[release.py](../../scripts/release.py) e o [template de release](../../workflows/release.yml) controlam a publicação. Os alvos Make de pacote e imagem rodam no consumidor. Os comandos de VPS pertencem ao projeto adaptado de [examples/mixed](../../examples/mixed/).

Revise quando mudar a matriz, a promoção por digest, a evidência de uma tentativa ou a [recuperação](../recovery.md).

## Entrega por tag

### CLI

Cada saída principal tem uma entrada na matriz. Veja o [agrupamento de arquivos complementares](contrato.md#interface-de-entrega). O padrão é ubuntu-24.04. Implemente make package e make test-package com COMPONENT, VERSION, OUTPUT e DIST. O primeiro gera DIST/OUTPUT e seus complementares declarados e o segundo testa o pacote. O exemplo empacota Python com zipapp e tar e testa a ajuda em diretório temporário. Para binários, implemente compilação cruzada e testes apropriados ao destino. Para wheels e dependências específicas de ABI, prepare por plataforma o pacote instalável e valide em ambiente limpo.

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

Antes de qualquer escrita na release, o publicador grava e persiste como artefato do Actions a evidência da tentativa, com plano, manifesto, hashes dos assets e digests das imagens. O rascunho leva um marcador com run, tentativa original e hash dessa evidência. Uma publicação interrompida só é retomada ao reexecutar os jobs com falha da execução original da tag, dentro de 48 horas e enquanto os artefatos de build existirem: a tentativa confere evidência, marcador, autor `github-actions[bot]`, `target_commitish` e assets, envia só o que falta e promove. Release publicada, outra execução, rascunho sem marcador, tag movida ou recompilação bloqueiam sem apagar nem substituir nada. Siga o [guia de retomada](../recovery.md) e não use "Re-run all jobs".

## VPS

O [exemplo de operação](../../examples/mixed/vps.py) é independente da CI. No diretório do exemplo adaptado ao consumidor, o operador usa gh autenticado para leitura da release e Docker com acesso de leitura ao GHCR e Compose v2. O comando `make run REPO=conta/projeto VERSION=2.0.0` altera serviços. Ele confere o checksum e a identidade do manifesto, exige os dois digests, baixa ambas as imagens e então aplica o Compose com espera pelos healthchecks. O exemplo usa portas locais 18000 e 18001 e projeto delivery-example. Ajuste o isolamento antes de operar.

Use `make status` para inspecionar e `make rollback REPO=conta/projeto VERSION=1.9.0` para reaplicar uma versão anterior publicada e compatível. O Compose não garante reversão automática nem desfaz migrações de dados. Checksum verifica integridade e pressupõe confiança no repositório de origem.
