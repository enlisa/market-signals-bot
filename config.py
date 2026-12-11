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
# SELECTIVE FILTERS AND QUALITY SCORE MODEL (see docs/SELECTIVE_SIGNALS.md)
# ---------------------------------------------------------

# "v2" scores only confirmations that are NOT already required by the
# entry gate (independent evidence). "legacy" restores the previous
# formula exactly, as an emergency switch. Quality Score is a ranking of
# setup quality, NOT a probability of profit.
SCORE_MODEL = _env_str("SCORE_MODEL", "v2").lower()

if SCORE_MODEL not in ("v2", "legacy"):
    SCORE_MODEL = "v2"

# Extra entry gates and duplicate rules for the existing 1m/5m/15m
# strategies. "false" restores the previous gates. Thresholds below are
# PROVISIONAL design values, not fitted to results.
SELECTIVE_FILTERS = _env_bool("SELECTIVE_FILTERS", True)

# Reject entries that are chasing: |price - EMA20(1m)| / ATR(1m).
MAX_EXTENSION_ATR = _env_float("MAX_EXTENSION_ATR", 1.5)

# Reject choppy trends: |EMA20 - EMA50| / ATR on the 15m chart must be at
# least this value (the EMA stack alone also passes in tight ranges).
MIN_TREND_SEPARATION_ATR = _env_float("MIN_TREND_SEPARATION_ATR", 0.5)

# Crypto only: the signal candle must show at least average volume.
MIN_VOLUME_RATIO_CRYPTO = _env_float("MIN_VOLUME_RATIO_CRYPTO", 1.0)

# Tracker rules (per market + symbol), minutes. 0 disables a rule.
REVERSAL_LOCKOUT_MINUTES = _env_int("REVERSAL_LOCKOUT_MINUTES", 60)
REPEAT_LEVEL_MINUTES = _env_int("REPEAT_LEVEL_MINUTES", 120)

# Same-direction repeat inside that window is a duplicate unless the new
# entry is at least this many previous risk distances beyond the old one.
REPEAT_LEVEL_RISK_MULTIPLE = _env_float("REPEAT_LEVEL_RISK_MULTIPLE", 1.0)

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


# ---------------------------------------------------------
# 4H PAPER STRATEGY (separate strategy, separate tables and reports)
# ---------------------------------------------------------
# Disabled by default so deploying this code changes nothing. Set
# FOURH_ENABLED=true to start the 4H scan and monitor jobs.
FOURH_ENABLED = _env_bool("FOURH_ENABLED", False)

# 4H candles are evaluated only after they are fully closed. Binance 4H
# candles open at 00/04/08/12/16/20 UTC; Twelve Data is requested in UTC.
FOURH_CANDLE_LIMIT = _env_int("FOURH_CANDLE_LIMIT", 500)
FOURH_MIN_CANDLES = 220

# Stop: beyond the pullback swing, padded by this many ATR(4H); the
# resulting risk must stay inside the ATR band or the setup is skipped.
FOURH_STOP_PAD_ATR = 0.25
FOURH_MIN_RISK_ATR = 1.0
FOURH_MAX_RISK_ATR = 3.0

# Targets in R (initial risk). Half the position closes at TP1, the stop
# then moves to entry, the other half targets TP2.
FOURH_TP1_R = 1.5
FOURH_TP2_R = 3.0
FOURH_TP1_FRACTION = 0.5

# A trade that has neither stopped nor reached TP2 after this many closed
# 4H candles is closed at that candle's close.
FOURH_MAX_HOLD_CANDLES = _env_int("FOURH_MAX_HOLD_CANDLES", 18)

# No new signal for the same market+symbol for this many 4H candles after
# the previous one closed (and no opposite signal for twice as long).
FOURH_COOLDOWN_CANDLES = _env_int("FOURH_COOLDOWN_CANDLES", 2)

# Open 4H paper signals allowed at once per market.
FOURH_MAX_OPEN_PER_MARKET = _env_int("FOURH_MAX_OPEN_PER_MARKET", 2)

# Cost ASSUMPTIONS (not verified market data). Per side, fraction of price.
FOURH_CRYPTO_FEE_RATE = _env_float("FOURH_CRYPTO_FEE_RATE", CRYPTO_FEE_RATE)
FOURH_CRYPTO_SLIPPAGE_RATE = _env_float("FOURH_CRYPTO_SLIPPAGE_RATE", 0.0005)

# Forex: assumed round-trip spread and per-side slippage, in pips.
FOURH_FOREX_SPREAD_PIPS = _env_float("FOURH_FOREX_SPREAD_PIPS", 1.0)
FOURH_FOREX_SLIPPAGE_PIPS = _env_float("FOURH_FOREX_SLIPPAGE_PIPS", 0.2)

# A 4H setup is skipped when estimated round-trip costs (fees, spread and
# slippage) would exceed this fraction of the initial risk (R).
FOURH_MAX_COST_R = 0.25
