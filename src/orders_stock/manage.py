"""Database commands.

python -m orders_stock.manage init-db    create the tables and the index (safe to run again)
python -m orders_stock.manage seed       delete all orders and add the demo products
"""

import argparse
import logging

from orders_stock.config import Settings
from orders_stock.database import apply_schema, connect
from orders_stock.logging_setup import configure_logging
from orders_stock.seed import DEMO_PRODUCTS, seed

# A fixed name, because __name__ is "__main__" when this runs with python -m.
logger = logging.getLogger("orders_stock.manage")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m orders_stock.manage")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init-db", help="create the tables and the index (safe to run again)")
    commands.add_parser("seed", help="delete all orders and add the demo products")
    args = parser.parse_args(argv)

    settings = Settings()
    configure_logging(settings.log_level)
    with connect(settings.database_url) as conn:
        if args.command == "init-db":
            apply_schema(conn)
            logger.info("event=schema_applied database=%s", conn.info.dbname)
        elif args.command == "seed":
            seed(conn)
            logger.info(
                "event=seeded database=%s products=%d", conn.info.dbname, len(DEMO_PRODUCTS)
            )


if __name__ == "__main__":
    main()
