"""
4H PAPER strategy: data fetching, scan and monitor steps, messages.

Synchronous functions with injectable fetchers so they are testable
without network access. main.py wraps them in Telegram jobs, and only
schedules them when FOURH_ENABLED is true. PAPER ONLY.
"""

import html
import logging
import os

import pandas as pd

import config
import fourh_store as store
import fourh_strategy as strat

logger = logging.getLogger("MarketScope.FourH")

DISCLAIMER = (
    "Paper trading only. Statistics are descriptive, not a promise of "
    "future results."
)


# =========================================================
# DATA (closed candles only)
# =========================================================

def fetch_crypto(symbol, interval):
    import market_data

    limit = (
        config.FOURH_CANDLE_LIMIT if interval == "4h" else 400
    )

    return market_data.get_market_data(symbol, interval, limit=limit)


def fetch_forex(symbol, interval):
    """Twelve Data native 4h / 1day candles (UTC). One request each."""
    import forex_data as fd

    api_key = os.getenv("TWELVE_DATA_API_KEY")

    if not api_key:
        raise ValueError("TWELVE_DATA_API_KEY is missing")

    if symbol not in fd.FOREX_SYMBOLS:
        raise ValueError(f"Unsupported Forex symbol: {symbol}")

    td_interval = {"4h": "4h", "1d": "1day"}[interval]
    size = config.FOURH_CANDLE_LIMIT if interval == "4h" else 400

    payload = fd.request_json(
        fd.API_URL,
        params={
            "symbol": symbol, "interval": td_interval,
            "outputsize": size, "timezone": "UTC", "format": "JSON",
        },
        headers={"Authorization": f"apikey {api_key}"},
        timeout=fd.REQUEST_TIMEOUT,
        max_attempts=config.HTTP_MAX_ATTEMPTS,
        base_delay=max(config.HTTP_BASE_DELAY, 2.0),
        max_delay=config.HTTP_MAX_DELAY,
        label=f"Twelve Data {symbol} {td_interval}",
        body_check=fd._is_rate_limited,
        before_attempt=fd._before_attempt,
    )

    if (
        not isinstance(payload, dict)
        or payload.get("status") == "error"
        or not payload.get("values")
    ):
        raise ValueError(f"No {td_interval} candles for {symbol}")

    df = pd.DataFrame(payload["values"]).rename(
        columns={"datetime": "open_time"}
    )
    df["volume"] = 0.0

    return fd.validate_ohlc(df, symbol)[[
        "open_time", "open", "high", "low", "close", "volume",
    ]]


FETCHERS = {"CRYPTO": fetch_crypto, "FOREX": fetch_forex}


def symbols_for(market):
    return (
        list(config.CRYPTO_SYMBOLS) if market == "CRYPTO"
        else list(config.FOREX_SYMBOLS)
    )


# =========================================================
# SCAN
# =========================================================

def scan_sync(market, fetch=None, now=None, force=False):
    """
    Evaluate the latest fully closed 4H candle once per market and
    register any new signals. Returns the list of registered signals.
    """
    market = market.upper()
    fetch = fetch or FETCHERS[market]
    now = pd.Timestamp(now) if now is not None else pd.Timestamp.now(
        tz="UTC"
    )
    candle_open = strat.latest_closed_open(now, "4h")

    if not force and store.already_scanned(market, candle_open):
        return []

    if market == "FOREX" and now.weekday() >= 5 and not force:
        # No new Forex 4H candle exists on Saturday/Sunday.
        return []

    registered = []
    failures = 0
    stale = 0

    for symbol in symbols_for(market):
        try:
            df_4h = fetch(symbol, "4h")
            df_1d = fetch(symbol, "1d")
        except Exception:
            failures += 1
            logger.exception("4H data failed for %s", symbol)
            continue

        signal, reason = strat.evaluate_setup(
            market, symbol, df_4h, df_1d, now
        )

        if signal is None:
            logger.info("4H %s: no signal (%s)", symbol, reason)
            stale += reason == "stale_candle"
            continue

        try:
            signal_id, created = store.register(signal, now=now)
        except store.Rejected as exc:
            logger.info("4H %s rejected: %s", symbol, exc.reason)
            continue

        if created:
            signal["id"] = signal_id
            registered.append(signal)

    # A scan with data failures or a not-yet-published candle is retried
    # on the next job run instead of being marked as done.
    if failures == 0 and stale == 0:
        store.mark_scanned(market, candle_open, len(registered))

    return registered


# =========================================================
# MONITOR
# =========================================================

