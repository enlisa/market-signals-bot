import importlib.util
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
STUBS = Path(__file__).resolve().parent / "stubs"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Use the real python-telegram-bot when installed; otherwise the stub.
USING_TELEGRAM_STUB = importlib.util.find_spec("telegram") is None

if USING_TELEGRAM_STUB:
    sys.path.insert(0, str(STUBS))


@pytest.fixture
def tmp_db(tmp_path, monkeypatch):
    """A temporary database path. The production DB is never touched."""
    import db

    path = tmp_path / "data" / "signals.db"
    monkeypatch.setenv("DATABASE_PATH", str(path))
    db.reset_ready_cache()

    yield path

    db.reset_ready_cache()


@pytest.fixture(autouse=True)
def no_real_sleep(monkeypatch):
    import http_client

    monkeypatch.setattr(http_client, "_sleep", lambda s: None)
    monkeypatch.setattr(http_client, "_random", lambda: 0.0)


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "shadow: run with the shadow ledger enabled (writes to a temp DB).",
    )
    config.addinivalue_line(
        "markers",
        "pending_model: run with ENTRY_MODEL=PENDING (the production "
        "default). All other tests run with IMMEDIATE so older tests keep "
        "their original fill assumptions.",
    )


@pytest.fixture(autouse=True)
def entry_model(request, monkeypatch):
    import config

    pending = request.node.get_closest_marker("pending_model") is not None
    monkeypatch.setattr(
        config, "ENTRY_MODEL", "PENDING" if pending else "IMMEDIATE"
    )


@pytest.fixture(autouse=True)
def shadow_mode(request, monkeypatch):
    """The shadow ledger writes to the database, so it is off for every
    test except those marked `shadow`."""
    import config

    enabled = request.node.get_closest_marker("shadow") is not None
    monkeypatch.setattr(config, "SHADOW_ENABLED", enabled)


@pytest.fixture(autouse=True)
def pinned_candle_clock():
    """
    One fixed 'now' per test for synthetic candles (see helpers.make_1m).
    Set directly on os.environ (not through monkeypatch) so a test that calls
    monkeypatch.undo() mid-way keeps the same clock.
    """
    import pandas as pd
    previous = os.environ.get("TEST_PINNED_NOW")
    os.environ["TEST_PINNED_NOW"] = pd.Timestamp.now(tz="UTC").isoformat()
    yield
    if previous is None:
        os.environ.pop("TEST_PINNED_NOW", None)
    else:
        os.environ["TEST_PINNED_NOW"] = previous
