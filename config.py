"""
MarketScope central configuration.

Single source of truth for symbols, strategy constants and optional
runtime settings. Every environment variable that already existed
(TELEGRAM_BOT_TOKEN, TWELVE_DATA_API_KEY, DATABASE_PATH) keeps its name.
All new variables are OPTIONAL and have safe defaults.

The bot is PAPER TRADING ONLY. There is no order-execution code.
"""

import os


def _env_str(name, default=""):
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    return value.strip()


def _env_float(name, default):
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    try:
        return float(value)
    except ValueError:
        return default


def _env_int(name, default):
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    try:
        return int(value)
    except ValueError:
        return default


def _env_bool(name, default):
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _env_id_set(name):
    ids = set()
    for part in os.getenv(name, "").replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            ids.add(int(part))
        except ValueError:
            continue
    return frozenset(ids)


# ---------------------------------------------------------
# SAFETY: THE BOT IS PAPER TRADING ONLY
# ---------------------------------------------------------

AUTOMATIC_TRADING = False
PAPER_TRADING = True

# ---------------------------------------------------------
# MARKETS
# ---------------------------------------------------------

CRYPTO_SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]

# XAU/USD was listed in the previous config.py but was never enabled
# anywhere else (/status says "Gold: Not enabled"), so it is removed.
FOREX_SYMBOLS = [
    "EUR/USD",
    "GBP/USD",
    "EUR/GBP",
    "USD/CHF",
    "EUR/CHF",
]

# ---------------------------------------------------------
# STRATEGY CONSTANTS (unchanged from the audited version)
# ---------------------------------------------------------

MIN_SCORE = 80
ATR_MULTIPLIER = 1.5
RSI_PERIOD = 14
ATR_PERIOD = 14
EMA_PERIODS = [20, 50, 200]

TP1_R = 2.0
TP2_R = 3.0
TP3_R = 4.0
TP_MULTIPLES = (TP1_R, TP2_R, TP3_R)

# Realized-R model: the paper position is scaled out in equal thirds at
# TP1, TP2 and TP3. The stop is NOT moved after a target is hit.
TP_LEG_COUNT = 3

MIN_RISK_REWARD = 2.0

# Candles requested per timeframe for crypto. 1000 is the Binance maximum
# per call and lets EMA 200 settle (250 candles left it seed-dominated).
CRYPTO_CANDLE_LIMIT = 1000

# ---------------------------------------------------------
# TELEGRAM / SECURITY
# ---------------------------------------------------------

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TWELVE_DATA_API_KEY = os.getenv("TWELVE_DATA_API_KEY")

# Optional. Comma-separated Telegram chat/user ids allowed to run
# /scan, /scanforex and /testforex. Unset = commands stay open (the
# previous behaviour) and a warning is logged at startup.
ADMIN_CHAT_IDS = _env_id_set("ADMIN_CHAT_IDS")

# Minimum seconds between manual scans per market (protects API quota).
MANUAL_SCAN_COOLDOWN_SECONDS = _env_int("MANUAL_SCAN_COOLDOWN_SECONDS", 60)

# ---------------------------------------------------------
# DATABASE
# ---------------------------------------------------------

DEFAULT_DATABASE_PATH = "signals.db"

# Run additive migrations automatically at startup (after a verified
# backup). Set to "false" to refuse to start when migrations are pending.
DB_AUTO_MIGRATE = _env_bool("DB_AUTO_MIGRATE", True)

# ---------------------------------------------------------
# SIGNAL LIFECYCLE
# ---------------------------------------------------------

# How new paper signals are filled.
#   PENDING   (default) the signal is published as PENDING_ENTRY and becomes
#             ACTIVE only when a later closed candle shows the entry level
#             was reached before the expiry deadline. No position, and
#             therefore no TP/SL/loss, exists before that.
#   IMMEDIATE previous behaviour (position opened at publication). Kept only
#             as an emergency switch.
ENTRY_MODEL = os.getenv("ENTRY_MODEL", "PENDING").strip().upper()

if ENTRY_MODEL not in ("PENDING", "IMMEDIATE"):
    ENTRY_MODEL = "PENDING"

# How long a published signal may wait for its entry, counted from the
# publication time. PROVISIONAL values, see docs/ENTRY_EXPIRY.md.
ENTRY_VALIDITY_MINUTES = {
    "CRYPTO": _env_int("ENTRY_VALIDITY_MINUTES_CRYPTO", 15),
    "FOREX": _env_int("ENTRY_VALIDITY_MINUTES_FOREX", 30),
}

# If candle data for the validity window is still incomplete this long
# after the deadline, the signal is expired anyway (reason recorded).
EXPIRY_DATA_GRACE_MINUTES = {"CRYPTO": 10, "FOREX": 45}

