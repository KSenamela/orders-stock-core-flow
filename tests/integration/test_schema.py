"""The database itself rejects data that would break the core rules.

Most tests write to the tables directly, the way buggy code could, and check that PostgreSQL
refuses. A few check what must still be allowed, and that the schema can be applied again
without losing data. Every test starts with no orders and the two test products (see
conftest.py).
"""

from datetime import UTC, datetime
from typing import Any

import pytest
from psycopg import errors, sql
from psycopg.types.json import Jsonb

from orders_stock.database import Connection, apply_schema

pytestmark = pytest.mark.integration

PAYLOAD = Jsonb({"order_ref": "web-1", "items": [{"sku": "BAN-001", "qty": 2}]})


def insert_order(
    conn: Connection,
    order_ref: str = "web-1",
    customer_id: str = "cust-42",
    total_cents: int = 398,
) -> int:
    row = conn.execute(
        "INSERT INTO orders (order_ref, customer_id, total_cents) VALUES (%s, %s, %s) RETURNING id",
        (order_ref, customer_id, total_cents),
    ).fetchone()
    assert row is not None
    return row["id"]


def insert_order_line(conn: Connection, order_id: int, qty: int = 1) -> None:
    conn.execute(
        "INSERT INTO order_items (order_id, sku, qty, unit_price_cents)"
        " VALUES (%s, 'BAN-001', %s, 199)",
        (order_id, qty),
    )


def insert_outbox_row(conn: Connection, order_id: int) -> dict[str, Any]:
    row = conn.execute(
        "INSERT INTO outbox (order_id, payload) VALUES (%s, %s) RETURNING status, processed_at",
        (order_id, PAYLOAD),
    ).fetchone()
    assert row is not None
    return row


def add_ledger_row(conn: Connection, order_ref: str | None, qty_change: int) -> None:
    conn.execute(
        "INSERT INTO stock_movements (order_ref, sku, qty_change) VALUES (%s, 'BAN-001', %s)",
        (order_ref, qty_change),
    )


def stock_of(conn: Connection, sku: str) -> int:
    row = conn.execute("SELECT stock FROM products WHERE sku = %s", (sku,)).fetchone()
    assert row is not None
    return row["stock"]


def count_rows(conn: Connection, table: str) -> int:
    # sql.Identifier quotes the table name safely. Never paste names into SQL with f-strings.
    query = sql.SQL("SELECT count(*) AS n FROM {}").format(sql.Identifier(table))
    row = conn.execute(query).fetchone()
    assert row is not None
    return row["n"]


# products


def test_stock_can_never_go_below_zero(conn: Connection) -> None:
    with pytest.raises(errors.CheckViolation):
        conn.execute("UPDATE products SET stock = stock - 51 WHERE sku = 'BAN-001'")

    assert stock_of(conn, "BAN-001") == 50


# orders


def test_an_order_ref_can_only_be_saved_once(conn: Connection) -> None:
    insert_order(conn, "web-1")

    with pytest.raises(errors.UniqueViolation):
        insert_order(conn, "web-1")


@pytest.mark.parametrize(
    "order_ref",
    [
        pytest.param("web-100045", id="typical"),
        pytest.param("A_b-9", id="letters-digits-dash-underscore"),
        pytest.param("x" * 64, id="64-characters"),
    ],
)
def test_these_order_refs_are_allowed(conn: Connection, order_ref: str) -> None:
    insert_order(conn, order_ref)


@pytest.mark.parametrize(
    "order_ref",
    [
        pytest.param("", id="empty"),
        pytest.param("has space", id="space"),
        pytest.param("semi;colon", id="semicolon"),
        pytest.param("x" * 65, id="65-characters"),
    ],
)
def test_an_order_ref_must_be_1_to_64_letters_digits_dashes_or_underscores(
    conn: Connection, order_ref: str
) -> None:
    with pytest.raises(errors.CheckViolation):
        insert_order(conn, order_ref)


@pytest.mark.parametrize(
    "customer_id", [pytest.param("", id="empty"), pytest.param("x" * 65, id="65-characters")]
)
def test_a_customer_id_must_be_1_to_64_characters(conn: Connection, customer_id: str) -> None:
    with pytest.raises(errors.CheckViolation):
        insert_order(conn, customer_id=customer_id)


def test_a_total_can_not_be_negative(conn: Connection) -> None:
    with pytest.raises(errors.CheckViolation):
        insert_order(conn, total_cents=-1)


# order_items


@pytest.mark.parametrize("qty", [0, -2])
def test_an_order_line_needs_a_quantity_above_zero(conn: Connection, qty: int) -> None:
    order_id = insert_order(conn)

    with pytest.raises(errors.CheckViolation):
        insert_order_line(conn, order_id, qty)


def test_an_order_can_not_list_the_same_sku_twice(conn: Connection) -> None:
    order_id = insert_order(conn)
    insert_order_line(conn, order_id)

    with pytest.raises(errors.UniqueViolation):
        insert_order_line(conn, order_id)


# outbox


def test_a_new_outbox_row_starts_as_accepted_and_not_processed(conn: Connection) -> None:
    row = insert_outbox_row(conn, insert_order(conn))

    assert row == {"status": "accepted", "processed_at": None}


def test_an_order_has_at_most_one_outbox_row(conn: Connection) -> None:
    order_id = insert_order(conn)
    insert_outbox_row(conn, order_id)

    with pytest.raises(errors.UniqueViolation):
        insert_outbox_row(conn, order_id)


@pytest.mark.parametrize(
    ("status", "processed_at"),
    [
        pytest.param("shipped", datetime.now(UTC), id="unknown-status"),
        pytest.param("accepted", datetime.now(UTC), id="accepted-but-processed"),
        pytest.param("confirmed", None, id="confirmed-but-not-processed"),
    ],
)
def test_the_status_and_processed_at_must_fit_together(
    conn: Connection, status: str, processed_at: datetime | None
) -> None:
    order_id = insert_order(conn)

    with pytest.raises(errors.CheckViolation):
        conn.execute(
            "INSERT INTO outbox (order_id, payload, status, processed_at) VALUES (%s, %s, %s, %s)",
            (order_id, PAYLOAD, status, processed_at),
        )


# stock_movements (the stock ledger)


def test_an_order_can_change_the_stock_of_a_product_only_once(conn: Connection) -> None:
    add_ledger_row(conn, "web-1", -2)

    with pytest.raises(errors.UniqueViolation):
        add_ledger_row(conn, "web-1", -2)


def test_ledger_rows_without_an_order_ref_can_repeat(conn: Connection) -> None:
    # The seed rows have no order_ref, and two NULLs never clash in a UNIQUE constraint.
    add_ledger_row(conn, None, 50)
    add_ledger_row(conn, None, 10)

    assert count_rows(conn, "stock_movements") == 2


def test_a_ledger_row_must_change_the_stock(conn: Connection) -> None:
    with pytest.raises(errors.CheckViolation):
        add_ledger_row(conn, "web-1", 0)


# the schema as a whole


def test_a_failed_statement_rolls_back_the_whole_transaction(conn: Connection) -> None:
    with pytest.raises(errors.UniqueViolation), conn.transaction():
        insert_order(conn, "web-1")  # this insert works on its own...
        insert_order(conn, "web-1")  # ...but this one fails, so both are undone

    assert count_rows(conn, "orders") == 0


def test_the_schema_can_be_applied_again_without_losing_data(conn: Connection) -> None:
    insert_order(conn, "web-1")

    apply_schema(conn)

    assert count_rows(conn, "orders") == 1
