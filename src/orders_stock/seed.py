"""Demo data: four products and their starting stock."""

from orders_stock.database import Connection

# The demo products: (sku, name, price_cents, stock). Prices are in cents, so 199 is R1.99.
DEMO_PRODUCTS = [
    ("BAN-001", "Bananas 1kg", 199, 50),
    ("MLK-002", "Full cream milk 2L", 2899, 20),
    ("APL-003", "Apples 1kg", 349, 30),
    ("BRD-004", "White bread 700g", 1899, 15),
]


def seed(conn: Connection) -> None:
    """Delete every order and product, then add the demo products at their starting stock.

    It all runs in one transaction, so if anything fails, nothing changes.
    """
    with conn.transaction():
        # No RESTART IDENTITY, so the ids keep counting. The events feed uses outbox ids as
        # event ids, and a consumer saves the last one it saw. If the ids started at 1 again,
        # the consumer would skip the new events until they passed its saved id.
        conn.execute("TRUNCATE outbox, order_items, orders, stock_movements, products")
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO products (sku, name, price_cents, stock) VALUES (%s, %s, %s, %s)",
                DEMO_PRODUCTS,
            )
            # The starting stock goes into the ledger too, so each product's stock is the sum
            # of its ledger rows from the start. Seed rows have no order_ref.
            cur.executemany(
                "INSERT INTO stock_movements (sku, qty_change) VALUES (%s, %s)",
                [(sku, stock) for sku, _name, _price_cents, stock in DEMO_PRODUCTS],
            )
