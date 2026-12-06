"""The orders component: saving an order with its outbox row, and reading it back.

An order, its items and its outbox row are saved in one transaction, so there is never an
order without its outbox row. The order_ref is the idempotency key: a second order with the
same order_ref saves nothing and gets the order that was saved first.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from psycopg.types.json import Jsonb

from orders_stock.database import Connection
from orders_stock.inventory import get_prices

# Upper limits, checked by the API, so a huge order gets a clear error. The total is also
# checked against MAX_TOTAL_CENTS, the largest value its integer column holds, because a
# product with a very high price can pass it even within the limits.
MAX_QTY = 1000
MAX_LINES = 50
MAX_TOTAL_CENTS = 2_147_483_647

# The events feed: how many events one GET /order-events returns, unless it asks for fewer.
DEFAULT_EVENTS_LIMIT = 100
MAX_EVENTS_LIMIT = 500


@dataclass(frozen=True)
class OrderLine:
    sku: str
    qty: int


class UnknownSkusError(Exception):
    """One or more SKUs in the order don't exist. Nothing was saved."""

    def __init__(self, skus: list[str]) -> None:
        super().__init__(f"Unknown SKUs: {', '.join(skus)}")
        self.skus = skus


class TotalTooLargeError(Exception):
    """The order's total is above MAX_TOTAL_CENTS. Nothing was saved."""


def merge_lines(lines: Iterable[OrderLine]) -> list[OrderLine]:
    """Merge repeated SKUs into one line, keeping the order in which the SKUs first appear."""
    qty_by_sku: dict[str, int] = {}
    for line in lines:
        qty_by_sku[line.sku] = qty_by_sku.get(line.sku, 0) + line.qty
    return [OrderLine(sku, qty) for sku, qty in qty_by_sku.items()]


def create_order(
    conn: Connection, order_ref: str, customer_id: str, lines: list[OrderLine]
) -> tuple[dict[str, Any], bool]:
    """Save a new order, or find the one already saved with this order_ref.

    `lines` must already be merged, with each SKU once. Returns the order and True when this
    call saved it, or the existing order and False for a duplicate. The transaction has
    committed by the time this returns.
    """
    # Read the prices before the transaction, so it stays short. The total and the price
    # snapshot on each item come from this one read, so they always agree.
    prices = get_prices(conn, [line.sku for line in lines])
    unknown = [line.sku for line in lines if line.sku not in prices]
    if unknown:
        raise UnknownSkusError(unknown)
    total_cents = sum(prices[line.sku] * line.qty for line in lines)
    if total_cents > MAX_TOTAL_CENTS:
        raise TotalTooLargeError(f"The order total of {total_cents} cents is too large")

    with conn.transaction():
        # If another request has inserted this order_ref and not committed yet, this waits
        # for it. After its COMMIT, nothing is inserted and no id comes back.
        row = conn.execute(
            "INSERT INTO orders (order_ref, customer_id, total_cents) VALUES (%s, %s, %s)"
            " ON CONFLICT (order_ref) DO NOTHING RETURNING id",
            (order_ref, customer_id, total_cents),
        ).fetchone()
        created = row is not None
        if row is not None:
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO order_items (order_id, sku, qty, unit_price_cents)"
                    " VALUES (%s, %s, %s, %s)",
                    [(row["id"], line.sku, line.qty, prices[line.sku]) for line in lines],
                )
            # The payload is the contract with the inventory worker: the order_ref and the
            # merged items, not the raw API request.
            payload = {
                "order_ref": order_ref,
                "items": [{"sku": line.sku, "qty": line.qty} for line in lines],
            }
            conn.execute(
                "INSERT INTO outbox (order_id, payload) VALUES (%s, %s)",
                (row["id"], Jsonb(payload)),
            )
        order = get_order(conn, order_ref)
    # The order was just saved, or the INSERT found a committed order with this order_ref.
    assert order is not None
    return order, created


def get_order(conn: Connection, order_ref: str) -> dict[str, Any] | None:
    """Return the order with its items and its latest status, or None if there is none."""
    order = conn.execute(
        "SELECT o.id, o.order_ref, o.customer_id, ob.status, o.total_cents, o.created_at"
        " FROM orders o JOIN outbox ob ON ob.order_id = o.id"
        " WHERE o.order_ref = %s",
        (order_ref,),
    ).fetchone()
    if order is None:
        return None
    items = conn.execute(
        "SELECT sku, qty, unit_price_cents FROM order_items WHERE order_id = %s ORDER BY id",
        (order.pop("id"),),
    ).fetchall()
    return {**order, "items": items}


def list_events(conn: Connection, after: int, limit: int) -> list[dict[str, Any]]:
    """Return up to `limit` "order accepted" events with an event id above `after`, in order.

    An event is an outbox row: its id is the event id, and its payload gives the order_ref and
    the items. Every order has one, whatever the worker did with it later, so the feed is
    only a read of the outbox and also works while the worker is paused.
    """
    return conn.execute(
        "SELECT id AS event_id, payload->>'order_ref' AS order_ref, payload->'items' AS items,"
        " created_at FROM outbox WHERE id > %s ORDER BY id LIMIT %s",
        (after, limit),
    ).fetchall()
