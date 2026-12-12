# AGENTS.md — career-pipeline

Job scraper (`jobspy/`) plus the Cockpit TUI/pipeline (`cockpit/`, `run_pipeline.py`).

## Commands
- Test: `make test` (runs `.venv/bin/python -m pytest -q`)
- Narrow: `.venv/bin/python -m pytest tests/<file>.py -q`
- Lint: `make lint` (ruff; skipped with a note if ruff is not installed)
- Pre-push: `make check` (lint + test)

## Do not touch or commit
- `pipeline_config.json`, `credentials.json`, `.env`, `proxies.txt`, `.pipeline_state/`, `data/` outputs: local and secret.
- Work in a worktree under `.worktrees/<branch>`; never commit to `main`.
