# M15_ONLY Premium Signal Card

The M15_ONLY Telegram signal is sent as a picture (a "card") with a short
caption instead of the long text message. The card is built for every signal
from the registered payload; no price, score or indicator is typed into the
drawing code.

## Pieces

| File | Role |
|---|---|
| `signal_card.py` | `build_card_data()` (pure data model: every string shown) and `render_card()` (Pillow drawing). Variants: CRYPTO, FOREX, METALS (symbols XAU/XAG/XPT/XPD). Forex and metals never show Volume. Statuses: PENDING_ENTRY, ACTIVE, TP1-TP3, STOP_LOSS, EXPIRED, CANCELLED, TIMEOUT. |
| `notifications_15m.py` | The text message (kept as the fallback) and `format_m15_delivery()`, which returns the same text as a `str` that remembers its signal. |
| `main.py` | `m15_card_for()` and `send_m15_message()`: photo first, text fallback. |
| `assets/fonts/` | Inter (SIL Open Font License, licence file included). Fonts are bundled so the image never depends on the host's fonts. |

## Honesty rules

* A factor with zero points is shown as "no points", never as a negative
  signal. A missing value is "N/A".
* The picture contains no decorative chart: nothing in it can be mistaken
  for market data.
* Quality Score is a heuristic, not a probability of profit.

## Delivery and fallback

1. The card is rendered once per signal in a worker thread.
2. `send_photo` with an HTML caption (levels in `<code>` for copying).
3. Telegram rejects the caption markup: the photo is resent with a plain
   caption. Telegram rejects the photo: the text message is sent instead.
   Both are definite rejections, so nothing was delivered before.
4. A timeout or network error on the photo is UNKNOWN, exactly like the
   text message: it is never resent (at-most-once for ambiguous outcomes).
5. Pillow, a font or the renderer failing means the text message is sent.
6. `M15_SIGNAL_CARD=0` keeps the text message only (kill switch; the
   variable is optional and defaults to the card).

The outbox rules (two-minute reaction rule, `PENDING_ENTRY` gate, UNKNOWN
never resent, per-recipient state) are unchanged. A photo upload can take
longer than a text message; the time rule is checked before every attempt
and Telegram delay is not included.

## Dependency

`Pillow>=10,<14` was added to `requirements.txt`.
