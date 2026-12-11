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
        "selective: run with the production defaults for selective "
        "filters and Quality Score v2 (other tests run legacy).",
    )
    config.addinivalue_line(
        "markers",
        "pending_model: run with ENTRY_MODEL=PENDING (the production "
        "default). All other tests run with IMMEDIATE so older tests keep "
        "their original fill assumptions.",
    )


@pytest.fixture(autouse=True)
def selective_mode(request, monkeypatch):
    """
    Older tests were written for the original gates and score. They run
    with SELECTIVE_FILTERS off and SCORE_MODEL=legacy so they keep
    guarding that behaviour. Tests marked `selective` run the production
    defaults (v2 score, selective gates, duplicate rules).
    """
    import config

    selective = request.node.get_closest_marker("selective") is not None
    monkeypatch.setattr(config, "SELECTIVE_FILTERS", selective)
    monkeypatch.setattr(
        config, "SCORE_MODEL", "v2" if selective else "legacy"
    )


@pytest.fixture(autouse=True)
def entry_model(request, monkeypatch):
    import config

    pending = request.node.get_closest_marker("pending_model") is not None
    monkeypatch.setattr(
        config, "ENTRY_MODEL", "PENDING" if pending else "IMMEDIATE"
    )
