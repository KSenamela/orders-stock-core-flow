"""The inventory component: product prices for the orders component.

The orders component only reads prices through this module. It never reads or writes the
inventory tables itself.
"""

from collections.abc import Collection

from orders_stock.database import Connection


def get_prices(conn: Connection, skus: Collection[str]) -> dict[str, int]:
    """Return the current price in cents of each SKU that exists. Unknown SKUs are left out."""
    rows = conn.execute("SELECT sku, price_cents FROM products WHERE sku = ANY(%s)", (list(skus),))
    return {row["sku"]: row["price_cents"] for row in rows}
