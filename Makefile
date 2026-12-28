# One command that runs what CI runs (issue #15). CI's lint-and-unit job calls these same targets,
# so the two cannot drift. Needs uv 0.13.7, the version CI pins (.github/workflows/ci.yml).
.PHONY: check install lint constraints test

check: install lint constraints test

# Install exactly what uv.lock pins; 3.12 like the python:3.12-slim images.
install:
	uv sync --locked --all-extras --python 3.12

lint:
	uv run --frozen ruff check .

# The images install with -c constraints.txt; fail if those files drift from uv.lock.
constraints:
	scripts/export_constraints.sh --check

# Hermetic: integration, live and visual tests are excluded by default.
test:
	uv run --frozen pytest --cov=app --cov=runner --cov=corpus --cov=evaluations --cov-report=term-missing --cov-fail-under=90
