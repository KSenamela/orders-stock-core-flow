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
4. Open **GET /orders/{order_ref}**, click **Try it out**, enter `web-100045` and click **Execute** to see the order and its status. The status is `confirmed` once the inventory worker has reduced the stock, usually within a second.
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

### Simulate an inventory outage

The inventory worker runs inside the app and reduces the stock for each order, oldest first. Pausing it simulates an outage: orders still come in, and the stock waits.

Start from the demo data, so bananas are at 50. `make seed` deletes all orders. Then start the app with `make run`, and in a second terminal:

```bash
curl -s -X POST http://127.0.0.1:8000/admin/worker/pause
```

```bash
for ref in web-100045 web-100046 web-100047; do curl -s -o /dev/null -w "$ref HTTP %{http_code}\n" -H 'content-type: application/json' -d "{\"order_ref\":\"$ref\",\"customer_id\":\"cust-42\",\"items\":[{\"sku\":\"BAN-001\",\"qty\":2}]}" http://127.0.0.1:8000/orders; done
```

```bash
curl -s http://127.0.0.1:8000/products/BAN-001/stock
```

```bash
curl -s -X POST http://127.0.0.1:8000/admin/worker/resume
```

```bash
curl -s http://127.0.0.1:8000/products/BAN-001/stock
```

1. The pause answers `{"paused":true}`, and the app logs `event=worker_paused`.
2. The three orders each get `HTTP 201`. They are saved with the status `accepted`.
3. The stock still says `{"sku":"BAN-001","stock":50}`, because the worker hasn't handled the orders yet.
4. The resume answers `{"paused":false}`. The app logs `event=worker_resumed`, then `event=order_confirmed` for each order, oldest first.
5. The stock now says `{"sku":"BAN-001","stock":44}`.

The same controls are in Swagger, under **POST /admin/worker/pause** and **POST /admin/worker/resume**. To start the app without the worker, set `WORKER_ENABLED=false` in `.env`. Pause and resume then answer `409`.

### Read the order events feed

`GET /order-events` lists one "order accepted" event per order, sorted by event id, for other systems to read. It only reads the outbox, so it works during an inventory outage too.

```bash
curl -s 'http://127.0.0.1:8000/order-events?limit=2'
```

```bash
curl -s 'http://127.0.0.1:8000/order-events?after=2'
```

The first command returns the first 2 events. The second returns the events after event 2. An event has the `event_id`, the `order_ref`, the items and `created_at`. It has no status, because the worker changes that later; `GET /orders/{order_ref}` has it. `limit` is 100 unless you give one, and 500 at most.

`make consume` runs a small consumer, [scripts/consume_events.py](scripts/consume_events.py), which stands in for another system. With `make run` running, in a second terminal:

```bash
make consume
```

It prints `consumer_started after=0`, then one line per event, such as `event_id=3 order_ref=web-100045 items=BAN-001x2 created_at=...`. Event ids keep counting after `make seed`, so the first one isn't always 1. It then checks for new events every 2 seconds, so a new order shows up within a few seconds. Ctrl-C stops it.

