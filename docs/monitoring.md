# Monitoramento das rotinas de entrega

A camada `scripts/monitor.py` fica fora de `audit.py` e `node_updates.py`. Ela envolve as duas rotinas agendadas no VPS, registra cada execução, separa a saúde do agendamento dos achados, detecta execuções atrasadas ou ausentes e mantém uma fila de avisos sem duplicatas. Os programas monitorados não mudam. O código de saída e a saída padrão continuam iguais aos da rotina e seguem para o journal.

O envio externo começa **desligado**. Com `enabled: false`, os avisos ficam registrados no estado como `disabled` e nada sai da máquina. Destinos fora de loopback exigem também `external: true`. Sem isso, o aviso fica como `blocked`. Escolha o provedor de e-mail e o destinatário antes de ativar. O canal é independente do GitHub. O xticket fica reservado para escalonamento manual.

## Componentes

| Arquivo | Papel |
|---|---|
| `scripts/monitor.py run [--fleet ARQ] JOB [--fleet ARQ] -- CMD...` | Executa a rotina (tudo após o primeiro `--` vai sem alteração), ignora no diagnóstico os projetos `pending` de `--fleet`, registra início e término com o `INVOCATION_ID` do systemd e devolve o código da rotina |
| `scripts/monitor.py stopped JOB` | `ExecStopPost`: registra timeout, término por sinal ou falha antes do relatório quando o wrapper não registrou |
| `scripts/monitor.py on-failure UNIT` | `OnFailure=`: segunda cobertura, fecha a última execução aberta da unidade |
| `scripts/monitor.py check` | Timer de 15 min: atraso, ausência, interrupção, lembretes e reenvio |
| `scripts/monitor.py status` | Execuções, durações, incidentes e fila, para calibrar a tolerância |
| `scripts/monitor_receiver.py` | Receptor isolado em loopback (HTTP para sinais, SMTP para avisos), com falhas injetáveis |
| `systemd/*.service.d/project-monitor.conf` | Drop-ins que envolvem o `ExecStart` original e acrescentam `ExecStopPost` e `OnFailure` |
| `systemd/project-monitor-check.{service,timer}` | Verificação periódica, também 5 min após o boot |
| `systemd/project-monitor-failure@.service` | Alvo de `OnFailure=` |
| `examples/monitor.json` | Configuração inicial, com tudo desligado e destinos em loopback |

As unidades base continuam válidas sem os drop-ins. Remover os drop-ins e desativar `project-monitor-check.timer` devolve as rotinas ao estado anterior. Um teste garante que cada drop-in envolve o `ExecStart` atual da unidade base sem alterá-lo.

## Estado e temporários

- Estado: `~/.local/state/project-monitor/state.json`, modo 600, gravado por arquivo temporário, `fsync` e `rename` sob `flock`. Um estado ilegível é preservado como `state.corrupt-*.json`, e um novo estado é iniciado.
- Configuração: `~/.config/project-delivery/monitor.json`. A senha SMTP, quando houver, fica em `password_file`, nunca no JSON nem no ambiente.
- Temporários: as unidades definem `TMPDIR=%h/tmp/<rotina>`. O wrapper não grava arquivos temporários. Ele repassa stdout e stderr e só retém o relatório e os últimos 64 KiB de stderr em memória para classificar.
- Variáveis de teste: `PROJECT_MONITOR_NOW` (relógio), `PROJECT_MONITOR_BOOT` (boot id), `PROJECT_MONITOR_STATE`, `PROJECT_MONITOR_CONFIG` e `PROJECT_MONITOR_UNITS`. As unidades não as definem.

## Classificação

A leitura se adapta ao JSON em uso:

| Saída | Interpretação |
|---|---|
| audit `results[repo].failures[].code` | Cada código vira a causa do incidente (por exemplo `WF_MISSING`). O `reason` bruto nunca é guardado nem enviado. |
| audit `results[repo].pending: true` | Ignorado, exceto `FLEET_OPTION_INVALID`, como a própria auditoria faz |
| audit `projects[repo]` em lista (formato anterior) | Causa `drift`, e `--fleet` exclui os projetos `pending` |
| audit `error.code = CONFIG_INVALID`, saída 2 | `config` no serviço |
| node_updates `{repo: {status: error}}` | `error` no projeto |
| node_updates `inventory: unreadable`, saída 2 | `config` no serviço |
| node_updates `sources: unavailable`, saída 3 | Causa do serviço pelo motivo, sem recuperar nenhum projeto |
| `new_builds` não vazio | `drift` em `podman` |
| sem JSON e saída diferente de 0 | `exception`, ou `network`/`auth` pela pista do stderr |

