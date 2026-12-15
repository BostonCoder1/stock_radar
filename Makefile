PYTHON ?= python3.12
VENV ?= .venv
VENV_PYTHON := $(VENV)/bin/python
FRONTEND := frontend/stock-market-simulation
EXPERIMENTS ?= .local-only/experiments/$(shell date +%Y%m%d-%H%M%S)
EXPERIMENTS := $(EXPERIMENTS)

.PHONY: setup dev demo experiments verify test lint typecheck build ingest-history ingest-daily data-quality historical-research

help:
	@printf '%s\n' 'SETUP: help setup doctor' 'APPLICATION: dev backend frontend (Ctrl+C stops)' 'OFFLINE: demo e1 e2 e3 e4 compare (no keys/data)' 'EVALUATION: experiments results (offline; new local outputs)' 'OPTIONAL PAID: e2-openai e3-openai e4-openai (OPENAI_API_KEY and OPENAI_MODEL)' 'HISTORICAL: ingest-history ingest-daily (plan default), data-quality, historical-research' 'OPTIONAL PAPER BOT: bot-demo bot-test bot-status bot-kill (local; no brokerage)' 'TEST: test; MAINTENANCE: clean' 'Setup requires Python 3.12, Node 20+, npm, make and internet. No automatic ingestion/inference.'

setup:
	PYTHON=$(PYTHON) VENV=$(VENV) sh scripts/setup.sh

dev:
	VENV=$(abspath $(VENV)) sh scripts/dev.sh

demo:
	PYTHONPATH=src:tests/agents $(VENV_PYTHON) -m stock_radar.pipelines.research_evaluation E3 --scenario stock_radar_scenario:accept --mode fixture --max-output-tokens 1024

experiments:
	mkdir -p $(EXPERIMENTS)
	PYTHONPATH=src:tests/agents $(VENV_PYTHON) tests/agents/final_project_suite.py $(EXPERIMENTS)
	$(VENV_PYTHON) scripts/generate_static_report.py $(EXPERIMENTS) $(EXPERIMENTS)/report.html

test:
	PYTHONPATH=src:tests/agents PYTHONDONTWRITEBYTECODE=1 $(VENV_PYTHON) -m pytest -q

lint:
	$(VENV_PYTHON) -m black --check --line-length 79 src tests

typecheck:
	$(VENV_PYTHON) -m mypy --strict --no-incremental --cache-dir /dev/null src/stock_radar

verify: lint typecheck test
	cd $(FRONTEND) && npm run typecheck && npm run lint

build:
	cd $(FRONTEND) && npm run build


# Planning is the safe default. Live execution retains service approval gates.
INGEST_MODE ?= plan
INGEST_ARGS ?=

ingest-history:
	PYTHONPATH=src $(VENV_PYTHON) -m stock_radar.pipelines.historical_ingestion $(INGEST_MODE) $(INGEST_ARGS)

ingest-daily:
	PYTHONPATH=src $(VENV_PYTHON) -m stock_radar.pipelines.daily_ingestion $(INGEST_MODE) $(INGEST_ARGS)

data-quality:
	PYTHONPATH=src $(VENV_PYTHON) -m stock_radar.pipelines.data_quality

historical-research:
	PYTHONPATH=src $(VENV_PYTHON) -m stock_radar.pipelines.historical_research $(RESEARCH_ARGS)


.PHONY: help doctor backend frontend e1 e2 e3 e4 compare results e2-openai e3-openai e4-openai clean

doctor:
	$(PYTHON) --version
	node --version
	npm --version
	PYTHONPATH=src:tests/agents $(VENV_PYTHON) -c "import sqlite3,langgraph,openai,stock_radar.api.main,stock_radar_scenario; print('Imports OK; private data and live credentials optional')"

backend:
	PYTHONPATH=src:tests/agents $(VENV_PYTHON) -m uvicorn stock_radar.api.main:app --host 127.0.0.1 --port 8000

frontend:
	cd $(FRONTEND) && node node_modules/next/dist/bin/next dev --hostname 127.0.0.1 --port 3000

e1 e2 e3 e4:
	PYTHONPATH=src:tests/agents $(VENV_PYTHON) -m stock_radar.pipelines.research_evaluation $(shell echo $@ | tr a-z A-Z) --scenario stock_radar_scenario:accept --mode fixture --max-output-tokens 1024 --audit

compare:
	PYTHONPATH=src:tests/agents $(VENV_PYTHON) -m stock_radar.pipelines.research_evaluation compare --scenario stock_radar_scenario:accept --mode fixture --max-output-tokens 1024 --audit

results:
	$(VENV_PYTHON) -m json.tool docs/final_project/analysis/verified_results.json

e2-openai:
	@test -n "$$OPENAI_API_KEY" -a -n "$$OPENAI_MODEL" || (echo 'Set OPENAI_API_KEY and OPENAI_MODEL; this command incurs provider charges'; exit 2)
	mkdir -p $(EXPERIMENTS)
	PYTHONPATH=src:tests/agents $(VENV_PYTHON) -m stock_radar E2 --scenario stock_radar_scenario:accept --mode openai --model "$$OPENAI_MODEL" --timeout-ms 60000 --max-output-tokens 1024 --export $(EXPERIMENTS)/E2.json

e3-openai e4-openai:
	@test -n "$$OPENAI_API_KEY" -a -n "$$OPENAI_MODEL" || (echo 'Set OPENAI_API_KEY and OPENAI_MODEL; this command incurs provider charges'; exit 2)
	PYTHONPATH=src:tests/agents $(VENV_PYTHON) -m stock_radar.pipelines.decision_policy $(shell echo $@ | cut -d- -f1 | tr a-z A-Z) --scenario policy_scenarios:strong_both --policy research-v1 --mode openai --model "$$OPENAI_MODEL" --timeout-ms 60000 --max-output-tokens 1024 --output $(EXPERIMENTS)/$@.json

clean:
	@echo 'Remove only disposable Python bytecode caches; data, evidence and dependencies are preserved.'
	$(VENV_PYTHON) -c "from pathlib import Path; import shutil; [shutil.rmtree(p) for root in ('src','tests') for p in Path(root).rglob('__pycache__')]"

# Optional, isolated local paper bot. No automatic live inference or ingestion.
.PHONY: bot-demo bot-test bot-status bot-kill
bot-demo:
	PYTHONPATH=src $(VENV_PYTHON) -m stock_radar.pipelines.autonomous_trading demo

bot-test:
	PYTHONPATH=src:tests/agents PYTHONDONTWRITEBYTECODE=1 $(VENV_PYTHON) -m pytest -q tests/trading

bot-status:
	PYTHONPATH=src $(VENV_PYTHON) -m stock_radar.pipelines.autonomous_trading status

bot-kill:
	PYTHONPATH=src $(VENV_PYTHON) -m stock_radar.pipelines.autonomous_trading kill
