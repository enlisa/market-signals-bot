"""
Diagnostics for the Crypto scanner. LOGGING ONLY.

Nothing here takes part in a decision. The scanner calls note() to record
why a symbol did not become a signal; finish() writes ONE summary line when
the picture changes (or at most once per interval otherwise), so a quiet
market does not fill the log. Every public method swallows its own errors:
a diagnostics bug can never stop a scan.
"""

import threading
import time

DEFAULT_INTERVAL_SECONDS = 3600


def direction_gate_cause(direction_15m, direction_5m, price, ema20, rsi):
    """
    Why the direction gate in signal_engine.analyze_symbol returned no
    direction, as (cause, detail). It mirrors the gate's rules only to
    EXPLAIN a rejection; the decision itself stays in analyze_symbol.
    Returns ("direction_ok", detail) when the gate would pass.
    """
    detail = (
        f"15m={direction_15m} 5m={direction_5m} "
        f"price_vs_ema20={'above' if price > ema20 else 'not_above'} "
        f"rsi={rsi:.1f}"
    )

    if direction_15m not in ("BULLISH", "BEARISH"):
        return "15m_trend_neutral", detail

    if direction_5m != direction_15m:
        return "5m_trend_not_aligned_with_15m", detail

    if direction_15m == "BULLISH":
        if not price > ema20:
            return "long_price_not_above_ema20", detail

        if not 50 < rsi < 70:
            return "long_rsi_outside_50_70", detail

        return "direction_ok", detail

    if not price < ema20:
        return "short_price_not_below_ema20", detail

    if not 30 < rsi < 50:
        return "short_rsi_outside_30_50", detail

    return "direction_ok", detail


class ScanDiagnostics:
    def __init__(self, interval=DEFAULT_INTERVAL_SECONDS, clock=time.monotonic):
        self.interval = interval
        self._clock = clock
        self._local = threading.local()
        self._lock = threading.Lock()
        self._last_key = None
        self._last_logged = None

    def start(self):
        try:
            self._local.entries = {}
        except Exception:
            pass

    def note(self, symbol, cause, detail=""):
        """Record one symbol's outcome for the scan running on this thread."""
        try:
            entries = getattr(self._local, "entries", None)

            if entries is not None:
                entries[str(symbol)] = (str(cause), str(detail))
        except Exception:
            pass

    def finish(self, logger, label="Crypto"):
        """Log one summary line, throttled. Never raises."""
        try:
            entries = getattr(self._local, "entries", None)
            self._local.entries = None

            if not entries:
                return False

            key = tuple(sorted((s, c) for s, (c, _d) in entries.items()))
            now = self._clock()

            with self._lock:
                unchanged = key == self._last_key
                recent = (
                    self._last_logged is not None
                    and now - self._last_logged < self.interval
                )

                if unchanged and recent:
                    return False

                self._last_key = key
                self._last_logged = now

            parts = [
                f"{symbol}={cause}" + (f" [{detail}]" if detail else "")
                for symbol, (cause, detail) in sorted(entries.items())
            ]
            logger.info(
                "%s scan diagnostics (logged when the picture changes, "
                "at least hourly): %s",
                label, " | ".join(parts),
            )
            return True
        except Exception:
            return False
