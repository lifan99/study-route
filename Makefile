PYTHON := .venv/bin/python
NPM ?= npm

# A developer shell may still have live tests enabled. Only acceptance opts back in.
unexport STUDYROUTE_LIVE_MODEL_TEST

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
acceptance: export STUDYROUTE_LIVE_MODEL_TEST := 1
acceptance: check e2e
	node tests/e2e/run_browser.mjs --real-model
	node tests/e2e/run_browser.mjs --real-model --missing-source

.PHONY: check-evals
check-evals:
	cd web && $(NPM) run build
	test -f web/dist/index.html
	$(PYTHON) -m ruff format --check evals tests/evaluation
	$(PYTHON) -m ruff check evals tests/evaluation
	@set -e; results=$$(mktemp); trap 'rm -f "$$results"' EXIT; \
		STUDYROUTE_REQUIRE_BROWSER=1 $(PYTHON) -m pytest -q tests/evaluation --junitxml="$$results"; \
		$(PYTHON) -c 'import sys, xml.etree.ElementTree as ET; '\
'tests = ET.parse(sys.argv[1]).iter("testcase"); '\
'actual = {t.get("name") for t in tests if not len(t)}; '\
'expected = {"test_ui_and_batch[" + c + "]" for c in ("F01","A03","D01","H02")}; '\
'sys.exit("Missing Chromium parity: " + str(expected - actual)) if expected - actual else print("Chromium parity passed:", sorted(expected))' "$$results"
	PATH="$(CURDIR)/.venv/bin:$$PATH" node tests/e2e/evaluation_report.mjs
