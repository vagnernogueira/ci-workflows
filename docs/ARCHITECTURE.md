# Arquitetura de ci-workflows

[Voltar ao README](../README.md)

O projeto consumidor declara o contrato JSON, as versões e os alvos Make. Seu workflow chama uma revisão fixa dos workflows reutilizáveis. Aqui, Python e PyYAML geram YAML com o validador incorporado. A validação de contrato usa JSON Schema. O job que executa código do consumidor recebe leitura. Os estágios de publicação controlam a escrita no GitHub e no GHCR.

```mermaid
flowchart LR
    A[delivery.json e Makefile] --> B[validate.yml]
    B --> C[make check]
    C --> D{Push de tag válida?}
    D -->|CLI| E[Pacotes]
    D -->|Web| F[Imagens no GHCR]
    E --> G[GitHub Release]
    F --> G
```

## Módulos

- [Contrato do consumidor](architecture/contrato.md) — perfis, versões, interface Make e adoção por SHA.
- [Validação e geração](architecture/validacao.md) — checagens locais, eventos e autorização dos jobs.
- [Publicação de CLI e web](architecture/publicacao.md) — pacotes, imagens, manifesto, retomada e exemplo de VPS.
- [Governança da frota](architecture/governanca.md) — auditoria, atualizações, cotas e compatibilidade.

Ao mudar um contrato entre módulos, atualize este mapa e os módulos envolvidos. Para uma alteração interna, revise o módulo do domínio.
