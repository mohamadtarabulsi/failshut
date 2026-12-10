# Targets assume a virtualenv at .venv (`make install`) and, for test/demo, Postgres
# and Redis reachable at the URLs below (`make up` starts them with Docker). Values in
# .env (copy .env.example) apply to every target unless your environment already sets
# them; write each bare or in one pair of quotes, without `#` or `$`.
PY ?= python3.12
PYTHON ?= .venv/bin/python
BASE ?= origin/main

ifneq (,$(wildcard .env))
-include .env.mk
# .env as make syntax; regenerated whenever .env changes. One pair of quotes is dropped.
.env.mk: .env
	@sed -n -e "s/^\([A-Za-z_][A-Za-z0-9_]*\)='\(.*\)'\$$/export \1 ?= \2/p" -e t \
	  -e 's/^\([A-Za-z_][A-Za-z0-9_]*\)="\(.*\)"$$/export \1 ?= \2/p' -e t \
	  -e 's/^\([A-Za-z_][A-Za-z0-9_]*\)=\(.*\)$$/export \1 ?= \2/p' .env > $@
endif

export HOST_PORT_POSTGRES ?= 5432
export HOST_PORT_REDIS ?= 6379
export AGENTFUSE_DATABASE_URL ?= postgresql://agentfuse:agentfuse@localhost:$(HOST_PORT_POSTGRES)/agentfuse
export AGENTFUSE_REDIS_URL ?= redis://localhost:$(HOST_PORT_REDIS)/0
export AGENTFUSE_TEST_DATABASE_URL ?= postgresql://agentfuse:agentfuse@localhost:$(HOST_PORT_POSTGRES)/agentfuse_test
export AGENTFUSE_TEST_REDIS_URL ?= redis://localhost:$(HOST_PORT_REDIS)/15

.PHONY: help install up down test lint typecheck pit-check mutation mutation-selftest licenses secrets demo demo-logs check

help: ## List targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-18s %s\n", $$1, $$2}'

install: ## Create .venv (PY=python3.12 by default) and install with dev tools, as CI does
	$(PY) -m venv .venv
	$(PYTHON) -m pip install --upgrade pip
	$(PYTHON) -m pip install -e '.[dev,anthropic]'

up: ## Start Postgres, Redis, the gateway and the MCP server (Docker Compose 2.24+)
	docker compose build setup
	docker compose up -d --wait postgres redis
	docker compose run --rm setup
	docker compose up -d --wait --no-deps gateway mcp-server

down: ## Stop the stack and delete its volumes
	docker compose --profile demo down -v

test: ## Run the suite against real Postgres and Redis (fails, never skips, if they are down)
	$(PYTHON) -m pytest -q

lint: ## ruff (lint and format check)
	$(PYTHON) -m ruff check src tests tools demo examples
	$(PYTHON) -m ruff format --check src tests tools demo examples

typecheck: ## mypy --strict
	$(PYTHON) -m mypy

pit-check: ## Every read of a point-in-time table bounds both time axes
	$(PYTHON) -m agentfuse.tools.pit_scan

mutation: ## Mutation gate on lines changed since BASE (default origin/main)
	$(PYTHON) -m agentfuse.tools.mutation_gate --base $(BASE)

mutation-selftest: ## Show the gate going red on an unpinned guard
	$(PYTHON) tools/mutation_selftest.py

licenses: ## Fail on a dependency licence that is not permissive (two named MPL-2.0 exceptions)
	$(PYTHON) -m piplicenses --partial-match --ignore-packages certifi pathspec \
	  --allow-only="MIT;BSD;Apache;PSF;ISC"
	$(PYTHON) -m piplicenses --partial-match --packages certifi pathspec \
	  --allow-only="MPL-2.0;Mozilla Public License 2.0"

secrets: ## gitleaks over the working tree and the git history (8.19+; older versions use detect)
	@if gitleaks dir --help >/dev/null 2>&1; then \
	  gitleaks dir --redact . && gitleaks git --redact . ; \
	else \
	  gitleaks detect --no-git --redact --source . && gitleaks detect --redact --source . ; \
	fi

demo: ## Run the four scenarios (needs Postgres and Redis: `make up`)
	$(PYTHON) -m demo.run

demo-logs: ## The four scenarios with the structured log lines they emit
	$(PYTHON) -m demo.run --logs

check: lint typecheck pit-check test licenses ## lint, types, point-in-time scan, tests, licences (CI also runs the demo, the mutation gate and its self-test, gitleaks and the compose stack)
