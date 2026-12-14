"""
MarketScope Premium Signal Card (new module; nothing here is read by the
strategy, the scanners, the outbox rules or the database).

Two layers:

  build_card_data(signal, market, status)  pure data model. Every string and
      number that the picture shows is produced HERE from the signal payload
      and from `config`; nothing is hard-coded or estimated. A value that is
      missing from the payload is shown as "N/A" or left out.

  render_card(data)  draws exactly the strings of the data model with Pillow
      and returns PNG bytes. It contains no price, score or indicator value
      of its own.

The caller (main.py) falls back to the existing text message when the image
cannot be built (Pillow missing, font missing, any exception) or when
M15_SIGNAL_CARD=0.

Statuses understood by the data model: PENDING_ENTRY (wired to the outbox),
ACTIVE, TP1, TP2, TP3, STOP_LOSS, EXPIRED, CANCELLED, TIMEOUT. The image
never makes a profit claim: Quality Score is shown as a heuristic.
"""

import io
import os
import re
from pathlib import Path

import pandas as pd

import config
import explain_15m as ex
from notifications import format_price

FONT_DIR = Path(__file__).resolve().parent / "assets" / "fonts"
FONT_FILES = {
    "regular": "Inter-Regular.otf",
    "semibold": "Inter-SemiBold.otf",
    "bold": "Inter-Bold.otf",
    "bolditalic": "Inter-BoldItalic.otf",
}

WIDTH = 1200
HEIGHT = 1290
SCALE = 2                       # supersampling for smooth shapes

METAL_PREFIXES = ("XAU", "XAG", "XPT", "XPD")
QUOTE_SUFFIXES = ("USDT", "USDC", "BUSD", "USD", "EUR", "BTC", "ETH")

# status -> (label, sub label, tone)
STATUSES = {
    "PENDING_ENTRY": ("PENDING ENTRY", "(FIXED PRICE)", "amber"),
    "ACTIVE": ("ENTRY ACTIVATED", "", "green"),
    "TP1": ("TP1 REACHED", "", "green"),
    "TP2": ("TP2 REACHED", "", "green"),
    "TP3": ("TP3 REACHED", "", "green"),
    "STOP_LOSS": ("STOP LOSS", "", "red"),
    "EXPIRED": ("EXPIRED", "(NO POSITION)", "grey"),
    "CANCELLED": ("CANCELLED", "(NO POSITION)", "grey"),
    "TIMEOUT": ("TIMEOUT", "", "grey"),
}

REACHED = {
    "PENDING_ENTRY": (),
    "ACTIVE": ("entry",),
    "TP1": ("entry", "tp1"),
    "TP2": ("entry", "tp1", "tp2"),
    "TP3": ("entry", "tp1", "tp2", "tp3"),
    "STOP_LOSS": ("entry", "stop"),
    "EXPIRED": (),
    "CANCELLED": (),
    "TIMEOUT": ("entry",),
}


def card_enabled():
    """Kill switch: M15_SIGNAL_CARD=0 keeps the text-only message."""
    return os.getenv("M15_SIGNAL_CARD", "1").strip().lower() not in (
        "0", "false", "no", "off")


# ------------------------------------------------------------------
# Data model
# ------------------------------------------------------------------

def variant_of(signal, market):
    symbol = str(signal.get("symbol", "")).upper().replace("/", "")

    if str(market).upper() == "CRYPTO":
        return "CRYPTO"

    return "METALS" if symbol.startswith(METAL_PREFIXES) else "FOREX"


def base_asset(symbol, variant):
    symbol = str(symbol).upper().replace("/", "").replace("_", "")

    if variant == "CRYPTO":
        for suffix in QUOTE_SUFFIXES:
            if symbol.endswith(suffix) and len(symbol) > len(suffix):
                return symbol[:-len(suffix)]

    return symbol[:3] if symbol else "?"


def _utc(value):
    try:
        return pd.Timestamp(value).tz_convert("UTC").strftime(
            "%Y-%m-%d %H:%M:%S UTC")
    except (TypeError, ValueError):
        return "N/A"


