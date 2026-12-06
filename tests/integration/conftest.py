"""Fixtures for the integration tests, which run against a real PostgreSQL test database.

The tests read TEST_DATABASE_URL from the environment or from the repository's .env. Its
database name must end in _test, because every test run drops the schema and creates it again.
"""

from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict
from pydantic_settings import BaseSettings, SettingsConfigDict

from orders_stock.api import create_app
from orders_stock.config import Settings
from orders_stock.database import Connection, apply_schema, connect

# The products every test starts with: (sku, name, price_cents, stock).
TEST_PRODUCTS = [
    ("BAN-001", "Bananas 1kg", 199, 50),
    ("APL-003", "Apples 1kg", 349, 30),
]


# The .env in the repository folder, wherever pytest is started from.
ENV_FILE = Path(__file__).resolve().parents[2] / ".env"


class _TestSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ENV_FILE, extra="ignore")

    test_database_url: str | None = None


@pytest.fixture(scope="session")
def database_url() -> str:
    """Once per test run: check the URL names a test database, then give it a fresh schema."""
    url = _TestSettings().test_database_url
    if not url:
        pytest.skip("TEST_DATABASE_URL is not set, so the integration tests are skipped")
    dbname = str(conninfo_to_dict(url).get("dbname", ""))
    if not dbname.endswith("_test"):
        pytest.fail(
            f"TEST_DATABASE_URL must name a database ending in _test, not {dbname!r}",
            pytrace=False,
        )
    try:
        conn = connect(url)
    except psycopg.OperationalError as exc:
        pytest.fail(
            f"Cannot connect to TEST_DATABASE_URL. Is PostgreSQL running (make db)? {exc}",
            pytrace=False,
        )
    with conn:
        conn.execute("DROP SCHEMA IF EXISTS public CASCADE")
        conn.execute("CREATE SCHEMA public")
        apply_schema(conn)
    return url


@pytest.fixture(autouse=True)
def clean_database(database_url: str) -> None:
    """Start every test with no orders and the test products at their starting stock."""
    with connect(database_url) as conn, conn.transaction():
        # RESTART IDENTITY starts the ids at 1 again, so every test sees the same ids.
        conn.execute(
            "TRUNCATE outbox, order_items, orders, stock_movements, products RESTART IDENTITY"
        )
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO products (sku, name, price_cents, stock) VALUES (%s, %s, %s, %s)",
                TEST_PRODUCTS,
            )


@pytest.fixture
def conn(database_url: str) -> Iterator[Connection]:
    """A connection to the test database, closed again after the test."""
    with connect(database_url) as conn:
        yield conn


@pytest.fixture
def client(database_url: str) -> Iterator[TestClient]:
    """The API on the test database, without the worker, so orders stay accepted.

    The with block runs the app's start-up, which opens the pool.
    """
    settings = Settings(database_url=database_url, worker_enabled=False)
    with TestClient(create_app(settings)) as client:
        yield client


@pytest.fixture
def worker_client(database_url: str) -> Iterator[TestClient]:
    """The API on the test database, with the worker looking for new rows every 0.05 s."""
    settings = Settings(
        database_url=database_url, worker_enabled=True, worker_poll_interval_seconds=0.05
    )
    with TestClient(create_app(settings)) as client:
        yield client
