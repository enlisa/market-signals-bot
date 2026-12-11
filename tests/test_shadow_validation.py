"""Historical shadow validation: read-only access, comparison, costs,
missing data, drawdown, reproducibility."""

import hashlib
import json
import os
import sqlite3
from pathlib import Path

import pandas as pd
import pytest

import config
import cost_model
import db
import shadow_backfill
import shadow_report
import shadow_simulator as sim
import shadow_validate as sv
from tests.helpers import EVENT_PRICE_EVENTS, build_legacy_db, make_1m

T0 = pd.Timestamp("2026-12-08T10:00:00+00:00")


@pytest.fixture(autouse=True)
def short_hold(monkeypatch):
    monkeypatch.setitem(config.MAX_HOLD_MINUTES, "CRYPTO", 60)
    monkeypatch.setitem(config.MAX_HOLD_MINUTES, "FOREX", 60)


def sidecars_of(path):
    return sv.sidecars(path)


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


# ---------------------------------------------------------------------
# Synthetic candles and a synthetic "production" database
# ---------------------------------------------------------------------

def minute_frame(events=None, drop=(), n=180):
    """Flat 1m candles around 100 from 10:00; `events` = {minute: (h, l)}."""
    events = events or {}
    rows = []

    for i in range(n):
        if i in drop:
            continue

        high, low = events.get(i, (100.2, 99.8))
        rows.append({
            "open_time": (T0 + pd.Timedelta(minutes=i)).isoformat(),
            "open": 100.0, "high": high, "low": low, "close": 100.0,
            "volume": 10.0,
        })

    return pd.DataFrame(rows)


def write_candles(directory, name, frame):
    directory.mkdir(parents=True, exist_ok=True)
    frame.to_csv(directory / f"{name}.csv", index=False)


COLUMNS = (
    "signal_key", "symbol", "market", "direction", "entry", "stop_loss",
    "tp1", "tp2", "tp3", "signal_time", "expires_at", "status", "tp1_hit",
    "tp2_hit", "tp3_hit", "exit_time", "exit_price", "result",
    "created_at", "entry_time", "entry_mode", "realized_r", "r_model",
    "risk_distance", "signal_candle_time",
)


def signal_row(i, symbol, minute, result, flags, r, exit_minute=None,
               market="CRYPTO", **over):
    anchor = T0 + pd.Timedelta(minutes=minute)
    exit_price = {"TP3": 104.0, "SL": 99.0, "STOP_LOSS": 99.0}[result]
    row = {
        "signal_key": f"k{i}", "symbol": symbol, "market": market,
        "direction": "LONG", "entry": 100.0, "stop_loss": 99.0,
        "tp1": 102.0, "tp2": 103.0, "tp3": 104.0,
        "signal_time": anchor.isoformat(), "expires_at": None,
        "status": "CLOSED", "tp1_hit": flags[0], "tp2_hit": flags[1],
        "tp3_hit": flags[2],
        "exit_time": (T0 + pd.Timedelta(
            minutes=exit_minute or minute + 7)).isoformat(),
        "exit_price": exit_price, "result": result,
        "created_at": anchor.isoformat(),
        "entry_time": (anchor + pd.Timedelta(minutes=1)).isoformat(),
        "entry_mode": "PAPER_REFERENCE", "realized_r": r, "r_model": 2,
        "risk_distance": 1.0, "signal_candle_time": anchor.isoformat(),
    }
    row.update(over)
    return row


def build_db(path, rows, events=()):
    db.reset_ready_cache()
    db.ensure_ready()

    with db.transaction() as conn:
        # synthetic copy of a database that still carries the legacy column
        conn.execute("ALTER TABLE signal_events ADD COLUMN event_price REAL")

        for row in rows:
            conn.execute(
                f"INSERT INTO tracked_signals ({','.join(COLUMNS)}) "
                f"VALUES ({','.join('?' * len(COLUMNS))})",
                [row[c] for c in COLUMNS])

        for signal_id, kind, price, old in events:
            conn.execute(
                "INSERT INTO signal_events (signal_id, event_type, "
                "event_time, price, event_price) VALUES (?,?,?,?,?)",
                (signal_id, kind, T0.isoformat(), price, old))

    db.reset_ready_cache()