def _hm(value):
    try:
        return pd.Timestamp(value).tz_convert("UTC").strftime("%H:%M")
    except (TypeError, ValueError):
        return None


def _percent_of_entry(signal, level):
    entry, other = ex._num(signal.get("entry")), ex._num(signal.get(level))

    if entry is None or other is None or entry <= 0:
        return None

    return abs(other - entry) / entry * 100.0


def _price(value):
    number = ex._num(value)

    return "N/A" if number is None else format_price(number)


def reason_rows(signal, breakdown, crypto):
    """(state, text) rows; state is ok / none / na. Neutral wording."""
    direction = str(signal.get("direction", "")).upper()
    trend = str(signal.get("trend_15m") or "").lower()
    rows = []

    def row(key, ok_text, none_text, na_text):
        got = ex.points(breakdown, key)

        if got is None:
            rows.append(("na", na_text))
        elif got > 1e-9:
            rows.append(("ok", ok_text))
        else:
            rows.append(("none", none_text))

    row("trend", f"Trend: aligned (15M {trend})" if trend
        else "Trend: aligned", "Trend: no points", "Trend: N/A")
    row("ema_position", "EMA20: close on trade side",
        "EMA20 position: no points", "EMA20 position: N/A")
    row("ema_slope", "EMA slope: in trade direction",
        "EMA slope: no points", "EMA slope: N/A")
    row("rsi", "RSI: inside scoring band", "RSI band: no points",
        "RSI band: N/A")
    row("rsi_momentum", "RSI momentum: in trade direction",
        "RSI momentum: no points", "RSI momentum: N/A")

    if crypto:
        ratio = ex._num(signal.get("volume_ratio"))
        got = ex.points(breakdown, "volume")
        label = ("Volume" if ratio is None else f"Volume: {ratio:.2f}×"
                 " SMA20")

        if got is None or ratio is None:
            rows.append(("na", "Volume: N/A"))
        elif got > 1e-9:
            rows.append(("ok", label))
        else:
            rows.append(("none", f"{label} (no points)"))

    row("candle", "Candle: closed in trade direction",
        "Candle: no points", "Candle: N/A")

    got = ex.points(breakdown, "extension")
    full = ex.weight("extension")

    if got is not None and got > 1e-9 and full is not None:
        near = (config.M15_EXTENSION_FULL if got >= full - 1e-9
                else config.M15_EXTENSION_PARTIAL)
        rows.append(("ok", f"Extension: within {near:g} ATR of EMA20"))
    elif got is None:
        rows.append(("na", "Extension: N/A"))
    else:
        rows.append(("none", "Extension: no points"))

    return rows


