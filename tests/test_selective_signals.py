"""Selective filters, duplicate rules and Quality Score v2."""
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

import config
import db
import forex_signal_engine as fe
import signal_engine as se
import signal_filters as sf
import signal_tracker as st
from helpers import sample_signal

pytestmark = pytest.mark.selective


# ------------------------------------------------------------------
# synthetic indicator frames for the scorers
# ------------------------------------------------------------------

def tf(n=80, close=100.0, ema20=99.9, ema50=99.0, atr=0.5, rsi=58.0,
       rsi_back=54.0, volume_ratio=2.1, trend="BULLISH"):
    # rsi14.iloc[-4] is rsi_back, the last value is rsi
    rsi_col = [rsi_back] * (n - 3) + [(rsi + rsi_back) / 2, rsi, rsi]
    return pd.DataFrame({
        "close": [close] * n, "ema20": [ema20] * n, "ema50": [ema50] * n,
        "atr14": [atr] * n, "rsi14": rsi_col,
        "rsi_momentum": [0.5] * n, "volume_ratio": [volume_ratio] * n,
        "trend": [trend] * n,
    })


def crypto_score(**kw):
    m1 = tf(**{k: v for k, v in kw.items() if k != "m15"})
    m15 = kw.get("m15") if kw.get("m15") is not None else tf(
        close=100.0, ema20=100.0, ema50=98.9, atr=0.5)
    return se.calculate_signal_score_v2("LONG", m15, tf(), m1)


STRONG = dict(close=100.0, ema20=99.9, atr=0.5)


# ------------------------------------------------------------------
# Quality Score v2: structure
# ------------------------------------------------------------------

def test_strong_independent_setup_scores_full_marks():
    r = crypto_score(**STRONG)
    assert r["score_breakdown"] == {
        "trend_strength": 25, "entry_location": 25, "momentum": 15,
        "volume": 20, "volatility": 15}
    assert r["score"] == 100 and r["score_model"] == "v2"


def test_components_sum_to_total_and_never_exceed_100():
    for kw in (STRONG, dict(close=101.2, ema20=100.0, atr=0.5),
               dict(volume_ratio=0.4), dict(rsi=75, rsi_back=80)):
        r = crypto_score(**{**STRONG, **kw})
        assert r["score"] == sum(r["score_breakdown"].values()) <= 100


def test_gate_guaranteed_facts_earn_no_points():
    """A setup that only just passes the gate must score far below 80."""
    weak = crypto_score(
        close=101.4, ema20=100.0, atr=1.0,        # 1.4 ATR from EMA20
        rsi=66, rsi_back=67,                      # outside sweet zone, falling
        volume_ratio=1.0,
        m15=tf(ema20=100.0, ema50=99.6, atr=0.9))  # separation 0.44 ATR
    assert weak["score"] < config.MIN_SCORE - 25
    assert weak["score_breakdown"]["trend_strength"] == 0
    assert weak["score_breakdown"]["momentum"] == 0


def test_score_does_not_depend_on_5m_or_trend_text():
    base = se.calculate_signal_score_v2(
        "LONG", tf(ema20=100.0, ema50=98.9), tf(), tf(**STRONG))
    other_5m = se.calculate_signal_score_v2(
        "LONG", tf(ema20=100.0, ema50=98.9),
        tf(close=1, ema20=50, trend="BEARISH"), tf(**STRONG))
    other_text = se.calculate_signal_score_v2(
        "LONG", tf(ema20=100.0, ema50=98.9, trend="NEUTRAL"), tf(),
        tf(**STRONG))
    assert base["score"] == other_5m["score"] == other_text["score"]


def test_ema_slope_is_not_scored():
    """The legacy score paid separately for EMA20 slope (trend again)."""
    steep = tf(**STRONG)
    steep["ema20"] = [99.0 + i * 0.01 for i in range(len(steep))]
    steep.loc[steep.index[-1], "ema20"] = STRONG["ema20"]
    falling = tf(**STRONG)
    falling["ema20"] = [101.0 - i * 0.01 for i in range(len(falling))]
    falling.loc[falling.index[-1], "ema20"] = STRONG["ema20"]
    m15 = tf(ema20=100.0, ema50=98.9)
    assert se.calculate_signal_score_v2("LONG", m15, tf(), steep)[
        "score"] == se.calculate_signal_score_v2(
        "LONG", m15, tf(), falling)["score"]


@pytest.mark.parametrize("volume", [0.5, 1.0, 1.2, 1.5, 2.0, 3.0])
def test_more_volume_never_lowers_the_score(volume):
    lower = crypto_score(**STRONG, volume_ratio=volume)["score"]
    higher = crypto_score(**STRONG, volume_ratio=volume + 0.3)["score"]
    assert higher >= lower