@pytest.fixture
def world(tmp_db, tmp_path):
    """A database whose outcomes match the candles, plus planted faults."""
    candles = tmp_path / "candles"
    write_candles(candles, "CRYPTO_BTCUSDT", minute_frame({
        6: (104.5, 99.9),      # row 1 TP3 at 10:06
        65: (104.5, 99.9),     # row 4 (stored SL) actually TP3 at 11:05
        95: (104.5, 99.9),     # row 5 TP3 at 11:35
    }))
    write_candles(candles, "CRYPTO_ETHUSDT", minute_frame({
        3: (100.2, 98.5),      # row 2 stop at 10:03
        64: (100.2, 98.5),     # row 7 stop at 11:04
    }))
    write_candles(candles, "CRYPTO_SOLUSDT", minute_frame({
        2: (103.5, 98.5),      # row 3 same candle stop + target
    }, drop=(93,)))            # row 9 gap at 11:33
    rows = [
        signal_row(1, "BTCUSDT", 0, "TP3", (1, 1, 1), 3.0),
        signal_row(2, "ETHUSDT", 0, "SL", (0, 0, 0), -1.0,
                   exit_minute=4),
        signal_row(3, "SOLUSDT", 0, "SL", (0, 0, 0), -1.0,
                   exit_minute=3),
        signal_row(4, "BTCUSDT", 60, "SL", (0, 0, 0), -1.0,
                   exit_minute=66),
        signal_row(5, "BTCUSDT", 90, "TP3", (1, 1, 1), 2.0,
                   exit_minute=96),
        signal_row(6, "BTCUSDT", 30, "TP3", (1, 1, 1), 3.0, tp2=103.7),
        signal_row(7, "ETHUSDT", 60, "STOP_LOSS", (0, 0, 0), -1.0,
                   exit_minute=65),
        signal_row(8, "EUR/USD", 0, "SL", (0, 0, 0), -1.0,
                   market="FOREX"),
        signal_row(9, "SOLUSDT", 90, "SL", (0, 0, 0), -1.0),
    ]
    events = [(1, "TP3", 104.0, 104.0), (2, "SL", 99.0, 99.5)]
    build_db(tmp_db, rows, events)
    return {"db": tmp_db, "candles": candles}


def codes(report, signal_id):
    return {i["code"] for i in report["historical_validation"]["issues"]
            if i["signal_id"] == signal_id}


# ---------------------------------------------------------------------
# Read-only access and integrity
# ---------------------------------------------------------------------

def test_the_database_file_is_never_modified(world, tmp_path):
    before = sha(world["db"])
    listing = sorted(p.name for p in world["db"].parent.iterdir())
    report = sv.run_validation(world["db"], world["candles"])
    assert report["input"]["unchanged"] is True
    assert report["input"]["sha256_before"] == before == sha(world["db"])
    assert sorted(p.name for p in world["db"].parent.iterdir()) == listing
    assert report["input"]["migrations_run"] is False


def test_connection_cannot_write(world):
    conn, mode = sv.open_readonly(world["db"])

    with pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM tracked_signals")

    with pytest.raises(sqlite3.OperationalError):
        conn.execute("CREATE TABLE x (a)")

    conn.close()
    assert mode == "immutable"
    assert sidecars_of(world["db"]) == []


