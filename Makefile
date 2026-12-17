.PHONY: install test lint bench run demo

install:
	pip install -e ".[dev]"

lint:
	ruff check src tests && ruff format --check src tests && mypy

test:
	pytest -q

bench:
	datahound bench --out benchmarks/results.json

run:
	datahound -v run pipelines/payments_radar.yaml --publish reports/latest
