.PHONY: install dev test repro repro-switch strace verify-local verify-compose demo up down logs clean

PYTHON ?= python3
VENV ?= .venv

install:
	$(PYTHON) -m pip install -r requirements.txt

dev:
	$(PYTHON) -m pip install -r requirements-dev.txt

test:
	$(PYTHON) -m pytest -q

repro:
	$(PYTHON) scripts/reproduce_bug.py

repro-switch:
	$(PYTHON) scripts/reproduce_switch_faults.py

strace:
	./scripts/strace_watch.sh --both

verify-local:
	$(PYTHON) scripts/verify_e2e.py

verify-compose:
	./scripts/verify_e2e.sh compose

demo:
	./scripts/demo_api.sh

up:
	docker compose up -d --build api

down:
	docker compose down

logs:
	docker compose logs -f api

clean:
	rm -rf data artifacts/e2e/work artifacts/repro/work artifacts/switch-faults/work artifacts/strace/work-*
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
