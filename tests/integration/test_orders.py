"""Order intake: POST /orders and GET /orders/{order_ref}.

Every test starts with no orders and the two test products from conftest.py: BAN-001 at 199
cents with 50 in stock, and APL-003 at 349 cents with 30 in stock.
"""

import threading
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from orders_stock.database import Connection, connect
from orders_stock.orders import OrderLine, create_order

pytestmark = pytest.mark.integration

# The example order from SOLUTION.md.
ORDER = {
    "order_ref": "web-100045",
    "customer_id": "cust-42",
    "items": [{"sku": "BAN-001", "qty": 2}, {"sku": "APL-003", "qty": 1}],
}


def counts(conn: Connection) -> tuple[int, int, int]:
    """The number of orders, order items and outbox rows."""
    row = conn.execute(
        "SELECT (SELECT count(*) FROM orders) AS orders,"
        " (SELECT count(*) FROM order_items) AS items,"
        " (SELECT count(*) FROM outbox) AS outbox"
    ).fetchone()
    assert row is not None
    return row["orders"], row["items"], row["outbox"]


def with_changes(**changes: Any) -> dict[str, Any]:
    """The example order with some fields changed. A value of None removes that field."""
    order = {**ORDER, **changes}
    return {key: value for key, value in order.items() if value is not None}


def test_a_new_order_gets_201_with_its_total_and_the_prices(client: TestClient) -> None:
    response = client.post("/orders", json=ORDER)

    assert response.status_code == 201
    body = response.json()
    assert body.pop("created_at").endswith("Z")
    assert body == {
        "order_ref": "web-100045",
        "customer_id": "cust-42",
        "status": "accepted",
        "total_cents": 747,
        "items": [
            {"sku": "BAN-001", "qty": 2, "unit_price_cents": 199},
            {"sku": "APL-003", "qty": 1, "unit_price_cents": 349},
        ],
    }


def test_get_returns_the_saved_order(client: TestClient) -> None:
    created = client.post("/orders", json=ORDER).json()

    response = client.get("/orders/web-100045")

    assert response.status_code == 200
    assert response.json() == created


def test_get_of_an_unknown_order_ref_is_404(client: TestClient) -> None:
    assert client.get("/orders/web-999999").status_code == 404


@pytest.mark.parametrize("order_ref", ["web%00", "web%20100045", "a" * 65])
def test_get_of_an_order_ref_that_could_never_be_saved_is_404(
    client: TestClient, order_ref: str
) -> None:
    assert client.get(f"/orders/{order_ref}").status_code == 404


def test_the_order_is_saved_with_one_outbox_row_for_the_worker(
    client: TestClient, conn: Connection
) -> None:
    client.post("/orders", json=ORDER)

    assert counts(conn) == (1, 2, 1)
    outbox = conn.execute("SELECT payload, status, processed_at FROM outbox").fetchone()
    assert outbox == {
        "payload": {
            "order_ref": "web-100045",
            "items": [{"sku": "BAN-001", "qty": 2}, {"sku": "APL-003", "qty": 1}],
        },
        "status": "accepted",
        "processed_at": None,
    }


def test_taking_an_order_does_not_touch_the_stock(client: TestClient, conn: Connection) -> None:
    client.post("/orders", json=ORDER)

    stock = conn.execute("SELECT sku, stock FROM products ORDER BY sku").fetchall()
    assert stock == [{"sku": "APL-003", "stock": 30}, {"sku": "BAN-001", "stock": 50}]
    assert conn.execute("SELECT count(*) AS n FROM stock_movements").fetchone() == {"n": 0}


def test_a_duplicate_gets_200_with_the_saved_order_and_saves_nothing(
    client: TestClient, conn: Connection
) -> None:
    first = client.post("/orders", json=ORDER)

    second = client.post("/orders", json=ORDER)

    assert second.status_code == 200
    assert second.json() == first.json()
    assert counts(conn) == (1, 2, 1)


def test_a_duplicate_with_other_items_still_gets_the_first_order(
    client: TestClient, conn: Connection
) -> None:
    # A known limitation (see SOLUTION.md): a duplicate is not compared with the saved order.
    first = client.post("/orders", json=ORDER)

    other = with_changes(customer_id="cust-7", items=[{"sku": "APL-003", "qty": 5}])
    second = client.post("/orders", json=other)

    assert second.status_code == 200
    assert second.json() == first.json()
    assert counts(conn) == (1, 2, 1)


