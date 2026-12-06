"""The order events feed, GET /order-events, and the consumer script that reads it.

Every test starts with no orders, so the event ids start at 1. The app here runs without the
worker, as during an inventory outage, unless a test runs process_next itself.
"""

import importlib.util
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from orders_stock.database import Connection, connect
from orders_stock.inventory import process_next
from orders_stock.orders import OrderLine, create_order

pytestmark = pytest.mark.integration

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "consume_events.py"


def load_consumer() -> ModuleType:
    """Load scripts/consume_events.py, which is a script and not part of the package."""
    spec = importlib.util.spec_from_file_location("consume_events", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


consumer = load_consumer()


def post(client: TestClient, order_ref: str, *items: tuple[str, int]) -> None:
    order = {
        "order_ref": order_ref,
        "customer_id": "cust-42",
        "items": [{"sku": sku, "qty": qty} for sku, qty in items or [("BAN-001", 2)]],
    }
    assert client.post("/orders", json=order).status_code == 201


def events(client: TestClient, **params: Any) -> list[dict]:
    response = client.get("/order-events", params=params)
    assert response.status_code == 200
    return response.json()["events"]


def refs(found: list[dict]) -> list[str]:
    return [event["order_ref"] for event in found]


# GET /order-events


def test_the_feed_is_empty_with_no_orders(client: TestClient) -> None:
    assert client.get("/order-events").json() == {"events": []}


def test_an_event_has_the_order_ref_and_the_merged_items(client: TestClient) -> None:
    post(client, "web-100045", ("BAN-001", 2), ("APL-003", 1), ("BAN-001", 1))

    [event] = events(client)

    assert event.pop("created_at").endswith("Z")
    assert event == {
        "event_id": 1,
        "order_ref": "web-100045",
        "items": [{"sku": "BAN-001", "qty": 3}, {"sku": "APL-003", "qty": 1}],
    }


def test_events_are_sorted_by_event_id(client: TestClient) -> None:
    for ref in ["web-1", "web-2", "web-3"]:
        post(client, ref)

    found = events(client)

    assert [event["event_id"] for event in found] == [1, 2, 3]
    assert refs(found) == ["web-1", "web-2", "web-3"]


def test_after_returns_only_the_later_events(client: TestClient) -> None:
    for ref in ["web-1", "web-2", "web-3"]:
        post(client, ref)

    assert refs(events(client, after=1)) == ["web-2", "web-3"]
    assert events(client, after=3) == []


def test_limit_returns_the_first_events(client: TestClient) -> None:
    for ref in ["web-1", "web-2", "web-3"]:
        post(client, ref)

    assert refs(events(client, limit=2)) == ["web-1", "web-2"]
    assert refs(events(client, after=2, limit=2)) == ["web-3"]


def test_the_limit_is_100_unless_asked_and_500_at_most(
    client: TestClient, conn: Connection
) -> None:
    # 501 outbox rows, written straight to the table: through the API this would be slow.
    conn.execute(
        "INSERT INTO orders (order_ref, customer_id, total_cents)"
        " SELECT 'bulk-' || n, 'cust-42', 199 FROM generate_series(1, 501) AS n"
    )
    conn.execute(
        "INSERT INTO outbox (order_id, payload)"
        " SELECT id, jsonb_build_object('order_ref', order_ref,"
        " 'items', jsonb_build_array(jsonb_build_object('sku', 'BAN-001', 'qty', 1)))"
        " FROM orders ORDER BY id"
    )

    assert len(events(client)) == 100
    assert len(events(client, limit=500)) == 500
    assert client.get("/order-events", params={"limit": 501}).status_code == 422


@pytest.mark.parametrize(
    "params",
    [
        pytest.param({"after": -1}, id="after negative"),
        pytest.param({"after": "abc"}, id="after not a number"),
        pytest.param({"after": 1.5}, id="after not whole"),
        pytest.param({"after": 2**63}, id="after above the largest id"),
        pytest.param({"limit": 0}, id="limit 0"),
        pytest.param({"limit": 501}, id="limit 501"),
        pytest.param({"limit": "abc"}, id="limit not a number"),
    ],
)
def test_bad_after_or_limit_gets_422(client: TestClient, params: dict[str, Any]) -> None:
    assert client.get("/order-events", params=params).status_code == 422


def test_an_event_doesnt_change_when_the_worker_handles_the_order(
    client: TestClient, conn: Connection
) -> None:
    post(client, "web-1", ("BAN-001", 2))
    post(client, "web-2", ("BAN-001", 60))
    before = events(client)

    assert process_next(conn) == ("web-1", "confirmed")
    assert process_next(conn) == ("web-2", "refused")

    # A refused order was still accepted, so its event stays in the feed, unchanged.
    assert events(client) == before
    assert "status" not in before[0]


def test_the_feed_works_while_the_worker_is_paused(worker_client: TestClient) -> None:
    worker_client.post("/admin/worker/pause")
    post(worker_client, "web-100045")

    assert refs(events(worker_client)) == ["web-100045"]
    assert worker_client.get("/orders/web-100045").json()["status"] == "accepted"


def test_the_feed_can_skip_an_event_whose_order_commits_late(
    client: TestClient, database_url: str
) -> None:
    # The known limitation in SOLUTION.md, "In a rare case, the feed can skip an event". The
    # event id is handed out at the INSERT, but the row only shows once its transaction commits.
    with connect(database_url) as late, late.transaction():
        create_order(late, "late-1", "cust-42", [OrderLine("BAN-001", 1)])  # event id 1
        post(client, "web-2")  # event id 2, committed first
        seen = events(client)
        assert refs(seen) == ["web-2"]
        position = seen[-1]["event_id"]  # where a consumer would carry on from
    # late-1 has committed now, with an event id below the consumer's position.
    assert events(client, after=position) == []
    assert refs(events(client)) == ["late-1", "web-2"]


# The consumer script


def run_consumer(client: TestClient, state_file: Path, **options: Any) -> list[str]:
    """Run the consumer until it has caught up, and return the lines it printed."""
    lines: list[str] = []
    consumer.consume(client, state_file, once=True, output=lines.append, **options)
    return lines


def test_the_consumer_prints_each_event_and_saves_its_position(
    client: TestClient, tmp_path: Path
) -> None:
    state_file = tmp_path / "state.json"
    post(client, "web-100045", ("BAN-001", 2), ("APL-003", 1))
    post(client, "web-100046")

    lines = run_consumer(client, state_file)

    assert lines[0] == "consumer_started after=0"
    assert lines[1].startswith("event_id=1 order_ref=web-100045 items=BAN-001x2,APL-003x1 ")
    assert lines[2].startswith("event_id=2 order_ref=web-100046 items=BAN-001x2 ")
    assert lines[3] == "consumer_caught_up after=2"
    assert json.loads(state_file.read_text()) == {"last_event_id": 2}


def test_after_a_restart_the_consumer_carries_on_where_it_stopped(
    client: TestClient, tmp_path: Path
) -> None:
    state_file = tmp_path / "state.json"
    post(client, "web-1")
    run_consumer(client, state_file)

    post(client, "web-2")
    post(client, "web-3")
    lines = run_consumer(client, state_file)

    assert lines[0] == "consumer_started after=1"
    assert [line.split()[1] for line in lines[1:-1]] == ["order_ref=web-2", "order_ref=web-3"]
    assert lines[-1] == "consumer_caught_up after=3"


def test_the_consumer_reads_page_by_page_without_skipping(
    client: TestClient, tmp_path: Path
) -> None:
    for n in range(1, 6):
        post(client, f"web-{n}")

    lines = run_consumer(client, tmp_path / "state.json", limit=2)

    printed = [line.split()[0] for line in lines if line.startswith("event_id=")]
    assert printed == [f"event_id={n}" for n in range(1, 6)]


def test_the_consumer_keeps_its_position_when_the_app_cant_be_reached(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    consumer.save_position(state_file, 7)
    lines: list[str] = []

    # Port 9 is the "discard" port: nothing listens on it on a normal machine.
    with httpx.Client(base_url="http://127.0.0.1:9") as unreachable, pytest.raises(httpx.HTTPError):
        consumer.consume(unreachable, state_file, once=True, output=lines.append)

    assert lines[1].startswith("consumer_error ")
    assert json.loads(state_file.read_text()) == {"last_event_id": 7}


def test_the_consumer_refuses_a_limit_the_feed_would_refuse(tmp_path: Path) -> None:
    # An unreachable --url and a state file in tmp_path, so even if the check failed, this
    # couldn't reach a running app or write a state file in the repo folder.
    argv = ["--limit", "501", "--once", "--url", "http://127.0.0.1:9"]
    argv += ["--state-file", str(tmp_path / "state.json")]

    with pytest.raises(SystemExit) as exit_info:
        consumer.main(argv)

    # 2 is argparse's code for a bad argument. An HTTP error would give 1.
    assert exit_info.value.code == 2


def test_the_consumer_stops_on_a_4xx_instead_of_trying_forever(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_retry(seconds: float) -> None:
        raise AssertionError("the consumer waited to try again")

    # A retry would sleep first, so this turns a retry into a test failure, not a hang.
    monkeypatch.setattr(consumer.time, "sleep", no_retry)
    lines: list[str] = []
    wrong_url = TestClient(client.app, base_url="http://testserver/wrong-prefix")

    with pytest.raises(httpx.HTTPStatusError):
        consumer.consume(wrong_url, tmp_path / "state.json", output=lines.append)

    assert lines[-1] == "consumer_error status=404 stopping=true"


@pytest.mark.parametrize(
    "content",
    ["", "not json", '{"other": 1}', '{"last_event_id": "x"}', '{"last_event_id": -1}', "[]"],
)
def test_a_bad_state_file_gives_a_clear_error(tmp_path: Path, content: str) -> None:
    state_file = tmp_path / "state.json"
    state_file.write_text(content)

    with pytest.raises(consumer.StateFileError):
        consumer.load_position(state_file)