# No new signal for the same market+symbol for this long after the
# previous one closed, expired or timed out. 0 disables the cooldown.
COOLDOWN_MINUTES = {
    "CRYPTO": _env_int("COOLDOWN_MINUTES_CRYPTO", 30),
    "FOREX": _env_int("COOLDOWN_MINUTES_FOREX", 30),
}

# An ACTIVE paper signal that has not hit stop or TP3 after this long is
# closed as TIMEOUT (marked at the last closed candle).
MAX_HOLD_MINUTES = {
    "CRYPTO": _env_int("MAX_HOLD_MINUTES_CRYPTO", 720),
    "FOREX": _env_int("MAX_HOLD_MINUTES_FOREX", 720),
}

# Alerts for candles older than this are flagged as delayed.
LATE_ALERT_MINUTES = {"CRYPTO": 10, "FOREX": 45}

# ---------------------------------------------------------
# COSTS (ASSUMPTIONS, NOT VERIFIED EXCHANGE DATA)
# ---------------------------------------------------------

# Binance spot taker fee is commonly quoted at 0.1% per side. This is an
# assumption used only for estimates; override with the env variable if
# your fee tier differs.
CRYPTO_FEE_RATE = _env_float("CRYPTO_FEE_RATE", 0.001)

# Optional hard cost filter: reject a crypto signal when
# (spread + round-trip fees) / risk_distance exceeds this value.
# None = disabled (default). It is not enabled by default because it
# would change the number of signals without statistical evidence.
_max_cost = _env_float("MAX_COST_TO_RISK", 0.0)
MAX_COST_TO_RISK = _max_cost if _max_cost > 0 else None

# Forex spread is not available from the paper feed. No value is invented:
# net-of-cost forex figures are reported as "not modelled".
FOREX_SPREAD_PIPS = None

# ---------------------------------------------------------
# STATISTICS
# ---------------------------------------------------------

# Below this many decided trades a win rate is shown as not meaningful.
MIN_SAMPLE_SIZE = 30

# ---------------------------------------------------------
# NETWORK
# ---------------------------------------------------------

BINANCE_PRIMARY_URL = _env_str(
    "BINANCE_PRIMARY_URL", "https://api.binance.com"
)
BINANCE_FALLBACK_URL = _env_str(
    "BINANCE_FALLBACK_URL", "https://data-api.binance.vision"
)

TWELVE_DATA_URL = "https://api.twelvedata.com/time_series"

# Twelve Data free plan: 8 requests/minute (as far as known; confirm on
# your plan page). Override with TWELVE_DATA_MAX_PER_MINUTE.
TWELVE_DATA_MAX_PER_MINUTE = _env_int("TWELVE_DATA_MAX_PER_MINUTE", 8)

HTTP_MAX_ATTEMPTS = _env_int("HTTP_MAX_ATTEMPTS", 4)
HTTP_BASE_DELAY = _env_float("HTTP_BASE_DELAY", 1.0)
HTTP_MAX_DELAY = _env_float("HTTP_MAX_DELAY", 30.0)


# =========================================================
# SHADOW RESEARCH (never affects public signals)
# =========================================================
#
# The shadow ledger records every valid candidate, including those the
# public Quality Score threshold rejects, together with regime, structure,
# entry-quality, exposure and cost context. Nothing here changes a public
# decision, and shadow rows are never sent to Telegram.

# OFF unless SHADOW_ENABLED is set to a true value. The ledger writes to the
# same database as the live signals, so it must never be switched on by a
# deployment that simply did not mention it. The isolated TEST service sets
# SHADOW_ENABLED=true explicitly; production activation needs a separate
# explicit approval and a retention policy.
SHADOW_ENABLED = _env_bool("SHADOW_ENABLED", False)
SHADOW_STRATEGY_VERSION = "legacy-v1"
SHADOW_MODULE_VERSION = 1

# Market regime (closed candles only). All thresholds are research
# defaults, not calibrated on data.
REGIME_LOOKBACK = 20
REGIME_ATR_BASELINE = 100
REGIME_HIGH_VOL_ATR_RATIO = 2.0
REGIME_TREND_EFFICIENCY = 0.35
REGIME_RANGE_EFFICIENCY = 0.20
REGIME_MIN_EMA_GAP_ATR = 0.5

# Market structure: a pivot needs this many candles on each side and is
# only known once the right-hand candles have closed.
STRUCTURE_PIVOT_STRENGTH = 3

# Entry quality
ENTRY_MAX_EXTENSION_ATR = 1.5
ENTRY_LATE_RUN_CANDLES = 5

# Correlation (computed from candle data, never invented)
CORRELATION_THRESHOLD = _env_float("CORRELATION_THRESHOLD", 0.7)
CORRELATION_MIN_BARS = 60
CORRELATION_WINDOW_MINUTES = 15

