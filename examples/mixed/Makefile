.DEFAULT_GOAL := help
.PHONY: help
help:
	@echo "help - Lista os alvos e seus parâmetros"
	@echo "dev - Executa o projeto em desenvolvimento"
	@echo "test - Executa os testes"
	@echo "check - Executa testes e verificações do projeto"
	@echo "build-local - Gera e verifica o artefato local sem publicar"
	@echo "package - Gera o pacote em DIST com COMPONENT, VERSION e OUTPUT"
	@echo "test-package - Testa COMPONENT, VERSION e OUTPUT em DIST"
	@echo "test-image - Testa IMAGE com COMPONENT, VERSION e OUTPUT"
	@echo "run - Inicia a entrega de REPO e VERSION"
	@echo "rollback - Reativa a versão indicada por REPO e VERSION"
	@echo "status - Exibe o estado dos serviços"

.PHONY: dev test check build-local package test-package test-image
dev:
	python3 app --help

test:
	python3 app | grep -x ok

check: test
	test -s versions/cli.txt
	test -s versions/site.txt

build-local:
	mkdir -p dist
	$(MAKE) package test-package COMPONENT=cli VERSION="$$(cat versions/cli.txt)" OUTPUT=tool.pyz DIST="$(CURDIR)/dist"

package:
	test "$(COMPONENT)" = cli
	test "$(VERSION)" = "$$(cat versions/cli.txt)"
	case "$(OUTPUT)" in \
	  tool.pyz) python3 -m zipapp app -o "$(DIST)/$(OUTPUT)" ;; \
	  tool.tar.gz) tar -czf "$(DIST)/$(OUTPUT)" app ;; \
	  *) exit 1 ;; esac

test-package:
	@set -eu; tmp=$$(mktemp -d); trap 'rm -rf "$$tmp"' EXIT; cd "$$tmp"; \
	case "$(OUTPUT)" in \
	  tool.pyz) python3 -I "$(DIST)/$(OUTPUT)" --help ;; \
	  tool.tar.gz) tar -xzf "$(DIST)/$(OUTPUT)"; python3 -I app --help ;; \
	  *) exit 1 ;; esac

test-image:
	test "$(COMPONENT)" = site
	test "$(VERSION)" = "$$(cat versions/site.txt)"
	test "$$(docker run --rm --network none "$(IMAGE)" cat role)" = "$(OUTPUT)"
	docker run --rm --network none "$(IMAGE)" python -I . --help

# Apenas no VPS, após escolha explícita da versão pelo operador.
.PHONY: run rollback status
run rollback:
	test -n "$(REPO)" && test -n "$(VERSION)"
	python3 vps.py "$(REPO)" "$(VERSION)"

status:
	docker ps --filter label=com.docker.compose.project=delivery-example