def monitor_sync(market=None, fetch=None, now=None):
    events = []

    for signal in store.get_active(market):
        fetch_fn = fetch or FETCHERS[signal["market"]]

        try:
            candles = fetch_fn(signal["symbol"], "4h")
        except Exception:
            logger.exception("4H monitor data failed for %s",
                             signal["symbol"])
            continue

        events.extend(store.apply_candles(signal, candles, now=now))

    return events


# =========================================================
# MESSAGES (HTML)
# =========================================================

def _fmt(value, market):
    return f"{float(value):.2f}" if market == "CRYPTO" else (
        f"{float(value):.5f}"
    )


def format_signal(signal):
    market = signal["market"]
    arrow = "🟢" if signal["direction"] == "LONG" else "🔴"
    esc = html.escape

    return "\n".join([
        f"🕓 <b>4H PAPER SIGNAL · {esc(market)}</b>",
        f"{arrow} <b>{esc(signal['symbol'])} {esc(signal['direction'])}"
        f"</b>",
        "",
        f"Entry (reference): <code>{_fmt(signal['entry'], market)}</code>",
        f"Stop: <code>{_fmt(signal['stop_loss'], market)}</code>",
        f"TP1 (1.5R, half off, stop to entry): "
        f"<code>{_fmt(signal['tp1'], market)}</code>",
        f"TP2 (3R): <code>{_fmt(signal['tp2'], market)}</code>",
        "",
        f"Estimated costs: {signal['estimated_cost_r']:.2f}R "
        "(assumed fees, spread, slippage)",
        "Based on a fully closed 4H candle.",
        "",
        f"<i>{DISCLAIMER}</i>",
    ])


def format_event(event):
    s = event["signal"]
    market = s["market"]
    esc = html.escape
    kind = event["type"]

    if kind == "TP1":
        head = "🎯 <b>4H PAPER · TP1 reached</b>"
        tail = "Half closed, stop moved to entry."
    else:
        labels = {
            "STOP": "🛑 4H PAPER · Stop hit",
            "TP1_BE": "⚖️ 4H PAPER · Closed at entry after TP1",
            "TP2": "🏆 4H PAPER · TP2 reached",
            "TIMEOUT": "⌛ 4H PAPER · Timed out",
        }
        head = f"<b>{labels.get(kind, '4H PAPER · Closed')}</b>"
        tail = (
            f"Result: {s['gross_r']:+.2f}R gross, "
            f"{s['net_r']:+.2f}R after estimated costs."
        )

        if s.get("ambiguous"):
            tail += " (Same-candle order unknown: counted conservatively.)"

    return "\n".join([
        head,
        f"{esc(s['symbol'])} {esc(s['direction'])}",
        f"Price: <code>{_fmt(event['price'], market)}</code>",
        tail,
        "",
        f"<i>{DISCLAIMER}</i>",
    ])


def _one(name, stats):
    if not stats["published"]:
        return f"<b>{name}</b>\nNo 4H signals yet."

    lines = [
        f"<b>{name}</b>",
        f"Signals: {stats['published']} · open {stats['active']} · "
        f"closed {stats['closed']}",
    ]

    if stats["closed"]:
        parts = ", ".join(
            f"{k} {v}" for k, v in sorted(stats["results"].items())
        )
        lines.append(f"Results: {parts}")
        lines.append(
            f"Net R: {stats['net_r']:+.2f} "
            f"(gross {stats['gross_r']:+.2f}, "
            f"estimated costs -{stats['cost_r']:.2f})"
        )
        lines.append(f"Max drawdown: {stats['max_drawdown_r']:.2f}R")

        if stats["sample_meaningful"]:
            low, high = stats["win_rate_ci"]
            lines.append(
                f"Win rate (after costs): {stats['win_rate']:.0%} "
                f"(95% range {low:.0%}-{high:.0%})"
            )

            if stats["profit_factor"] is not None:
                lines.append(
                    f"Profit factor: {stats['profit_factor']:.2f}"
                )
        else:
            lines.append(
                f"Win rate: not meaningful yet "
                f"(fewer than {config.MIN_SAMPLE_SIZE} closed)."
            )

        if stats["ambiguous"]:
            lines.append(
                f"Same-candle ambiguous (counted conservatively): "
                f"{stats['ambiguous']}"
            )

    return "\n".join(lines)


def format_performance(perf):
    return "\n\n".join([
        "📊 <b>4H PAPER performance</b>",
        _one("Crypto", perf["CRYPTO"]),
        _one("Forex", perf["FOREX"]),
        "These figures cover the separate 4H strategy only. Costs are "
        "assumptions; Forex spread is a configured estimate.",
        f"<i>{DISCLAIMER}</i>",
    ])