def build_card_data(signal, market, status="PENDING_ENTRY"):
    status = str(status).upper()

    if status not in STATUSES:
        raise ValueError(f"Unknown card status: {status}")

    market = str(market).upper()
    variant = variant_of(signal, market)
    crypto = variant == "CRYPTO"
    direction = str(signal["direction"]).upper()
    breakdown = ex.breakdown_of(signal)
    lo, hi = ex.gate_for(direction)
    label, sub, tone = STATUSES[status]

    trend = str(signal.get("trend_15m") or "").upper() or "N/A"
    rsi = ex._num(signal.get("rsi"))
    atr_pct = ex._num(signal.get("atr_percent"))
    atr_pts = ex.points(breakdown, "atr_quality")
    atr_full = ex.weight("atr_quality")
    score = ex._num(signal.get("quality_score"))
    threshold = float(config.M15_MIN_SCORE)

    tp_multiples = tuple(signal.get("tp_multiples", config.TP_MULTIPLES))
    atr_multiple = float(signal.get("atr_multiplier", config.ATR_MULTIPLIER))
    rr = signal.get("risk_reward", tp_multiples[-1])
    stop_pct = _percent_of_entry(signal, "stop_loss")
    reached = REACHED[status]

    def level(key, name, field, chip, tone_):
        return {"key": key, "name": name, "price": _price(signal.get(field)),
                "chip": chip, "tone": tone_, "reached": key in reached}

    levels = [
        level("entry", "Entry", "entry", "", "neutral"),
        level("stop", "Stop Loss", "stop_loss",
              "N/A" if stop_pct is None else f"{stop_pct:.2f}%", "red"),
    ]

    for index, name in enumerate(("tp1", "tp2", "tp3")):
        mult = tp_multiples[index] if index < len(tp_multiples) else None
        levels.append(level(name, name.upper(), name,
                            "" if mult is None else f"{mult:g}R", "green"))

    deadline = _hm(signal.get("valid_until"))
    verb = "up to" if direction == "LONG" else "down to"

    return {
        "brand": "MARKETSCOPE",
        "tagline": "TRADING SIGNAL",
        "variant": variant,
        "badge": f"{variant} · 15M",
        "strategy": f"{signal.get('strategy', '')} (EXPERIMENTAL)",
        "symbol": str(signal.get("symbol", "?")),
        "base": base_asset(signal.get("symbol", "?"), variant),
        "direction": direction,
        "direction_tone": "green" if direction == "LONG" else "red",
        "status": status,
        "status_label": label,
        "status_sub": sub,
        "status_tone": tone,
        "analysis": {
            "trend": trend,
            "trend_tone": ("green" if trend == "BULLISH" else
                           "red" if trend == "BEARISH" else "grey"),
            "rsi": "N/A" if rsi is None else f"{rsi:.2f}",
            "rsi_zone": f"({lo:g} – {hi:g})",
            "atr": "N/A" if atr_pct is None else f"{atr_pct:.2f}%",
            "atr_points": ("" if atr_pts is None or atr_full is None else
                           f"(+{atr_pts:g} / {atr_full:g})"),
        },
        "score": {
            "value": "N/A" if score is None else f"{score:g}",
            "max": "/100",
            "fraction": (0.0 if score is None
                         else max(0.0, min(1.0, score / 100.0))),
            "threshold": threshold,
            "threshold_fraction": max(0.0, min(1.0, threshold / 100.0)),
            "passed": score is not None and score >= threshold - 1e-9,
            "note": (f"≥ {threshold:g}  MINIMUM (PASSED)"
                     if score is not None and score >= threshold - 1e-9
                     else f"≥ {threshold:g}  MINIMUM (NOT MET)"),
            "normalised": ex.score_note_lines(signal, breakdown),
        },
        "levels": levels,
        "reasons": reason_rows(signal, breakdown, crypto),
        "rr": f"1 : {float(rr):g}",
        "stop_distance": ("N/A" if stop_pct is None
                          else f"{stop_pct:.2f}%"),
        "stop_note": f"(SL = {atr_multiple:g} × ATR)",
        "created": _utc(signal.get("time")),
        "valid_until": _utc(signal.get("valid_until")),
        "invalidation": [
            (f"Expires at {deadline} UTC if entry is not reached."
             if deadline else "Expires at the deadline if entry is not "
             "reached."),
            "Cancelled with no position if stop is hit before entry.",
        ],
        "entry_verb": verb,
        "footer": "PAPER ONLY",
        "footer_sub": "No automatic trading.",
        "disclaimer": "Quality Score is a heuristic, not a probability "
                      "of profit.",
        "reached": list(reached),
    }


def card_caption(signal, market, status="PENDING_ENTRY"):
    """Short HTML caption sent with the picture (copyable levels)."""
    from notifications import _header, bold, esc, DIRECTION_BADGE

    data = build_card_data(signal, market, status)
    arrow = DIRECTION_BADGE.get(data["direction"], data["direction"])
    lines = [_header(market), bold(f"{data['symbol']} · {arrow}"),
             bold(f"{data['status_label']} {data['status_sub']}".strip())]

    for level in data["levels"]:
        lines.append(f"{esc(level['name'])}: <code>{esc(level['price'])}"
                     "</code>")

    lines.append(f"⌛ Valid until: {esc(data['valid_until'])}")
    lines.append(
        f"⏱ Sent only while at least {config.M15_MIN_REACTION_MINUTES:g}"
        " min remain; Telegram delay is not included and no reaction time "
        "is guaranteed.")
    lines.append(esc(f"{data['footer']} — {data['footer_sub']} "
                     f"{data['disclaimer']}"))

    return "\n".join(lines)