# Shadow cost ESTIMATES (not measured exchange or broker data)
SHADOW_CRYPTO_SPREAD_RATE = 0.0001
SHADOW_CRYPTO_SLIPPAGE_RATE = 0.0005
SHADOW_FOREX_SPREAD_PIPS = 1.0
SHADOW_FOREX_SLIPPAGE_PIPS = 0.2
SHADOW_FOREX_COMMISSION_PIPS = 0.0

# ---------------------------------------------------------
# EXPERIMENTAL 15M-ONLY STRATEGY (additive; LEGACY is unchanged)
# ---------------------------------------------------------
#
# STRATEGY_MODE=LEGACY (default) keeps the audited strategy exactly as it
# was. M15_ONLY switches the scanners to the experimental 15m-only
# strategy. All figures below are INITIAL EXPERIMENTAL parameters, not
# optimised and not validated.

STRATEGY_MODE = _env_str("STRATEGY_MODE", "LEGACY").upper()

if STRATEGY_MODE not in ("LEGACY", "M15_ONLY"):
    STRATEGY_MODE = "LEGACY"

M15_STRATEGY_ID = "M15_ONLY_V1"

# Telegram publication switch. "V1" (default, nothing changes) or
# "V1E1_PREVIEW": V1 still generates, registers and tracks its PAPER signals
# (the forward sample), but sends NOTHING to Telegram; only the gated
# "V1-E1 PREVIEW - PAPER ONLY" messages are sent. An unknown value falls back
# to V1 so a typo can never silence or change the Production bot.
PUBLISH_MODE = _env_str("PUBLISH_MODE", "V1").upper()
if PUBLISH_MODE not in ("V1", "V1E1_PREVIEW"):
    PUBLISH_MODE = "V1"
V2_PREVIEW_MAX_PER_DAY = _env_int("V2_PREVIEW_MAX_PER_DAY", 4)
V2_PREVIEW_STAND_DOWN = _env_bool("V2_PREVIEW_STAND_DOWN", False)
M15_TIMEFRAME_MINUTES = 15

# EMA200 needs history to settle; fewer closed 15m candles than this is
# INSUFFICIENT_DATA and never produces a signal.
M15_MIN_CANDLES = _env_int("M15_MIN_CANDLES", 250)

# Quality score threshold for the 15m-only score (0-100). NOT copied from
# the LEGACY threshold (MIN_SCORE) and not calibrated.
# NOTE (documented property, formula and gate unchanged): the direction
# gate already guarantees trend (25) and ema_position (10) = 35 points to
# EVERY candidate. A threshold of 70 therefore asks for 35 of the other 65
# points (Crypto), or 28 of the other 55 (Forex, 63 of 90 rescaled), i.e.
# it is less strict than the number suggests. Not calibrated.
M15_MIN_SCORE = _env_float("M15_MIN_SCORE", 70.0)

# Entry window. Parameters, not optimised.
M15_ENTRY_VALIDITY_MINUTES = _env_int("M15_ENTRY_VALIDITY_MINUTES", 15)
M15_MIN_REACTION_MINUTES = _env_int("M15_MIN_REACTION_MINUTES", 2)

# Hard direction gate (15m only).
M15_RSI_LONG = (50.0, 70.0)
M15_RSI_SHORT = (30.0, 50.0)

# Score components; the weights of the enabled components sum to 100.
M15_SCORE_WEIGHTS = {
    "trend": 25,            # 15m EMA20/50/200 alignment
    "ema_position": 10,     # close on the trade side of the 15m EMA20
    "ema_slope": 10,        # 15m EMA20 slope in the trade direction
    "rsi": 8,               # 15m RSI inside the healthy band
    "rsi_momentum": 7,      # 15m RSI change in the trade direction
    "volume": 10,           # 15m volume / SMA20 (Crypto only)
    "atr_quality": 15,      # 15m ATR as % of price
    "candle": 5,            # signal candle closed in the trade direction
    "extension": 10,        # distance from the 15m EMA20 in 15m ATR
}
M15_EMA_SLOPE_LOOKBACK = 3

# ATR% bands for the 15m ATR: (low, high) -> share of the weight.
M15_ATR_FULL = (0.15, 3.0)
M15_ATR_PARTIAL = ((0.08, 0.15), (3.0, 4.5))        # 2/3 of the weight
M15_ATR_MINIMAL = ((0.04, 0.08), (4.5, 6.0))        # 1/3 of the weight

# Extension from the EMA20 in ATR units.
M15_EXTENSION_FULL = 1.0
M15_EXTENSION_PARTIAL = 1.5

# Retries for the SAME closed 15m candle when the newest candle is not
# published yet or a request fails (1 attempt + this many retries, then the
# candle is closed as DATA_UNAVAILABLE and no more requests are made).
M15_DATA_RETRIES = 3
