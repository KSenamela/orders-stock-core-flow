"""Demos run against the running app (make run): the seed-and-burst, and the two unhappy paths
in SOLUTION.md.

    make seed-burst                             (make seed, then: scripts/demo.py burst)
    uv run python scripts/demo.py duplicates    (or: make demo-duplicates)
    uv run python scripts/demo.py outage        (or: make demo-outage)

Each demo prints numbered steps, then `RESULT: ok` when the app behaved as SOLUTION.md says, or
`RESULT: unexpected` with what was different. It only talks to the app over HTTP. The two
unhappy-path demos use new order_refs each run, so they can be run again. They add orders and
use up stock, but delete nothing; `make seed` starts the demo data again. The burst uses fixed
order_refs, so it needs the fresh demo data that make seed-burst loads first.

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

# The burst: four orders, (sku, qty) for each item, and how many times each one is sent. All
# the requests go at the same moment, so the copies of one order_ref race each other.
BURST_ORDERS: dict[str, list[tuple[str, int]]] = {
    "burst-1": [("BAN-001", 2), ("APL-003", 1)],  # the example order from the brief
    "burst-2": [("BAN-001", 1)],
    "burst-3": [("APL-003", 2)],
    "burst-4": [("BAN-001", 3), ("APL-003", 1)],
}
BURST_COPIES = {"burst-1": 3, "burst-2": 1, "burst-3": 2, "burst-4": 1}
BURST_SKUS = ["BAN-001", "APL-003"]

Output = Callable[[str], None]


class DemoError(Exception):
    """The demo can't run, or can't go on. Nothing more is sent after it."""


class WorkerOffError(DemoError):
    """The app runs without the worker (WORKER_ENABLED=false), so it can't be paused."""


def new_ref(prefix: str) -> str:
    """A new order_ref for this run, from the clock, such as dup-201530."""
    return f"{prefix}-{datetime.now():%H%M%S}"


def order_body(order_ref: str, items: list[tuple[str, int]] | None = None) -> dict[str, Any]:
    items = items or [(SKU, QTY)]
    return {
        "order_ref": order_ref,
        "customer_id": CUSTOMER_ID,
        "items": [{"sku": sku, "qty": qty} for sku, qty in items],
    }


def get_stock(client: httpx.Client, sku: str = SKU) -> int:
    response = client.get(f"/products/{sku}/stock")
    if response.status_code == 404:
        raise DemoError(f"There is no product {sku}. Run make seed to add the demo products.")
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