def card_texts(data):
    """Every string the picture shows (used by tests)."""
    texts = []

    def walk(value):
        if isinstance(value, str):
            texts.append(value)
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                walk(item)

    walk(data)

    return texts


# ------------------------------------------------------------------
# Rendering
# ------------------------------------------------------------------

PALETTE = {
    "bg_top": (4, 10, 26), "bg_bottom": (9, 22, 48),
    "panel": (9, 20, 44), "panel_edge": (28, 92, 128),
    "text": (240, 245, 255), "muted": (150, 170, 200),
    "cyan": (40, 200, 255), "teal": (28, 215, 190),
    "green": (40, 220, 110), "green_dark": (12, 74, 40),
    "red": (235, 64, 72), "red_dark": (92, 20, 28),
    "amber": (250, 190, 40), "amber_dark": (150, 100, 10),
    "grey": (120, 132, 150), "grey_dark": (48, 58, 76),
    "navy": (14, 32, 70),
}


class _Fonts:
    def __init__(self):
        self.cache = {}

    def get(self, weight, size):
        from PIL import ImageFont

        key = (weight, int(round(size * SCALE)))

        if key not in self.cache:
            path = FONT_DIR / FONT_FILES[weight]

            if not path.is_file():                # never a system look-alike
                raise FileNotFoundError(f"Card font missing: {path.name}")

            self.cache[key] = ImageFont.truetype(str(path), key[1])

        return self.cache[key]


class _Canvas:
    """Thin wrapper: logical pixels in, supersampled drawing out."""

    def __init__(self):
        from PIL import Image, ImageDraw
        import numpy as np

        self.Image, self.ImageDraw = Image, ImageDraw
        self.fonts = _Fonts()
        top = np.array(PALETTE["bg_top"], dtype=float)
        bottom = np.array(PALETTE["bg_bottom"], dtype=float)
        ramp = np.linspace(0.0, 1.0, HEIGHT * SCALE)[:, None, None]
        base = top * (1 - ramp) + bottom * ramp
        base = np.repeat(base, WIDTH * SCALE, axis=1)
        self.img = Image.fromarray(base.astype("uint8"), "RGB")
        self.draw = ImageDraw.Draw(self.img, "RGBA")
        self.drawn = []

    # -- geometry ----------------------------------------------------
    def s(self, *values):
        out = tuple(int(round(v * SCALE)) for v in values)

        return out if len(out) > 1 else out[0]

    def box(self, x0, y0, x1, y1):
        return self.s(x0, y0, x1, y1)

    # -- shapes ------------------------------------------------------
    def rrect(self, box, radius, fill=None, outline=None, width=2):
        self.draw.rounded_rectangle(
            self.box(*box), radius=self.s(radius), fill=fill,
            outline=outline, width=self.s(width))

    def gradient_rrect(self, box, radius, top, bottom, outline=None,
                       width=2):
        import numpy as np

        x0, y0, x1, y1 = self.box(*box)
        w, h = x1 - x0, y1 - y0
        ramp = np.linspace(0.0, 1.0, h)[:, None, None]
        top_a = np.array(top, dtype=float)
        bottom_a = np.array(bottom, dtype=float)
        pixels = (top_a * (1 - ramp) + bottom_a * ramp)
        pixels = np.repeat(pixels, w, axis=1).astype("uint8")
        layer = self.Image.fromarray(pixels, "RGB")
        mask = self.Image.new("L", (w, h), 0)
        self.ImageDraw.Draw(mask).rounded_rectangle(
            (0, 0, w - 1, h - 1), radius=self.s(radius), fill=255)
        self.img.paste(layer, (x0, y0), mask)

        if outline:
            self.rrect(box, radius, outline=outline, width=width)

    def glow(self, boxes, color, radius=7):
        from PIL import ImageFilter

        layer = self.Image.new("RGBA", self.img.size, (0, 0, 0, 0))
        d = self.ImageDraw.Draw(layer)

        for box, rad in boxes:
            d.rounded_rectangle(self.box(*box), radius=self.s(rad),
                                outline=color + (150,), width=self.s(4))

        layer = layer.filter(ImageFilter.GaussianBlur(self.s(radius)))
        self.img.paste(layer.convert("RGB"), (0, 0), layer.split()[3])
        self.draw = self.ImageDraw.Draw(self.img, "RGBA")

    def polygon(self, points, fill):
        self.draw.polygon([self.s(*p) for p in points], fill=fill)

    def line(self, points, fill, width=3):
        self.draw.line([self.s(*p) for p in points], fill=fill,
                       width=self.s(width), joint="curve")

    def circle(self, cx, cy, r, fill=None, outline=None, width=2):
        self.draw.ellipse(self.s(cx - r, cy - r, cx + r, cy + r),
                          fill=fill, outline=outline, width=self.s(width))

    # -- text --------------------------------------------------------
    def font(self, weight, size):
        return self.fonts.get(weight, size)

    def width(self, text, weight, size):
        return self.font(weight, size).getlength(text) / SCALE

    def fit(self, text, weight, size, max_width, minimum=20):
        while size > minimum and self.width(text, weight, size) > max_width:
            size -= 1

        return size

    def text(self, x, y, text, weight="regular", size=26,
             fill=PALETTE["text"], anchor="la", max_width=None):
        text = str(text)

        if max_width:
            size = self.fit(text, weight, size, max_width)

        self.drawn.append(text)
        self.draw.text(self.s(x, y), text, font=self.font(weight, size),
                       fill=fill, anchor=anchor)

        return size

    def spaced(self, x, y, text, weight, size, fill, spacing):
        self.drawn.append(str(text))
        cursor = x

        for ch in str(text):
            self.draw.text(self.s(cursor, y), ch,
                           font=self.font(weight, size), fill=fill,
                           anchor="la")
            cursor += self.width(ch, weight, size) + spacing

    def png(self):
        out = self.img.resize((WIDTH, HEIGHT), self.Image.LANCZOS)
        buffer = io.BytesIO()
        out.save(buffer, "PNG")

        return buffer.getvalue()


