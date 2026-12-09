"""Print real example notifications (uses the production formatters)."""
from datetime import datetime, timedelta, timezone

import config
import notifications as nt

NOW = datetime(2026, 12, 9, 14, 30, tzinfo=timezone.utc)


def sig(market, mode, direction="LONG", **extra):
    if market == "CRYPTO":
        base = dict(symbol="SOLUSDT", entry=60.81, stop_loss=60.71192,
                    tp1=61.00616, tp2=61.10424, tp3=61.20232)
        if direction == "SHORT":
            base.update(entry=60.81, stop_loss=60.90808, tp1=60.61384,
                        tp2=60.51576, tp3=60.41768)
    else:
        base = dict(symbol="EUR/USD", entry=1.08500, stop_loss=1.08400,
                    tp1=1.08700, tp2=1.08800, tp3=1.08900)
    base.update(market=market, direction=direction, entry_mode=mode,
                status="ACTIVE", tp1_hit=0, tp2_hit=0, tp3_hit=0,
                quality_score=84, rsi=58.4, spread=0.01, cost_to_risk=0.12)
    base.update(extra)
    return base


def ev(kind, s, when="2026-12-09T14:29:00+00:00", late=False):
    return {"type": kind, "signal": s, "event_time": when, "late": late}


def examples():
    config.ENTRY_MODEL = "PENDING"
    return [
        ("1. Crypto MARKET signal",
         nt.format_signal_message(sig("CRYPTO", "MARKET"), "CRYPTO")),
        ("2. Forex PAPER_REFERENCE signal",
         nt.format_signal_message(sig("FOREX", "PAPER_REFERENCE"), "FOREX")),
        ("3. LIMIT pending signal",
         nt.format_signal_message(sig("CRYPTO", "LIMIT"), "CRYPTO")),
        ("4. Entry activation",
         nt.format_event_message(ev("ENTRY_REACHED", sig("CRYPTO", "LIMIT")),
                                 now=NOW)),
        ("5a. TP1", nt.format_event_message(
            ev("TP1", sig("CRYPTO", "MARKET", tp1_hit=1)), now=NOW)),
        ("5b. TP2", nt.format_event_message(
            ev("TP2", sig("CRYPTO", "MARKET", tp1_hit=1, tp2_hit=1)),
            now=NOW)),
        ("5c. TP3 (confirmed closure)", nt.format_event_message(
            ev("TP3", sig("CRYPTO", "MARKET", tp1_hit=1, tp2_hit=1,
                          tp3_hit=1, status="CLOSED", result="TP3",
                          realized_r=3.0)), now=NOW)),
        ("6. Stop loss", nt.format_event_message(
            ev("STOP_LOSS", sig("CRYPTO", "MARKET", status="CLOSED",
                                result="SL", realized_r=-1.0)), now=NOW)),
        ("7. Break-even", nt.format_event_message(
            ev("STOP_LOSS", sig("FOREX", "PAPER_REFERENCE", tp1_hit=1,
                                status="CLOSED", result="SL",
                                realized_r=0.0)), now=NOW)),
        ("8. Expired entry", nt.format_event_message(
            ev("EXPIRED", sig("CRYPTO", "LIMIT", status="EXPIRED",
                              result="EXPIRED",
                              expiry_reason="entry_not_reached")),
            now=NOW)),
        ("9. Delayed alert", nt.format_event_message(
            ev("TP1", sig("FOREX", "PAPER_REFERENCE", tp1_hit=1),
               when="2026-12-09T13:20:00+00:00", late=True), now=NOW)),
    ]


if __name__ == "__main__":
    for title, text in examples():
        print(f"### {title}\n```html\n{text}\n```\n")