def send_together(client: httpx.Client, bodies: list[dict[str, Any]]) -> list[httpx.Response]:
    """Send every body to POST /orders at the same moment, one thread each, and return the
    responses in the same order."""
    # The threads wait at the barrier, then send together.
    barrier = threading.Barrier(len(bodies))
    responses: list[httpx.Response | None] = [None] * len(bodies)
    errors: list[BaseException] = []

    def send(index: int) -> None:
        try:
            barrier.wait(timeout=5)
            responses[index] = client.post("/orders", json=bodies[index])
        except Exception as exc:  # handed to the main thread below
            errors.append(exc)

    threads = [threading.Thread(target=send, args=(index,)) for index in range(len(bodies))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    if errors:
        raise errors[0]
    return [response for response in responses if response is not None]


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


# The seed-and-burst: a short burst of orders, with some duplicates of the same order_ref


def burst_requests() -> list[str]:
    """The order_ref of each request in the burst, with the copies spread out."""
    copies = dict(BURST_COPIES)
    refs: list[str] = []
    while any(copies.values()):
        for ref in BURST_ORDERS:
            if copies[ref]:
                refs.append(ref)
                copies[ref] -= 1
    return refs


def burst_stock_taken() -> dict[str, int]:
    """How much stock of each SKU the burst's orders take, each order counted once."""
    taken = dict.fromkeys(BURST_SKUS, 0)
    for items in BURST_ORDERS.values():
        for sku, qty in items:
            taken[sku] += qty
    return taken


def check_burst(
    codes: dict[str, list[int]],
    statuses: dict[str, str],
    stock_before: dict[str, int],
    stock_after: dict[str, int],
) -> list[str]:
    """What differs from one order saved and counted per order_ref. Empty when all is as
    expected."""
    problems = []
    for ref, ref_codes in codes.items():
        expected = [201] + [200] * (BURST_COPIES[ref] - 1)
        if sorted(ref_codes, reverse=True) != expected:
            problems.append(
                f"expected {ref} to get {expected}, got {sorted(ref_codes, reverse=True)}"
            )
    for ref, status in statuses.items():
        if status != "confirmed":
            problems.append(f"expected {ref} to be confirmed, it is {status}")
    for sku, taken in burst_stock_taken().items():
        if stock_after[sku] != stock_before[sku] - taken:
            problems.append(
                f"expected the stock of {sku} to go from {stock_before[sku]} to"
                f" {stock_before[sku] - taken}, it is {stock_after[sku]}"
            )
    return problems


def demo_burst(client: httpx.Client, *, timeout: float = 15.0, output: Output = print) -> bool:
    """Send a burst of orders at the same moment, some of them more than once, and show that
    each order_ref is saved once and reduces the stock once."""
    refs = burst_requests()
    output(
        f"Seed and burst: {len(refs)} requests for {len(BURST_ORDERS)} orders, all sent at the"
        " same moment"
    )
    for ref in BURST_ORDERS:
        if client.get(f"/orders/{ref}").status_code == 200:
            raise DemoError(
                f"{ref} is already saved, so the burst can't show it saved once."
                " Run make seed-burst, which loads the demo data first."
            )
    taken = burst_stock_taken()
    stock_before = {sku: get_stock(client, sku) for sku in BURST_SKUS}
    for sku, needed in taken.items():
        if stock_before[sku] < needed:
            raise DemoError(
                f"{sku} has {stock_before[sku]} left, and the burst needs {needed}."
                " Run make seed-burst to start again."
            )
    output("1. Stock before: " + ", ".join(f"{sku} {n}" for sku, n in stock_before.items()))

    output(f"2. Sending {len(refs)} requests at the same moment")
    responses = send_together(client, [order_body(ref, BURST_ORDERS[ref]) for ref in refs])
    codes: dict[str, list[int]] = {ref: [] for ref in BURST_ORDERS}
    for ref, response in zip(refs, responses, strict=True):
        codes[ref].append(response.status_code)
        if response.status_code == 201:
            meaning = f"new order, total {response.json()['total_cents']} cents"
        else:
            meaning = {200: "already saved"}.get(response.status_code, "unexpected")
        output(f"   {ref}: HTTP {response.status_code} ({meaning})")

    saved = [ref for ref, ref_codes in codes.items() if 201 in ref_codes or 200 in ref_codes]
    output(f"3. Waiting for the worker to handle the {len(saved)} orders...")
    statuses = wait_until_handled(client, saved, timeout) if saved else {}
    for ref, status in statuses.items():
        output(f"   {ref}: {status}")

    stock_after = {sku: get_stock(client, sku) for sku in BURST_SKUS}
    output(
        "4. Stock after: "
        + ", ".join(
            f"{sku} {stock_after[sku]} (it was {stock_before[sku]}; the orders take {taken[sku]})"
            for sku in BURST_SKUS
        )
    )
    return report(check_burst(codes, statuses, stock_before, stock_after), output)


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
    # Whichever request is second waits for the first one's lock, or finds the saved order.
    # Either way it gets 200.
    pair = send_together(client, [order_body(order_ref)] * 2)
    responses = dict(zip(("A", "B"), pair, strict=True))
    for name, response in responses.items():
        meaning = {201: "new order", 200: "already saved"}.get(response.status_code, "unexpected")
        output(f"   request {name}: HTTP {response.status_code} ({meaning})")
    codes = [response.status_code for response in responses.values()]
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
    parser = argparse.ArgumentParser(
        description="The seed-and-burst, and demos of the two unhappy paths in SOLUTION.md."
    )
    parser.add_argument("demo", choices=["burst", "duplicates", "outage"])
    parser.add_argument("--url", default=DEFAULT_URL, help=f"the app (default {DEFAULT_URL})")
    args = parser.parse_args(argv)

    def output(line: str) -> None:
        print(line, flush=True)

    with httpx.Client(base_url=args.url, timeout=10) as client:
        try:
            if args.demo == "burst":
                ok = demo_burst(client, output=output)
            elif args.demo == "duplicates":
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
