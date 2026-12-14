"""Check the stream gate without enabling Locust's process-wide gevent patches."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


@pytest.fixture
def scenario(monkeypatch):
    monkeypatch.setenv("LOCUST_SKIP_MONKEY_PATCH", "1")
    from loadtests import locustfile

    return locustfile


@pytest.mark.parametrize(
    ("status", "mime", "payload", "success"),
    [
        (200, "text/event-stream; charset=utf-8", b"retry: 3000\n\n", True),
        (403, "text/event-stream", b": error\n\n", False),
        (200, "text/html", b"<html>", False),
        (200, "text/event-stream", b"", False),
        (200, "text/event-stream", b"retry: 3000\n", False),
    ],
)
def test_stream_metrics(scenario, monkeypatch, status, mime, payload, success):
    user = MagicMock()
    response = user.client.get.return_value.__enter__.return_value
    response.status_code = status
    response.headers = {"Content-Type": mime}
    response.iter_lines.return_value = iter(payload.splitlines())
    fire = MagicMock()
    monkeypatch.setattr(scenario.events.request, "fire", fire)
    scenario.LiveStream.stream(user)
    assert (fire.call_args.kwargs["exception"] is None) is success
    assert response.failure.called is not success
    response.close.assert_called_once()


@pytest.mark.parametrize("method", ["GET", "SSE"])
@pytest.mark.parametrize(("ms", "exit_code"), [(299, None), (300, 1), (310, 1)])
def test_stream_gate(scenario, method, ms, exit_code):
    entry = SimpleNamespace(
        method=method,
        name="stream: first event",
        num_requests=10,
        get_response_time_percentile=lambda _: ms,
    )
    stats = SimpleNamespace(entries={"test": entry}, total=SimpleNamespace(fail_ratio=0))
    environment = SimpleNamespace(stats=stats, process_exit_code=None)
    scenario._check_targets(environment)
    assert environment.process_exit_code == exit_code