Autenticação (`HTTP 401`, `Bad credentials`, `gh auth login`) e rede (DNS, conexão, timeout, `HTTP 5xx/429`) viram um único incidente `*` por serviço. Esses projetos, assim como `PROJECT_ERROR`, `CI_QUERY_FAILED` e `error`, ficam não verificados. Nenhum incidente deles se recupera nessa execução. Falhas de subprocesso ambíguas (`returned non-zero exit status`) seguem a pista do stderr da execução.

O sinal externo (`/start`, sucesso, `/fail`, com `rid` igual ao id da execução) informa que a rotina rodou. Desvios e erros por projeto enviam sucesso. Rede, autenticação, exceção, configuração, timeout e término enviam `/fail`.

## Política de aviso

- Deduplicação por serviço, projeto e causa. O primeiro erro gera aviso imediato.
- As repetições só aumentam a contagem. Um lembrete sai a cada `reminder_hours` (padrão 24 h) enquanto o incidente estiver aberto.
- A recuperação sai uma única vez, quando uma execução completa da mesma rotina comprova o projeto sem a causa. Projeto removido do relatório fecha sem mensagem.
- Execuções normais não geram mensagens.
- A mensagem só leva `kind, host, service, project, cause, first_seen, last_seen, count, run`, mais o comando de consulta do journal. Não leva stderr, ambiente, URL nem texto de achado. Nomes fora de `[A-Za-z0-9._/-]` viram `invalid`.
- Entrega: SMTP com confirmação pela resposta 250 do servidor e `Message-ID` estável. Em caso de falha, até 5 avisos por rodada são reenviados com espera exponencial de 5 min a 6 h. Após 7 dias, o aviso expira. A partir da terceira tentativa sem sucesso, `check` termina com erro, e a falha aparece no journal e em `make monitor-status`.

## Execuções atrasadas ou ausentes

O horário vem do `OnCalendar=*-*-* HH:MM[:SS] Zona` do timer instalado, ou de `jobs.<rotina>.schedule` e `timezone` no `monitor.json`. Sem término até `tolerance_minutes` (padrão 30) depois do horário, `check` abre um destes incidentes:

| Causa | Situação |
|---|---|
| `missed` | Nenhuma execução começou depois do horário |
| `late` | A execução segue viva no mesmo boot (processo travado ou fila longa) |
| `interrupted` | A execução começou, mas o processo morreu ou o boot mudou (reboot) |

O timer persistente reexecuta a rotina após o boot. O término completo recupera os incidentes dessa rotina. Só contam os horários posteriores à criação do estado. Calibre `tolerance_minutes` com `duration_seconds.max` de `make monitor-status` após algumas execuções reais. O `TimeoutStartSec=15min` do node-updates cabe na tolerância padrão.

A indisponibilidade total do VPS só é visível de fora: o provedor do sinal precisa alertar quando o sucesso não chega até 30 min após cada horário. `monitor_receiver.overdue` reproduz essa regra nos testes. Também é possível configurar `signal.urls.check` para acompanhar o próprio timer de verificação.

## Uso

```sh
make monitor-status                  # estado, durações e fila
make monitor-check                   # verificação manual, com o estado real
make monitor-receiver HTTP_PORT=8025 SMTP_PORT=2525   # receptor isolado em loopback
make install-monitor                 # após sincronizar main, no checkout ~/ci-workflows
```

Para ensaiar com o receptor isolado, inicie `make monitor-receiver` e aponte `alerts.smtp` e `signal.urls` de um `monitor.json` de teste para `127.0.0.1` nas portas mostradas. Ative `enabled` e use `PROJECT_MONITOR_STATE`/`PROJECT_MONITOR_CONFIG` próprios, em uma subpasta de `~/tmp`. O log fica em `~/tmp/project-monitor-receiver/receiver.jsonl`.

O instalador exige checkout limpo em `origin/main`, copia `monitor.py` para `~/.local/share/project-monitor`, cria `monitor.json` desligado se ele não existir, instala os drop-ins e ativa `project-monitor-check.timer`. Para desligar só o canal, ponha `alerts.enabled` ou `signal.enabled` como `false`. Não é preciso reiniciar nada, e as rotinas continuam. Para retirar a camada, remova os drop-ins, rode `systemctl --user daemon-reload` e desative o timer de verificação.

## Ativação pendente

Antes de ativar o envio externo, faça o seguinte:

1. Escolha o provedor e o destinatário. Configure `alerts.smtp` com `security: starttls` ou `ssl`, `password_file` em modo 600 e `external: true`.
2. Crie, no provedor de sinal, uma verificação diária para cada rotina (06h15 e 07h15 de São Paulo) com 30 min de tolerância. Configure `signal.urls` e `external: true`.
3. Confirme a primeira janela real de cada timer pelo sinal externo e por `journalctl --user -u project-node-updates.service -u project-delivery-audit.service -u project-monitor-check.service`.
4. Ensaie a falha do canal desligando o destino e conferindo `make monitor-status`.
