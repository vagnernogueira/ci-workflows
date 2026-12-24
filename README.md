# ci-workflows

Workflows reutilizáveis para validar e publicar CLIs e aplicações web no GitHub.

## Visão Geral

O consumidor descreve as entregas em `delivery.json`, implementa os alvos Make e fixa os workflows por SHA. Uma tag seleciona o componente pelo prefixo. O [exemplo misto](examples/mixed/delivery.json) combina `cli` e `site` no mesmo repositório.

## Stack de Tecnologias

- GitHub Actions, GitHub Releases e GHCR para execução e publicação.
- Python, jsonschema e PyYAML para validação e geração.
- GNU Make, Git e actionlint para desenvolvimento em Linux.

## Principais Funcionalidades

- Validar o contrato e calcular a matriz de saídas localmente.
- Conferir PRs e commits da branch padrão.
- Publicar pacotes e imagens com manifesto e evidências para recuperação.

## Como Usar

### Adotar em um projeto consumidor

1. Na raiz **do consumidor**, defina `delivery.json` conforme o [schema](schemas/delivery.schema.json) e `versions/<id>.txt` para cada componente. Confira os [prefixos e versões](docs/architecture/contrato.md#contrato-v1).
2. Adapte o [Makefile de exemplo](examples/mixed/Makefile). Rode `make help` e `make check` no consumidor. Implemente `package` e `test-package` para CLI ou `test-image` para web.
3. Siga o [guia de acesso e revisão fixa](docs/architecture/contrato.md#acesso-e-revisão-fixa) para adaptar o [caller](examples/callers/delivery.yml) em `.github/workflows/delivery.yml`. A [skill project-delivery](https://github.com/vagnernogueira/agent-skills/tree/main/skills/project-delivery) ajuda na adoção. A CI funciona sem a skill.

### Validar o exemplo sem publicar

Na raiz **de ci-workflows**, com Python 3.11+ e venv, prepare só as dependências Python e rode o validador.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python scripts/delivery.py validate examples/mixed/delivery.json
make release-plan TAG=cli-v1.2.3
.venv/bin/python scripts/delivery.py plan examples/mixed/delivery.json v2.0.0-rc.1
```

Confira no terminal a mensagem `delivery.json válido`. O alvo `release-plan` passa `TAG` para `plan` no mesmo arquivo. O primeiro JSON seleciona `cli` com `tool.pyz` e `tool.tar.gz`. O segundo seleciona `site` com `backend` e `frontend`. `action` indica a publicação prevista. Nenhum desses comandos cria tags ou inicia workflows.

## Guia de Onboarding

Para manter o gerador, clone `https://github.com/vagnernogueira/ci-workflows.git` e entre na raiz de ci-workflows.

Use Linux com Make, Git, Python 3.11+ com venv e Go com suporte a download de toolchains. O validador isolado também funciona em Python 3.10 com jsonschema 4.18+. O setup instala as dependências Python em .venv e actionlint no diretório de binários do Go.

```sh
make setup
make dev
make test
make check
make build-local
```

`dev` executa o exemplo. `check` compara a geração, roda actionlint e inclui os testes. `build-local` cria e testa `examples/mixed/dist/tool.pyz`.

Edite scripts/, schemas/ e os templates em workflows/. Execute `make render` e `make check`. Versione também os YAML gerados em .github/workflows/. A incorporação do código Python fixa o validador com o workflow e evita buscar scripts privados durante a execução. self-test.yml valida este repositório em PR e push na main.

Os testes locais usam Git temporário, pacotes reais do exemplo e simulações de GitHub, GHCR e Compose. A execução hospedada, o acesso entre repositórios, o push de imagens e uma publicação de ponta a ponta dependem de ensaio autorizado.

## Documentação Adicional

[Arquitetura](docs/ARCHITECTURE.md) · [Módulos](docs/architecture/) · [Documentos técnicos](docs/)

- [Contrato](docs/architecture/contrato.md), [validação](docs/architecture/validacao.md) e [publicação](docs/architecture/publicacao.md).
- [Governança e alvos de manutenção](docs/architecture/governanca.md#guias-e-alvos-vigentes), [cota](docs/artifacts.md) e [retomada de releases](docs/recovery.md).
