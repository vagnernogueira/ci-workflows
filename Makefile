PYTHON ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,python3)
ACTIONLINT ?= $(if $(shell command -v actionlint),actionlint,$(HOME)/go/bin/actionlint)
.PHONY: help setup dev test check render build-local lint release-plan
help:
	@echo 'setup dev test check render lint build-local release-plan TAG=cli-v1.2.3'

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
