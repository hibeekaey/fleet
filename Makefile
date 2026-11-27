# Developer and CI entry points. Every target runs from this folder.
UV ?= uv
RUN = $(UV) run --quiet --group dev
SHELL_SCRIPTS = install.sh tests/clean-machine/run.sh tests/clean-machine/stand-in-lane
CHECK_DIR := $(shell mktemp -u /tmp/fleet-check.XXXXXX)

CONFIG ?= fleet.toml
.DEFAULT_GOAL := help

.PHONY: help install install-check test lint format format-check check clean-machine ci

install: install-check ## check fleet.toml (or CONFIG=path), then install the fleet on this machine
	./install.sh --config "$(CONFIG)"

install-check: ## check the config and this machine's prerequisites; changes nothing
	@test -f "$(CONFIG)" || { echo "make: no config at $(CONFIG); copy fleet.example.toml to $(CONFIG), fill it in, or pass CONFIG=path" >&2; exit 2; }
	./install.sh --config "$(CONFIG)" --check

help: ## list the targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | sed -E 's/^([a-z-]+):.*## (.*)/  make \1\t\2/' | expand -t 24

test: ## unit tests
	$(RUN) pytest -q

lint: ## Python lint and shell syntax
	$(RUN) ruff check .
	@for f in $(SHELL_SCRIPTS); do bash -n "$$f" || exit 1; done; echo "shell syntax ok: $(words $(SHELL_SCRIPTS)) scripts"

format: ## format the whole package
	$(RUN) ruff format .
	$(RUN) ruff check --select I --fix .

format-check: ## fail if anything is not formatted
	$(RUN) ruff format --check .
	$(RUN) ruff check --select I .

check: ## install.sh --check on the shipped example (local store in a temporary folder; changes nothing)
	@mkdir -p $(CHECK_DIR)
	@sed -e 's#^backend = "gcs"#backend = "local"#' -e 's#^path = ""#path = "$(CHECK_DIR)/store"#' fleet.example.toml > $(CHECK_DIR)/fleet.toml
	./install.sh --check --config $(CHECK_DIR)/fleet.toml; rc=$$?; rm -rf $(CHECK_DIR); exit $$rc

clean-machine: ## the install on a fresh systemd container against a storage stand-in (needs docker)
	bash tests/clean-machine/run.sh "$(CURDIR)"

ci: format-check lint test ## what CI runs on every pull request and push
