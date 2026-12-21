.DEFAULT_GOAL := help
.PHONY: help
help:
	@echo "help - Lista os alvos e seus parâmetros"
	@echo "audit - Audita as entregas configuradas em FLEET"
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