It saves the last event id it has handled in `.consumer-state.json`, so after a restart it carries on where it stopped. Git ignores that file. To read the feed from the start again, delete it, for example after `make seed`. A consumer can see the same event twice, if it stops after printing an event but before saving its position, so a real consumer must make handling an event twice safe (see [SOLUTION.md](SOLUTION.md#option-a-order-events-feed)).

### Send a burst of orders

`make seed-burst` loads the demo data with `make seed`, then sends a short burst of orders to the running app, with some duplicates of the same `order_ref`. With `make run` running, in a second terminal:

```bash
make seed-burst
```

> [!WARNING]
> `make seed-burst` starts with `make seed`, so it empties all five tables in the database that `DATABASE_URL` points to, and there's no undo (see [Load the demo data](#load-the-demo-data)).

It sends 7 requests for 4 orders, all at the same moment: `burst-1` three times, `burst-3` twice, and `burst-2` and `burst-4` once each. `burst-1` is the example order from the brief.

- Each `order_ref` gets one `HTTP 201` (a new order, with its total, such as `total 747 cents` for `burst-1`), and every other copy gets `HTTP 200` (already saved). Which copy gets the `201` changes from run to run, because the copies race each other.
- The worker then confirms the 4 orders, and the stock goes down once per order: `BAN-001` from 50 to 44, and `APL-003` from 30 to 26.
- Success is the last line, `RESULT: ok`. `RESULT: unexpected` lists what was different.
- The burst uses the same `order_ref`s every time, so it needs the fresh demo data that `make seed-burst` loads first. Run on its own after a burst, `uv run python scripts/demo.py burst` stops with a message and sends nothing.

### Run the demos

Two demos act out the unhappy paths from [SOLUTION.md](SOLUTION.md#handling-the-unhappy-paths), one step at a time. With `make run` running, in a second terminal:

```bash
make demo-duplicates
```

```bash
make demo-outage
```

- `make demo-duplicates` sends one order twice at the same moment. One request gets `HTTP 201` (a new order) and the other `HTTP 200` (already saved). The order is confirmed once, the stock of `BAN-001` goes down by 2, not 4, and the feed has one event for it.
- `make demo-outage` pauses the worker and sends three orders. They get `HTTP 201 accepted`, but for 3 seconds the stock doesn't move and the orders stay `accepted`, while the feed already has all three events. Then it resumes the worker, which confirms the orders, and the stock goes down by 6. The `make run` terminal shows `event=order_confirmed` for each order, oldest first.

Success is the last line, `RESULT: ok`. `RESULT: unexpected` lists what was different. Each run uses new `order_ref`s from the clock, such as `dup-201530`, so you can run the demos again. They add orders and use up stock, but delete nothing.

- The outage demo always resumes the worker at the end, even when a step fails or you press Ctrl-C.
- Both demos stop before sending anything if `BAN-001` has too little stock left. Run `make seed` to start the demo data again.
- If the worker is off, `make demo-outage` says to set `WORKER_ENABLED=true`, and sends nothing. If the worker is paused or off, `make demo-duplicates` waits 15 seconds for the order to be handled, then says how to fix either.
- The stock numbers assume no other orders are handled while a demo runs.

### Restart the app with orders waiting

This shows the third unhappy path in [SOLUTION.md](SOLUTION.md#restart-with-pending-orders) by hand. With `make run` running, in a second terminal, pause the worker and send an order:

```bash
curl -s -X POST http://127.0.0.1:8000/admin/worker/pause
```

```bash
curl -s -X POST http://127.0.0.1:8000/orders -H 'Content-Type: application/json' -d '{"order_ref":"restart-1","customer_id":"cust-42","items":[{"sku":"APL-003","qty":3}]}'
```

The order says `"status":"accepted"`. Stop the app with Ctrl-C in the `make run` terminal, then start it again with `make run`. The pause was only kept in memory, so the worker runs again and confirms the order within a few seconds. Check it:

```bash
curl -s http://127.0.0.1:8000/orders/restart-1
```

It now says `"status":"confirmed"`, and the stock of `APL-003` went down by 3. Nothing was lost, because the order and its outbox row were saved in PostgreSQL before the `201`. Use a new `order_ref` each time: sending `restart-1` again only returns the saved order.

### What the API does so far

| Endpoint | What it does | Responses |
|---|---|---|
| `POST /orders` | Saves an order, its items and one outbox row in one transaction. The worker reduces the stock afterwards. | `201` new order, `200` the order already saved with this `order_ref`, `422` bad input |
| `GET /orders/{order_ref}` | Returns the order, its items and its status: `accepted`, then `confirmed` or `refused` | `200`, `404` if there is no such order |
| `GET /products/{sku}/stock` | Returns the current stock of a SKU | `200`, `404` if there is no such SKU |
| `GET /order-events?after={event_id}&limit={n}` | Returns up to `n` "order accepted" events after the given event id, sorted by event id | `200`, `422` if `after` or `limit` is not valid |
| `POST /admin/worker/pause` | Demo control: the worker stops picking up orders | `200`, `409` if the worker is off |
| `POST /admin/worker/resume` | Demo control: the worker picks up orders again, oldest first | `200`, `409` if the worker is off |

An order gets `422`, and nothing is saved, when it breaks one of the rules in [SOLUTION.md](SOLUTION.md#api). Examples: no items, a `qty` below 1 or above 1,000, more than 50 lines, or a SKU that doesn't exist. Repeated SKUs in one order are merged into one line.

The worker confirms an order when there is enough stock for every item: it reduces the stock and adds one row per item to the stock ledger. If any item is short, it refuses the whole order and changes no stock.

## Run the tests and checks

```bash
make test
make lint
```

- `make test` runs the integration tests against `orders_test`. They create their own tables and wipe that database on every run, so they never touch your demo data in `orders`. They refuse to run against a database whose name doesn't end in `_test`. Success ends with `139 passed` and `1 warning`. The warning comes from FastAPI's test tool, which still uses an `httpx` feature that is being retired.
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
| `make seed-burst` | Load the demo data, then send a burst of orders with duplicates (needs `make run`; deletes data) |
| `make run` | Start the API on http://127.0.0.1:8000 (Ctrl-C stops it) |
| `make consume` | Print the order events feed as it grows (needs `make run`; Ctrl-C stops it) |
| `make demo-duplicates` | Demo: one order sent twice at the same moment is saved once (needs `make run`) |
| `make demo-outage` | Demo: an inventory outage, then the catch-up (needs `make run`) |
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
- **`make consume` says the state file doesn't hold a valid position:** `.consumer-state.json` was changed or damaged. Delete it, and the consumer reads the feed from the start.
- **`make consume` prints `consumer_error status=404 stopping=true`:** it reached a program that isn't this app, for example another program on port 8000. A `4xx` answer can't get better by trying again, so it stops. When the app isn't running at all, it prints `consumer_error` with `ConnectError` instead, and tries again every 2 seconds until `make run` is up.
- **`make run` fails with `address already in use`:** another program has port 8000, perhaps an earlier `make run` that is still running. Stop that one with Ctrl-C in its terminal.
- **`make seed` prints its command and then waits:** another session has an open transaction that has read or changed one of the five tables, for example a `psql` session after `BEGIN;` and a `SELECT`. End that transaction with `COMMIT;` or `ROLLBACK;`, and the seed finishes. Ctrl-C cancels the seed with nothing changed.
- **`make test` says `139 skipped`:** the tests couldn't find `TEST_DATABASE_URL`. Run them from the repository folder, with `.env` in place.

## Project layout

```
.
├── src/orders_stock/
│   ├── api.py              the HTTP API, and starting and stopping the worker
│   ├── config.py           settings, from environment variables or .env
│   ├── database.py         connections, and applying the schema
│   ├── inventory.py        prices, the stock, and the inventory worker
│   ├── logging_setup.py    log lines in key=value form
│   ├── manage.py           the init-db and seed commands
│   ├── orders.py           saving an order with its outbox row, reading it, and the events
│   ├── schema.sql          the five tables and the outbox index
│   └── seed.py             the demo products
├── scripts/
│   ├── consume_events.py   the consumer of the events feed (make consume)
│   └── demo.py             the burst and the two demos (make seed-burst, make demo-duplicates,
│                           make demo-outage)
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
- The seed-and-burst from the brief, `make seed-burst`: the demo data, then a burst of orders with duplicates.
- Order intake: `POST /orders` and `GET /orders/{order_ref}`, with duplicate submissions counted only once.
- The inventory worker, with pause and resume, and `GET /products/{sku}/stock`.
- The order events feed, `GET /order-events`, and the consumer script, `make consume`.
- Demos of the two unhappy paths, `make demo-duplicates` and `make demo-outage`, and the steps to show a restart by hand.

Everything in the Proposed Solution, the unhappy paths and Option A of [SOLUTION.md](SOLUTION.md) is built. What is left out on purpose is in its Known Limitations and Out of Scope, and How This Would Evolve describes the next steps.