@pytest.mark.parametrize("extension", [0.2, 0.6, 1.1, 1.6])
def test_chasing_never_raises_the_score(extension):
    near = crypto_score(close=100.0, ema20=100.0 - extension * 0.5,
                        atr=0.5)["score"]
    far = crypto_score(close=100.0, ema20=100.0 - (extension + 0.5) * 0.5,
                       atr=0.5)["score"]
    assert far <= near


def test_fees_are_reported_but_not_scored():
    """Costs are controlled by MAX_COST_TO_RISK, not hidden in the score."""
    wide = crypto_score(close=100.0, ema20=99.9, atr=0.5)
    tiny = crypto_score(close=100.0, ema20=99.99, atr=0.05)
    assert tiny["fee_r"] > wide["fee_r"] > 0
    assert "cost_efficiency" not in wide["score_breakdown"]
    assert wide["score"] == 100 and tiny["score"] == 100
    assert config.MAX_COST_TO_RISK is None          # still opt-in


def test_short_side_is_mirrored():
    m1 = tf(close=100.0, ema20=100.1, atr=0.5, rsi=42, rsi_back=46,
            trend="BEARISH")
    r = se.calculate_signal_score_v2(
        "SHORT", tf(ema20=100.0, ema50=101.1, trend="BEARISH"), tf(), m1)
    assert r["score_breakdown"]["momentum"] == 15


def test_dispatch_follows_score_model_and_legacy_still_works(monkeypatch):
    m1, m5, m15 = tf(**STRONG), tf(), tf(ema20=100.0, ema50=98.9)
    assert se.calculate_signal_score(
        "LONG", m15, m5, m1)["score_model"] == "v2"
    monkeypatch.setattr(config, "SCORE_MODEL", "legacy")
    legacy = se.calculate_signal_score("LONG", m15, m5, m1)
    assert legacy["score_model"] == "legacy"
    assert set(legacy["score_breakdown"]) == {
        "trend", "timeframe_confirmation", "rsi_momentum", "volume",
        "atr_quality", "entry_confirmation"}


def test_invalid_score_model_env_falls_back_to_v2(monkeypatch):
    import importlib
    monkeypatch.setenv("SCORE_MODEL", "bogus")
    reloaded = importlib.reload(config)
    try:
        assert reloaded.SCORE_MODEL == "v2"
    finally:
        monkeypatch.delenv("SCORE_MODEL")
        importlib.reload(config)


# ------------------------------------------------------------------
# Forex score v2
# ------------------------------------------------------------------

def forex_score(**kw):
    m15 = tf(ema20=1.0, ema50=0.989, atr=0.005, close=1.0)
    m1 = tf(**{**dict(close=1.0, ema20=0.9995, atr=0.001), **kw})
    return fe.calculate_forex_score_v2("LONG", m1, tf(), m15)


def test_forex_score_has_no_volume_and_sums_to_100():
    r = forex_score()
    assert set(r["score_breakdown"]) == {
        "trend_strength", "entry_location", "momentum", "volatility"}
    assert r["score"] == 100 == sum(r["score_breakdown"].values())


def test_forex_score_ignores_volume_ratio_and_penalises_chasing():
    assert forex_score(volume_ratio=0.0)["score"] == \
        forex_score(volume_ratio=9.0)["score"]
    chasing = forex_score(close=1.0, ema20=0.9975, atr=0.001)
    assert chasing["score_breakdown"]["entry_location"] == 0


def test_forex_volatility_regime_scoring():
    assert fe._forex_regime_points(1.0, 25) == 25
    assert fe._forex_regime_points(0.7, 25) == 14
    assert fe._forex_regime_points(2.0, 25) == 14
    assert fe._forex_regime_points(0.3, 25) == 0
    assert fe._forex_regime_points(3.0, 25) == 0


def test_forex_dispatch_and_legacy(monkeypatch):
    m15 = tf(ema20=1.0, ema50=0.989, atr=0.005, close=1.0)
    m1 = tf(close=1.0, ema20=0.9995, atr=0.001)
    assert fe.calculate_forex_score(
        "LONG", m1, tf(), m15)["score_model"] == "v2"
    monkeypatch.setattr(config, "SCORE_MODEL", "legacy")
    assert fe.calculate_forex_score(
        "LONG", m1, tf(), m15)["score_model"] == "legacy"


# ------------------------------------------------------------------
# selective gate
# ------------------------------------------------------------------

GATE = dict(price=100.0, ema20_1m=99.9, atr_1m=0.5, ema20_15m=100.0,
            ema50_15m=99.0, atr_15m=0.5, volume_ratio=1.3,
            market="CRYPTO")


def test_gate_accepts_a_clean_entry():
    assert sf.selective_gate(**GATE) == (True, "")


