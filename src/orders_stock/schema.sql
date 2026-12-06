-- The schema for the orders and stock core flow.
-- It is safe to run more than once: CREATE ... IF NOT EXISTS skips what already exists.
-- It never changes an existing table, so a schema change needs a fresh database.
--
-- The inventory component owns products and stock_movements.
-- The orders component owns orders, order_items and outbox.
-- No foreign key crosses between the two components.

-- Inventory component

CREATE TABLE IF NOT EXISTS products (
    sku         text    PRIMARY KEY,
    name        text    NOT NULL,
    -- The current price of one unit, in cents. An order copies it when it is saved.
    price_cents integer NOT NULL CHECK (price_cents >= 0),
    -- The last line of defence against overselling: an update below zero fails.
    stock       integer NOT NULL CHECK (stock >= 0)
);

-- The stock ledger: one row for every stock change. Rows are only ever added.
CREATE TABLE IF NOT EXISTS stock_movements (
    id         bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    -- Empty for the seed rows, which hold the starting stock.
    order_ref  text,
    sku        text        NOT NULL REFERENCES products (sku),
    qty_change integer     NOT NULL CHECK (qty_change <> 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    -- An order can change the stock of a product only once. Two NULLs never clash in a
    -- UNIQUE constraint, so the seed rows, which have no order_ref, can repeat.
    CONSTRAINT stock_movements_order_ref_sku_key UNIQUE (order_ref, sku)
);

-- Orders component

CREATE TABLE IF NOT EXISTS orders (
    id          bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    -- The idempotency key, chosen by the client. UNIQUE makes a second order with the same
    -- key fail, even when two requests insert it at the same moment.
    order_ref   text        NOT NULL UNIQUE CHECK (order_ref ~ '^[A-Za-z0-9_-]{1,64}$'),
    customer_id text        NOT NULL CHECK (char_length(customer_id) BETWEEN 1 AND 64),
    -- An integer holds up to 2,147,483,647 cents (R21,474,836.47), far above any order here.
    total_cents integer     NOT NULL CHECK (total_cents >= 0),
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS order_items (
    id               bigint  GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id         bigint  NOT NULL REFERENCES orders (id),
    -- Not a foreign key to products, because products belongs to the inventory component.
    sku              text    NOT NULL,
    -- Above zero: a negative quantity would add stock instead of taking it away.
    qty              integer NOT NULL CHECK (qty > 0),
    -- The price snapshot: the unit price when the order was saved.
    unit_price_cents integer NOT NULL CHECK (unit_price_cents >= 0),
    -- Repeated SKUs are merged into one line before an order is saved.
    UNIQUE (order_id, sku)
);

CREATE TABLE IF NOT EXISTS outbox (
    id           bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    -- One outbox row per order.
    order_id     bigint      NOT NULL UNIQUE REFERENCES orders (id),
    -- The order_ref and the merged items: everything the inventory worker needs.
    payload      jsonb       NOT NULL,
    status       text        NOT NULL DEFAULT 'accepted'
                             CHECK (status IN ('accepted', 'confirmed', 'refused')),
    created_at   timestamptz NOT NULL DEFAULT now(),
    -- Empty until the inventory worker has handled the row.
    processed_at timestamptz,
    -- A row is processed exactly when its status is final (confirmed or refused).
    CHECK ((status = 'accepted') = (processed_at IS NULL))
);

-- The worker looks for the oldest rows it has not handled yet. The outbox is never emptied,
-- so without this partial index that read would go through every row ever written.
CREATE INDEX IF NOT EXISTS outbox_unprocessed_idx ON outbox (id) WHERE processed_at IS NULL;
