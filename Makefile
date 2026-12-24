.DEFAULT_GOAL := help
.PHONY: help
help:
	@echo "usage - Exibe o consumo mensal estimado pelos dados do VPS"
	@echo "install-usage - Instala amostragem horária e revisão semanal no VPS"
	@echo "artifacts - Mostra temporários de CLI removíveis na frota FLEET"
	@echo "clean-artifacts - Confere novamente e remove os temporários elegíveis em FLEET"
	@echo "install-artifacts - Instala a limpeza a cada 30 minutos no VPS"
	@echo "help - Lista os alvos e seus parâmetros"
	@echo "node-updates - Mostra as propostas Node.js para FLEET"
	@echo "node-prs - Abre os PRs elegiveis em FLEET"
	@echo "install-node-updates - Instala o agendamento na conta do VPS"
	@echo "workflow-updates - Mostra as propostas de pin de ci-workflows para FLEET, com REPOS opcional"
	@echo "workflow-prs - Abre os PRs de pin para os REPOS escolhidos em FLEET"
	@echo "audit - Audita as entregas configuradas em FLEET"
	@echo "monitor-status - Mostra execuções, durações, incidentes e fila de avisos"
	@echo "monitor-check - Verifica execuções atrasadas ou ausentes e reenvia avisos pendentes"
	@echo "monitor-receiver - Inicia o receptor isolado em loopback (HTTP_PORT, SMTP_PORT)"
	@echo "install-monitor - Instala a camada de monitoramento na conta do VPS"
	@echo "setup - Instala as dependências de desenvolvimento"
	@echo "dev - Executa o projeto em desenvolvimento"
	@echo "test - Executa os testes"
	@echo "check - Executa testes e verificações do projeto"
	@echo "render - Atualiza os workflows gerados"
	@echo "build-local - Gera e verifica o artefato local sem publicar"
	@echo "lint - Valida os workflows e a geração"
	@echo "release-plan - Mostra o plano para TAG sem publicar"

PYTHON ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,python3)
ACTIONLINT ?= $(if $(shell command -v actionlint),actionlint,$(HOME)/go/bin/actionlint)
.PHONY: setup dev test check render build-local lint release-plan

setup:
	python3 -m venv .venv
	.venv/bin/python -m pip install -r requirements.txt
	go install github.com/rhysd/actionlint/cmd/actionlint@v1.7.9

dev:
	$(MAKE) -C examples/mixed dev

test:
	$(PYTHON) -m unittest discover -s tests -v

render:
	$(PYTHON) scripts/render.py

lint:
	$(PYTHON) scripts/render.py --check
	$(ACTIONLINT) .github/workflows/*.yml examples/callers/*.yml

check: lint test

build-local:
	$(MAKE) -C examples/mixed build-local

release-plan:
	$(PYTHON) scripts/delivery.py plan examples/mixed/delivery.json "$(TAG)"

.PHONY: audit
audit:
	$(PYTHON) scripts/audit.py "$(FLEET)"

.PHONY: node-updates node-prs install-node-updates
node-updates:
	$(PYTHON) scripts/node_updates.py "$(FLEET)"

node-prs:
	$(PYTHON) scripts/node_updates.py "$(FLEET)" --apply

install-node-updates:
	bash scripts/install-node-updates.sh

HTTP_PORT ?= 8025
SMTP_PORT ?= 2525
.PHONY: monitor-status monitor-check monitor-receiver install-monitor
monitor-status:
	$(PYTHON) scripts/monitor.py status

monitor-check:
	$(PYTHON) scripts/monitor.py check

monitor-receiver:
	$(PYTHON) scripts/monitor_receiver.py --http-port "$(HTTP_PORT)" --smtp-port "$(SMTP_PORT)"

install-monitor:
	bash scripts/install-monitor.sh

.PHONY: workflow-updates workflow-prs
workflow-updates:
	$(PYTHON) scripts/workflow_updates.py "$(FLEET)" $(foreach repo,$(REPOS),--repo $(repo))

workflow-prs:
	$(PYTHON) scripts/workflow_updates.py "$(FLEET)" --apply $(foreach repo,$(REPOS),--repo $(repo))

.PHONY: artifacts clean-artifacts install-artifacts
artifacts:
	$(PYTHON) scripts/artifacts.py "$(FLEET)"

clean-artifacts:
	$(PYTHON) scripts/artifacts.py "$(FLEET)" --apply

install-artifacts:
	bash scripts/install-artifacts.sh

.PHONY: usage install-usage
usage:
	@$(PYTHON) scripts/usage.py

install-usage:
	bash scripts/install-usage.sh
