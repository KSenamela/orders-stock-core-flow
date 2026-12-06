"""The inventory component: prices for the orders component, the stock, and the worker.

The orders component only reads prices through this module. It never reads or writes the
inventory tables itself. The worker reads the outbox and changes the stock. The only thing it
writes in the orders component's tables is the status of the outbox row it has handled.
"""

import logging
import threading
from collections.abc import Collection
from typing import Literal

from psycopg_pool import ConnectionPool

from orders_stock.database import Connection

logger = logging.getLogger(__name__)

# The longest the worker waits for a connection from the pool. It is shorter than the time
# stop() waits for the worker, so a worker waiting on a PostgreSQL that is down still stops.
CONNECTION_TIMEOUT_SECONDS = 5.0
STOP_TIMEOUT_SECONDS = 10.0

Outcome = Literal["confirmed", "refused"]


def get_prices(conn: Connection, skus: Collection[str]) -> dict[str, int]:
    """Return the current price in cents of each SKU that exists. Unknown SKUs are left out."""
    rows = conn.execute("SELECT sku, price_cents FROM products WHERE sku = ANY(%s)", (list(skus),))
    return {row["sku"]: row["price_cents"] for row in rows}


def get_stock(conn: Connection, sku: str) -> int | None:
    """Return the current stock of a SKU, or None if there is no such SKU."""
    row = conn.execute("SELECT stock FROM products WHERE sku = %s", (sku,)).fetchone()
    return None if row is None else row["stock"]


def process_next(conn: Connection) -> tuple[str, Outcome] | None:
    """Handle the oldest outbox row that is not processed yet, in one transaction.

    With enough stock for every item, it adds one ledger row per item, reduces the stock and
    marks the row confirmed. With too little stock for any item, it changes no stock and marks
    the row refused. Returns the order_ref and the outcome, or None when no row is waiting.
    """
    with conn.transaction():
        row = conn.execute(
            "SELECT id, payload FROM outbox WHERE processed_at IS NULL ORDER BY id LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        order_ref: str = row["payload"]["order_ref"]
        items: list[dict] = row["payload"]["items"]

        # Only this worker changes the stock, so the stock read here is still the stock when
        # the UPDATE below runs. More workers would need locks (see SOLUTION.md).
        stock = {
            r["sku"]: r["stock"]
            for r in conn.execute(
                "SELECT sku, stock FROM products WHERE sku = ANY(%s)",
                ([item["sku"] for item in items],),
            )
        }
        outcome: Outcome = (
            "confirmed"
            if all(stock.get(item["sku"], 0) >= item["qty"] for item in items)
            else "refused"
        )
        if outcome == "confirmed":
            with conn.cursor() as cur:
                # The ledger's unique key on (order_ref, sku) is a safety net: an order can
                # only reduce the stock of a product once.
                cur.executemany(
                    "INSERT INTO stock_movements (order_ref, sku, qty_change) VALUES (%s, %s, %s)",
                    [(order_ref, item["sku"], -item["qty"]) for item in items],
                )
                cur.executemany(
                    "UPDATE products SET stock = stock - %s WHERE sku = %s",
                    [(item["qty"], item["sku"]) for item in items],
                )
        conn.execute(
            "UPDATE outbox SET status = %s, processed_at = now() WHERE id = %s",
            (outcome, row["id"]),
        )
    return order_ref, outcome


class InventoryWorker:
    """Runs process_next in a background thread, oldest outbox row first.

    When no row is waiting, it looks again after `poll_interval` seconds. It can be paused and
    resumed while the app runs. The pause is only kept in memory, so after a restart the worker
    runs again.
    """

    def __init__(self, pool: ConnectionPool, poll_interval: float) -> None:
        self._pool = pool
        self._poll_interval = poll_interval
        self._condition = threading.Condition()
        self._paused = False
        self._stopping = False
        # True while the worker handles a row, so pause() can wait for that row to finish.
        self._busy = False
        self._thread = threading.Thread(target=self._run, name="inventory-worker", daemon=True)

    @property
    def paused(self) -> bool:
        return self._paused

    def start(self) -> None:
        self._thread.start()
        logger.info("event=worker_started poll_interval_seconds=%s", self._poll_interval)

    def stop(self) -> None:
        """Stop after the row being handled, if any, and wait for the thread to end."""
        with self._condition:
            self._stopping = True
            self._condition.notify_all()
        self._thread.join(timeout=STOP_TIMEOUT_SECONDS)
        if self._thread.is_alive():
            # For example, it is waiting for a lock that another transaction holds. The thread
            # is a daemon, so it ends with the process, and its transaction rolls back.
            logger.warning("event=worker_stop_timeout seconds=%s", STOP_TIMEOUT_SECONDS)
        else:
            logger.info("event=worker_stopped")

    def pause(self) -> None:
        """Pick up no more rows.

        A row being handled when this is called is still finished, and this waits for it, so
        once it returns no row is handled until resume().
        """
        with self._condition:
            self._paused = True
            finished = self._condition.wait_for(
                lambda: not self._busy, timeout=STOP_TIMEOUT_SECONDS
            )
        if not finished:
            logger.warning("event=worker_pause_waiting seconds=%s", STOP_TIMEOUT_SECONDS)
        logger.info("event=worker_paused")

    def resume(self) -> None:
        with self._condition:
            self._paused = False
            self._condition.notify_all()
        logger.info("event=worker_resumed")

    def _run(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._stopping or not self._paused)
                if self._stopping:
                    return
                # Set while the lock is still held, so a pause() from now on waits for this row.
                self._busy = True
            try:
                with self._pool.connection(timeout=CONNECTION_TIMEOUT_SECONDS) as conn:
                    result = process_next(conn)
            except Exception as exc:
                # For example a lost connection to PostgreSQL. The transaction rolled back, so
                # the row is still waiting. Wait, then try again.
                logger.error("event=worker_error error=%r", exc)
                result = None
            finally:
                with self._condition:
                    self._busy = False
                    self._condition.notify_all()
            if result is None:
                with self._condition:
                    self._condition.wait_for(lambda: self._stopping, timeout=self._poll_interval)
                continue
            order_ref, outcome = result
            logger.info("event=order_%s order_ref=%s", outcome, order_ref)
