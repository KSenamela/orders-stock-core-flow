"""Demos of the two unhappy paths in SOLUTION.md, run against the running app (make run).

    uv run python scripts/demo.py duplicates    (or: make demo-duplicates)
    uv run python scripts/demo.py outage        (or: make demo-outage)

Each demo prints numbered steps, then `RESULT: ok` when the app behaved as SOLUTION.md says, or
`RESULT: unexpected` with what was different. It only talks to the app over HTTP, and it uses
new order_refs each run, so it can be run again. It adds orders and uses up stock, but deletes
nothing; `make seed` starts the demo data again.

The stock numbers assume no other orders are handled while a demo runs.
"""

import argparse
import sys
import threading
from collections.abc import Callable
from datetime import datetime
from time import monotonic, sleep
from typing import Any

import httpx

DEFAULT_URL = "http://127.0.0.1:8000"
SKU = "BAN-001"
QTY = 2
OUTAGE_ORDERS = 3
CUSTOMER_ID = "cust-demo"
FEED_PAGE = 500  # the most events GET /order-events returns at once

Output = Callable[[str], None]


class DemoError(Exception):
    """The demo can't run, or can't go on. Nothing more is sent after it."""


class WorkerOffError(DemoError):
    """The app runs without the worker (WORKER_ENABLED=false), so it can't be paused."""


def new_ref(prefix: str) -> str:
    """A new order_ref for this run, from the clock, such as dup-201530."""
    return f"{prefix}-{datetime.now():%H%M%S}"


def order_body(order_ref: str) -> dict[str, Any]:
    return {"order_ref": order_ref, "customer_id": CUSTOMER_ID, "items": [{"sku": SKU, "qty": QTY}]}


def get_stock(client: httpx.Client) -> int:
    response = client.get(f"/products/{SKU}/stock")
    if response.status_code == 404:
        raise DemoError(f"There is no product {SKU}. Run make seed to add the demo products.")
    response.raise_for_status()
    return response.json()["stock"]


def get_status(client: httpx.Client, order_ref: str) -> str:
    response = client.get(f"/orders/{order_ref}")
    response.raise_for_status()
    return response.json()["status"]


def last_event_id(client: httpx.Client) -> int:
    """The id of the newest event in the feed, or 0 when it is empty."""
    after = 0
    while True:
        events = read_events(client, after)
        if events:
            after = events[-1]["event_id"]
        if len(events) < FEED_PAGE:
            return after


def read_events(client: httpx.Client, after: int) -> list[dict[str, Any]]:
    response = client.get("/order-events", params={"after": after, "limit": FEED_PAGE})
    response.raise_for_status()
    return response.json()["events"]


def events_for(client: httpx.Client, after: int, order_refs: list[str]) -> int:
    """How many events after the event id `after` belong to these order_refs."""
    count = 0
    while True:
        events = read_events(client, after)
        count += sum(1 for event in events if event["order_ref"] in order_refs)
        if len(events) < FEED_PAGE:
            return count
        after = events[-1]["event_id"]


def wait_until_handled(
    client: httpx.Client, order_refs: list[str], timeout: float
) -> dict[str, str]:
    """Wait until the worker has confirmed or refused every order, and return their statuses."""
    deadline = monotonic() + timeout
    while True:
        statuses = {ref: get_status(client, ref) for ref in order_refs}
        if "accepted" not in statuses.values():
            return statuses
        if monotonic() >= deadline:
            raise DemoError(
                f"The worker didn't handle the orders within {timeout:g} seconds. It may be paused:"
                f" resume it with curl -s -X POST {str(client.base_url).rstrip('/')}"
                "/admin/worker/resume. Or it may be off: set WORKER_ENABLED=true in .env, then"
                " restart make run."
            )
        sleep(0.2)


def check_stock_for(client: httpx.Client, needed: int) -> int:
    stock = get_stock(client)
    if stock < needed:
        raise DemoError(
            f"{SKU} has {stock} left, and this demo needs {needed}. Run make seed to start again."
        )
    return stock


def report(problems: list[str], output: Output) -> bool:
    if not problems:
        output("RESULT: ok")
        return True
    output("RESULT: unexpected")
    for problem in problems:
        output(f"  - {problem}")
    return False


# Demo 1: duplicate submissions


