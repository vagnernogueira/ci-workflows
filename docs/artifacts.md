# Cota do Actions e limpeza de temporários

Use o inventário local da frota no VPS. A prévia consulta o GitHub com a conta do serviço e ignora projetos públicos, arquivados e pendentes. Nenhum código do consumidor é executado. Para a aplicação, a conta precisa de escrita em Actions. Os workflows mantêm as permissões de publicação atuais.

```sh
cd "$HOME/ci-workflows"
make artifacts FLEET="$HOME/.config/project-delivery/fleet.json"
make clean-artifacts FLEET="$HOME/.config/project-delivery/fleet.json"
```

Cada execução de tag elegível precisa ter terminado com sucesso, usar release-cli em uma revisão aprovada e ter release publicada pelo bot. A ferramenta confere a tag, o SHA, o plano da revisão, o ZIP da evidência original, o marcador da release, o manifesto, a lista de hashes e os digests de todos os assets. Em seguida lista os IDs de temporários da matriz CLI vinculados à execução. Na aplicação, repete a consulta e exige o mesmo plano antes de excluir esses IDs. Uma execução sem candidatos não produz exclusões. Após interrupção, repita a prévia. A limpeza é irreversível, sem alteração das releases.

Falhas, cancelamentos e rascunhos conservam a janela de retomada de dois dias. Permanecem os demais arquivos, a evidência com retenção de 30 dias e todas as tags. Não encurte a retenção global. A remoção interrompe a acumulação futura e não repõe a franquia consumida. Em recusa por armazenamento, suspenda novas tentativas e siga o controle de cota de project-delivery.

Para manter o serviço, na main limpa do VPS rode `make install-artifacts` depois da prévia e a cada atualização dos scripts. A unidade instala uma cópia da revisão e roda aos minutos 07 e 37. Confira `systemctl --user status project-artifacts.timer` e `journalctl --user -u project-artifacts.service`. Para pausar, use `systemctl --user disable --now project-artifacts.timer` e aguarde a conclusão de uma execução já iniciada.

Somente o contrato usa ubuntu-slim. O caller de exemplo cancela execuções superadas do mesmo PR. No transporte CLI, o alias de um executável Windows só sai do ZIP se já tiver passado pelos testes e for idêntico ao original. Antes de publicar exigimos o mesmo SHA-256 para restaurar a cópia. Os nomes e hashes consumidos pelos instaladores permanecem iguais.
