# Orders & Stock Core Flow

A small Python and PostgreSQL system that accepts orders and updates stock. It handles duplicate submissions and a brief stock outage. The design and its trade-offs are in [SOLUTION.md](SOLUTION.md).

This README covers what is built so far. See [Status](#status) for what comes next.

## What you need

- macOS or Linux
- [Docker](https://docs.docker.com/get-docker/) with Compose (the `docker compose` command)
- [uv](https://docs.astral.sh/uv/getting-started/installation/), which manages Python and the dependencies
- `make` and `git`. On macOS, both come with the Xcode Command Line Tools (`xcode-select --install`).

You don't need to install Python. uv reads the version, 3.13, from `.python-version`. It uses a Python 3.13 you already have, or downloads one. You don't need `psql` on your computer either, because it runs inside the database container.

## Set up, once

Run every command from the repository folder. The app and the tests read their settings from the `.env` file in the folder you are in.

1. Get the code:

   ```bash
   git clone https://github.com/KSenamela/orders-stock-core-flow.git
   cd orders-stock-core-flow
   ```

2. Create your settings file:

   ```bash
   cp .env.example .env
   ```

   Open `.env` and choose a password. Put it in all three places: `POSTGRES_PASSWORD`, `DATABASE_URL` and `TEST_DATABASE_URL`. Use only letters and digits, because characters such as `@`, `:` or `/` break the two URLs. Do this before the first `make db`. PostgreSQL only reads the password when it first creates its data.

3. Install the dependencies, start PostgreSQL and create the tables:

   ```bash
   make install
   make db
   make init-db
   ```

   - `make install` creates `.venv` with the dependencies and the dev tools.
   - `make db` starts PostgreSQL 18 in Docker on `127.0.0.1:5433` and waits until it accepts connections. The first time, it also creates two databases: `orders` for the app and the demos, and `orders_test` for the tests.
   - `make init-db` creates the tables and the index in `orders`. It ends with a log line containing `event=schema_applied database=orders`. It's safe to run again.

## Load the demo data

```bash
make seed
```

> [NOTE]
> `make seed` deletes data, and there's no undo. It empties all five tables in the database that `DATABASE_URL` points to (`orders` by default): the orders, their items, the outbox, the products and the stock ledger. Then it adds the four demo products and records their starting stock in the ledger.

It ends with a log line containing `event=seeded database=orders products=4`. To look at the products:

```bash
docker compose exec db psql -U orders -d orders -c 'SELECT sku, name, price_cents, stock FROM products ORDER BY sku'
```

```
   sku   |        name        | price_cents | stock
---------+--------------------+-------------+-------
 APL-003 | Apples 1kg         |         349 |    30
 BAN-001 | Bananas 1kg        |         199 |    50
 BRD-004 | White bread 700g   |        1899 |    15
 MLK-002 | Full cream milk 2L |        2899 |    20
(4 rows)
```

Prices are in cents, so 199 is R1.99. If you changed `POSTGRES_USER` or `POSTGRES_DB` in `.env`, use those names after `-U` and `-d`.

## Run the API

```bash
make run
```

This starts the API on `http://127.0.0.1:8000`, using the `orders` database. It logs `event=api_started` and then `Uvicorn running on http://127.0.0.1:8000`. Ctrl-C stops it. If PostgreSQL isn't running, the app stops after about 10 seconds with a connection error.

### Try it in the browser

Open http://127.0.0.1:8000/docs. This is Swagger, a page FastAPI makes from the code, with a form for each endpoint.

1. Open **POST /orders** and click **Try it out**. The request body already holds the example order, `web-100045`.
2. Click **Execute**. The response is `201` with the saved order and a total of 747 cents. If `web-100045` is already saved, for example by the curl command below, it is `200` instead.
3. Click **Execute** again. The response is `200` with the same order, because an `order_ref` is only saved once.
4. Open **GET /orders/{order_ref}**, click **Try it out**, enter `web-100045` and click **Execute** to see the order and its status.
5. To see a `422`, change a `qty` in the POST body to `0` and execute it.

### Try it with curl

In a second terminal:

```bash
curl -s -w '\nHTTP %{http_code}\n' -H 'content-type: application/json' -d '{"order_ref":"web-100045","customer_id":"cust-42","items":[{"sku":"BAN-001","qty":2},{"sku":"APL-003","qty":1}]}' http://127.0.0.1:8000/orders
```

```bash
curl -s -w '\nHTTP %{http_code}\n' http://127.0.0.1:8000/orders/web-100045
```

The first command ends with `HTTP 201` for a new order, and `HTTP 200` when you send it again. The second shows the order and its status.

### What the API does so far

| Endpoint | What it does | Responses |
|---|---|---|
| `POST /orders` | Saves an order, its items and one outbox row in one transaction. It doesn't change the stock yet. | `201` new order, `200` the order already saved with this `order_ref`, `422` bad input |
| `GET /orders/{order_ref}` | Returns the order, its items and its status | `200`, `404` if there is no such order |

An order gets `422`, and nothing is saved, when it breaks one of the rules in [SOLUTION.md](SOLUTION.md#api). Examples: no items, a `qty` below 1 or above 1,000, more than 50 lines, or a SKU that doesn't exist. Repeated SKUs in one order are merged into one line.

## Run the tests and checks

```bash
make test
make lint
```

- `make test` runs the integration tests against `orders_test`. They create their own tables and wipe that database on every run, so they never touch your demo data in `orders`. They refuse to run against a database whose name doesn't end in `_test`. Success ends with `73 passed` and `1 warning`. The warning comes from FastAPI's test tool, which still uses an `httpx` feature that is being retired.
- `make lint` checks the code style with Ruff. Success shows `All checks passed!` and `files already formatted`.

## All commands

`make help` lists them:

| Command | What it does |
|---|---|
| `make help` | Show the available commands |
| `make install` | Install the dependencies into `.venv` |
| `make db` | Start PostgreSQL in Docker and wait until it is ready |
| `make db-down` | Stop PostgreSQL (the data volume is kept) |
| `make init-db` | Create the tables and the index in `DATABASE_URL` (safe to run again) |
| `make seed` | Delete all orders and add the demo products in `DATABASE_URL` (deletes data) |
| `make run` | Start the API on http://127.0.0.1:8000 (Ctrl-C stops it) |
| `make lint` | Check the code style |
| `make test` | Run all tests (the integration tests need `TEST_DATABASE_URL`) |

## Stop, reset and fix problems

- **Stop PostgreSQL:** `make db-down`. Your data is kept, and `make db` starts it again.
- **Start again from nothing:** `docker compose down -v`, then `make db`, `make init-db` and `make seed`.

  > [NOTE]
  > `docker compose down -v` deletes all the data in both databases, `orders` and `orders_test`, and there's no undo.

- **Port 5433 is already in use:** `make db` fails with `port is already allocated` (another container has the port) or `address already in use` (another program on your computer has it). Pick a free port and put it in all three places in `.env`: `POSTGRES_PORT` and the two URLs.
- **`password authentication failed`:** the database's data is older than your `.env`. This happens when you change the password after the first `make db`. It also happens when you clone again into a folder with the same name, because the data volume is named after the folder (for example `orders-stock-core-flow_pgdata`) and stays when the folder is deleted. To fix it, run `docker compose down -v` (it deletes the data), then `make db`, `make init-db` and `make seed`.
- **`make init-db`, `make seed` or `make run` fails with `Connection refused`:** PostgreSQL isn't running. Run `make db` first.
- **`make run` fails with `address already in use`:** another program has port 8000, perhaps an earlier `make run` that is still running. Stop that one with Ctrl-C in its terminal.
- **`make seed` prints its command and then waits:** another session has an open transaction that has read or changed one of the five tables, for example a `psql` session after `BEGIN;` and a `SELECT`. End that transaction with `COMMIT;` or `ROLLBACK;`, and the seed finishes. Ctrl-C cancels the seed with nothing changed.
- **`make test` says `73 skipped`:** the tests couldn't find `TEST_DATABASE_URL`. Run them from the repository folder, with `.env` in place.

## Project layout

```
.
├── src/orders_stock/
│   ├── api.py              the HTTP API: POST /orders and GET /orders/{order_ref}
│   ├── config.py           settings, from environment variables or .env
│   ├── database.py         connections, and applying the schema
│   ├── inventory.py        product prices, for the orders component
│   ├── logging_setup.py    log lines in key=value form
│   ├── manage.py           the init-db and seed commands
│   ├── orders.py           saving an order with its outbox row, and reading it back
│   ├── schema.sql          the five tables and the outbox index
│   └── seed.py             the demo products
├── tests/integration/      tests that run against orders_test
├── db/init/                creates orders_test when the data volume is new
├── docker-compose.yml      PostgreSQL for development, the demos and the tests
├── Makefile                the commands above
├── pyproject.toml          the dependencies and the tool settings
├── .env.example            the settings to copy into .env
└── SOLUTION.md             the design and its trade-offs
```

## Status

Built so far:

- The database: five tables whose constraints enforce the core rules, such as stock never going below zero and each `order_ref` being saved only once.
- The demo data and `make seed`.
- Order intake: `POST /orders` and `GET /orders/{order_ref}`, with duplicate submissions counted only once.

Coming next, as described in [SOLUTION.md](SOLUTION.md):

- The inventory worker, with pause and resume, and `GET /products/{sku}/stock`
- The order events feed, `GET /order-events`, and a small consumer script
- Demos of the two unhappy paths: duplicate submissions, and an outage with catch-up