def _tone(name):
    return {"green": PALETTE["green"], "red": PALETTE["red"],
            "amber": PALETTE["amber"], "grey": PALETTE["grey"],
            "neutral": PALETTE["cyan"]}[name]


def _panel(c, box, title=None, icon=None):
    c.rrect(box, 22, fill=PALETTE["panel"] + (215,),
            outline=PALETTE["panel_edge"], width=2)

    if title:
        x0, y0 = box[0], box[1]
        c.text(x0 + 70, y0 + 20, title, "bold", 30, PALETTE["text"])

        if icon:
            icon(c, x0 + 40, y0 + 40)

        c.line([(x0 + 2, y0 + 70), (box[2] - 2, y0 + 70)],
               PALETTE["panel_edge"] + (120,), 2)


# -- small icons --------------------------------------------------------

def _icon_search(c, x, y):
    c.circle(x - 4, y - 4, 12, outline=PALETTE["cyan"], width=4)
    c.line([(x + 5, y + 5), (x + 16, y + 16)], PALETTE["cyan"], 5)


def _icon_target(c, x, y):
    c.circle(x, y, 17, outline=PALETTE["cyan"], width=3)
    c.circle(x, y, 8, outline=PALETTE["cyan"], width=3)
    c.circle(x, y, 2, fill=PALETTE["cyan"])


def _icon_list(c, x, y):
    c.rrect((x - 14, y - 18, x + 14, y + 18), 5, outline=PALETTE["cyan"],
            width=3)

    for dy in (-7, 1, 9):
        c.line([(x - 7, y + dy), (x + 7, y + dy)], PALETTE["cyan"], 3)


def _icon_stack(c, x, y):
    for dy in (-10, 0, 10):
        c.rrect((x - 16, y + dy - 5, x + 16, y + dy + 5), 5,
                outline=PALETTE["cyan"], width=3)


