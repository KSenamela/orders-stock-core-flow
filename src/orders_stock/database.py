"""PostgreSQL connections and the database schema."""

from importlib.resources import files
from typing import Any

import psycopg
from psycopg.rows import DictRow, dict_row

# A connection whose rows come back as dicts, such as {"sku": "BAN-001", "stock": 50}.
Connection = psycopg.Connection[DictRow]

# Every connection runs in autocommit mode. A statement outside `with conn.transaction():`
# then commits on its own, and every `with conn.transaction():` block is one real
# BEGIN ... COMMIT. Without autocommit, psycopg would open a transaction at the first
# statement, and a later transaction() block would only be a savepoint inside it.
CONNECTION_KWARGS: dict[str, Any] = {
    "autocommit": True,
    "row_factory": dict_row,
    # Timestamps come back in UTC, whatever time zone the server or the computer uses.
    "options": "-c TimeZone=UTC",
}


def connect(database_url: str) -> Connection:
    """Open one connection, for the command line tools and the tests."""
    return psycopg.connect(database_url, **CONNECTION_KWARGS)


def apply_schema(conn: Connection) -> None:
    """Create the tables and the index in one transaction. Safe to run more than once."""
    schema = files("orders_stock").joinpath("schema.sql").read_text(encoding="utf-8")
    with conn.transaction():
        conn.execute(schema)
