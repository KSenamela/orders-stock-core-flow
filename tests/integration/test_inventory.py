"""The inventory worker, pausing and resuming it, and GET /products/{sku}/stock.

Every test starts with no orders and the two test products from conftest.py: BAN-001 at 199
cents with 50 in stock, and APL-003 at 349 cents with 30 in stock.
"""

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient

from orders_stock.database import Connection
from orders_stock.inventory import process_next
from orders_stock.orders import OrderLine, create_order

pytestmark = pytest.mark.integration


def add_order(conn: Connection, order_ref: str, *lines: tuple[str, int]) -> None:
    """Save an order the way POST /orders does, with its outbox row."""
    create_order(conn, order_ref, "cust-42", [OrderLine(sku, qty) for sku, qty in lines])


def stock(conn: Connection) -> dict[str, int]:
    return {r["sku"]: r["stock"] for r in conn.execute("SELECT sku, stock FROM products")}


def ledger(conn: Connection) -> list[tuple[str | None, str, int]]:
    rows = conn.execute("SELECT order_ref, sku, qty_change FROM stock_movements ORDER BY id")
    return [(r["order_ref"], r["sku"], r["qty_change"]) for r in rows]


def statuses(conn: Connection) -> dict[str, str]:
    rows = conn.execute(
        "SELECT o.order_ref, ob.status FROM orders o JOIN outbox ob ON ob.order_id = o.id"
    )
    return {r["order_ref"]: r["status"] for r in rows}


def sessions_blocked_by(conn: Connection) -> int:
    """The number of sessions waiting for a lock that the transaction on `conn` holds."""
    row = conn.execute(
        "SELECT count(*) AS n FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))",
        (conn.info.backend_pid,),
    ).fetchone()
    assert row is not None
    return row["n"]


def wait_for(check: Callable[[], Any], timeout: float = 5) -> None:
    """Wait until check() is true, for the worker in its own thread."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.02)
    pytest.fail("Gave up waiting for the worker")


# process_next, one outbox row at a time


def test_an_order_with_enough_stock_is_confirmed(conn: Connection) -> None:
    add_order(conn, "web-1", ("BAN-001", 2), ("APL-003", 1))

    assert process_next(conn) == ("web-1", "confirmed")

    assert stock(conn) == {"BAN-001": 48, "APL-003": 29}
    assert ledger(conn) == [("web-1", "BAN-001", -2), ("web-1", "APL-003", -1)]
    row = conn.execute("SELECT status, processed_at FROM outbox").fetchone()
    assert row is not None
    assert row["status"] == "confirmed"
    assert row["processed_at"] is not None


def test_an_order_short_of_one_item_is_refused_and_changes_no_stock(conn: Connection) -> None:
    add_order(conn, "web-1", ("BAN-001", 2), ("APL-003", 31))

    assert process_next(conn) == ("web-1", "refused")

    assert stock(conn) == {"BAN-001": 50, "APL-003": 30}
    assert ledger(conn) == []
    row = conn.execute("SELECT status, processed_at FROM outbox").fetchone()
    assert row is not None
    assert row["status"] == "refused"
    assert row["processed_at"] is not None


def test_an_order_can_take_the_last_unit(conn: Connection) -> None:
    add_order(conn, "web-1", ("APL-003", 30))

    assert process_next(conn) == ("web-1", "confirmed")

    assert stock(conn)["APL-003"] == 0


def test_rows_are_handled_oldest_first_and_once(conn: Connection) -> None:
    for ref in ["web-1", "web-2", "web-3"]:
        add_order(conn, ref, ("BAN-001", 1))

    handled = [process_next(conn) for _ in range(3)]

    assert handled == [("web-1", "confirmed"), ("web-2", "confirmed"), ("web-3", "confirmed")]
    assert process_next(conn) is None
    assert stock(conn)["BAN-001"] == 47


def test_when_the_stock_runs_out_the_later_orders_are_refused(conn: Connection) -> None:
    add_order(conn, "web-1", ("APL-003", 20))
    add_order(conn, "web-2", ("APL-003", 20))
    add_order(conn, "web-3", ("APL-003", 10))

    # A fixed number of calls, not "until None", so a bug that never finishes a row fails
    # the test instead of looping forever.
    assert [process_next(conn) for _ in range(4)][3] is None

    assert statuses(conn) == {"web-1": "confirmed", "web-2": "refused", "web-3": "confirmed"}
    assert stock(conn)["APL-003"] == 0


def test_a_stop_before_the_commit_leaves_the_row_waiting(conn: Connection) -> None:
    """The app stops in the middle of the worker's transaction (SOLUTION.md, Restart)."""

    class Crash(Exception):
        pass

    add_order(conn, "web-1", ("BAN-001", 2))

    # The outer transaction makes process_next's own one a savepoint inside it, so raising
    # here rolls back everything the worker did, as a stop before its COMMIT would.
    with pytest.raises(Crash), conn.transaction():
        assert process_next(conn) == ("web-1", "confirmed")
        raise Crash

    assert statuses(conn) == {"web-1": "accepted"}
    assert stock(conn)["BAN-001"] == 50
    assert ledger(conn) == []

    # After the restart, the worker picks the row up again, and reduces the stock once.
    assert process_next(conn) == ("web-1", "confirmed")
    assert process_next(conn) is None
    assert stock(conn)["BAN-001"] == 48
    assert ledger(conn) == [("web-1", "BAN-001", -2)]


