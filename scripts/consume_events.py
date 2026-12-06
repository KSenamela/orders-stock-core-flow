"""A consumer of the order events feed, standing in for another system.

It reads GET /order-events, prints each new event, and saves the last event id it has handled
in a file. After a restart it carries on from that id. It only talks to the app over HTTP.

    uv run python scripts/consume_events.py            (or: make consume)
    uv run python scripts/consume_events.py --once     read until caught up, then stop

It saves its position after printing each event. If it stops between the two, it prints that
event again after the restart: an event can arrive twice (at-least-once delivery), so a real
consumer must make handling an event twice safe.
"""

import argparse
import json
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

DEFAULT_URL = "http://127.0.0.1:8000"
DEFAULT_STATE_FILE = Path(".consumer-state.json")


class StateFileError(Exception):
    """The state file exists but doesn't hold a valid position."""


def load_position(state_file: Path) -> int:
    """The last event id handled, or 0 when there is no state file yet."""
    if not state_file.exists():
        return 0
    try:
        position = int(json.loads(state_file.read_text(encoding="utf-8"))["last_event_id"])
    except (ValueError, KeyError, TypeError) as exc:
        raise StateFileError(
            f"The state file {state_file} doesn't hold a valid position ({exc!r})."
            " Fix it, or delete it to read the feed from the start."
        ) from exc
    if position < 0:
        raise StateFileError(f"The state file {state_file} holds a negative position, {position}.")
    return position


def save_position(state_file: Path, event_id: int) -> None:
    """Save the position in a new file, then rename it over the old one.

    The rename replaces the file in one step, and the fsync makes sure the new file is on disk
    first, so even a power cut never leaves a half-written state file.
    """
    tmp = state_file.with_name(state_file.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        f.write(json.dumps({"last_event_id": event_id}) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, state_file)


def describe(event: dict[str, Any]) -> str:
    items = ",".join(f"{item['sku']}x{item['qty']}" for item in event["items"])
    return (
        f"event_id={event['event_id']} order_ref={event['order_ref']} items={items}"
        f" created_at={event['created_at']}"
    )


def consume(
    client: httpx.Client,
    state_file: Path,
    *,
    limit: int = 100,
    interval: float = 2.0,
    once: bool = False,
    output: Callable[[str], None] = print,
) -> int:
    """Read and print new events until stopped, or until caught up with `once`.

    Returns the number of events printed.
    """
    after = load_position(state_file)
    output(f"consumer_started after={after}")
    printed = 0
    while True:
        try:
            response = client.get("/order-events", params={"after": after, "limit": limit})
            response.raise_for_status()
            events = response.json()["events"]
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code < 500:
                # A 4xx, for example a wrong --url (404). The same request will never work,
                # so stop instead of trying again forever.
                output(f"consumer_error status={exc.response.status_code} stopping=true")
                raise
            # A 5xx: a problem in the app that may pass. Keep the position and try again.
            output(f"consumer_error status={exc.response.status_code}")
            if once:
                raise
            time.sleep(interval)
            continue
        except httpx.TransportError as exc:
            # For example, the app isn't running. Keep the position and try again later.
            output(f"consumer_error error={exc!r}")
            if once:
                raise
            time.sleep(interval)
            continue
        for event in events:
            output(describe(event))
            after = event["event_id"]
            save_position(state_file, after)
            printed += 1
        if len(events) < limit:
            # Caught up: fewer events than asked for means there are no more right now.
            if once:
                output(f"consumer_caught_up after={after}")
                return printed
            time.sleep(interval)


def events_limit(value: str) -> int:
    """An argparse type: a whole number from 1 to 500, the range the feed accepts."""
    limit = int(value)
    if not 1 <= limit <= 500:
        raise argparse.ArgumentTypeError("must be from 1 to 500")
    return limit


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Print the order events feed as it grows.")
    parser.add_argument("--url", default=DEFAULT_URL, help=f"the app (default {DEFAULT_URL})")
    parser.add_argument("--state-file", type=Path, default=DEFAULT_STATE_FILE)
    parser.add_argument(
        "--limit", type=events_limit, default=100, help="events per request (1 to 500)"
    )
    parser.add_argument("--interval", type=float, default=2.0, help="seconds between polls")
    parser.add_argument("--once", action="store_true", help="stop when caught up")
    args = parser.parse_args(argv)

    with httpx.Client(base_url=args.url, timeout=10) as client:
        try:
            consume(
                client,
                args.state_file,
                limit=args.limit,
                interval=args.interval,
                once=args.once,
                output=lambda line: print(line, flush=True),
            )
        except KeyboardInterrupt:
            print(f"consumer_stopped after={load_position(args.state_file)}", flush=True)
        except StateFileError as exc:
            print(f"consumer_error {exc}", file=sys.stderr, flush=True)
            sys.exit(1)
        except httpx.HTTPError:
            sys.exit(1)


if __name__ == "__main__":
    main()
