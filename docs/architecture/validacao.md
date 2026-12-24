# Validação e geração

[Arquitetura](../ARCHITECTURE.md) · [README](../../README.md)

O [gerador](../../scripts/render.py) combina [templates](../../workflows/) e scripts para produzir os [workflows publicados](../../.github/workflows/). Na raiz de ci-workflows, `make lint` compara a geração e chama actionlint. `make check` também roda os testes.

No consumidor, [goals.py](../../scripts/goals.py) verifica a interface Make. [delivery.py](../../scripts/delivery.py) separa validação do JSON, seleção pelo prefixo e validação do evento. Um plano local não verifica o histórico Git, a versão no arquivo ou as permissões do runner. Consulte a [revisão de Node](../node-review.md) para a matriz adicional em PRs.

Revise quando mudar o gerador, a seleção de jobs, as permissões ou os eventos aceitos.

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