# The worker thread in the running app


def post(client: TestClient, order_ref: str, qty: int = 2) -> dict:
    order = {
        "order_ref": order_ref,
        "customer_id": "cust-42",
        "items": [{"sku": "BAN-001", "qty": qty}],
    }
    response = client.post("/orders", json=order)
    assert response.status_code == 201
    return response.json()


def test_the_worker_confirms_a_new_order(worker_client: TestClient) -> None:
    assert post(worker_client, "web-100045")["status"] == "accepted"

    wait_for(lambda: worker_client.get("/orders/web-100045").json()["status"] == "confirmed")
    assert worker_client.get("/products/BAN-001/stock").json() == {"sku": "BAN-001", "stock": 48}


def test_an_outage_delays_the_stock_and_the_worker_catches_up(
    worker_client: TestClient, conn: Connection
) -> None:
    """The outage demo from SOLUTION.md: pause, three orders, resume, 50 bananas become 44."""
    assert worker_client.post("/admin/worker/pause").json() == {"paused": True}

    refs = ["web-100045", "web-100046", "web-100047"]
    for ref in refs:
        post(worker_client, ref)

    # Long enough for several polls if the worker were not paused.
    time.sleep(0.3)
    assert worker_client.get("/products/BAN-001/stock").json()["stock"] == 50
    assert statuses(conn) == dict.fromkeys(refs, "accepted")

    assert worker_client.post("/admin/worker/resume").json() == {"paused": False}

    wait_for(lambda: statuses(conn) == dict.fromkeys(refs, "confirmed"))
    assert worker_client.get("/products/BAN-001/stock").json()["stock"] == 44
    # Oldest first: the ledger rows are in the order the orders came in.
    assert [row[0] for row in ledger(conn)] == refs


def test_a_pause_waits_for_the_row_being_handled(
    worker_client: TestClient, conn: Connection, database_url: str
) -> None:
    worker = worker_client.app.state.worker  # type: ignore[attr-defined]
    with conn.transaction():
        # Lock the bananas row, so the worker gets stuck in the middle of web-1, at its
        # UPDATE of the stock.
        conn.execute("SELECT stock FROM products WHERE sku = 'BAN-001' FOR UPDATE")
        post(worker_client, "web-1")
        wait_for(lambda: sessions_blocked_by(conn) > 0)
        pausing = threading.Thread(target=worker.pause)
        pausing.start()
        pausing.join(timeout=0.3)
        assert pausing.is_alive(), "pause() should wait for the row being handled"
    # The lock is gone, so the worker finishes web-1, and the pause returns.
    pausing.join(timeout=5)
    assert not pausing.is_alive()
    assert statuses(conn) == {"web-1": "confirmed"}

    # After the pause, no new row is handled.
    post(worker_client, "web-2")
    time.sleep(0.3)
    assert statuses(conn)["web-2"] == "accepted"


def test_the_worker_keeps_going_after_an_error(
    worker_client: TestClient, conn: Connection, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.ERROR, logger="orders_stock.inventory")
    worker_client.post("/admin/worker/pause")
    # An outbox row the worker can't read, as a bug would leave. It blocks the rows behind it.
    post(worker_client, "web-1")
    conn.execute("UPDATE outbox SET payload = '{}'")
    post(worker_client, "web-2")
    worker_client.post("/admin/worker/resume")

    wait_for(lambda: "event=worker_error" in caplog.text)
    assert statuses(conn) == {"web-1": "accepted", "web-2": "accepted"}

    # Once the bad row is out of the way, the worker carries on with the next one.
    conn.execute("UPDATE outbox SET status = 'refused', processed_at = now() WHERE payload = '{}'")
    wait_for(lambda: statuses(conn)["web-2"] == "confirmed")


def test_pause_and_resume_answer_409_when_the_worker_is_off(client: TestClient) -> None:
    assert client.post("/admin/worker/pause").status_code == 409
    assert client.post("/admin/worker/resume").status_code == 409


def test_without_the_worker_orders_stay_accepted(client: TestClient, conn: Connection) -> None:
    post(client, "web-1")

    time.sleep(0.2)
    assert statuses(conn) == {"web-1": "accepted"}


# GET /products/{sku}/stock


def test_the_stock_of_a_product(client: TestClient) -> None:
    response = client.get("/products/APL-003/stock")

    assert response.status_code == 200
    assert response.json() == {"sku": "APL-003", "stock": 30}


@pytest.mark.parametrize("sku", ["NOPE-999", "BAN-001%00"])
def test_the_stock_of_an_unknown_sku_is_404(client: TestClient, sku: str) -> None:
    assert client.get(f"/products/{sku}/stock").status_code == 404
