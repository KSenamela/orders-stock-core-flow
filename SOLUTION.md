# Orders & Stock Core Flow
**Author**: Klaas Senamela

## Executive Summary
This document is a design of two loosely coupled components, the orders component and the inventory component,
which work independently. An outage of the inventory component does not stop orders from coming in, and a
duplicate request is only counted once. The orders component accepts orders even when the inventory worker is
down, and when the worker is back it catches up making use of an outbox and a stock ledger.
All the work that is still pending is stored in PostgreSQL, so nothing is lost when the system restarts and
stock is never reduced twice.

## Problem Statement
Mr D needs a small, reliable orders flow that updates stock and exposes order information to other systems.
The system needs to be able to:
- accept and store orders, and work out the total using the product prices at the time of the order
- handle duplicate requests, so the same `order_ref` is only counted once
- accept orders even when the inventory component is unreachable, and catch up on stock when it is back
- handle restarts without losing orders that are still pending, or reducing stock twice
- return the details and status of an order, and the current stock of a SKU
- share "order accepted" information with other systems

## Proposed Solution

### Orders component
- **Owns:** `orders`, `order_items` and `outbox`. The only thing that writes to these tables from outside is
  the inventory worker, when it marks an outbox row as processed. This is like acknowledging a message on a queue.
- **Does:** checks that the order is valid, works out the total using the product prices at that time, and saves
  the order, its items and one outbox row in **one transaction**. If one of them fails, none of them get saved.
  Then it returns the order straight away with the status `accepted`.
- **Doesn't:** wait for the stock to be reduced. The outbox row says the order was accepted, and the inventory
  worker picks it up later. This is the reason an inventory outage can't stop orders from coming in. The only
  thing it reads from the inventory component is the prices (see Create order flow).
- **Also serves:** the details and status of an order, and the "order accepted" events feed for other systems.

### Inventory component
- **Owns:** `products` and `stock_movements` (the stock ledger). The orders component only reads prices, making
  use of a small function in this component. It never writes to these tables.
- **Does:** runs a background worker that picks up the outbox rows that are not processed yet, starting with the
  oldest. For each row it uses **one transaction** to add a ledger row for each item, reduce the stock in
  `products`, and mark the outbox row as processed with the status `confirmed`. If there is not enough stock,
  it does not reduce anything and marks the row as `refused`.
- **Doesn't:** read the `orders` or `order_items` tables. Everything it needs (the `order_ref` and the items)
  is inside the payload of the outbox row.
- **Also serves:** the current stock of a SKU, and product prices for the orders component.

### Order statuses
- **`accepted`:** the order is saved, but the stock might not be reduced yet.
- **`confirmed`:** the inventory worker reduced the stock.
- **`refused`:** the inventory worker found that there is not enough stock, so nothing was reduced.

The orders component sets `accepted` when the order is saved. The inventory worker then changes it to `confirmed`
or `refused`. The status is kept on the outbox row of the order, so there is only one place to look for it.
Accepted means the orders component received and saved the order. Confirmed means the stock was actually reduced.

### Data model
There are five tables in one PostgreSQL database. There is no foreign key between the tables of the two
components, which keeps the boundary between them clean.

**Orders component tables**
```mermaid
erDiagram
    ORDERS ||--|{ ORDER_ITEMS : "has"
    ORDERS ||--|| OUTBOX : "queued in"
    ORDERS {
        bigint id PK
        text order_ref UK "idempotency key"
        text customer_id
        int total_cents
        timestamptz created_at
    }
    ORDER_ITEMS {
        bigint id PK
        bigint order_id FK, UK "unique together with sku"
        text sku UK "unique together with order_id"
        int qty
        int unit_price_cents "price snapshot"
    }
    OUTBOX {
        bigint id PK
        bigint order_id FK, UK "one outbox row per order"
        jsonb payload "order_ref and items"
        text status "accepted (default), confirmed, refused"
        timestamptz created_at
        timestamptz processed_at "empty until handled"
    }
```

