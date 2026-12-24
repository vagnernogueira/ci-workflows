# Governança da frota

[Arquitetura](../ARCHITECTURE.md) · [README](../../README.md)

Execute os alvos deste módulo na raiz de ci-workflows. [audit.py](../../scripts/audit.py) consulta os consumidores. [compatibility.py](../../scripts/compatibility.py) valida as versões aceitas. Revise ao mudar a política de pins, o inventário ou as rotinas do VPS.

## Governança

Veja a [economia de cota e limpeza de temporários](../artifacts.md) para a prévia, a conferência de releases e o serviço do VPS.

Execute `make audit FLEET=/caminho/fleet.json` com gh autenticado para leitura dos repositórios. O auditor inspeciona a revisão remota sem executar código dos projetos. A [documentação da auditoria](../audit.md) descreve o inventário, a política de referências, a transição de versões, os cenários dos workflows, a verificação da CI e os códigos do relatório. Exemplo de configuração local:

```json
{"podman":true,"workflow":{"target":{"sha":"7a4e8f142a06b9796cf9f5180f28ba83dec7abbd","version":"legacy"},"accepted":[]},"projects":{"owner/app":{"containers":{"site":"app"}},"owner/cli":{"pending":true}}}
```

Registre cada novo projeto no inventário. A política `workflow` define o SHA aprovado e versões anteriores aceitas com prazo; sem ela, a auditoria termina com erro de configuração. O mapa containers associa cada saída web ao nome local. Use pending durante a migração e remova ao adotar. O relatório JSON separa falhas e avisos com códigos estáveis e destaca alvos, ajuda, contrato, pins, comportamento dos workflows, execução da CI no SHA, jobs locais, versões, tags, SHA, hashes fornecidos pelo GitHub, manifesto, imagens, contêineres mapeados e rascunhos. Para cada job especializado, documente `- delivery-exception nome-do-job - motivo técnico detalhado` fora do bloco gerenciado em AGENTS.md. O código de saída 1 indica desvio, erro de consulta ou build Podman a investigar; o código 2 indica inventário inválido. Pendências planejadas permanecem visíveis.

No VPS com checkout em ~/ci-workflows, use `make setup`, configure ~/.config/project-delivery/fleet.json e instale as duas unidades em systemd/ no gerenciador do usuário. Ative com `systemctl --user enable --now project-delivery-audit.timer`. Consulte `journalctl --user -u project-delivery-audit.service`. O timer verifica diariamente às 07h15 de São Paulo. A opção podman pesquisa os eventos disponíveis da conta nos últimos sete dias. Para separar histórico anterior à ativação, defina monitorFrom em ISO 8601 com fuso. Eventos não provam qual projeto iniciou o build. Confira o ID da imagem antes de atribuir responsabilidade. Não há correção, publicação nem reinício automático.

### Guias e alvos vigentes

| Assunto | Guia | Alvos |
| --- | --- | --- |
| Auditoria da frota, política de pins e transição de versões | [docs/audit.md](../audit.md) | `make audit FLEET=...` |
| Instalações do VPS comparadas com as releases | [docs/installations.md](../installations.md) | `make audit FLEET=...` (campo `installation`) |
| Pins de ci-workflows nos consumidores e registro de compatibilidade | [docs/workflow-updates.md](../workflow-updates.md) | `make workflow-updates FLEET=... [REPOS=...]`, `make workflow-prs FLEET=... REPOS=...` |
| Atualização de Node.js, matriz de PRs e `allow-node-removal` | [docs/node-review.md](../node-review.md) | `make node-updates FLEET=...`, `make node-prs FLEET=...`, `make install-node-updates` |
| Monitoramento das rotinas e avisos | [docs/monitoring.md](../monitoring.md) | `make monitor-status`, `make monitor-check`, `make monitor-receiver`, `make install-monitor` |
| Retomada de publicação por tag | [docs/recovery.md](../recovery.md) | Reexecução dos jobs com falha no Actions |

As prévias (`audit`, `node-updates`, `workflow-updates`, `monitor-status`) só leem. Os alvos `node-prs` e `workflow-prs` abrem PRs nos consumidores, e os alvos `install-*` alteram unidades do systemd do usuário. Use todos eles a partir do checkout `~/ci-workflows` sincronizado com a main.

### Cota do GitHub Actions

No VPS, use `make install-usage` na main limpa e sincronizada. O serviço `project-usage` consulta apenas os repositórios privados do titular autenticado em `gh` no GitHub.com. Usa somente leitura, sem executar Actions, alterar orçamentos ou enviar mensagens. Acompanhe com `systemctl --user status project-usage.timer` e `journalctl --user -u project-usage.service`. Para interromper, use `systemctl --user disable --now project-usage.timer`.

Confira `make usage` toda semana e antes de publicar uma série de versões. O serviço amostra os artefatos ativos a cada hora. Atualiza o custo estimado dos jobs no início de cada semana e de cada mês em UTC. O estado em `~/.local/state/project-usage/usage.json` guarda só contagens, horários, titular e totais do mês observado. Em caso de falha na coleta, confira a data da última amostra e os registros do serviço.

- Revise o ritmo das entregas ao atingir 0,35 GB-mês projetados ou US$ 9 em execução. O campo `review` sinaliza esses limites internos. No [painel da conta](https://github.com/settings/billing), confira os valores efetivos e preserve o bloqueio do excedente pago e os avisos de 90% e 100%. Ao detectar recusa por cota, suspenda uploads e siga o procedimento de project-delivery.
- `sampled_gb_month` soma o tamanho observado em cada hora e divide pelas horas do mês. `projected_gb_month` acrescenta a projeção do tamanho atual até o fim do mês. `missing_hours` conta horas passadas sem amostra. Os totais são parciais, especialmente no primeiro mês. Podem faltar arquivos entre amostras, Packages e dados anteriores à instalação.
- `compute.estimated_usd` usa as [tarifas de runners padrão](https://docs.github.com/en/billing/reference/actions-runner-pricing) de dezembro de 2026 e arredonda cada job alocado e concluído ao minuto superior. Conta tentativas pelo início do job, inclusive reexecuções, e exclui a execução dinâmica do Dependabot. Confira `unknown_jobs`, alterações de tarifa e execuções excluídas ao comparar com a fatura.

### Registro de compatibilidade e primeira homologação

Cada versão homologada de ci-workflows é uma tag estável `vX.Y.Z` cuja release traz o asset `delivery-compatibility.json`. O registro diz com que contrato, skill project-delivery, workflows, inputs, secrets e permissões a versão é compatível, e quais pins legados podem migrar para ela até um prazo. `scripts/compatibility.py` gera e valida o registro, e `scripts/workflow_updates.py` só propõe PRs para um alvo com registro publicado e conferido. Os campos estão em [docs/workflow-updates.md](../workflow-updates.md#registro-de-compatibilidade).

A primeira homologação sai do pin `legacy` (`7a4e8f142a06b9796cf9f5180f28ba83dec7abbd`), usado pelos seis consumidores na época da migração:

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

## Operação do atualizador de Node.js no VPS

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
