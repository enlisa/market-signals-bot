"""
SHADOW_ENABLED is OFF unless explicitly enabled.

Each case loads a FRESH copy of config.py under a different module name with
a controlled environment, so the real `config` module (and every other test)
is not affected.
"""
import importlib.util
import itertools
from pathlib import Path

import pytest

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.py"


def load_config(monkeypatch, value=None):
    if value is None:
        monkeypatch.delenv("SHADOW_ENABLED", raising=False)
    else:
        monkeypatch.setenv("SHADOW_ENABLED", value)

    name = f"config_fresh_{next(_counter)}"
    spec = importlib.util.spec_from_file_location(name, CONFIG_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_counter = itertools.count()


def test_missing_variable_means_shadow_is_disabled(monkeypatch):
    assert load_config(monkeypatch, None).SHADOW_ENABLED is False


@pytest.mark.parametrize("value", ["true", "TRUE", "True", "1", "yes",
                                   "on", " true "])
def test_explicit_true_enables_shadow(monkeypatch, value):
    assert load_config(monkeypatch, value).SHADOW_ENABLED is True


@pytest.mark.parametrize("value", ["false", "FALSE", "0", "no", "off"])
def test_explicit_false_disables_shadow(monkeypatch, value):
    assert load_config(monkeypatch, value).SHADOW_ENABLED is False


@pytest.mark.parametrize("value", ["", "   ", "maybe", "2", "enabled"])
def test_empty_or_unrecognised_values_leave_shadow_disabled(
        monkeypatch, value):
    assert load_config(monkeypatch, value).SHADOW_ENABLED is False


def test_a_disabled_hook_writes_nothing(monkeypatch, tmp_db):
    """With the default (off) the engine hook must not touch the database."""
    import config
    import db
    import shadow_ledger

    monkeypatch.setattr(config, "SHADOW_ENABLED", False)
    assert shadow_ledger.observe_candidate(
        market="CRYPTO", symbol="BTCUSDT", direction="LONG", price=100.0,
        atr=1.0, quality={"score": 90, "score_breakdown": {}},
        frames={}, candle_time="2026-12-12T08:00:00+00:00") is False
    assert not tmp_db.exists()


def test_strategy_constants_are_unchanged_by_the_default(monkeypatch):
    cfg = load_config(monkeypatch, None)
    assert cfg.MIN_SCORE == 80
    assert cfg.ATR_MULTIPLIER == 1.5
    assert (cfg.TP1_R, cfg.TP2_R, cfg.TP3_R) == (2.0, 3.0, 4.0)
    assert cfg.EMA_PERIODS == [20, 50, 200]
    assert cfg.RSI_PERIOD == cfg.ATR_PERIOD == 14


def test_docs_state_the_default_and_the_test_service_setting():
    root = CONFIG_PATH.parent
    foundation = (root / "docs" / "SHADOW_FOUNDATION.md").read_text()
    service = (root / "docs" / "RAILWAY_TEST_SERVICE.md").read_text()
    assert "OFF by default" in foundation
    assert "`SHADOW_ENABLED` | `true`" in service
    assert "production" in service.lower()
