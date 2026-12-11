"""
Historical shadow backfill (research only, writes ONLY to a scratch DB).

The production database holds published signals, not the candidates the
public score threshold rejected, and it has no shadow ledger yet. To
reconstruct them this module replays the LIVE engines
(`signal_engine.analyze_symbol`, `forex_signal_engine.analyze_forex_symbol`)
over historical 1m candles. At every step the engines see only candles that
were fully CLOSED at that moment (no look-ahead); their own gate, legacy
score and shadow hook run unchanged, and the hook writes into a scratch
SQLite file that this function creates. The database the user supplied is
never opened here.

Fidelity limits (stated in every report that uses this)
  * Steps happen every `step_minutes` (live scans: Crypto 5, Forex 15).
  * Live engines fetch 1000 candles per Crypto timeframe from Binance and
    5000 1m candles from Twelve Data; the replay serves the same sizes, but
    the 5m and 15m series are built from 1m candles (complete buckets
    only), exactly as the Forex engine does. Binance serves its own native
    5m/15m klines, which can differ slightly.
  * The forex session filter and the cooldown / open-signal rules of the
    tracker are applied later (report position rule), not here.
"""

import logging
import os
import tempfile
from pathlib import Path

import pandas as pd

import config
import db

logger = logging.getLogger(__name__)

ONE_MINUTE = pd.Timedelta(minutes=1)


def prepare_candles(frame):
    """Sorted, de-duplicated 1m candles with UTC open_time."""
    data = frame[
        [c for c in ("open_time", "open", "high", "low", "close", "volume")
         if c in frame.columns]
    ].copy()
    data["open_time"] = pd.to_datetime(data["open_time"], utc=True)

    if "volume" not in data.columns:
        data["volume"] = 0.0

    return (
        data.drop_duplicates("open_time")
        .sort_values("open_time").reset_index(drop=True)
    )


def resample_complete(m1, minutes):
    """Only buckets with all `minutes` 1m candles; with their close time."""
    data = m1.copy()
    data["bucket"] = data["open_time"].dt.floor(f"{minutes}min")
    grouped = data.groupby("bucket", sort=True).agg(
        open=("open", "first"), high=("high", "max"),
        low=("low", "min"), close=("close", "last"),
        volume=("volume", "sum"), n=("open", "count"),
    ).reset_index().rename(columns={"bucket": "open_time"})
    grouped = grouped[grouped["n"] == minutes].drop(columns="n")
    grouped["close_time"] = (
        grouped["open_time"] + pd.Timedelta(minutes=minutes)
    )
    return grouped.reset_index(drop=True)


class ClosedView:
    """Serves frames that contain only candles closed at time t."""

    def __init__(self, m1):
        self.m1 = m1
        self.m1_close = m1["open_time"] + ONE_MINUTE
        self.series = {
            1: m1.assign(close_time=self.m1_close),
            5: resample_complete(m1, 5),
            15: resample_complete(m1, 15),
        }

    def frame(self, minutes, t, limit):
        data = self.series[minutes]
        count = data["close_time"].searchsorted(t, side="right")
        return data.iloc[max(0, count - limit):count][
            ["open_time", "open", "high", "low", "close", "volume"]
        ].reset_index(drop=True)


def _step_times(m1, step_minutes, start, end):
    first = m1["open_time"].iloc[0] + ONE_MINUTE
    last = m1["open_time"].iloc[-1] + ONE_MINUTE
    start = max(pd.Timestamp(start), first) if start is not None else first
    end = min(pd.Timestamp(end), last) if end is not None else last
    step = pd.Timedelta(minutes=step_minutes)
    # align the grid to the step so reruns hit the same instants
    t = start.ceil(f"{step_minutes}min")
    times = []

    while t <= end:
        times.append(t)
        t += step

    return times


def backfill(
    candles, scratch_path=None, step_minutes=5, start=None, end=None,
    min_history_minutes=None,
):
    """
    Replay the live engines. `candles` maps (market, symbol) to a 1m frame.
    Returns {"scratch_db": path, "steps": n, "by_key": {...}}.
    """
    import forex_signal_engine as fe
    import shadow_ledger
    import signal_engine as se

    directory = None

    if scratch_path is None:
        directory = tempfile.mkdtemp(prefix="marketscope_backfill_")
        scratch_path = Path(directory) / "scratch.db"

    scratch_path = Path(scratch_path).resolve()
    previous_env = os.environ.get("DATABASE_PATH")

    if previous_env and Path(previous_env).resolve() == scratch_path:
        raise ValueError("scratch DB must differ from the active DB")

    saved = {
        "se_data": se.get_market_data,
        "fe_data": fe.get_forex_data,
        "enabled": config.SHADOW_ENABLED,
    }
    os.environ["DATABASE_PATH"] = str(scratch_path)
    db.reset_ready_cache()
    config.SHADOW_ENABLED = True
    summary = {"scratch_db": str(scratch_path), "steps": 0, "by_key": {}}
    history = pd.Timedelta(
        minutes=min_history_minutes or config.CRYPTO_CANDLE_LIMIT // 2
    )

    try:
        for (market, symbol), frame in sorted(candles.items()):
            m1 = prepare_candles(frame)

            if len(m1) < 3:
                summary["by_key"][f"{market}:{symbol}"] = 0
                continue

            view = ClosedView(m1)
            current = {"t": None}

            if market == "CRYPTO":
                minutes = {"1m": 1, "5m": 5, "15m": 15}
                se.get_market_data = (
                    lambda symbol, interval, limit=None, v=view,
                    c=current: v.frame(
                        minutes[interval], c["t"],
                        limit or config.CRYPTO_CANDLE_LIMIT,
                    )
                )
                analyze = se.analyze_symbol
            else:
                fe.get_forex_data = (
                    lambda symbol=None, interval="1min", outputsize=5000,
                    v=view, c=current: v.frame(1, c["t"], outputsize)
                )
                analyze = fe.analyze_forex_symbol

            steps = 0
            lower = m1["open_time"].iloc[0] + history

            for t in _step_times(m1, step_minutes, start, end):
                if t < lower:
                    continue

                current["t"] = t
                analyze(symbol)
                steps += 1

            summary["by_key"][f"{market}:{symbol}"] = steps
            summary["steps"] += steps

        # Wall-clock fields written by the hook are meaningless in a
        # replay: use the candle time, and drop the live-peer exposure.
        db.ensure_ready()

        with db.transaction() as conn:
            shadow_ledger.ensure_table(conn)
            conn.execute(
                "UPDATE shadow_candidates SET recorded_at = signal_time, "
                "exposure = NULL"
            )
    finally:
        se.get_market_data = saved["se_data"]
        fe.get_forex_data = saved["fe_data"]
        config.SHADOW_ENABLED = saved["enabled"]

        if previous_env is None:
            os.environ.pop("DATABASE_PATH", None)
        else:
            os.environ["DATABASE_PATH"] = previous_env

        db.reset_ready_cache()

    return summary
