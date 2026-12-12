PY := .venv/bin/python

.PHONY: test lint check

test:
	$(PY) -m pytest -q

lint:
	@if command -v ruff >/dev/null 2>&1; then ruff check .; else echo "ruff not installed; skipping"; fi

check: lint test
