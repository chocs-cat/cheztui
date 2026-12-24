.PHONY: check

# One pytest process per core, five at most: more would swamp a busy laptop.
PARALLEL = -n auto --maxprocesses 5

# Everything CI checks except the packaging job. Run it before every push.
check:
	uv run ruff check .
	uv run ruff format --check .
	uv run ty check
	uv run pytest -q $(PARALLEL)
