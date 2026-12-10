# Targets assume a virtualenv at .venv (`make install`) and, for test/demo, Postgres
# and Redis reachable at the URLs below (`make up` starts them with Docker).
PYTHON ?= .venv/bin/python
BASE ?= origin/main

export FAILCLOSED_DATABASE_URL ?= postgresql://failclosed:failclosed@localhost:5432/failclosed
export FAILCLOSED_REDIS_URL ?= redis://localhost:6379/0
export FAILCLOSED_TEST_DATABASE_URL ?= postgresql://failclosed:failclosed@localhost:5432/failclosed_test
export FAILCLOSED_TEST_REDIS_URL ?= redis://localhost:6379/15

.PHONY: help install up down test lint typecheck pit-check mutation mutation-selftest licenses secrets demo check

help: ## List targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-18s %s\n", $$1, $$2}'

install: ## Create .venv and install the package with dev tools
	python3.12 -m venv .venv
	$(PYTHON) -m pip install --upgrade pip
	$(PYTHON) -m pip install -e '.[dev]'

up: ## Start Postgres, Redis, the gateway and the MCP server (Docker)
	docker compose up -d --build --wait postgres redis gateway mcp-server

down: ## Stop the stack and delete its volumes
	docker compose down -v

test: ## Run the suite against real Postgres and Redis (fails, never skips, if they are down)
	$(PYTHON) -m pytest -q

lint: ## ruff (lint and format check)
	$(PYTHON) -m ruff check src tests tools demo
	$(PYTHON) -m ruff format --check src tests tools demo

typecheck: ## mypy --strict
	$(PYTHON) -m mypy

pit-check: ## Every read of a point-in-time table bounds both time axes
	$(PYTHON) tools/check_pit_knowledge_time.py

mutation: ## Mutation gate on lines changed since BASE (default origin/main)
	$(PYTHON) tools/check_diff_mutation.py --base $(BASE)

mutation-selftest: ## Show the gate going red on an unpinned guard
	$(PYTHON) tools/mutation_selftest.py

licenses: ## Fail on any non-permissive dependency licence
	$(PYTHON) -m piplicenses --partial-match --allow-only="MIT;BSD;Apache;PSF;ISC;MPL-2.0;Mozilla Public License 2.0"
	@! $(PYTHON) -m pip show pglast >/dev/null 2>&1 || (echo "pglast (GPL) must not be installed" && exit 1)

secrets: ## gitleaks over the working tree and the git history
	gitleaks dir --redact .
	gitleaks git --redact .

demo: ## Run the four scenarios (needs Postgres and Redis: `make up`)
	$(PYTHON) -m demo.run

check: lint typecheck pit-check test licenses ## Everything CI runs except the mutation gate and gitleaks
