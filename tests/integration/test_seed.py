"""The seed puts the database back to the demo products at their starting stock.

Every test starts with no orders and the two test products from conftest.py. The seed replaces
those with the four demo products.
"""

import pytest
from psycopg import sql
from psycopg.types.json import Jsonb

from orders_stock.database import Connection
from orders_stock.seed import DEMO_PRODUCTS, seed

pytestmark = pytest.mark.integration


def add_order(conn: Connection, order_ref: str) -> int:
    """Save an order for 2 bananas the way order intake will, and return its outbox id."""
    order = conn.execute(
        "INSERT INTO orders (order_ref, customer_id, total_cents)"
        " VALUES (%s, 'cust-42', 398) RETURNING id",
        (order_ref,),
    ).fetchone()
    assert order is not None
    conn.execute(
        "INSERT INTO order_items (order_id, sku, qty, unit_price_cents)"
        " VALUES (%s, 'BAN-001', 2, 199)",
        (order["id"],),
    )
    outbox = conn.execute(
        "INSERT INTO outbox (order_id, payload) VALUES (%s, %s) RETURNING id",
        (order["id"], Jsonb({"order_ref": order_ref, "items": [{"sku": "BAN-001", "qty": 2}]})),
    ).fetchone()
    assert outbox is not None
    return outbox["id"]


def products(conn: Connection) -> list[tuple[str, str, int, int]]:
    rows = conn.execute("SELECT sku, name, price_cents, stock FROM products ORDER BY sku")
    return [(r["sku"], r["name"], r["price_cents"], r["stock"]) for r in rows]


def ledger(conn: Connection) -> list[tuple[str | None, str, int]]:
    rows = conn.execute("SELECT order_ref, sku, qty_change FROM stock_movements ORDER BY sku, id")
    return [(r["order_ref"], r["sku"], r["qty_change"]) for r in rows]


def count_rows(conn: Connection, table: str) -> int:
    # sql.Identifier quotes the table name safely. Never paste names into SQL with f-strings.
    query = sql.SQL("SELECT count(*) AS n FROM {}").format(sql.Identifier(table))
    row = conn.execute(query).fetchone()
    assert row is not None
    return row["n"]


def test_the_seed_adds_the_demo_products_at_their_starting_stock(conn: Connection) -> None:
    seed(conn)

    # Written out by hand rather than taken from DEMO_PRODUCTS, so a typo in seed.py fails
    # this test. They are in sku order, the order products() returns.
    assert products(conn) == [
        ("APL-003", "Apples 1kg", 349, 30),
        ("BAN-001", "Bananas 1kg", 199, 50),
        ("BRD-004", "White bread 700g", 1899, 15),
        ("MLK-002", "Full cream milk 2L", 2899, 20),
    ]


def test_each_products_ledger_rows_add_up_to_its_stock(conn: Connection) -> None:
    seed(conn)

    rows = conn.execute("SELECT sku, sum(qty_change) AS total FROM stock_movements GROUP BY sku")
    ledger_by_sku = {row["sku"]: row["total"] for row in rows}
    stock_by_sku = {sku: stock for sku, _name, _price_cents, stock in products(conn)}
    assert ledger_by_sku == stock_by_sku
    # The seed rows hold the starting stock, so they belong to no order.
    order_refs = [order_ref for order_ref, _sku, _qty_change in ledger(conn)]
    assert order_refs == [None] * len(DEMO_PRODUCTS)


def test_the_seed_removes_old_orders_and_puts_the_stock_back(conn: Connection) -> None:
    seed(conn)
    # An order took 2 bananas: the stock went down and the ledger recorded it.
    add_order(conn, "web-1")
    conn.execute("UPDATE products SET stock = stock - 2 WHERE sku = 'BAN-001'")
    conn.execute(
        "INSERT INTO stock_movements (order_ref, sku, qty_change) VALUES ('web-1', 'BAN-001', -2)"
    )

    seed(conn)

    assert count_rows(conn, "orders") == 0
    assert count_rows(conn, "order_items") == 0
    assert count_rows(conn, "outbox") == 0
    assert products(conn) == sorted(DEMO_PRODUCTS)
    assert ("web-1", "BAN-001", -2) not in ledger(conn)


def test_seeding_twice_gives_the_same_result_as_seeding_once(conn: Connection) -> None:
    seed(conn)
    after_one_seed = (products(conn), ledger(conn))

    seed(conn)

    assert (products(conn), ledger(conn)) == after_one_seed


def test_outbox_ids_keep_counting_after_a_reseed(conn: Connection) -> None:
    # The events feed will use outbox ids as event ids, and a consumer saves the last one it
    # saw. If a reseed started the ids at 1 again, that consumer would skip the new events.
    seed(conn)
    id_before = add_order(conn, "web-1")

    seed(conn)
    id_after = add_order(conn, "web-2")

    assert id_after > id_before