def test_repeated_skus_are_merged_into_one_line(client: TestClient, conn: Connection) -> None:
    items = [
        {"sku": "BAN-001", "qty": 2},
        {"sku": "APL-003", "qty": 1},
        {"sku": "BAN-001", "qty": 3},
    ]

    body = client.post("/orders", json=with_changes(items=items)).json()

    assert body["items"] == [
        {"sku": "BAN-001", "qty": 5, "unit_price_cents": 199},
        {"sku": "APL-003", "qty": 1, "unit_price_cents": 349},
    ]
    assert body["total_cents"] == 5 * 199 + 349
    payload = conn.execute("SELECT payload FROM outbox").fetchone()
    assert payload == {
        "payload": {
            "order_ref": "web-100045",
            "items": [{"sku": "BAN-001", "qty": 5}, {"sku": "APL-003", "qty": 1}],
        }
    }


def test_the_order_keeps_the_price_it_was_saved_with(client: TestClient, conn: Connection) -> None:
    client.post("/orders", json=ORDER)

    conn.execute("UPDATE products SET price_cents = 999 WHERE sku = 'BAN-001'")

    body = client.get("/orders/web-100045").json()
    assert body["total_cents"] == 747
    assert body["items"][0] == {"sku": "BAN-001", "qty": 2, "unit_price_cents": 199}


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"order_ref": None}, id="order_ref missing"),
        pytest.param({"order_ref": ""}, id="order_ref empty"),
        pytest.param({"order_ref": "web 100045"}, id="order_ref with a space"),
        pytest.param({"order_ref": "web/100045"}, id="order_ref with a slash"),
        pytest.param({"order_ref": "a" * 65}, id="order_ref of 65 characters"),
        pytest.param({"order_ref": 100045}, id="order_ref a number"),
        pytest.param({"customer_id": None}, id="customer_id missing"),
        pytest.param({"customer_id": ""}, id="customer_id empty"),
        pytest.param({"customer_id": "c" * 65}, id="customer_id of 65 characters"),
        pytest.param({"items": None}, id="items missing"),
        pytest.param({"items": []}, id="no items"),
        pytest.param({"items": [{"sku": "BAN-001", "qty": 1}] * 51}, id="51 lines"),
        pytest.param({"items": [{"sku": "BAN-001"}]}, id="qty missing"),
        pytest.param({"items": [{"sku": "BAN-001", "qty": 0}]}, id="qty 0"),
        pytest.param({"items": [{"sku": "BAN-001", "qty": -1}]}, id="qty negative"),
        pytest.param({"items": [{"sku": "BAN-001", "qty": 2.5}]}, id="qty 2.5"),
        pytest.param({"items": [{"sku": "BAN-001", "qty": "2"}]}, id="qty a string"),
        pytest.param({"items": [{"sku": "BAN-001", "qty": True}]}, id="qty true"),
        pytest.param({"items": [{"sku": "BAN-001", "qty": 1001}]}, id="qty 1001"),
        pytest.param(
            {"items": [{"sku": "BAN-001", "qty": 600}, {"sku": "BAN-001", "qty": 401}]},
            id="qty 1001 after merging",
        ),
        pytest.param({"items": [{"qty": 1}]}, id="sku missing"),
        pytest.param({"items": [{"sku": "", "qty": 1}]}, id="sku empty"),
        pytest.param({"items": [{"sku": "NOPE-999", "qty": 1}]}, id="unknown sku"),
        pytest.param({"items": [{"sku": "BAN-001\x00", "qty": 1}]}, id="sku with a NUL"),
        pytest.param({"customer_id": "cust\x00-42"}, id="customer_id with a NUL"),
        pytest.param(
            {"items": [{"sku": "BAN-001", "qty": 1}, {"sku": "NOPE-999", "qty": 1}]},
            id="one unknown sku among known ones",
        ),
    ],
)
def test_bad_input_gets_422_and_saves_nothing(
    client: TestClient, conn: Connection, changes: dict[str, Any]
) -> None:
    response = client.post("/orders", json=with_changes(**changes))

    assert response.status_code == 422
    assert counts(conn) == (0, 0, 0)


