.PHONY: help install db db-down lint test

help:  ## Show the available commands
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "}; {printf "  %-18s %s\n", $$1, $$2}'

install:  ## Install the dependencies into .venv
	uv sync

db:  ## Start PostgreSQL in Docker and wait until it is ready
	docker compose up -d --wait db

db-down:  ## Stop PostgreSQL (the data volume is kept)
	docker compose down

lint:  ## Check the code style
	uv run ruff check .
	uv run ruff format --check .

test:  ## Run all tests (the integration tests need TEST_DATABASE_URL)
	uv run pytest
