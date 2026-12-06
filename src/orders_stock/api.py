"""The HTTP API.

Run it with: uvicorn orders_stock.api:create_app --factory   (or: make run)
"""

import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Query, Request, Response
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, ConfigDict, Field, model_validator

from orders_stock.config import Settings
from orders_stock.database import CONNECTION_KWARGS
from orders_stock.inventory import InventoryWorker, get_stock
from orders_stock.logging_setup import configure_logging
from orders_stock.orders import (
    DEFAULT_EVENTS_LIMIT,
    MAX_EVENTS_LIMIT,
    MAX_LINES,
    MAX_QTY,
    OrderLine,
    TotalTooLargeError,
    UnknownSkusError,
    create_order,
    get_order,
    list_events,
    merge_lines,
)

logger = logging.getLogger(__name__)

# Letters, digits, - and _ only, so an order_ref is safe in GET /orders/{order_ref}.
ORDER_REF_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
# PostgreSQL text can't hold a NUL character, so text with one is refused with a 422 here
# instead of failing in the database driver with a 500.
NO_NUL_PATTERN = r"^[^\x00]*$"


class OrderItemIn(BaseModel):
    sku: Annotated[str, Field(min_length=1, max_length=64, pattern=NO_NUL_PATTERN)]
    # strict: only a whole JSON number. 2.5, "2" and true are refused instead of converted.
    qty: Annotated[int, Field(strict=True, ge=1, le=MAX_QTY)]


class CreateOrderIn(BaseModel):
    # The example order from SOLUTION.md, which Swagger at /docs puts in its request form.
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "order_ref": "web-100045",
                    "customer_id": "cust-42",
                    "items": [{"sku": "BAN-001", "qty": 2}, {"sku": "APL-003", "qty": 1}],
                }
            ]
        }
    )

    order_ref: Annotated[str, Field(pattern=ORDER_REF_PATTERN)]
    customer_id: Annotated[str, Field(min_length=1, max_length=64, pattern=NO_NUL_PATTERN)]
    items: Annotated[list[OrderItemIn], Field(min_length=1, max_length=MAX_LINES)]

    @model_validator(mode="after")
    def merged_qty_within_limit(self) -> "CreateOrderIn":
        for line in merge_lines(OrderLine(i.sku, i.qty) for i in self.items):
            if line.qty > MAX_QTY:
                raise ValueError(
                    f"The total qty of {line.sku} is {line.qty}, above the limit of {MAX_QTY}"
                )
        return self


class OrderItemOut(BaseModel):
    sku: str
    qty: int
    unit_price_cents: int


class OrderOut(BaseModel):
    order_ref: str
    customer_id: str
    status: Literal["accepted", "confirmed", "refused"]
    total_cents: int
    items: list[OrderItemOut]
    created_at: datetime


class StockOut(BaseModel):
    sku: str
    stock: int


class EventItemOut(BaseModel):
    sku: str
    qty: int


class EventOut(BaseModel):
    event_id: int
    order_ref: str
    items: list[EventItemOut]
    created_at: datetime


class EventsOut(BaseModel):
    events: list[EventOut]