@pytest.mark.parametrize("change,reason", [
    (dict(price=101.0), "extended_entry"),
    (dict(ema20_15m=99.2), "weak_trend_separation"),
    (dict(volume_ratio=0.9), "low_volume"),
    (dict(volume_ratio=None), "low_volume"),
    (dict(atr_1m=0.0), "invalid_atr"),
    (dict(atr_15m=0.0), "invalid_atr_15m"),
])
def test_gate_rejections_are_specific(change, reason):
    assert sf.selective_gate(**{**GATE, **change}) == (False, reason)


def test_gate_boundaries_are_inclusive_of_the_limit():
    assert sf.selective_gate(
        **{**GATE, "price": 99.9 + 1.5 * 0.5})[0] is True
    assert sf.selective_gate(**{**GATE, "volume_ratio": 1.0})[0] is True


def test_forex_gate_ignores_volume():
    assert sf.selective_gate(
        **{**GATE, "volume_ratio": None, "market": "FOREX"})[0] is True


# ------------------------------------------------------------------
# engines apply the gate and report the score model
# ------------------------------------------------------------------

def test_crypto_engine_returns_none_when_gate_rejects(monkeypatch):
    from test_engines import find_crypto_signal, patch_crypto
    monkeypatch.setattr(config, "SELECTIVE_FILTERS", False)
    monkeypatch.setattr(config, "SCORE_MODEL", "legacy")
    found = find_crypto_signal(monkeypatch, "LONG")
    assert found is not None and found["score_model"] == "legacy"

    monkeypatch.setattr(config, "SELECTIVE_FILTERS", True)
    monkeypatch.setattr(sf, "selective_gate",
                        lambda **kw: (False, "extended_entry"))
    assert se.analyze_symbol("BTCUSDT") is None


def test_scan_market_keeps_best_signal_per_direction(monkeypatch):
    sigs = {
        "BTCUSDT": dict(symbol="BTCUSDT", direction="LONG",
                        quality_score=82),
        "ETHUSDT": dict(symbol="ETHUSDT", direction="LONG",
                        quality_score=91),
        "SOLUSDT": dict(symbol="SOLUSDT", direction="SHORT",
                        quality_score=85),
    }
    monkeypatch.setattr(se, "SYMBOLS", list(sigs))
    monkeypatch.setattr(se, "analyze_symbol", lambda s: sigs[s])
    result = se.scan_market()
    assert [s["symbol"] for s in result] == ["ETHUSDT", "SOLUSDT"]


def test_scan_forex_market_drops_shared_currency_bets(monkeypatch):
    sigs = {
        "EUR/USD": dict(symbol="EUR/USD", direction="LONG",
                        quality_score=88),
        "GBP/USD": dict(symbol="GBP/USD", direction="LONG",
                        quality_score=84),
        "EUR/CHF": dict(symbol="EUR/CHF", direction="SHORT",
                        quality_score=90),
    }
    monkeypatch.setattr(fe, "FOREX_SYMBOLS", list(sigs))
    monkeypatch.setattr(fe, "analyze_forex_symbol", lambda s: sigs[s])
    result = fe.scan_forex_market()
    # EUR/CHF SHORT is short EUR / long CHF, EUR/USD LONG is long EUR /
    # short USD: no shared signed leg, both stay. GBP/USD LONG is also
    # short USD, so it duplicates EUR/USD LONG and the lower score loses.
    assert [s["symbol"] for s in result] == ["EUR/USD", "EUR/CHF"]


# ------------------------------------------------------------------
# correlation filter details
# ------------------------------------------------------------------

def test_currency_exposure():
    assert sf.currency_exposure("EUR/USD", "LONG") == {"EUR": 1, "USD": -1}
    assert sf.currency_exposure("EUR/USD", "SHORT") == {"EUR": -1, "USD": 1}
    assert sf.currency_exposure("BTCUSDT", "LONG") == {}


def test_opposite_exposure_is_not_a_conflict():
    kept, dropped = sf.select_uncorrelated([
        dict(symbol="EUR/USD", direction="LONG", quality_score=90),
        dict(symbol="EUR/CHF", direction="SHORT", quality_score=80),
    ], "FOREX")
    assert len(kept) == 2 and dropped == []


def test_ties_keep_the_earlier_signal_and_reason_is_reported():
    kept, dropped = sf.select_uncorrelated([
        dict(symbol="BTCUSDT", direction="LONG", quality_score=85),
        dict(symbol="ETHUSDT", direction="LONG", quality_score=85),
    ], "CRYPTO")
    assert [s["symbol"] for s in kept] == ["BTCUSDT"]
    assert dropped[0][1] == "correlated_with_BTCUSDT"


