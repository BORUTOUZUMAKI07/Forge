# Forge single-command quality & security gates (mirrored in CI).
# Windows users without `make` can run the same commands directly via `python scripts/check.py`.

.PHONY: format lint typecheck test security check build

format:
	uv run ruff format --check .

lint:
	uv run ruff check .

typecheck:
	uv run mypy src

test:
	uv run pytest -q

security:
	python .github/scripts/check_secrets.py
	uv run pip-audit -l --skip-editable

check: format lint typecheck test security

build:
	uv build