def _icon_info(c, x, y):
    c.circle(x, y, 17, fill=PALETTE["cyan"])
    c.line([(x, y - 2), (x, y + 9)], PALETTE["navy"], 4)
    c.circle(x, y - 8, 2.5, fill=PALETTE["navy"])


def _check(c, x, y):
    c.circle(x, y, 15, fill=PALETTE["green"])
    c.line([(x - 7, y), (x - 2, y + 6), (x + 8, y - 6)], (255, 255, 255), 4)


def _cross(c, x, y, state):
    c.circle(x, y, 15, fill=PALETTE["grey"])
    mark = (255, 255, 255)
    c.line([(x - 6, y - 6), (x + 6, y + 6)], mark, 4)
    c.line([(x + 6, y - 6), (x - 6, y + 6)], mark, 4)


def _na(c, x, y):
    c.circle(x, y, 15, outline=PALETTE["grey"], width=3)
    c.line([(x - 6, y), (x + 6, y)], PALETTE["grey"], 4)


def _arrow(c, x, y, direction, color, size=18):
    """Diagonal arrow: LONG up-right, SHORT down-right."""
    dy = -1 if direction == "LONG" else 1
    tip = (x + size, y + dy * size)
    c.line([(x - size, y - dy * size), tip], color, 7)
    c.polygon([tip, (tip[0] - 15, tip[1] - dy * 2),
               (tip[0] - 2, tip[1] - dy * 15)], color)


def _logo(c, x, y):
    for index, height in enumerate((26, 44, 64)):
        left = x + index * 26
        c.polygon([(left, y + 64), (left + 18, y + 64 - height - 4),
                   (left + 30, y + 64 - height - 4), (left + 12, y + 64)],
                  PALETTE["cyan"] if index else (30, 110, 220))


def _background_art(c):
    """A soft light only: decoration, never market data."""
    c.glow([((700, -40, 1260, 330), 160)], (30, 90, 200), radius=40)


# -- sections ------------------------------------------------------------

def _header(c, data):
    _logo(c, 40, 24)
    c.text(145, 18, "MARKET", "bolditalic", 62, PALETTE["text"])
    offset = c.width("MARKET", "bolditalic", 62)
    c.text(145 + offset, 18, "SCOPE", "bolditalic", 62, PALETTE["cyan"])
    c.spaced(148, 92, data["tagline"], "regular", 26, PALETTE["muted"], 9)
    c.rrect((830, 24, 1175, 84), 18, fill=PALETTE["teal"] + (30,),
            outline=PALETTE["teal"], width=3)
    c.text(1002, 54, data["badge"], "bold", 34, PALETTE["text"],
           anchor="mm", max_width=315)
    c.text(1175, 98, data["strategy"], "regular", 24, PALETTE["text"],
           anchor="ra", max_width=345)


def _symbol_row(c, data):
    c.rrect((40, 140, 140, 240), 22, fill=PALETTE["navy"] + (255,),
            outline=PALETTE["panel_edge"], width=3)
    c.text(90, 190, data["base"], "bold", 36, PALETTE["text"],
           anchor="mm", max_width=84)
    c.text(172, 190, data["symbol"], "bold", 84, PALETTE["text"],
           anchor="lm", max_width=620)
    tone = data["direction_tone"]
    dark = PALETTE["red_dark"] if tone == "red" else PALETTE["green_dark"]
    c.gradient_rrect((32, 262, 410, 340), 22, _tone(tone), dark,
                     outline=(255, 255, 255, 90), width=2)
    _arrow(c, 92, 301, data["direction"], (255, 255, 255))
    c.text(150, 301, data["direction"], "bold", 56, (255, 255, 255),
           anchor="lm")
    tone = data["status_tone"]
    dark = {"amber": PALETTE["amber_dark"], "green": PALETTE["green_dark"],
            "red": PALETTE["red_dark"], "grey": PALETTE["grey_dark"]}[tone]
    light = _tone(tone)
    c.gradient_rrect((430, 262, 800, 340), 22, light, dark,
                     outline=(255, 255, 255, 90), width=2)
    text_color = (20, 14, 0) if tone == "amber" else (255, 255, 255)

    if data["status_sub"]:
        c.text(615, 287, data["status_label"], "bold", 34, text_color,
               anchor="mm", max_width=340)
        c.text(615, 320, data["status_sub"], "semibold", 25, text_color,
               anchor="mm")
    else:
        c.text(615, 301, data["status_label"], "bold", 36, text_color,
               anchor="mm", max_width=340)