def test_no_migration_is_run_on_an_old_database(tmp_path):
    path = tmp_path / "old" / "signals.db"
    build_legacy_db(path, events_sql=EVENT_PRICE_EVENTS,
                    event_prices=[104.0, 104.0, 51.0, 51.0])
    before = sha(path)
    report = sv.run_validation(path, tmp_path / "none")
    con = sqlite3.connect(str(path))
    tables = {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    columns = [r[1] for r in con.execute(
        "PRAGMA table_info(signal_events)")]
    con.close()
    assert sha(path) == before and report["input"]["unchanged"]
    assert "schema_migrations" not in tables
    assert "event_price" in columns and "price" not in columns
    assert report["input"]["event_price"]["column_present"] is True
    assert report["input"]["event_price"]["non_null"] == 4


def test_missing_corrupt_and_incomplete_databases_are_refused(tmp_path):
    with pytest.raises(sv.ValidationError):
        sv.run_validation(tmp_path / "nope.db", tmp_path)

    bad = tmp_path / "bad.db"
    bad.write_bytes(b"this is not a database" * 500)

    with pytest.raises(sv.ValidationError):
        sv.run_validation(bad, tmp_path)

    empty = tmp_path / "empty.db"
    sqlite3.connect(str(empty)).execute("CREATE TABLE t (a)")
    with pytest.raises(sv.ValidationError, match="required tables"):
        sv.run_validation(empty, tmp_path)


def test_a_damaged_page_fails_the_integrity_check(world, tmp_path):
    damaged = tmp_path / "damaged.db"
    data = bytearray(Path(world["db"]).read_bytes())

    for offset in range(4096 * 2, min(len(data), 4096 * 6), 7):
        data[offset] ^= 0xFF

    damaged.write_bytes(bytes(data))

    with pytest.raises(sv.ValidationError):
        sv.run_validation(damaged, tmp_path)


def test_cli_refuses_without_touching_anything(tmp_path, capsys):
    code = sv.main(["--db", str(tmp_path / "missing.db"),
                    "--candles-dir", str(tmp_path),
                    "--out-dir", str(tmp_path / "out")])
    assert code == 2
    assert "REFUSED" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


# ---------------------------------------------------------------------
# Historical comparison
# ---------------------------------------------------------------------

def test_consistent_rows_have_no_errors(world):
    report = sv.run_validation(world["db"], world["candles"])

    for signal_id in (1, 3):
        errors = [i for i in report["historical_validation"]["issues"]
                  if i["signal_id"] == signal_id
                  and i["severity"] == "ERROR"]
        assert errors == [], (signal_id, errors)


def test_same_candle_rule_is_reported_not_hidden(world):
    report = sv.run_validation(world["db"], world["candles"])
    assert "SAME_CANDLE_SL_TP" in codes(report, 3)
    record = [i for i in report["historical_validation"]["issues"]
              if i["code"] == "SAME_CANDLE_SL_TP"][0]
    assert record["severity"] == "INFO"


def test_outcome_mismatch_is_reported(world):
    report = sv.run_validation(world["db"], world["candles"])
    issue = [i for i in report["historical_validation"]["issues"]
             if i["signal_id"] == 4 and i["code"] == "OUTCOME"][0]
    assert issue["stored"] == "STOP_LOSS" and issue["simulated"] == "TP3"


def test_gross_r_discrepancies_are_reported(world):
    report = sv.run_validation(world["db"], world["candles"])
    found = codes(report, 5)
    assert "GROSS_R" in found and "R_INTERNAL" in found


def test_level_geometry_fault_is_reported(world):
    report = sv.run_validation(world["db"], world["candles"])
    assert "LEVEL_GEOMETRY" in codes(report, 6)


def test_legacy_result_name_is_flagged_and_not_rewritten(world):
    report = sv.run_validation(world["db"], world["candles"])
    assert "LEGACY_RESULT_NAME" in codes(report, 7)
    con = sqlite3.connect(str(world["db"]))
    assert con.execute(
        "SELECT result FROM tracked_signals WHERE id=7").fetchone()[0] \
        == "STOP_LOSS"
    con.close()


def test_event_price_is_checked_and_preserved(world):
    report = sv.run_validation(world["db"], world["candles"])
    assert "EVENT_PRICE" in codes(report, 2)       # 99.0 vs 99.5
    assert "EVENT_PRICE" not in codes(report, 1)   # 104.0 vs 104.0
    info = report["input"]["event_price"]
    assert info["non_null"] == 2 and info["differs_from_price"] == 1


def test_missing_candles_and_gaps_are_coverage_not_errors(world):
    report = sv.run_validation(world["db"], world["candles"])
    no_file = [i for i in report["historical_validation"]["issues"]
               if i["signal_id"] == 8]
    no_candles = [i for i in no_file if i["code"] == "NO_CANDLES"]
    assert no_candles and no_candles[0]["severity"] == "COVERAGE"
    assert not [i for i in no_file if i["severity"] == "ERROR"]
    assert any(i["code"] == "SEQUENCE" and i["signal_id"] == 9
               for i in report["historical_validation"]["issues"])
    summary = report["historical_validation"]["summary"]
    assert summary["not_compared_no_candles_or_gap"] >= 2
    assert summary["stored_outcomes_modified"] is False


def test_every_discrepancy_is_written_to_csv(world, tmp_path):
    out = tmp_path / "out"
    assert sv.main(["--db", str(world["db"]), "--candles-dir",
                    str(world["candles"]), "--out-dir", str(out)]) == 0
    assert {p.name for p in out.iterdir()} == {
        "report.json", "report.md", "discrepancies.csv"}
    csv_text = (out / "discrepancies.csv").read_text()
    assert "OUTCOME" in csv_text and "GROSS_R" in csv_text
    assert "unchanged: **True**" in (out / "report.md").read_text()


def test_market_mode_rows_use_the_quote_minute_as_anchor():
    row = {"entry_mode": "MARKET", "entry_time": "2026-12-08T10:03:20+00:00",
           "signal_time": "2026-12-08T10:03:21+00:00"}
    assert sv.anchor_time(row) == pd.Timestamp("2026-12-08T10:03:00+00:00")
    ref = {"entry_mode": "PAPER_REFERENCE",
           "signal_candle_time": "2026-12-08T10:02:00+00:00",
           "entry_time": "2026-12-08T10:03:00+00:00"}
    assert sv.anchor_time(ref) == pd.Timestamp("2026-12-08T10:02:00+00:00")


def test_candle_files_parse_iso_and_epoch(tmp_path):
    iso = minute_frame(n=5)
    epoch = iso.copy()
    epoch["open_time"] = (
        pd.to_datetime(epoch["open_time"]).astype("int64") // 10**6)
    write_candles(tmp_path, "CRYPTO_BTCUSDT", iso)
    write_candles(tmp_path, "FOREX_EURUSD", epoch)
    (tmp_path / "junk.csv").write_text("a,b\n1,2\n")
    store = sv.CandleStore(tmp_path)
    assert store.has("CRYPTO", "BTC/USDT")      # names are normalised
    assert not store.has("CRYPTO", "ETHUSDT")
    assert store.has("CRYPTO", "BTCUSDT") and store.has("FOREX", "EUR/USD")
    assert store.frames[("FOREX", "EURUSD")]["open_time"].iloc[0] == T0
    assert store.problems and "junk.csv" in store.problems[0]


# ---------------------------------------------------------------------
# Execution and cost assumptions
# ---------------------------------------------------------------------

def crypto_candidate(**over):
    base = {
        "id": 1, "market": "CRYPTO", "symbol": "BTCUSDT",
        "direction": "LONG", "entry": 100.0, "stop_loss": 99.0,
        "tp1": 102.0, "tp2": 103.0, "tp3": 104.0, "risk_distance": 1.0,
        "signal_time": T0.isoformat(),
    }
    base.update(over)
    return base


def frame_for_sim(events):
    f = minute_frame(events, n=80)
    f["open_time"] = pd.to_datetime(f["open_time"], utc=True)
    return f


def test_crypto_entry_fills_at_the_ask_with_the_same_risk():
    result = sim.simulate_candidate(
        crypto_candidate(entry_bid=99.99, entry_ask=100.01),
        frame_for_sim({5: (104.5, 99.9)}),
        T0 + pd.Timedelta(hours=3), "MODEL")
    info = result["execution"]
    assert info["model"] == "CRYPTO_BID_ASK" and info["basis"] == "MEASURED"
    assert info["entry_fill"] == pytest.approx(100.01)
    assert info["shift"] == pytest.approx(0.01)
    # levels moved with the fill: 104.005 needs to be reached, not 104.0
    miss = sim.simulate_candidate(
        crypto_candidate(entry_bid=99.99, entry_ask=100.01),
        frame_for_sim({5: (104.004, 99.9)}),
        T0 + pd.Timedelta(hours=3), "MODEL")
    assert miss["outcome"] != sim.TP3
    assert sim.simulate_candidate(
        crypto_candidate(), frame_for_sim({5: (104.004, 99.9)}),
        T0 + pd.Timedelta(hours=3), "REFERENCE")["outcome"] == sim.TP3


def test_short_fills_at_the_bid():
    result = sim.simulate_candidate(
        crypto_candidate(direction="SHORT", stop_loss=101.0, tp1=98.0,
                         tp2=97.0, tp3=96.0, entry_bid=99.98,
                         entry_ask=100.02),
        frame_for_sim({5: (100.1, 95.5)}),
        T0 + pd.Timedelta(hours=3), "MODEL")
    assert result["execution"]["entry_fill"] == pytest.approx(99.98)
    assert result["outcome"] == sim.TP3


def test_estimated_spread_is_labelled_estimate_not_measured():
    result = sim.simulate_candidate(
        crypto_candidate(), frame_for_sim({5: (104.5, 99.9)}),
        T0 + pd.Timedelta(hours=3), "MODEL")
    assert result["execution"]["basis"] == "ESTIMATE"
    assert result["cost_basis"] == "ESTIMATE"
    assert result["cost_components"]["basis"]["spread"] == "ESTIMATE"


def test_measured_spread_still_leaves_fees_as_estimates():
    result = sim.simulate_candidate(
        crypto_candidate(entry_bid=99.99, entry_ask=100.01),
        frame_for_sim({5: (104.5, 99.9)}),
        T0 + pd.Timedelta(hours=3), "MODEL")
    basis = result["cost_components"]["basis"]
    assert basis["spread"] == "MEASURED"
    assert basis["fee"] == "ESTIMATE" and basis["slippage"] == "ESTIMATE"
    assert result["cost_basis"] == "ESTIMATE"


def test_crypto_costs_are_split_and_the_half_spread_is_not_doubled():
    result = sim.simulate_candidate(
        crypto_candidate(entry_bid=99.98, entry_ask=100.02),
        frame_for_sim({5: (104.5, 99.9)}),
        T0 + pd.Timedelta(hours=3), "MODEL")
    parts = result["cost_components"]
    assert parts["fee_r"] > 0 and parts["slippage_r"] > 0
    assert parts["spread_r"] == pytest.approx(0.02 / 1.0, abs=1e-3)
    assert parts["fee_r"] + parts["spread_r"] + parts["slippage_r"] \
        == pytest.approx(parts["cost_r"], abs=1e-3)
    assert result["net_r_est"] == pytest.approx(
        result["gross_r"] - parts["cost_r"], abs=1e-3)
    assert result["gross_r"] != result["net_r_est"]


def test_forex_uses_a_labelled_reference_price_and_full_estimates():
    cand = {
        "id": 2, "market": "FOREX", "symbol": "EUR/USD",
        "direction": "LONG", "entry": 1.1, "stop_loss": 1.099,
        "tp1": 1.102, "tp2": 1.103, "tp3": 1.104, "risk_distance": 0.001,
        "signal_time": T0.isoformat(),
    }
    frame = minute_frame({5: (1.1045, 1.0999)}, n=80)
    for c in ("open", "close"):
        frame[c] = 1.1
    frame["high"] = frame["high"].where(frame["high"] > 50, frame["high"])
    frame["open_time"] = pd.to_datetime(frame["open_time"], utc=True)
    flat = pd.DataFrame({
        "open_time": frame["open_time"], "open": 1.1, "close": 1.1,
        "high": 1.1002, "low": 1.0998})
    flat.loc[5, "high"] = 1.1045
    result = sim.simulate_candidate(
        cand, flat, T0 + pd.Timedelta(hours=3), "MODEL")
    assert result["execution"]["model"] == "FOREX_REFERENCE_PRICE"
    assert result["execution"]["entry_fill"] == 1.1
    assert set(result["cost_components"]["basis"].values()) \
        == {"ESTIMATE"}
    assert result["cost_components"]["spread_r"] == pytest.approx(0.1)
    assert result["gross_r"] == 3.0 and result["net_r_est"] < 3.0


def test_reference_mode_is_unchanged_and_models_are_validated():
    result = sim.simulate_candidate(
        crypto_candidate(costs={"cost_r": 0.4,
                                "basis": {"fee": "ESTIMATE"}}),
        frame_for_sim({5: (104.5, 99.9)}), T0 + pd.Timedelta(hours=3))
    assert result["net_r_est"] == pytest.approx(2.6)

    with pytest.raises(ValueError):
        sim.simulate_candidate(crypto_candidate(), None, None, "FAST")


def test_stored_row_cost_uses_half_spread_only_for_market_entries():
    base = {"market": "CRYPTO", "symbol": "BTCUSDT", "entry": 100.0,
            "stop_loss": 99.0, "risk_distance": 1.0, "spread": 0.04}
    market = sv.model_cost({**base, "entry_mode": "MARKET"})
    reference = sv.model_cost({**base, "entry_mode": "PAPER_REFERENCE"})
    assert market["spread"] == pytest.approx(0.02)
    assert reference["spread"] == pytest.approx(0.04)
    assert market["basis"]["spread"] == "MEASURED"
    forex = sv.model_cost({"market": "FOREX", "symbol": "EUR/USD",
                           "entry": 1.1, "stop_loss": 1.099,
                           "risk_distance": 0.001})
    assert set(forex["basis"].values()) == {"ESTIMATE"}
    assert cost_model.ESTIMATE == "ESTIMATE"


# ---------------------------------------------------------------------
# Metrics: drawdown, profit factor, missing data, sample rules
# ---------------------------------------------------------------------

def test_max_drawdown_known_sequences():
    assert shadow_report.max_drawdown([1, -2, -1, 3, -4]) == 4.0
    assert shadow_report.max_drawdown([1, 1, 1]) == 0.0
    assert shadow_report.max_drawdown([-1, -1]) == 2.0
    assert shadow_report.max_drawdown([]) is None


def test_profit_factor():
    assert shadow_report.profit_factor([3, -1, -1]) == 1.5
    assert shadow_report.profit_factor([3, 3]) is None   # no losses
    assert shadow_report.profit_factor([-1, -1]) is None  # no gains


def synthetic_rows(n, market="CRYPTO", lose_every=2):
    rows = []

    for i in range(n):
        win = i % lose_every != 0
        when = pd.Timestamp("2026-01-01T00:00:00+00:00") + \
            pd.Timedelta(days=i)
        rows.append({
            "id": i + 1, "market": market, "symbol": "BTCUSDT",
            "direction": "LONG", "signal_time": when.isoformat(),
            "legacy_score": 85, "score_passed": 1, "regime": "TRENDING",
            "structure": {"state": "UPTREND"},
            "entry_quality": {"verdict": "GOOD", "too_late": False},
            "exposure": {"correlated_with": []},
            "outcome": "TP3" if win else "STOP_LOSS",
            "gross_r": 3.0 if win else -1.0,
            "net_r_est": 2.7 if win else -1.3,
            "exit_time": (when + pd.Timedelta(hours=1)).isoformat(),
        })

    return rows


def test_below_30_hides_every_performance_figure():
    summary = shadow_report.redact(
        shadow_report.summarize(synthetic_rows(10)))
    assert summary["status"] == "INSUFFICIENT SAMPLE"

    for key in shadow_report.METRIC_KEYS:
        assert summary[key] is None

    assert summary["priced"] == 10 and summary["outcomes"]["TP3"] == 5


def test_at_30_or_more_results_are_descriptive_only():
    summary = shadow_report.redact(
        shadow_report.summarize(synthetic_rows(40)))
    assert summary["status"] == "DESCRIPTIVE ONLY"
    assert summary["avg_gross_r"] == pytest.approx(1.0)
    assert summary["avg_net_r_est"] == pytest.approx(0.7)
    assert summary["avg_gross_r"] != summary["avg_net_r_est"]
    assert summary["profit_factor_gross"] == pytest.approx(3.0)
    assert summary["max_drawdown_r_gross"] == pytest.approx(1.0)
    assert summary["distribution"]["win_tp3"] == 20
    assert summary["distribution"]["loss_stop"] == 20
    assert "significan" not in json.dumps(summary).lower()


def test_29_is_insufficient_and_30_is_not():
    assert shadow_report.redact(shadow_report.summarize(
        synthetic_rows(29)))["status"] == "INSUFFICIENT SAMPLE"
    assert shadow_report.redact(shadow_report.summarize(
        synthetic_rows(30)))["status"] == "DESCRIPTIVE ONLY"


def test_missing_data_rate_and_coverage():
    rows = synthetic_rows(10)
    rows[0]["outcome"] = "INSUFFICIENT_DATA"
    rows[0]["gross_r"] = rows[0]["net_r_est"] = None
    rows[1]["outcome"] = "AMBIGUOUS"
    rows[1]["gross_r"] = rows[1]["net_r_est"] = None
    rows[2]["outcome"] = None
    coverage = shadow_report.coverage(rows)
    assert coverage["candidates"] == 10 and coverage["priced"] == 7
    assert coverage["insufficient_data"] == 1 and coverage["ambiguous"] == 1
    assert coverage["unsimulated"] == 1
    assert coverage["missing_data_rate_pct"] == 30.0
    summary = shadow_report.summarize(rows)
    assert summary["missing_data_rate_pct"] == 30.0
    assert summary["distribution"]["unknown_no_r"] == 2


def test_crypto_and_forex_are_never_pooled():
    rows = synthetic_rows(40) + [
        dict(r, id=1000 + r["id"], market="FOREX", symbol="EUR/USD")
        for r in synthetic_rows(35, "FOREX")]
    report = shadow_report.build_market_reports(rows)
    assert set(report["markets"]) == {"CRYPTO", "FOREX"}
    assert report["markets"]["CRYPTO"]["sets"]["A_baseline"][
        "before_position_rule"] == 40
    assert report["markets"]["FOREX"]["sets"]["A_baseline"][
        "before_position_rule"] == 35
    assert "ALL" not in report["markets"]
    assert len(report["disclosures"]) >= 5
    text = " ".join(report["disclosures"]).lower()
    assert "selection bias" in text and "not independent" in text
    assert "missing data" in text


def test_published_signals_are_split_by_market_and_entry_mode(world):
    report = sv.run_validation(world["db"], world["candles"])
    published = report["published_signals"]
    assert set(published) == {"CRYPTO", "FOREX"}
    assert "PAPER_REFERENCE" in published["CRYPTO"]
    assert published["CRYPTO"]["PAPER_REFERENCE"]["status"] \
        == "INSUFFICIENT SAMPLE"


# ---------------------------------------------------------------------
# Backfill, no look-ahead, reproducibility
# ---------------------------------------------------------------------

def crypto_frame(n=9000, seed=3):
    frame = make_1m(n=n, seed=seed, drift=0.00004)
    frame["open_time"] = pd.to_datetime(frame["open_time"], utc=True)
    return frame


def backfill_rows(frame, step=15):
    out = shadow_backfill.backfill(
        {("CRYPTO", "BTCUSDT"): frame}, step_minutes=step)
    con = sqlite3.connect(out["scratch_db"])
    con.row_factory = sqlite3.Row
    rows = [dict(r) for r in con.execute(
        "SELECT candidate_key, signal_time, legacy_score, regime, "
        "entry, stop_loss, score_passed FROM shadow_candidates "
        "ORDER BY signal_time")]
    con.close()
    import shutil
    shutil.rmtree(Path(out["scratch_db"]).parent, ignore_errors=True)
    return rows


def test_backfill_only_uses_the_scratch_database(tmp_db, monkeypatch):
    db.ensure_ready()
    before = sha(tmp_db)
    previous = os.environ["DATABASE_PATH"]
    rows = backfill_rows(crypto_frame())
    assert rows, "the synthetic series produced no candidate"
    assert sha(tmp_db) == before
    assert os.environ["DATABASE_PATH"] == previous
    assert config.SHADOW_ENABLED is False  # restored (tests disable it)


def test_backfill_has_no_lookahead():
    full = crypto_frame()
    cut = full["open_time"].iloc[8000]
    short = full[full["open_time"] <= cut].reset_index(drop=True)
    a = backfill_rows(full)
    b = backfill_rows(short)
    limit = cut - pd.Timedelta(minutes=1)
    early_a = [r for r in a if pd.Timestamp(r["signal_time"]) <= limit]
    early_b = [r for r in b if pd.Timestamp(r["signal_time"]) <= limit]
    assert early_a and early_a == early_b


def test_backfill_candidates_start_after_enough_history():
    frame = crypto_frame()
    rows = backfill_rows(frame)
    first = frame["open_time"].iloc[0]
    assert all(pd.Timestamp(r["signal_time"]) > first for r in rows)


def test_full_report_is_reproducible(world, tmp_path, monkeypatch):
    candles = tmp_path / "bf_candles"
    write_candles(candles, "CRYPTO_BTCUSDT", crypto_frame(9000))
    runs = []

    for _ in range(2):
        report = sv.run_validation(
            world["db"], candles, backfill=True, step_minutes=15)
        runs.append(json.dumps(report, sort_keys=True, default=str))

    assert runs[0] == runs[1]
    parsed = json.loads(runs[0])
    block = parsed["shadow_comparison"]
    assert block["replay"]["execution_model"] == "MODEL"
    assert list(block["markets"]) == ["CRYPTO"]
    assert parsed["input"]["unchanged"] is True


def test_backfill_option_needs_candle_files(world, tmp_path):
    with pytest.raises(sv.ValidationError):
        sv.run_validation(world["db"], tmp_path / "empty", backfill=True)


def test_market_option_gives_a_separate_report(world):
    crypto = sv.run_validation(world["db"], world["candles"],
                               market="CRYPTO")
    forex = sv.run_validation(world["db"], world["candles"],
                              market="FOREX")
    assert crypto["market_scope"] == "CRYPTO"
    assert set(crypto["published_signals"]) == {"CRYPTO"}
    assert set(forex["published_signals"]) == {"FOREX"}
    assert {i["market"] for i in
            crypto["historical_validation"]["issues"]} == {"CRYPTO"}
    assert {i["market"] for i in
            forex["historical_validation"]["issues"]} == {"FOREX"}
    assert crypto["historical_validation"]["summary"]["signals"] == 8
    assert forex["historical_validation"]["summary"]["signals"] == 1
    assert crypto["input"]["unchanged"] and forex["input"]["unchanged"]

    with pytest.raises(sv.ValidationError):
        sv.run_validation(world["db"], world["candles"], market="FX")