class WorkerOut(BaseModel):
    paused: bool


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(settings.log_level)
        # check= tests a connection before handing it out, so one that broke while idle
        # (for example after a PostgreSQL restart) is replaced instead of failing a request.
        pool = ConnectionPool(
            settings.database_url,
            kwargs=CONNECTION_KWARGS,
            min_size=1,
            max_size=settings.db_pool_max_size,
            check=ConnectionPool.check_connection,
            open=False,
        )
        # Wait for a first connection, so the app doesn't start when PostgreSQL is down.
        pool.open(wait=True, timeout=10)
        # The inventory worker runs in a thread of this process (see SOLUTION.md). With
        # WORKER_ENABLED=false it doesn't run, and orders stay accepted.
        worker = None
        if settings.worker_enabled:
            worker = InventoryWorker(pool, settings.worker_poll_interval_seconds)
            worker.start()
        try:
            app.state.pool = pool
            app.state.worker = worker
            logger.info("event=api_started worker_enabled=%s", settings.worker_enabled)
            yield
        finally:
            if worker is not None:
                worker.stop()
            pool.close()

    app = FastAPI(title="Orders & Stock Core Flow", lifespan=lifespan)

    # Plain def, not async def: psycopg's calls block, so FastAPI runs these in a thread.
    @app.post(
        "/orders",
        status_code=201,
        response_model=OrderOut,
        responses={
            201: {"description": "The order is new and is saved."},
            200: {"model": OrderOut, "description": "The order already saved with this order_ref."},
        },
    )
    def post_order(body: CreateOrderIn, request: Request, response: Response) -> dict:
        lines = merge_lines(OrderLine(i.sku, i.qty) for i in body.items)
        try:
            # create_order commits before it returns, so a 201 always means the order is
            # saved. The commit is here and not in a FastAPI dependency, whose cleanup runs
            # after the response is sent.
            with request.app.state.pool.connection() as conn:
                order, created = create_order(conn, body.order_ref, body.customer_id, lines)
        except UnknownSkusError as exc:
            raise HTTPException(
                status_code=422,
                detail=[
                    {
                        "type": "unknown_sku",
                        "loc": ["body", "items", index, "sku"],
                        "msg": f"Unknown SKU: {item.sku}",
                        "input": item.sku,
                    }
                    for index, item in enumerate(body.items)
                    if item.sku in exc.skus
                ],
            ) from exc
        except TotalTooLargeError as exc:
            raise HTTPException(
                status_code=422,
                detail=[{"type": "total_too_large", "loc": ["body", "items"], "msg": str(exc)}],
            ) from exc

        if created:
            logger.info(
                "event=order_created order_ref=%s total_cents=%d",
                order["order_ref"],
                order["total_cents"],
            )
        else:
            response.status_code = 200
            logger.info("event=order_duplicate order_ref=%s", order["order_ref"])
        return order

    @app.get(
        "/orders/{order_ref}",
        response_model=OrderOut,
        responses={404: {"description": "There is no order with this order_ref."}},
    )
    def read_order(order_ref: str, request: Request) -> dict:
        # An order_ref that POST /orders would refuse can't exist, so it's simply not found.
        order = None
        if re.fullmatch(ORDER_REF_PATTERN, order_ref):
            with request.app.state.pool.connection() as conn:
                order = get_order(conn, order_ref)
        if order is None:
            raise HTTPException(status_code=404, detail="Order not found")
        return order

    @app.get(
        "/products/{sku}/stock",
        response_model=StockOut,
        responses={404: {"description": "There is no product with this SKU."}},
    )
    def read_stock(sku: str, request: Request) -> dict:
        stock = None
        # PostgreSQL text can't hold a NUL character, so a SKU with one can't exist.
        if "\x00" not in sku:
            with request.app.state.pool.connection() as conn:
                stock = get_stock(conn, sku)
        if stock is None:
            raise HTTPException(status_code=404, detail="Product not found")
        return {"sku": sku, "stock": stock}

    @app.get("/order-events", response_model=EventsOut)
    def read_events(
        request: Request,
        # The largest value a bigint id can have, so a bigger `after` gets a 422.
        after: Annotated[int, Query(ge=0, le=9_223_372_036_854_775_807)] = 0,
        limit: Annotated[int, Query(ge=1, le=MAX_EVENTS_LIMIT)] = DEFAULT_EVENTS_LIMIT,
    ) -> dict:
        """The "order accepted" events after the event id `after`, sorted by event id.

        A consumer saves the last event id it has handled, and next time asks for the events
        after it. It can get an event twice, so handling one twice must be safe.
        """
        with request.app.state.pool.connection() as conn:
            return {"events": list_events(conn, after, limit)}

    # Demo controls, to simulate an inventory outage while the app runs (see SOLUTION.md).
    # There is no authentication, because the brief says it is not needed.
    def running_worker(request: Request) -> InventoryWorker:
        worker = request.app.state.worker
        if worker is None:
            raise HTTPException(status_code=409, detail="The worker is off (WORKER_ENABLED=false)")
        return worker

    @app.post(
        "/admin/worker/pause",
        response_model=WorkerOut,
        responses={409: {"description": "The worker is off (WORKER_ENABLED=false)."}},
    )
    def pause_worker(request: Request) -> dict:
        """Stop picking up outbox rows, to simulate an inventory outage. Orders still come in."""
        worker = running_worker(request)
        worker.pause()
        return {"paused": worker.paused}

    @app.post(
        "/admin/worker/resume",
        response_model=WorkerOut,
        responses={409: {"description": "The worker is off (WORKER_ENABLED=false)."}},
    )
    def resume_worker(request: Request) -> dict:
        """Pick up outbox rows again, oldest first, until the worker has caught up."""
        worker = running_worker(request)
        worker.resume()
        return {"paused": worker.paused}

    return app