**Inventory component tables**
```mermaid
erDiagram
    PRODUCTS ||--o{ STOCK_MOVEMENTS : "tracked by"
    PRODUCTS {
        text sku PK
        text name
        int price_cents "current price, per unit"
        int stock "CHECK stock >= 0"
    }
    STOCK_MOVEMENTS {
        bigint id PK
        text order_ref UK "unique together with sku"
        text sku FK, UK "unique together with order_ref"
        int qty_change
        timestamptz created_at
    }
```

- **Orders to outbox is one-to-one:** `outbox.order_id` is a foreign key and is also UNIQUE. This means the
  database itself blocks a second outbox row for the same order, instead of relying on the code to do it.
- **Money** is stored as whole cents in integer columns. The reason is that floats can't store decimal numbers
  exactly, which causes rounding errors.
- **The ledger** (`stock_movements`) only gets new rows added, never changed, and has one row for every stock
  change. It shows why the stock is what it is, and its unique key on `order_ref` and `sku` makes sure an order
  can only reduce the stock of a product once. The seed rows (the starting stock) have no `order_ref`.
- **`order_items.sku` is not a foreign key to `products`.** The reason is that `products` belongs to the
  inventory component, and a foreign key between the two components would tie them together.
- **The outbox payload is its own contract.** It holds the `order_ref` and the items the way the orders component
  saved them (cleaned up, with repeated SKUs merged), not the raw API request. This way the API can change without
  breaking the inventory component.
- **Safety-net checks.** The database also rejects data the code should never write: an `order_ref` that isn't
  1 to 64 letters, digits, `-` or `_`; a `customer_id` that isn't 1 to 64 characters; an order line with a
  quantity below 1; the same SKU twice in one order; a status other than the three; a `processed_at` that
  doesn't match the status (it is set exactly when the status is `confirmed` or `refused`); negative prices
  or totals; and a ledger row that changes nothing. The API checks its input too, so these checks only matter
  if the code has a bug.

### API
The API has four endpoints, plus two demo controls for the worker. They all use JSON, and there is no
authentication, because the brief says it is not needed.

| Endpoint | What it does | Responses |
|---|---|---|
| `POST /orders` | Creates an order | `201` new order, `200` existing order (duplicate), `422` bad input |
| `GET /orders/{order_ref}` | Returns the details and status of an order | `200`, `404` if there is no such order |
| `GET /products/{sku}/stock` | Returns the current stock of a SKU | `200`, `404` if there is no such SKU |
| `GET /order-events?after={event_id}&limit={n}` | Returns up to `n` "order accepted" events after the given event id, sorted by event id | `200`, `422` if `after` or `limit` is not valid |
| `POST /admin/worker/pause` | Demo control: the worker stops picking up outbox rows, to simulate an inventory outage | `200`, `409` if the worker is off |
| `POST /admin/worker/resume` | Demo control: the worker picks up outbox rows again, oldest first | `200`, `409` if the worker is off |

**Example of creating an order**

`POST /orders`
```json
{
  "order_ref": "web-100045",
  "customer_id": "cust-42",
  "items": [
    { "sku": "BAN-001", "qty": 2 },
    { "sku": "APL-003", "qty": 1 }
  ]
}
```

The response is `201` with the saved order. `GET /orders/web-100045` returns the same thing, with the latest status.
```json
{
  "order_ref": "web-100045",
  "customer_id": "cust-42",
  "status": "accepted",
  "total_cents": 747,
  "items": [
    { "sku": "BAN-001", "qty": 2, "unit_price_cents": 199 },
    { "sku": "APL-003", "qty": 1, "unit_price_cents": 349 }
  ],
  "created_at": "2026-12-05T09:30:00Z"
}
```

