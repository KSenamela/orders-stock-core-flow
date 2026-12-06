.PHONY: help install db db-down init-db seed seed-burst run consume demo-duplicates demo-outage lint test

help:  ## Show the available commands
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "}; {printf "  %-18s %s\n", $$1, $$2}'

install:  ## Install the dependencies into .venv
	uv sync

db:  ## Start PostgreSQL in Docker and wait until it is ready
	docker compose up -d --wait db

db-down:  ## Stop PostgreSQL (the data volume is kept)
	docker compose down

init-db:  ## Create the tables and the index in DATABASE_URL (safe to run again)
	uv run python -m orders_stock.manage init-db

seed:  ## Delete all orders and add the demo products in DATABASE_URL (deletes data)
	uv run python -m orders_stock.manage seed

run:  ## Start the API on http://127.0.0.1:8000 (Ctrl-C stops it)
	uv run uvicorn orders_stock.api:create_app --factory --host 127.0.0.1 --port 8000

seed-burst: seed  ## Load the demo data, then send a burst of orders with duplicates (needs make run; deletes data)
	uv run python scripts/demo.py burst

consume:  ## Print the order events feed as it grows (needs make run; Ctrl-C stops it)
	uv run python scripts/consume_events.py

demo-duplicates:  ## Demo: one order sent twice at the same moment is saved once (needs make run)
	uv run python scripts/demo.py duplicates

demo-outage:  ## Demo: an inventory outage, then the catch-up (needs make run)
	uv run python scripts/demo.py outage

lint:  ## Check the code style
	uv run ruff check .
	uv run ruff format --check .

test:  ## Run all tests (the integration tests need TEST_DATABASE_URL)
	uv run pytest
