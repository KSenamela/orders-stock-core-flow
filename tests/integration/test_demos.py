"""The seed-and-burst and the demos in scripts/demo.py, run against the test app.

Every test starts with no orders and the two test products from conftest.py: BAN-001 at 199
cents with 50 in stock, and APL-003 at 349 cents with 30 in stock.
"""

import importlib.util
from pathlib import Path
from types import ModuleType

import httpx
import pytest
from fastapi.testclient import TestClient

from orders_stock.database import Connection

pytestmark = pytest.mark.integration

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "demo.py"


def load_demo() -> ModuleType:
    """Load scripts/demo.py, which is a script and not part of the package."""
    spec = importlib.util.spec_from_file_location("demo", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


demo = load_demo()


def stock(conn: Connection, sku: str = "BAN-001") -> int:
    row = conn.execute("SELECT stock FROM products WHERE sku = %s", (sku,)).fetchone()
    assert row is not None
    return row["stock"]


def order_count(conn: Connection) -> int:
    row = conn.execute("SELECT count(*) AS n FROM orders").fetchone()
    assert row is not None
    return row["n"]


def worker_paused(client: TestClient) -> bool:
    return client.app.state.worker.paused  # type: ignore[attr-defined]


# The seed-and-burst


def test_the_burst_sends_seven_requests_for_four_orders() -> None:
    refs = demo.burst_requests()

    assert len(refs) == 7
    assert {ref: refs.count(ref) for ref in refs} == demo.BURST_COPIES
    # The copies are spread out, not sent one after the other.
    assert refs[:4] == ["burst-1", "burst-2", "burst-3", "burst-4"]


def test_the_burst_saves_and_counts_each_order_once(
    worker_client: TestClient, conn: Connection
) -> None:
    lines: list[str] = []

    ok = demo.demo_burst(worker_client, output=lines.append)

    assert ok, lines
    assert lines[-1] == "RESULT: ok"
    assert "   burst-1: HTTP 201 (new order, total 747 cents)" in lines
    assert lines.count("   burst-1: HTTP 200 (already saved)") == 2
    assert lines.count("   burst-3: HTTP 200 (already saved)") == 1
    assert "3. Waiting for the worker to handle the 4 orders..." in lines
    assert order_count(conn) == 4
    outbox = conn.execute("SELECT count(*) AS n FROM outbox").fetchone()
    assert outbox is not None and outbox["n"] == 4
    assert stock(conn, "BAN-001") == 50 - 6
    assert stock(conn, "APL-003") == 30 - 4


def test_the_burst_stops_when_an_order_is_already_saved(
    worker_client: TestClient, conn: Connection
) -> None:
    worker_client.post("/orders", json=demo.order_body("burst-2", demo.BURST_ORDERS["burst-2"]))

    with pytest.raises(demo.DemoError, match="Run make seed-burst"):
        demo.demo_burst(worker_client, output=lambda line: None)

    assert order_count(conn) == 1


def test_the_burst_checks_the_stock_first(worker_client: TestClient, conn: Connection) -> None:
    conn.execute("UPDATE products SET stock = 3 WHERE sku = 'APL-003'")

    with pytest.raises(demo.DemoError, match="APL-003 has 3 left, and the burst needs 4"):
        demo.demo_burst(worker_client, output=lambda line: None)

    assert order_count(conn) == 0


# The duplicate submissions demo


def test_the_duplicates_demo_saves_the_order_once(
    worker_client: TestClient, conn: Connection
) -> None:
    lines: list[str] = []

    assert demo.demo_duplicates(worker_client, order_ref="dup-1", output=lines.append)

    assert lines[-1] == "RESULT: ok"
    assert sorted(line.split()[3] for line in lines if "request" in line) == ["200", "201"]
    assert "4. BAN-001 stock after: 48 (it was 50; one order takes 2)" in lines
    assert "5. Events in the feed for dup-1: 1" in lines
    assert order_count(conn) == 1
    assert stock(conn) == 48


def test_the_duplicates_demo_stops_when_the_worker_doesnt_handle_the_order(
    client: TestClient,
) -> None:
    # The client fixture runs without the worker, so the order stays accepted.
    with pytest.raises(demo.DemoError, match="It may be paused"):
        demo.demo_duplicates(client, order_ref="dup-1", timeout=0.3, output=lambda line: None)


def test_the_duplicates_demo_checks_the_stock_first(
    worker_client: TestClient, conn: Connection
) -> None:
    conn.execute("UPDATE products SET stock = 1 WHERE sku = 'BAN-001'")

    with pytest.raises(demo.DemoError, match="Run make seed"):
        demo.demo_duplicates(worker_client, order_ref="dup-1", output=lambda line: None)

    assert order_count(conn) == 0


# The inventory outage demo


def test_the_outage_demo_shows_the_stock_waiting_then_catching_up(
    worker_client: TestClient, conn: Connection
) -> None:
    lines: list[str] = []

    ok = demo.demo_outage(worker_client, prefix="out", wait_seconds=0.3, output=lines.append)

    assert ok, lines
    assert lines[-1] == "RESULT: ok"
    assert "   out-1: HTTP 201 accepted" in lines
    assert "   BAN-001 stock: 50 (before: 50)" in lines
    assert "   statuses: accepted, accepted, accepted" in lines
    assert "   events in the feed for these orders: 3" in lines
    assert "6. BAN-001 stock after: 44 (it was 50; 3 orders take 6)" in lines
    assert stock(conn) == 44
    assert not worker_paused(worker_client)


def test_the_outage_demo_stops_when_the_worker_is_off(client: TestClient, conn: Connection) -> None:
    with pytest.raises(demo.DemoError, match="WORKER_ENABLED=true"):
        demo.demo_outage(client, prefix="out", wait_seconds=0, output=lambda line: None)

    assert order_count(conn) == 0


def test_the_outage_demo_checks_the_stock_before_pausing(
    worker_client: TestClient, conn: Connection
) -> None:
    conn.execute("UPDATE products SET stock = 5 WHERE sku = 'BAN-001'")

    with pytest.raises(demo.DemoError, match="Run make seed"):
        demo.demo_outage(worker_client, prefix="out", wait_seconds=0, output=lambda line: None)

    assert order_count(conn) == 0
    assert not worker_paused(worker_client)


def test_the_outage_demo_resumes_the_worker_when_a_step_fails(
    worker_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Boom(Exception):
        pass

    def fail(seconds: float) -> None:
        raise Boom

    # The demo waits during the outage, so failing there leaves the worker paused, unless the
    # demo resumes it. Only the demo's sleep is replaced, not time.sleep everywhere.
    monkeypatch.setattr(demo, "sleep", fail)
    lines: list[str] = []

    with pytest.raises(Boom):
        demo.demo_outage(worker_client, prefix="out", output=lines.append)

    assert not worker_paused(worker_client)
    assert lines[-1] == "   (resumed the worker, so the app isn't left paused)"


def test_the_outage_demo_resumes_the_worker_when_the_pause_answer_times_out(
    worker_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_set_worker = demo.set_worker

    def pause_then_time_out(client: TestClient, action: str) -> None:
        # The app pauses the worker, but its answer comes too late for the demo, as when the
        # worker is in the middle of a row that is stuck on a lock.
        real_set_worker(client, action)
        if action == "pause":
            raise httpx.ReadTimeout("the pause answer came too late")

    monkeypatch.setattr(demo, "set_worker", pause_then_time_out)
    lines: list[str] = []

    with pytest.raises(httpx.ReadTimeout):
        demo.demo_outage(worker_client, prefix="out", output=lines.append)

    assert not worker_paused(worker_client)
    assert lines[-1] == "   (resumed the worker, so the app isn't left paused)"


# The checks that decide between RESULT: ok and RESULT: unexpected


def test_the_duplicates_check_passes_the_expected_result() -> None:
    assert demo.check_duplicates([201, 200], 50, 48, "confirmed", 1) == []


@pytest.mark.parametrize(
    ("codes", "stock_after", "status", "events", "found"),
    [
        pytest.param([201, 201], 48, "confirmed", 1, "one 201 and one 200", id="saved twice"),
        pytest.param([201, 200], 46, "confirmed", 1, "from 50 to 48", id="stock reduced twice"),
        pytest.param([201, 200], 48, "refused", 1, "confirmed", id="not confirmed"),
        pytest.param([201, 200], 48, "confirmed", 2, "1 event", id="two events"),
    ],
)
def test_the_duplicates_check_finds_a_wrong_result(
    codes: list[int], stock_after: int, status: str, events: int, found: str
) -> None:
    # Each case breaks one rule, so the check finds exactly one problem.
    [problem] = demo.check_duplicates(codes, 50, stock_after, status, events)

    assert found in problem


BURST_CODES = {
    "burst-1": [201, 200, 200],
    "burst-2": [201],
    "burst-3": [200, 201],
    "burst-4": [201],
}
BURST_CONFIRMED = dict.fromkeys(BURST_CODES, "confirmed")
STOCK_BEFORE = {"BAN-001": 50, "APL-003": 30}


def test_the_burst_check_passes_the_expected_result() -> None:
    after = {"BAN-001": 44, "APL-003": 26}

    assert demo.check_burst(BURST_CODES, BURST_CONFIRMED, STOCK_BEFORE, after) == []


@pytest.mark.parametrize(
    ("codes", "statuses", "after", "found"),
    [
        pytest.param(
            {**BURST_CODES, "burst-1": [201, 201, 200]},
            BURST_CONFIRMED,
            {"BAN-001": 44, "APL-003": 26},
            "expected burst-1 to get [201, 200, 200], got [201, 201, 200]",
            id="saved twice",
        ),
        pytest.param(
            BURST_CODES,
            {**BURST_CONFIRMED, "burst-4": "refused"},
            {"BAN-001": 44, "APL-003": 26},
            "expected burst-4 to be confirmed, it is refused",
            id="not confirmed",
        ),
        pytest.param(
            BURST_CODES,
            BURST_CONFIRMED,
            {"BAN-001": 42, "APL-003": 26},
            "expected the stock of BAN-001 to go from 50 to 44, it is 42",
            id="stock reduced twice",
        ),
    ],
)
def test_the_burst_check_finds_a_wrong_result(
    codes: dict[str, list[int]], statuses: dict[str, str], after: dict[str, int], found: str
) -> None:
    # Each case breaks one rule, so the check finds exactly one problem.
    assert demo.check_burst(codes, statuses, STOCK_BEFORE, after) == [found]


def test_the_outage_check_passes_the_expected_result() -> None:
    accepted = {"out-1": (201, "accepted"), "out-2": (201, "accepted")}
    paused = {"out-1": "accepted", "out-2": "accepted"}
    after = {"out-1": "confirmed", "out-2": "confirmed"}

    assert demo.check_outage(accepted, 50, 50, paused, 2, after, 46) == []


def test_the_outage_check_finds_a_wrong_result() -> None:
    accepted = {"out-1": (201, "accepted"), "out-2": (422, "-")}
    paused = {"out-1": "confirmed", "out-2": "accepted"}
    after = {"out-1": "confirmed", "out-2": "refused"}

    problems = demo.check_outage(accepted, 50, 48, paused, 1, after, 48)

    assert problems == [
        "expected out-2 to get 201 accepted, got 422 -",
        "expected the stock to stay at 50 during the outage, it was 48",
        "expected out-1 to stay accepted during the outage, it was confirmed",
        "expected 2 events in the feed, found 1",
        "expected out-2 to be confirmed after the catch-up, it is refused",
        "expected the stock to go from 50 to 46, it is 48",
    ]


def test_an_unexpected_result_prints_what_differed() -> None:
    lines: list[str] = []

    assert not demo.report(["expected this, got that"], lines.append)

    assert lines == ["RESULT: unexpected", "  - expected this, got that"]