def check_duplicates(
    codes: list[int], stock_before: int, stock_after: int, status: str, events: int
) -> list[str]:
    """What differs from SOLUTION.md, Duplicate submissions. Empty when all is as expected."""
    problems = []
    if sorted(codes) != [200, 201]:
        problems.append(f"expected one 201 and one 200, got {sorted(codes)}")
    if status != "confirmed":
        problems.append(f"expected the order to be confirmed, it is {status}")
    if stock_after != stock_before - QTY:
        problems.append(
            f"expected the stock to go from {stock_before} to {stock_before - QTY},"
            f" it is {stock_after}"
        )
    if events != 1:
        problems.append(f"expected 1 event for the order in the feed, found {events}")
    return problems


def demo_duplicates(
    client: httpx.Client,
    *,
    order_ref: str | None = None,
    timeout: float = 15.0,
    output: Output = print,
) -> bool:
    """Send one order twice at the same moment, and show it is saved and counted once."""
    order_ref = order_ref or new_ref("dup")
    output("Demo: duplicate submissions (SOLUTION.md, Duplicate submissions)")
    stock_before = check_stock_for(client, QTY)
    after = last_event_id(client)
    output(f"1. {SKU} stock before: {stock_before}")

    output(f"2. Sending order {order_ref} ({SKU} x{QTY}) twice at the same moment")
    # Both threads wait at the barrier, then send together. Whichever request is second waits
    # for the first one's lock, or finds the saved order. Either way it gets 200.
    barrier = threading.Barrier(2)
    responses: dict[str, httpx.Response] = {}
    errors: list[BaseException] = []

    def send(name: str) -> None:
        try:
            barrier.wait(timeout=5)
            responses[name] = client.post("/orders", json=order_body(order_ref))
        except Exception as exc:  # handed to the main thread below
            errors.append(exc)

    threads = [threading.Thread(target=send, args=(name,)) for name in ("A", "B")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    if errors:
        raise errors[0]
    for name in ("A", "B"):
        code = responses[name].status_code
        meaning = {201: "new order", 200: "already saved"}.get(code, "unexpected")
        output(f"   request {name}: HTTP {code} ({meaning})")
    codes = [responses[name].status_code for name in ("A", "B")]
    if 201 not in codes and 200 not in codes:
        raise DemoError(f"The order wasn't saved: {responses['A'].text}")

    output("3. Waiting for the worker to handle the order...")
    status = wait_until_handled(client, [order_ref], timeout)[order_ref]
    output(f"   {order_ref} is {status}")

    stock_after = get_stock(client)
    output(f"4. {SKU} stock after: {stock_after} (it was {stock_before}; one order takes {QTY})")
    events = events_for(client, after, [order_ref])
    output(f"5. Events in the feed for {order_ref}: {events}")
    return report(check_duplicates(codes, stock_before, stock_after, status, events), output)


# Demo 2: an inventory outage with catch-up


def check_outage(
    accepted: dict[str, tuple[int, str]],
    stock_before: int,
    stock_paused: int,
    statuses_paused: dict[str, str],
    events: int,
    statuses_after: dict[str, str],
    stock_after: int,
) -> list[str]:
    """What differs from SOLUTION.md, Inventory outage and recovery. Empty when all is as
    expected."""
    problems = []
    for ref, (code, status) in accepted.items():
        if (code, status) != (201, "accepted"):
            problems.append(f"expected {ref} to get 201 accepted, got {code} {status}")
    if stock_paused != stock_before:
        problems.append(
            f"expected the stock to stay at {stock_before} during the outage, it was {stock_paused}"
        )
    for ref, status in statuses_paused.items():
        if status != "accepted":
            problems.append(f"expected {ref} to stay accepted during the outage, it was {status}")
    if events != len(accepted):
        problems.append(f"expected {len(accepted)} events in the feed, found {events}")
    for ref, status in statuses_after.items():
        if status != "confirmed":
            problems.append(f"expected {ref} to be confirmed after the catch-up, it is {status}")
    expected_after = stock_before - QTY * len(accepted)
    if stock_after != expected_after:
        problems.append(
            f"expected the stock to go from {stock_before} to {expected_after}, it is {stock_after}"
        )
    return problems


def set_worker(client: httpx.Client, action: str) -> None:
    response = client.post(f"/admin/worker/{action}")
    if response.status_code == 409:
        raise WorkerOffError(
            "The worker is off. Set WORKER_ENABLED=true in .env, then restart make run."
        )
    response.raise_for_status()


def demo_outage(
    client: httpx.Client,
    *,
    prefix: str | None = None,
    wait_seconds: float = 3.0,
    timeout: float = 15.0,
    output: Output = print,
) -> bool:
    """Pause the worker, send orders, show the stock waits, then resume and show the catch-up."""
    prefix = prefix or new_ref("outage")
    refs = [f"{prefix}-{n}" for n in range(1, OUTAGE_ORDERS + 1)]
    output(
        "Demo: an inventory outage and the catch-up (SOLUTION.md, Inventory outage and recovery)"
    )
    stock_before = check_stock_for(client, QTY * OUTAGE_ORDERS)
    after = last_event_id(client)
    output(f"1. {SKU} stock before: {stock_before}")

    # True from the moment the pause is sent: the app pauses the worker straight away, even if
    # its answer then times out or Ctrl-C stops the demo while it waits.
    pause_sent = False
    resumed = False
    try:
        pause_sent = True
        try:
            set_worker(client, "pause")
        except WorkerOffError:
            pause_sent = False  # nothing was paused, so there is nothing to resume
            raise
        output("2. Paused the worker: the inventory outage starts")
        output(f"3. Sending {OUTAGE_ORDERS} orders, {SKU} x{QTY} each")
        accepted: dict[str, tuple[int, str]] = {}
        for ref in refs:
            response = client.post("/orders", json=order_body(ref))
            status = response.json().get("status", "-") if response.is_success else "-"
            accepted[ref] = (response.status_code, status)
            output(f"   {ref}: HTTP {response.status_code} {status}")

        output(f"4. Waiting {wait_seconds:g} seconds, to show that nothing moves during the outage")
        sleep(wait_seconds)
        stock_paused = get_stock(client)
        statuses_paused = {ref: get_status(client, ref) for ref in refs}
        events = events_for(client, after, refs)
        output(f"   {SKU} stock: {stock_paused} (before: {stock_before})")
        output(f"   statuses: {', '.join(statuses_paused.values())}")
        output(f"   events in the feed for these orders: {events}")

        set_worker(client, "resume")
        resumed = True
        output("5. Resumed the worker: it catches up, oldest first")
        statuses_after = wait_until_handled(client, refs, timeout)
        for ref, status in statuses_after.items():
            output(f"   {ref}: {status}")
        stock_after = get_stock(client)
        output(
            f"6. {SKU} stock after: {stock_after}"
            f" (it was {stock_before}; {OUTAGE_ORDERS} orders take {QTY * OUTAGE_ORDERS})"
        )
    finally:
        if pause_sent and not resumed:
            # Whatever went wrong, don't leave the app in an outage.
            try:
                client.post("/admin/worker/resume").raise_for_status()
                output("   (resumed the worker, so the app isn't left paused)")
            except httpx.HTTPError as exc:
                output(f"   (couldn't resume the worker: {exc!r}. Restart make run to resume it)")
    problems = check_outage(
        accepted, stock_before, stock_paused, statuses_paused, events, statuses_after, stock_after
    )
    return report(problems, output)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Demos of the two unhappy paths in SOLUTION.md.")
    parser.add_argument("demo", choices=["duplicates", "outage"])
    parser.add_argument("--url", default=DEFAULT_URL, help=f"the app (default {DEFAULT_URL})")
    args = parser.parse_args(argv)

    def output(line: str) -> None:
        print(line, flush=True)

    with httpx.Client(base_url=args.url, timeout=10) as client:
        try:
            if args.demo == "duplicates":
                ok = demo_duplicates(client, output=output)
            else:
                ok = demo_outage(client, output=output)
        except DemoError as exc:
            print(f"demo_error: {exc}", file=sys.stderr, flush=True)
            sys.exit(1)
        except httpx.HTTPStatusError as exc:
            print(f"demo_error: the app answered {exc}", file=sys.stderr, flush=True)
            sys.exit(1)
        except KeyboardInterrupt:
            print("demo_stopped", flush=True)
            sys.exit(130)
        except httpx.TransportError as exc:
            print(
                f"demo_error: can't reach the app at {args.url} ({exc!r}). Is make run running?",
                file=sys.stderr,
                flush=True,
            )
            sys.exit(1)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