A request gets `422` when `order_ref` or `customer_id` is missing or empty, `order_ref` is not 1 to 64 letters,
digits, dashes or underscores, `customer_id` is longer than 64 characters, there are no items or more than 50,
a `qty` is not a whole number from 1 to 1,000 (also after repeated SKUs are merged), a SKU does not exist, the
`customer_id` or a SKU contains a NUL character (PostgreSQL text can't hold one), or the total is too large
for the database. Nothing is saved.

### Create order flow
This is what happens when `POST /orders` comes in.

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant O as Orders component
    participant DB as PostgreSQL
    participant I as Inventory component
    C->>O: POST /orders (web-100045)
    O->>O: Check the request and merge repeated SKUs
    O->>I: Get the prices of BAN-001 and APL-003
    I->>DB: Read price_cents from products
    DB-->>I: 199 and 349
    I-->>O: Prices
    O->>O: Work out the total (747 cents)
    rect rgba(127, 119, 221, 0.15)
    Note over O,DB: One transaction
    O->>DB: INSERT into orders, ON CONFLICT (order_ref) DO NOTHING RETURNING id
    alt order_ref is new
        DB-->>O: Order row inserted, here is its id
        O->>DB: INSERT into order_items, with the order id and the prices
        O->>DB: INSERT into outbox, with the order id, the payload and status accepted
    else order_ref already exists
        DB-->>O: Nothing inserted, no id
        O->>DB: Read the existing order and its status
    end
    O->>DB: COMMIT
    end
    O-->>C: 201 with the new order, or 200 with the existing order
```

- **Bad input or an unknown SKU** gets a `422`, and nothing is saved.
- **The orders component only reads prices from the inventory component.** It does this through a small function
  that reads `products` in the same database. This does not need the inventory worker. This means orders still
  come in during an inventory outage, when the worker is paused.
- **The orders component does not wait for the stock to be reduced.** That is the job of the inventory worker,
  which picks up the outbox row later (see Inventory worker flow).

### Inventory worker flow
This is what the inventory worker does with the outbox rows that are not processed yet.
When there are none left, it waits a second and looks again.

```mermaid
sequenceDiagram
    autonumber
    participant W as Inventory worker
    participant DB as PostgreSQL
    loop While there are outbox rows that are not processed yet
        rect rgba(127, 119, 221, 0.15)
        Note over W,DB: One transaction
        W->>DB: Read the oldest outbox row that is not processed yet
        DB-->>W: The payload, web-100045 with BAN-001 qty 2 and APL-003 qty 1
        W->>DB: Read the stock of BAN-001 and APL-003
        DB-->>W: 50 and 30
        alt Enough stock for every item
            W->>DB: INSERT into stock_movements, one row for each item (-2 and -1)
            W->>DB: UPDATE products, stock = stock - qty (2 and 1)
            W->>DB: UPDATE outbox, status confirmed and processed_at now()
        else Not enough stock for one or more items
            W->>DB: UPDATE outbox, status refused and processed_at now()
        end
        W->>DB: COMMIT
        end
    end
```

- **There is only one worker, and it is the only thing that changes the stock.** This means the stock the worker
  reads is still the same when it reduces it. More workers would need locks (see Known Limitations and How This
  Would Evolve).

## Handling the Unhappy Paths
The brief asks for exactly two unhappy paths: duplicate submissions, and a brief inventory outage with the
catch-up afterwards. Each one has a demo.

### Duplicate submissions
A client can send the same order twice, for example when it did not get a response and tries again. The
`order_ref` is an idempotency key and makes sure the order is only saved once, even when both requests come in at
the same moment.

```mermaid
sequenceDiagram
    autonumber
    participant A as Request A
    participant DB as PostgreSQL
    participant B as Request B
    Note over A,B: Both requests have order_ref web-100045
    A->>DB: INSERT into orders, ON CONFLICT (order_ref) DO NOTHING RETURNING id
    DB-->>A: Order row inserted, here is its id
    B->>DB: INSERT into orders, ON CONFLICT (order_ref) DO NOTHING RETURNING id
    Note over DB,B: B waits, because A has not committed yet
    A->>DB: INSERT into order_items and outbox, then COMMIT
    DB-->>B: Nothing inserted, no id
    Note over A: Returns 201 with the new order
    B->>DB: Read the existing order and its status, then COMMIT
    Note over B: Returns 200 with the existing order
```

- **The client creates the `order_ref`.** This means it knows the key before it sends the order. So when the
  answer gets lost, it can send the order again, or look it up with `GET /orders/{order_ref}`. The key has to be
  unique across all clients, for example a prefix per client and its own order number, like `web-100045`.
- **PostgreSQL blocks the duplicate, not the code.** `orders.order_ref` is UNIQUE. If the code checked first and
  then saved, two requests at the same moment could both find nothing, and both save the order.
- **If A rolls back** instead of committing, B saves the order and returns `201`.
- **A duplicate gets the order as it was saved**, and its latest status. The items and customer it sends are not
  compared with the saved order (see Known Limitations).
- **A duplicate never reaches the stock.** It saves no outbox row, so the worker never sees it. The ledger's
  unique key on `order_ref` and `sku` is only a safety net.
- **The demo:** `make demo-duplicates` sends one order twice at the same moment to the running app, and shows one
  `201`, one `200`, and the stock reduced once (README, Run the demos). `make seed-burst` loads the demo data and
  sends a burst of 7 requests for 4 orders, with duplicates among them, and shows each order saved and its stock
  reduced once (README, Send a burst of orders).

### Inventory outage and recovery
An inventory outage means the inventory worker is down. To simulate it, I pause the worker, which the brief
allows. Orders keep coming in, and the work for the stock waits in the outbox until the worker is back.

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant O as Orders component
    participant DB as PostgreSQL
    participant W as Inventory worker
    Note over W: Paused
    loop For web-100045, web-100046 and web-100047
        C->>O: POST /orders with BAN-001 qty 2
        O->>DB: Save the order and its outbox row
        O-->>C: 201, status accepted
    end
    Note over DB: 3 outbox rows wait, BAN-001 stock is still 50
    Note over W: Resumed
    loop Each outbox row that is not processed yet, oldest first
        W->>DB: Reduce the stock, status confirmed
    end
    Note over DB: No outbox rows wait, BAN-001 stock is 44
```

- **The stock is behind until the worker catches up.** `GET /products/BAN-001/stock` still says 50 while three
  orders wait for 6 bananas, and the orders say `accepted`. This is called eventual consistency.
- **If the stock runs out during the catch-up**, the later orders that no longer fit get `refused` (see
  Known Limitations).
- **The demo:** `make demo-outage` runs these steps against the running app, and always resumes the worker at the
  end (README, Run the demos).

## Restart with Pending Orders
This is not a third unhappy path with its own demo. It is why the design survives the service restarts the brief
names as an everyday reality. A restart means the app stops and starts again, for example after a deploy or a
crash. The pending orders are the ones that are still `accepted`. Their outbox rows are saved in PostgreSQL, not in
memory, so a restart does not lose them. While the app restarts, the worker and `POST /orders` are both down. After
the restart, the worker catches up the same way as after an inventory outage (see Inventory outage and recovery).

Saving an order is one transaction, and so is the worker's work on each outbox row. So when the app stops, even in
the middle of a COMMIT, each one is either fully saved or not saved at all.

| The app stops | What is saved | After the restart |
|---|---|---|
| Before the COMMIT of the order | Nothing | The client sends the order again and gets `201` |
| After the COMMIT of the order, before the `201` | The order and its outbox row | The client sends the order again and gets `200` |
| Before the worker's COMMIT | None of the worker's changes | The row is not processed yet, so the worker picks it up again |
| After the worker's COMMIT | All of the worker's changes | The row is already processed, so the worker does not pick it up again |

- **The stock is never reduced twice.** The worker reduces the stock and marks the outbox row as processed in the
  same transaction. Here too, the ledger's unique key is only a safety net.

## Option A: Order Events Feed
I chose Option A, an events feed that other systems poll. The reason is that the outbox already has exactly one
"order accepted" row for every order, saved in the same transaction as the order. So the feed is only a read of the
outbox, and it keeps working during an inventory outage. Option B, the daily report, only gives totals, so another
system could not react to each order.

```mermaid
sequenceDiagram
    autonumber
    participant S as Consumer script
    participant O as Orders component
    participant DB as PostgreSQL
    S->>O: GET /order-events, the first time
    O->>DB: Read up to 100 outbox rows, sorted by id
    DB-->>O: Rows 1, 2 and 3
    O-->>S: Events 1, 2 and 3
    S->>S: Print each event, then save 3 as its last event id
    Note over S: Fewer than 100 events, so it waits a few seconds
    S->>O: GET /order-events?after=3
    O->>DB: Read up to 100 outbox rows after id 3, sorted by id
    DB-->>O: Row 4
    O-->>S: Event 4
    S->>S: Print it, then save 4 as its last event id
```

`event_id` is the id of the outbox row. `limit` is 100 by default and 500 at most. For example,
`GET /order-events?limit=1` returns the first event:
```json
{
  "events": [
    {
      "event_id": 1,
      "order_ref": "web-100045",
      "items": [
        { "sku": "BAN-001", "qty": 2 },
        { "sku": "APL-003", "qty": 1 }
      ],
      "created_at": "2026-12-05T09:30:00Z"
    }
  ]
}
```

- **The consumer keeps its own position.** The orders component keeps nothing per consumer, so a new system can
  just start reading the feed. The consumer script (`scripts/consume_events.py`, run with `make consume`) saves its
  last event id in a file, so after a restart it carries on where it stopped.
- **An event only has fields that never change.** The status is not in it, because the worker changes it later,
  and the customer and the total are not in the outbox payload. A consumer that needs them calls
  `GET /orders/{order_ref}`.
- **A consumer can get the same event twice**, for example when it crashes after printing an event but before
  saving its position. So handling an event twice has to be safe, like saving the event id with a unique key in
  the same transaction as its own work. This is called at-least-once delivery.
- **A higher event id can commit first.** When two orders are saved at the same moment, the one with the lower id
  can commit last. In a rare case a consumer then skips that event for good, so the feed is at-least-once apart
  from this gap (see Known Limitations).

## Trade-offs and Decisions

### Architecture
- **One process and one PostgreSQL (a modular monolith), instead of two services.** The brief allows it, and it
  keeps the project easy to run and to demo. The two components only talk through the outbox and one price
  function, so they can be split later (see How This Would Evolve). The cost is that restarting the app stops
  `POST /orders` too.
- **The worker runs in its own thread in the same process**, so a long catch-up does not slow down `POST /orders`.
  It can be paused and resumed while the app runs, to simulate the outage, with the two demo controls listed in API. The
  pause is only kept in memory, so after a restart the worker runs again. A pause lets the worker finish the row it
  is on. `WORKER_ENABLED=false` starts the app without the worker.
- **An outbox table in PostgreSQL, instead of a queue like SQS or Kafka.** The order and its outbox row are saved
  in one transaction, so there is never an order without its message, or a message without its order. A queue would
  be a second write to another system, and that write can fail on its own. The cost is that the worker has to poll
  the table.
- **Orders are accepted during an inventory outage, instead of refused.** Losing a sale costs more than sometimes
  refusing an order later. The cost is that the stock is behind for a while, and the client only learns later if
  its order was refused. The outage only delays the results, because the worker still handles the orders oldest
  first. In CAP terms this is availability over consistency between the orders and the inventory.

### Orders
- **A generated id is the primary key, and `order_ref` is UNIQUE.** The `order_ref` comes from the client, so
  `order_items` and `outbox` point to the generated id instead. The UNIQUE constraint still blocks duplicates, and
  lookups use `order_ref`.
- **Prices are read before the transaction starts, and nothing inside it talks to another system.** This means the
  transaction stays short, and a rollback undoes all of it. The total and the price snapshot on each item come from
  the same read, so they always agree.
- **Duplicates use `INSERT ... ON CONFLICT DO NOTHING`, instead of catching the unique error.** In PostgreSQL the
  error aborts the whole transaction, and a COMMIT after it quietly rolls back.
- **The isolation level stays at the default, read committed.** Under repeatable read, the waiting duplicate in
  Duplicate submissions would get an error instead of the saved order.
- **`201` is only sent after the COMMIT**, so a `201` always means the order is saved. The code commits in the
  request handler and not in a FastAPI dependency. Since FastAPI 0.118, a dependency's cleanup runs by default
  after the response is sent. If the COMMIT ran after the `201`, a restart in between would lose an order the
  client was told is saved.
- **The status lives on the outbox row**, so there is one place to look for it. The cost is that the worker writes
  to a table of the orders component, but only to mark its row as processed.
- **Repeated SKUs in one order are merged, not rejected.** The ledger allows one row per order and SKU, so the
  worker needs each SKU once.
- **`order_ref` is 1 to 64 letters, digits, dashes or underscores**, so it is safe to put in a URL like
  `GET /orders/{order_ref}`.
- **An order has at most 50 lines and at most 1,000 of each SKU.** Without limits, a huge `qty` would overflow
  the integer total and fail with a `500` instead of a clear `422`. The limits are well above a grocery order,
  and they are constants in the code, so they are easy to change. The total is also checked against the largest
  value the column holds, in case a product has a very high price.

### Inventory
- **A partial index on `outbox (id) WHERE processed_at IS NULL`.** The outbox is never emptied, because the
  status and the feed live there. Without the index, the worker's read becomes a full scan. With 20,000 processed
  rows, `EXPLAIN ANALYZE` showed PostgreSQL reading all 20,000 rows (441 pages) without the index, and 36 pages with it.
- **The worker reads the stock first and then decides**, instead of one `UPDATE ... WHERE stock >= qty` per item.
  The order is all or nothing, so nothing has to be undone when one item is short. This is safe because there is
  only one worker (see Inventory worker flow).
- **One item short refuses the whole order.** There is no partial order, so overselling here means an order is
  accepted and later refused. The stock never goes below zero.

### Events feed
- **Consumers poll the feed, instead of a webhook that calls them.** The orders component makes no outgoing calls,
  and a consumer that was down just carries on from its last event id.
- **The feed is sorted by event id, and its rare gap is named instead of fixed** (see Known Limitations). The brief
  asks for a simple feed and to keep other edge cases out of scope.
- **Events have no type**, because "order accepted" is the only event. A type can be added when a second one comes
  (see How This Would Evolve).

## Known Limitations and Out of Scope
- **An accepted order can still be refused.** When the stock runs out, the worker refuses the orders that no longer
  fit, even though they got `201` with the status `accepted`. The client and the feed consumers only see this
  through `GET /orders/{order_ref}`, because the feed only has "order accepted" events. The fix is an "order
  refused" event in the feed (see How This Would Evolve). There is no restock, so a refused order stays refused.
  Checking the stock when the order comes in would not fix this, because during an outage that number is behind.
- **A duplicate is not compared with the saved order.** If a client sends the same `order_ref` with other items or
  another customer, it gets `200` and the first order, so the second order is lost without an error. The fix is to
  save a fingerprint of the customer and the merged items with the order, and return `409` when a duplicate does
  not match.
- **Only one worker may run.** Two workers can pick up the same outbox row. The ledger still stops a second stock
  reduction, but one worker can mark the row `refused` after the other one confirmed it. This could happen
  with `uvicorn --workers 2`, or when a deploy starts the new app before the old one has stopped. The fix is a
  PostgreSQL advisory lock. The worker takes it when it starts, and if another worker has it, the worker waits and
  tries again.
- **A row that always fails blocks the rows behind it.** The worker goes oldest first, so if one row keeps failing,
  for example because of a bug, the orders behind it stay `accepted`. This is also what happens if the ledger's
  safety net fires on a row that is not processed yet, because its error then rolls back the worker's transaction
  every time. The fix is to count the attempts and set a row aside after a few tries.
- **In a rare case, the feed can skip an event.** Event ids are handed out at the INSERT, but a row only becomes
  visible when its transaction commits. So a consumer can move past a lower id that commits last, and never see
  it (`test_the_feed_can_skip_an_event_whose_order_commits_late` shows it). Only returning events older than a
  few seconds would make this rarer, not impossible. The worker is not affected, because it looks for the rows
  that are not processed yet every time. The fix is in How This Would Evolve.
- **A PostgreSQL outage stops everything.** If PostgreSQL is down, `POST /orders` fails too. The worker catches a
  lost connection, waits and tries again. After PostgreSQL restarts, nothing that was committed is lost, and the
  four cases in Restart with Pending Orders still hold. Losing the database machine needs a replica or
  backups.
- **If the app's machine dies, its transactions stay open for a while.** PostgreSQL only rolls them back when the
  connection times out, which takes about 2 hours by default. Until then, a retry of that `order_ref`, or the
  worker on that row, waits. Setting `idle_in_transaction_session_timeout` makes this shorter. Shorter
  `tcp_keepalives_*` settings also work, and would free the advisory lock from the fix above.

**Out of scope:** authentication (the brief says it is not needed), payments, changing or cancelling an order,
restocking and returns.

## How This Would Evolve
- **Two services, each with its own database.** A small relay would send the outbox rows to a broker like Kafka. A
  broker can deliver a row twice, so the ledger's unique key becomes the real guard, and a repeat is treated as
  already done. The worker can then no longer set the status in the orders database, so the inventory component
  sends `confirmed` or `refused` back from its own outbox. Kafka also gives each consumer its own position, so many
  systems can read the events without polling the orders database. The orders component would keep its own copy of
  the prices, so it can still price orders when the inventory database is down.
- **A faster catch-up.** One worker handled 20,000 waiting rows in about 58 seconds on a laptop, about 345 rows a
  second, and new orders wait behind the backlog. Handling a batch of rows per transaction would make it faster.
  So would more workers, where each one claims its row with `FOR UPDATE SKIP LOCKED` and locks the stock rows it
  reads. The orders are then no longer handled strictly oldest first.
- **Watching the outbox lag.** The number of outbox rows that are not processed yet, and the age of the oldest one,
  show an inventory outage straight away, so an alert on the age would catch it. The stock endpoint could also show
  the quantity that is still waiting in the outbox.
- **Deploys without downtime.** With the advisory lock from Known Limitations, the new app can start before the old
  one stops, so `POST /orders` stays up during a deploy.
- **A feed that never skips an event.** Each outbox row also stores the id of the transaction that saved it. The
  feed is ordered by that id, and only returns an event once its transaction, and every older one, has finished
  (tried in a throwaway PostgreSQL during the design, not built here). The cost is that the feed is no longer
  sorted by event id, and a transaction left open holds it back until it ends.
- **More event types**, for example a refused or a cancelled order. Each event gets a type, and an order then has
  more than one outbox row, so `outbox.order_id` is no longer UNIQUE and the status moves to `orders`. The ledger's
  unique key would be the outbox id and the SKU, instead of the `order_ref` and the SKU, so one order can change
  the stock more than once.

## How I Used AI on This Project
I used an AI assistant as a helper. I made the design decisions, reviewed everything it produced, and can explain
every part of the code.

1. **Unit tests.** After writing a change, I asked the AI to read it and draft unit tests. I then read each test,
   removed or fixed the weak ones, and made sure they ran against the real PostgreSQL database.
   Prompt: "Look at the current uncommitted changes, understand the logic, and write unit tests for them."
2. **PR descriptions.** I wrote a first draft of each PR description myself, then asked the AI to tidy and expand
   it without adding anything that didn't happen.
   Prompt: "I've committed the changes. Read my PR draft, polish it and add detail, but don't invent anything."
3. **Demo slides.** I asked the AI to build the animated opening slides that follow one order through the system,
   so a non-technical person can follow along.
   Prompt: "Create an opening slide that shows the flow of the system: follow one order from the orders API through
   the business logic, and animate it so someone non-technical can follow. Don't assume the audience knows anything
   about our system."
4. **Challenging my design.** I asked the AI to argue against my approach, so I had to defend each decision.
   Prompt: "Read my design and challenge it. Ask me questions and let me defend my choices. Where you still
   disagree, point me to reliable sources that support your view."
