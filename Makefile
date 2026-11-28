# HB Continuum developer entry points. Every target is safe to re-run.
PYTHON ?= python3
VENV ?= .venv
PY := $(VENV)/bin/python
PIP := $(VENV)/bin/python -m pip
TARGET ?=

.PHONY: help venv test mypy docs sidecar desktop install-cli clean

help:
	@echo "make venv         create $(VENV) and install dev + bundled requirements"
	@echo "make test         run the Python test suite"
	@echo "make mypy         type-check the engine"
	@echo "make docs         verify release-note claims against the inventory"
	@echo "make sidecar      build the batteries-included engine sidecar"
	@echo "make desktop      build the desktop bundles for this machine (set TARGET=)"
	@echo "make install-cli  install the CLI into a user directory (no system Python)"
	@echo "make clean        remove build output, caches and the frontend dist"

venv:
	$(PYTHON) -m venv $(VENV)
	$(PIP) install --upgrade pip
	$(PIP) install -r requirements-dev.txt -r requirements-bundled.txt

test:
	$(PY) -m unittest discover -s tests -v

mypy:
	$(PY) -m mypy

docs:
	$(PY) scripts/check_doc_fidelity.py

sidecar:
	$(PY) scripts/build_engine.py --smoke

desktop:
	cd frontend && npm ci && npm run build
	cd frontend && npm run tauri -- build $(if $(TARGET),--target $(TARGET),) \
		--config src-tauri/tauri.bundle.conf.json

install-cli:
	./scripts/install.sh --from-source

clean:
	rm -rf build dist .mypy_cache .pytest_cache frontend/dist
	find . -name '__pycache__' -type d -prune -exec rm -rf {} +
