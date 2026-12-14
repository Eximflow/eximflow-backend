"""Locust scenarios for the main read endpoints and the live event stream (M12, BUILD_PROMPT §2).

    uv run python -m loadtests.generate --scale 0.02           # data first
    uv run locust -f loadtests/locustfile.py --host http://localhost:8010 \\
        --headless -u 40 -r 10 -t 3m --csv loadtests/results/run

Each simulated person signs in to one generated tenant (fake auth, development only) and browses
like the web app: shipment list and board, a shipment file, inbox, parties, products, orders,
approvals, activity. A separate user class holds the SSE stream open and measures time to the
first complete SSE frame (normally the retry directive). Targets: reads p95 < 300 ms (§2); stream connect p95 < 300 ms.
"""

from __future__ import annotations

import json
import random
import time
from pathlib import Path
from typing import Any

from locust import HttpUser, between, events, task

TENANTS_FILE = Path(__file__).with_name(".tenants.json")
P = "/api/v1"


def _tenants() -> list[dict[str, str]]:
    if not TENANTS_FILE.exists():
        raise SystemExit("run `python -m loadtests.generate` first")
    data: list[dict[str, str]] = json.loads(TENANTS_FILE.read_text())
    return data


class Browsing(HttpUser):
    """A person working in the web app."""

    weight = 9
    wait_time = between(0.5, 2.0)

    def on_start(self) -> None:
        tenant = random.choice(_tenants())
        self.client.headers.update({"Authorization": f"Bearer {tenant['token']}"})
        self.shipments: list[str] = []
        r = self.client.get(f"{P}/shipments?limit=50", name="shipments: list")
        if r.ok:
            self.shipments = [s["id"] for s in r.json().get("items", [])]

    @task(6)
    def shipment_list(self) -> None:
        self.client.get(f"{P}/shipments?limit=50", name="shipments: list")

    @task(3)
    def shipment_board(self) -> None:
        self.client.get(f"{P}/shipments?group_by=phase&limit=100", name="shipments: board")

    @task(3)
    def shipment_file(self) -> None:
        if self.shipments:
            sid = random.choice(self.shipments)
            self.client.get(f"{P}/shipments/{sid}", name="shipments: detail")

    @task(5)
    def inbox(self) -> None:
        self.client.get(f"{P}/inbox/threads?limit=50", name="inbox: threads")

    @task(2)
    def inbox_needs_linking(self) -> None:
        self.client.get(
            f"{P}/inbox/threads?filter=needs_linking&limit=50", name="inbox: needs linking"
        )

    @task(2)
    def parties(self) -> None:
        self.client.get(f"{P}/parties?limit=50", name="parties: list")

    @task(1)
    def products(self) -> None:
        self.client.get(f"{P}/products?limit=50", name="products: list")

    @task(1)
    def orders(self) -> None:
        self.client.get(f"{P}/orders/sales-orders?limit=50", name="orders: sales orders")

    @task(2)
    def approvals(self) -> None:
        self.client.get(f"{P}/approvals?limit=50", name="approvals: list")

    @task(1)
    def activity(self) -> None:
        self.client.get(f"{P}/activity?limit=50", name="activity: feed")

    @task(1)
    def me(self) -> None:
        self.client.get(f"{P}/me", name="me")


class LiveStream(HttpUser):
    """An open browser tab: connects to /stream, waits for the first event, reconnects."""

    weight = 1
    wait_time = between(5, 15)

    def on_start(self) -> None:
        tenant = random.choice(_tenants())
        self.client.headers.update({"Authorization": f"Bearer {tenant['token']}"})

    @task
    def stream(self) -> None:
        started = time.perf_counter()
        exc: Exception | None = None
        length = 0
        try:
            with self.client.get(
                f"{P}/stream",
                stream=True,
                name="stream: connect",
                catch_response=True,
                timeout=30,
            ) as r:
                try:
                    r.raise_for_status()
                    mime = r.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                    if r.status_code != 200 or mime != "text/event-stream":
                        raise ValueError("Expected an HTTP 200 event stream")
                    for line in r.iter_lines(chunk_size=None):
                        if not line and length:
                            break
                        length += len(line)
                    else:
                        raise ValueError("Stream ended before a complete frame")
                except Exception as error:  # noqa: BLE001 - report both metrics
                    exc = error
                    r.failure(error)
                finally:
                    r.close()
        except Exception as e:  # noqa: BLE001 - reported to Locust as a failure
            exc = e
        events.request.fire(
            request_type="SSE",
            name="stream: time to first frame",
            response_time=(time.perf_counter() - started) * 1000,
            response_length=length,
            exception=exc,
            context={},
        )


@events.quitting.add_listener
def _check_targets(environment: Any, **_: Any) -> None:
    """Fail the run (exit code 1) when a read or stream misses the p95 target."""
    stats = environment.stats
    for entry in stats.entries.values():
        if entry.method in {"GET", "SSE"} and entry.num_requests:
            p95 = entry.get_response_time_percentile(0.95)
            if p95 >= 300:
                environment.process_exit_code = 1
    if stats.total.fail_ratio > 0.01:
        environment.process_exit_code = 1