def _analysis(c, data):
    box = (20, 365, 740, 585)
    _panel(c, box, "MARKET ANALYSIS (15M)", _icon_search)
    a = data["analysis"]
    columns = ((140, "TREND", a["trend"], "", _tone(a["trend_tone"])),
               (380, "RSI", a["rsi"], a["rsi_zone"], PALETTE["text"]),
               (620, "ATR", a["atr"], a["atr_points"], PALETTE["text"]))

    for index, (x, label, value, sub, color) in enumerate(columns):
        c.text(x, 450, label, "semibold", 25, PALETTE["muted"],
               anchor="ma")
        c.text(x, 480, value, "bold", 46 if index else 42, color,
               anchor="ma", max_width=215)
        c.text(x, 538, sub, "regular", 25, PALETTE["muted"], anchor="ma")

        if index:
            c.line([(x - 120, 440), (x - 120, 548)],
                   PALETTE["panel_edge"] + (160,), 2)


def _score(c, data):
    box = (765, 365, 1180, 585)
    _panel(c, box)
    _icon_target(c, 806, 402)
    c.text(845, 385, "QUALITY SCORE", "bold", 29, PALETTE["text"])
    s = data["score"]
    color = PALETTE["green"] if s["passed"] else PALETTE["amber"]
    value_w = c.width(s["value"], "bold", 84)
    max_w = c.width(s["max"], "bold", 40)
    left = 972 - (value_w + 8 + max_w) / 2
    c.text(left, 500, s["value"], "bold", 84, color, anchor="ls")
    c.text(left + value_w + 8, 500, s["max"], "bold", 40, PALETTE["text"],
           anchor="ls")
    bar = (790, 518, 1155, 534)
    c.rrect(bar, 9, fill=PALETTE["grey_dark"])
    right = bar[0] + (bar[2] - bar[0]) * s["fraction"]

    if right > bar[0] + 10:
        c.rrect((bar[0], bar[1], right, bar[3]), 9, fill=color)

    tick = bar[0] + (bar[2] - bar[0]) * s["threshold_fraction"]
    c.line([(tick, bar[1] - 6), (tick, bar[3] + 6)], (255, 255, 255), 3)
    c.text(972, 546, s["note"], "semibold", 24, color, anchor="ma",
           max_width=385)


def _setup(c, data):
    box = (20, 610, 640, 1010)
    _panel(c, box, "TRADE SETUP", _icon_stack)
    top = 640 + 52

    for index, level in enumerate(data["levels"]):
        y0 = top + index * 64
        y1 = y0 + 52
        tone = level["tone"]
        fill = {"red": PALETTE["red_dark"], "green": PALETTE["green_dark"],
                "neutral": PALETTE["navy"]}[tone]
        edge = {"red": PALETTE["red"], "green": PALETTE["green"],
                "neutral": PALETTE["cyan"]}[tone]
        c.rrect((38, y0, 622, y1), 12, fill=fill + (230,),
                outline=edge, width=2)
        mid = (y0 + y1) / 2

        if level["reached"] and level["key"] == "stop":
            _cross(c, 72, mid, "none")
        elif level["reached"] and level["key"] != "entry":
            _check(c, 72, mid)
        else:
            c.circle(72, mid, 15, outline=edge, width=3)
            c.circle(72, mid, 5, fill=edge)

        c.text(106, mid, level["name"], "semibold", 30, PALETTE["text"],
               anchor="lm")
        c.text(288, mid, level["price"], "bold", 36, PALETTE["text"],
               anchor="lm", max_width=204)

        if level["chip"]:
            c.rrect((500, y0 + 8, 608, y1 - 8), 10, fill=fill + (255,),
                    outline=edge, width=2)
            c.text(554, mid, level["chip"], "bold", 28, edge, anchor="mm",
                   max_width=96)