def test_an_unknown_sku_error_points_at_its_line(client: TestClient) -> None:
    items = [{"sku": "BAN-001", "qty": 1}, {"sku": "NOPE-999", "qty": 1}]

    response = client.post("/orders", json=with_changes(items=items))

    assert response.json()["detail"] == [
        {
            "type": "unknown_sku",
            "loc": ["body", "items", 1, "sku"],
            "msg": "Unknown SKU: NOPE-999",
            "input": "NOPE-999",
        }
    ]


def test_the_largest_order_within_the_limits_is_accepted(client: TestClient) -> None:
    order = with_changes(
        order_ref="a" * 64, customer_id="c" * 64, items=[{"sku": "BAN-001", "qty": 20}] * 50
    )

    response = client.post("/orders", json=order)

    assert response.status_code == 201
    assert response.json()["items"] == [{"sku": "BAN-001", "qty": 1000, "unit_price_cents": 199}]


def test_a_total_too_large_for_the_database_gets_422_and_saves_nothing(
    client: TestClient, conn: Connection
) -> None:
    # 1000 x 2,147,484 cents is just above the largest integer the total column holds.
    conn.execute("UPDATE products SET price_cents = 2147484 WHERE sku = 'BAN-001'")

    response = client.post("/orders", json=with_changes(items=[{"sku": "BAN-001", "qty": 1000}]))

    assert response.status_code == 422
    assert response.json()["detail"][0]["type"] == "total_too_large"
    assert counts(conn) == (0, 0, 0)


def start_duplicate_in_thread(database_url: str) -> tuple[threading.Thread, dict[str, Any]]:
    """Send the example order through create_order in another thread, like a second request."""
    result: dict[str, Any] = {}

    def run() -> None:
        with connect(database_url) as conn:
            lines = [OrderLine("BAN-001", 2), OrderLine("APL-003", 1)]
            result["order"], result["created"] = create_order(conn, "web-100045", "cust-42", lines)

    thread = threading.Thread(target=run)
    thread.start()
    return thread, result


def insert_order_without_committing(conn: Connection) -> None:
    """Do what request A does inside its transaction, up to just before its COMMIT."""
    row = conn.execute(
        "INSERT INTO orders (order_ref, customer_id, total_cents)"
        " VALUES ('web-100045', 'cust-42', 747) RETURNING id"
    ).fetchone()
    assert row is not None
    conn.execute(
        "INSERT INTO order_items (order_id, sku, qty, unit_price_cents)"
        " VALUES (%s, 'BAN-001', 2, 199), (%s, 'APL-003', 1, 349)",
        (row["id"], row["id"]),
    )
    conn.execute(
        "INSERT INTO outbox (order_id, payload) VALUES (%s, '{}')",
        (row["id"],),
    )


def wait_until_blocked_by(conn: Connection, database_url: str) -> None:
    """Wait until PostgreSQL reports a session blocked by the transaction open on `conn`."""
    with connect(database_url) as watcher:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            row = watcher.execute(
                "SELECT count(*) AS n FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))",
                (conn.info.backend_pid,),
            ).fetchone()
            if row is not None and row["n"] > 0:
                return
            time.sleep(0.02)
    pytest.fail("The second request never waited for the first one's lock")


def test_a_duplicate_at_the_same_moment_waits_and_gets_the_saved_order(
    database_url: str, conn: Connection
) -> None:
    # Request A has saved the order but not committed yet.
    with conn.transaction():
        insert_order_without_committing(conn)
        # Request B arrives with the same order_ref.
        thread, result = start_duplicate_in_thread(database_url)
        wait_until_blocked_by(conn, database_url)
    # A has committed.
    thread.join(timeout=5)

    assert not thread.is_alive()
    assert result["created"] is False
    assert result["order"]["total_cents"] == 747
    assert counts(conn) == (1, 2, 1)


def test_a_duplicate_saves_the_order_when_the_first_request_rolls_back(
    database_url: str, conn: Connection
) -> None:
    class RollBack(Exception):
        pass

    # Request A saves the order, then fails before its COMMIT.
    with pytest.raises(RollBack), conn.transaction():
        insert_order_without_committing(conn)
        thread, result = start_duplicate_in_thread(database_url)
        wait_until_blocked_by(conn, database_url)
        raise RollBack
    thread.join(timeout=5)

    assert not thread.is_alive()
    assert result["created"] is True
    assert counts(conn) == (1, 2, 1)
