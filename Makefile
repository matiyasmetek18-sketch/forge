PYTHON ?= .venv/bin/python
PYTEST ?= .venv/bin/pytest

.PHONY: setup doctor test test-fast quickstart build lint clean

setup:
	python3 -m venv .venv
	$(PYTHON) -m pip install -e ".[dev]"

doctor:
	PYTHONPATH=src $(PYTHON) -m forge.cli doctor

test:
	$(PYTEST) -q

test-fast:
	$(PYTEST) -q tests/test_architecture.py tests/test_ui.py tests/test_adversarial.py tests/test_expansion.py

quickstart:
	PYTHONPATH=src $(PYTHON) -m forge.cli quickstart --out-dir /tmp/forge-demo
	@echo "Preview report: open /tmp/forge-demo/report.html or run 'forge ui --db /tmp/forge-demo/quickstart.sqlite'"

build:
	rm -rf dist build
	$(PYTHON) -m pip wheel --no-deps -w dist .

lint:
	PYTHONPATH=src $(PYTHON) -W error -m compileall -q src tests
	$(PYTEST) -q tests/test_architecture.py

clean:
	rm -rf dist build .pytest_cache src/*.egg-info