def _reasons(c, data):
    box = (665, 610, 1180, 1010)
    _panel(c, box, "KEY REASONS", _icon_list)

    for index, (state, text) in enumerate(data["reasons"][:8]):
        y = 700 + index * 38
        {"ok": _check, "none": lambda cc, x, yy: _cross(cc, x, yy, "none"),
         "na": _na}[state](c, 700, y)
        c.text(730, y, text, "regular", 27,
               PALETTE["text"] if state == "ok" else PALETTE["muted"],
               anchor="lm", max_width=432)


def _risk(c, data):
    box = (20, 1030, 660, 1150)
    _panel(c, box)
    c.text(60, 1046, "RISK / REWARD", "bold", 26, PALETTE["text"])
    c.text(60, 1078, data["rr"], "bold", 56, PALETTE["green"])
    c.line([(280, 1046), (280, 1136)], PALETTE["panel_edge"], 2)
    c.text(305, 1046, "STOP DISTANCE", "bold", 26, PALETTE["text"])
    size = c.text(305, 1076, data["stop_distance"], "bold", 38,
                  PALETTE["amber"], max_width=150)
    c.text(305 + c.width(data["stop_distance"], "bold", size) + 12, 1098,
           "of entry", "regular", 26, PALETTE["text"], anchor="lm")
    c.text(305, 1118, data["stop_note"], "regular", 22, PALETTE["muted"],
           anchor="la")


def _times(c, data):
    box = (685, 1030, 1180, 1150)
    _panel(c, box)
    c.circle(722, 1090, 22, outline=PALETTE["amber"], width=4)
    c.line([(722, 1090), (722, 1075)], PALETTE["amber"], 4)
    c.line([(722, 1090), (733, 1096)], PALETTE["amber"], 4)
    c.text(760, 1066, "Created:", "regular", 23, PALETTE["muted"],
           anchor="lm")
    c.text(1165, 1066, data["created"], "regular", 25, PALETTE["text"],
           anchor="rm", max_width=270)
    c.text(760, 1114, "Valid until:", "regular", 23, PALETTE["muted"],
           anchor="lm")
    c.text(1165, 1114, data["valid_until"], "bold", 25, PALETTE["amber"],
           anchor="rm", max_width=270)


def _footer(c, data):
    box = (20, 1165, 1180, 1270)
    _panel(c, box)
    _icon_info(c, 62, 1217)
    c.text(100, 1217, "INVALIDATION", "bold", 29, PALETTE["text"],
           anchor="lm")
    for index, line in enumerate(data["invalidation"]):
        c.text(335, 1198 + index * 38, f"•  {line}", "regular", 24,
               PALETTE["text"], anchor="lm", max_width=640)
    c.line([(972, 1182), (972, 1254)], PALETTE["panel_edge"], 2)
    c.text(1076, 1203, data["footer"], "bold", 32, PALETTE["text"],
           anchor="mm", max_width=190)
    c.text(1076, 1240, data["footer_sub"], "regular", 22, PALETTE["muted"],
           anchor="mm", max_width=190)


def render_card(data, recorder=None):
    """PNG bytes for a data model. Raises on any rendering problem."""
    c = _Canvas()
    c.glow([((20, 365, 740, 585), 22), ((765, 365, 1180, 585), 22),
            ((20, 610, 640, 1010), 22), ((665, 610, 1180, 1010), 22)],
           PALETTE["cyan"])
    _background_art(c)
    _header(c, data)
    _symbol_row(c, data)
    _analysis(c, data)
    _score(c, data)
    _setup(c, data)
    _reasons(c, data)
    _risk(c, data)
    _times(c, data)
    _footer(c, data)

    if recorder is not None:
        recorder.extend(c.drawn)

    return c.png()


def render_signal_card(signal, market, status="PENDING_ENTRY"):
    return render_card(build_card_data(signal, market, status))
