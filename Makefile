PYTHON := .venv/bin/python
NPM ?= npm

.PHONY: check check-python check-web
check: check-python check-web

check-python:
	$(PYTHON) -m ruff format --check src tests scripts
	$(PYTHON) -m ruff check src tests scripts
	$(PYTHON) -m pytest -q

check-web:
	cd web && $(NPM) run check

.PHONY: e2e
e2e: check-web
	cd web && $(NPM) run test:browser
	node tests/e2e/run_browser.mjs
	node tests/e2e/run_browser.mjs --source-library
	node tests/e2e/run_browser.mjs --review-old-hint
	node tests/e2e/run_browser.mjs --multi-materials
	node tests/e2e/run_browser.mjs --learning-submit-retry
	node tests/e2e/run_browser.mjs --learning-attempt-review
	node tests/e2e/chat_web_workflow.mjs
	node tests/e2e/general_tools.mjs

.PHONY: acceptance
acceptance: export ZHIBU_LIVE_MODEL_TEST := 1
acceptance: check e2e
	node tests/e2e/run_browser.mjs --real-model
	node tests/e2e/run_browser.mjs --real-model --missing-source