def test_correlation_filter_is_off_when_selective_filters_off(monkeypatch):
    monkeypatch.setattr(config, "SELECTIVE_FILTERS", False)
    signals = [dict(symbol="BTCUSDT", direction="LONG", quality_score=85),
               dict(symbol="ETHUSDT", direction="LONG", quality_score=86)]
    kept, dropped = sf.select_uncorrelated(signals, "CRYPTO")
    assert len(kept) == 2 and dropped == []


# ------------------------------------------------------------------
# tracker duplicate rules
# ------------------------------------------------------------------

def stamp(minutes_ago):
    return (datetime.now(timezone.utc)
            - timedelta(minutes=minutes_ago)).isoformat()


def publish(direction, entry, minutes_ago, candle_tag, risk=1.0,
            symbol="BTCUSDT", close_after=True):
    sig = sample_signal(symbol, direction, entry, risk,
                        f"2026-12-08T10:{candle_tag:02d}:00+00:00")
    sig["time"] = stamp(minutes_ago)
    sid, _ = st.register_signal_ex(
        sig, "CRYPTO", execution_price=entry, entry_time=sig["time"],
        entry_mode="MARKET", enforce_rules=False)
    if close_after:
        low = entry - risk - 0.1 if direction == "LONG" else entry
        high = entry if direction == "LONG" else entry + risk + 0.1
        st.update_signal(sid, high=high, low=low,
                         candle_time="2026-12-08T10:59:00+00:00")
    return sid


def candidate(direction, entry, candle_tag=30, symbol="BTCUSDT"):
    sig = sample_signal(symbol, direction, entry, 1.0,
                        f"2026-12-08T11:{candle_tag:02d}:00+00:00")
    sig["time"] = stamp(0)
    return sig


@pytest.fixture
def clean(tmp_db, monkeypatch):
    db.ensure_ready()
    monkeypatch.setattr(config, "COOLDOWN_MINUTES",
                        {"CRYPTO": 0, "FOREX": 0})


def register_new(sig):
    return st.register_signal_ex(
        sig, "CRYPTO", execution_price=sig["entry"],
        entry_time=sig["time"], entry_mode="MARKET")


def test_reversal_inside_lockout_is_refused(clean):
    publish("LONG", 100.0, 30, 1)
    sig = candidate("SHORT", 100.0)
    assert st.can_register(sig, "CRYPTO") == (False, "reversal_lockout")
    with pytest.raises(st.SignalRejected) as exc:
        register_new(sig)
    assert exc.value.reason == "reversal_lockout"


def test_reversal_after_lockout_is_allowed(clean):
    publish("LONG", 100.0, 90, 1)
    assert st.can_register(candidate("SHORT", 100.0), "CRYPTO")[0]


def test_repeat_at_same_level_is_refused(clean):
    publish("LONG", 100.0, 40, 1)
    sig = candidate("LONG", 100.4)
    assert st.can_register(sig, "CRYPTO") == (False, "repeat_level")
    with pytest.raises(st.SignalRejected) as exc:
        register_new(sig)
    assert exc.value.reason == "repeat_level"


def test_repeat_is_allowed_after_a_full_risk_of_progress(clean):
    publish("LONG", 100.0, 40, 1)
    assert st.can_register(candidate("LONG", 101.0), "CRYPTO")[0]


def test_repeat_progress_direction_for_shorts(clean):
    publish("SHORT", 100.0, 40, 1)
    assert st.can_register(candidate("SHORT", 99.6), "CRYPTO") == (
        False, "repeat_level")
    assert st.can_register(candidate("SHORT", 99.0), "CRYPTO")[0]


def test_repeat_window_expires(clean):
    publish("LONG", 100.0, 150, 1)
    assert st.can_register(candidate("LONG", 100.1), "CRYPTO")[0]


def test_other_symbols_are_independent(clean):
    publish("LONG", 100.0, 30, 1, symbol="ETHUSDT")
    assert st.can_register(candidate("SHORT", 100.0), "CRYPTO")[0]


def test_duplicate_rules_are_disabled_with_selective_filters_off(
        clean, monkeypatch):
    publish("LONG", 100.0, 30, 1)
    monkeypatch.setattr(config, "SELECTIVE_FILTERS", False)
    assert st.can_register(candidate("SHORT", 100.0), "CRYPTO")[0]
    assert st.can_register(candidate("LONG", 100.2), "CRYPTO")[0]


def test_rules_can_be_tuned_to_zero(clean, monkeypatch):
    publish("LONG", 100.0, 30, 1)
    monkeypatch.setattr(config, "REVERSAL_LOCKOUT_MINUTES", 0)
    monkeypatch.setattr(config, "REPEAT_LEVEL_MINUTES", 0)
    assert st.can_register(candidate("SHORT", 100.0), "CRYPTO")[0]
    assert st.can_register(candidate("LONG", 100.2), "CRYPTO")[0]
