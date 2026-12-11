"""
Historical 1-minute candle collector for the shadow validation workflow.

MANUAL tool. It never touches the production database, Telegram, the
scanners or any signal logic. PAPER TRADING ONLY.

    python market_data_collector.py crypto --out-dir ./candles --days 30
    python market_data_collector.py forex  --out-dir ./candles --days 7
    python market_data_collector.py crypto --out-dir ./candles --incremental

Output: one CSV per instrument, named exactly as shadow_validate.py reads
them (CRYPTO_BTCUSDT.csv, FOREX_EURUSD.csv) with the columns
open_time,open,high,low,close,volume, open_time in UTC ISO-8601, plus
manifest.json (instrument, range, source, SHA-256, quality report).

Rules
  * only CLOSED candles; the current unfinished minute is never written;
  * nothing is ever invented: gaps stay gaps and are reported, weekends
    and holidays are not filled;
  * duplicates keep the last copy and are counted; invalid OHLC rows are
    dropped and counted;
  * an existing dataset is never overwritten without --overwrite --yes;
  * --incremental appends only newer candles and refuses if the file was
    changed since the manifest was written or the provider now disagrees
    with a candle that is already stored;
  * API keys are read from the environment, never printed or stored.

Environment
  TWELVE_DATA_API_KEY            required for forex (never logged)
  TWELVE_DATA_MAX_PER_MINUTE     optional, request limit (default 8)
  BINANCE_PRIMARY_URL / BINANCE_FALLBACK_URL, HTTP_MAX_ATTEMPTS,
  HTTP_BASE_DELAY, HTTP_MAX_DELAY   optional, same as the bot
"""

import argparse
import hashlib
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

import config
from http_client import ApiError, RateLimiter, request_json

TOOL_VERSION = 1
ONE_MINUTE = pd.Timedelta(minutes=1)
COLUMNS = ["open_time", "open", "high", "low", "close", "volume"]

BINANCE_PAGE = 1000
TWELVE_PAGE = 5000
MAX_PAGES_GUARD = 100_000
MAX_GAP_LIST = 50
DEFAULT_MAX_FOREX_REQUESTS = 200

CRYPTO_SOURCE = "Binance spot klines (/api/v3/klines, 1m)"
FOREX_SOURCE = "Twelve Data time_series (1min, timezone=UTC)"

# Exit codes
EXIT_OK, EXIT_REFUSED, EXIT_INCOMPLETE = 0, 2, 4


class CollectorError(Exception):
    """Unsafe request or unusable provider response."""


class ExistingDatasetError(CollectorError):
    """A dataset already exists and no explicit permission was given."""


# ---------------------------------------------------------------------
# Time helpers (everything is UTC)
# ---------------------------------------------------------------------

def to_utc(value):
    """Any timestamp-like value -> tz-aware UTC Timestamp (naive = UTC)."""
    stamp = pd.Timestamp(value)

    if stamp.tzinfo is None:
        return stamp.tz_localize("UTC")

    return stamp.tz_convert("UTC")


def parse_times(values):
    """
    Series of timestamps -> UTC. Naive text is UTC, offsets are converted.
    A bulk parse is tried first; entries it cannot read (mixed formats)
    are retried one by one, and only then become NaT.
    """
    series = pd.Series(values)
    parsed = pd.to_datetime(series, utc=True, errors="coerce")

    for index in parsed[parsed.isna() & series.notna()].index:
        try:
            parsed.at[index] = to_utc(series.at[index])
        except (ValueError, TypeError):
            pass

    return parsed


def now_utc():
    return pd.Timestamp(datetime.now(timezone.utc))


def last_closed_minute_end(now=None):
    """Exclusive upper bound: candles must OPEN before this to be closed."""
    return to_utc(now or now_utc()).floor("min")


def file_name(market, symbol):
    return f"{market.upper()}_{symbol.upper().replace('/', '')}.csv"


def sha256_file(path):
    digest = hashlib.sha256()

    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)

    return digest.hexdigest()


# ---------------------------------------------------------------------
# Cleaning and quality report
# ---------------------------------------------------------------------

def clean(frame, end_exclusive):
    """
    Returns (clean_frame, counts). Order of operations: parse, drop
    unparseable, drop unfinished candles, count duplicates, drop invalid
    OHLC. Nothing is ever added.
    """
    counts = {
        "raw_rows": int(len(frame)), "unparseable": 0, "unfinished": 0,
        "duplicates": 0, "invalid_ohlc": 0,
    }

    if frame.empty:
        return pd.DataFrame(columns=COLUMNS), counts

    data = frame.copy()
    data["open_time"] = parse_times(data["open_time"])

    for column in ("open", "high", "low", "close", "volume"):
        data[column] = pd.to_numeric(data[column], errors="coerce")

    bad = data[["open_time", "open", "high", "low", "close"]] \
        .isna().any(axis=1) | ~data[["open", "high", "low", "close"]] \
        .apply(lambda c: c.abs() != float("inf")).all(axis=1)
    counts["unparseable"] = int(bad.sum())
    data = data[~bad]

    unfinished = data["open_time"] >= end_exclusive
    counts["unfinished"] = int(unfinished.sum())
    data = data[~unfinished]

    counts["duplicates"] = int(data["open_time"].duplicated().sum())
    data = data.sort_values("open_time", kind="stable") \
        .drop_duplicates("open_time", keep="last")

    data["volume"] = data["volume"].fillna(0.0).clip(lower=0.0)
    valid = (
        (data[["open", "high", "low", "close"]] > 0).all(axis=1)
        & (data["high"] >= data["low"])
        & (data["high"] >= data["open"]) & (data["high"] >= data["close"])
        & (data["low"] <= data["open"]) & (data["low"] <= data["close"])
    )
    counts["invalid_ohlc"] = int((~valid).sum())
    data = data[valid]
    return data[COLUMNS].reset_index(drop=True), counts


def find_gaps(frame, market):
    """
    Missing one-minute intervals between consecutive stored candles.
    Each gap: first and last missing minute, minutes, and for Forex whether
    it lies inside the approximate weekly closure. Holidays are NOT
    modelled, so a holiday gap is reported as unexplained, never filled.
    """
    gaps = []

    if len(frame) < 2:
        return gaps

    times = frame["open_time"]
    deltas = times.diff()

    for index in deltas[deltas > ONE_MINUTE].index:
        first = times.iloc[index - 1] + ONE_MINUTE
        last = times.iloc[index] - ONE_MINUTE
        minutes = int((last - first) / ONE_MINUTE) + 1
        explained = False

        if str(market).upper() == "FOREX":
            import shadow_simulator
            explained = shadow_simulator.expected_gap(market, first, last)

        gaps.append({
            "first_missing": first.isoformat(),
            "last_missing": last.isoformat(),
            "minutes": minutes,
            "explained_by_weekend_closure": bool(explained),
        })

    return gaps


def quality_report(market, symbol, frame, counts, source, downloaded_at,
                   requested):
    gaps = find_gaps(frame, market)
    missing = sum(g["minutes"] for g in gaps)
    unexplained = [g for g in gaps if not g["explained_by_weekend_closure"]]
    first = frame["open_time"].iloc[0].isoformat() if len(frame) else None
    last = frame["open_time"].iloc[-1].isoformat() if len(frame) else None
    span = (
        int((frame["open_time"].iloc[-1] - frame["open_time"].iloc[0])
            / ONE_MINUTE) + 1 if len(frame) else 0
    )
    return {
        "market": market, "symbol": symbol, "source": source,
        "downloaded_at": to_utc(downloaded_at).isoformat(),
        "requested_start": requested[0], "requested_end": requested[1],
        "first_candle": first, "last_candle": last,
        "candles": int(len(frame)),
        "span_minutes": span,
        "duplicate_timestamps_removed": counts["duplicates"],
        "invalid_ohlc_dropped": counts["invalid_ohlc"],
        "unparseable_dropped": counts["unparseable"],
        "unfinished_excluded": counts["unfinished"],
        "missing_intervals": {
            "gaps": len(gaps), "missing_minutes": missing,
            "unexplained_gaps": len(unexplained),
            "unexplained_minutes": sum(g["minutes"] for g in unexplained),
            "listed": gaps[:MAX_GAP_LIST],
            "list_truncated": len(gaps) > MAX_GAP_LIST,
        },
        "coverage_pct": round(100.0 * len(frame) / span, 4) if span else 0.0,
        # share of the minutes that SHOULD exist (weekend closure removed)
        "coverage_excluding_weekend_closure_pct": round(
            100.0 * len(frame) / (span - sum(
                g["minutes"] for g in gaps
                if g["explained_by_weekend_closure"])), 4) if span else 0.0,
        "gaps_filled": False,
    }


# ---------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------

def _ms(stamp):
    return int(to_utc(stamp).timestamp() * 1000)


def fetch_binance(symbol, start, end_exclusive, get=None, progress=None):
    """
    Page forward through Binance 1m klines. `get(path, params, label)`
    defaults to the bot's own failover/retry client (market_data.binance_get).
    A page is accepted only if it moves forward; an empty page ends the
    download (Binance skips periods without trades, they stay gaps).
    """
    if get is None:
        import market_data
        get = market_data.binance_get

    rows, cursor, pages = [], to_utc(start), 0

    while cursor < end_exclusive:
        pages += 1

        if pages > MAX_PAGES_GUARD:
            raise CollectorError("page guard reached")

        data = get(
            "/api/v3/klines",
            {"symbol": symbol, "interval": "1m", "limit": BINANCE_PAGE,
             "startTime": _ms(cursor),
             "endTime": _ms(end_exclusive) - 1},
            f"klines {symbol} 1m",
        )

        if not isinstance(data, list):
            message = data.get("msg", "unexpected response") \
                if isinstance(data, dict) else "unexpected response"
            raise CollectorError(f"Binance error for {symbol}: {message}")

        if not data:
            break

        try:
            page = [
                (pd.to_datetime(int(r[0]), unit="ms", utc=True),
                 r[1], r[2], r[3], r[4], r[5]) for r in data
            ]
        except (IndexError, TypeError, ValueError):
            raise CollectorError(
                f"malformed Binance kline rows for {symbol}") from None

        newest = max(p[0] for p in page)

        if newest < cursor:
            raise CollectorError(
                f"Binance paging did not advance for {symbol}")

        rows.extend(page)
        cursor = newest + ONE_MINUTE

        if progress:
            progress(symbol, len(rows), newest)

        if len(data) < BINANCE_PAGE:
            break

    return pd.DataFrame(rows, columns=COLUMNS)


class TwelveDataClient:
    """Twelve Data time_series with the bot's retry/limit behaviour."""

    def __init__(self, api_key=None, limiter=None, max_requests=None,
                 getter=None):
        self.api_key = api_key if api_key is not None \
            else os.getenv("TWELVE_DATA_API_KEY")
        self.limiter = limiter or RateLimiter(
            config.TWELVE_DATA_MAX_PER_MINUTE, 60.0)
        self.max_requests = max_requests
        self.requests = 0
        self.getter = getter or request_json

    def _before(self):
        if self.max_requests is not None and \
                self.requests >= self.max_requests:
            raise CollectorError(
                f"request budget of {self.max_requests} used up; "
                "re-run with --incremental to continue")

        self.limiter.acquire()
        self.requests += 1

    @staticmethod
    def _rate_limited(payload):
        return (isinstance(payload, dict)
                and payload.get("status") == "error"
                and str(payload.get("code")) == "429")

    def window(self, symbol, start, end_inclusive):
        """One request for [start, end_inclusive]. Returns a DataFrame."""
        if not self.api_key:
            raise CollectorError("TWELVE_DATA_API_KEY is missing")

        params = {
            "symbol": symbol, "interval": "1min", "timezone": "UTC",
            "format": "JSON", "order": "ASC", "outputsize": TWELVE_PAGE,
            "start_date": to_utc(start).strftime("%Y-%m-%d %H:%M:%S"),
            "end_date": to_utc(end_inclusive).strftime("%Y-%m-%d %H:%M:%S"),
        }

        try:
            payload = self.getter(
                config.TWELVE_DATA_URL, params=params,
                headers={"Authorization": f"apikey {self.api_key}"},
                timeout=30, max_attempts=config.HTTP_MAX_ATTEMPTS,
                base_delay=max(config.HTTP_BASE_DELAY, 2.0),
                max_delay=config.HTTP_MAX_DELAY,
                label=f"Twelve Data {symbol}",
                body_check=self._rate_limited,
                before_attempt=self._before,
            )
        except ApiError as exc:
            raise CollectorError(
                f"Twelve Data request failed for {symbol}: "
                f"{str(exc).replace(self.api_key, '***')}") from None

        if not isinstance(payload, dict):
            raise CollectorError(f"unexpected Twelve Data response "
                                 f"for {symbol}")

        if payload.get("status") == "error" or "values" not in payload:
            message = str(payload.get("message", "unknown error"))

            # A window with no data (weekend, holiday) is not an error.
            if str(payload.get("code")) == "400" and \
                    "no data" in message.lower():
                return pd.DataFrame(columns=COLUMNS)

            raise CollectorError(
                f"Twelve Data error for {symbol}: "
                f"{message.replace(self.api_key, '***')}")

        values = payload.get("values") or []

        if not values:
            return pd.DataFrame(columns=COLUMNS)

        frame = pd.DataFrame(values)

        if "datetime" not in frame.columns:
            raise CollectorError(
                f"missing datetime column for {symbol}")

        frame = frame.rename(columns={"datetime": "open_time"})
        # Forex has no centralised volume; same convention as the bot.
        frame["volume"] = 0.0
        return frame[COLUMNS]


def fetch_twelve(symbol, start, end_exclusive, client, progress=None):
    """
    Walk forward in windows of at most 5000 minutes. A page that ends
    before the window end is continued from its last candle. Empty
    windows (weekends, holidays) simply advance.
    """
    frames, cursor, windows = [], to_utc(start), 0
    last_inclusive = end_exclusive - ONE_MINUTE

    while cursor <= last_inclusive:
        windows += 1

        if windows > MAX_PAGES_GUARD:
            raise CollectorError("page guard reached")

        window_end = min(
            cursor + pd.Timedelta(minutes=TWELVE_PAGE - 1), last_inclusive)
        frame = client.window(symbol, cursor, window_end)
        parsed = parse_times(frame["open_time"]) if len(frame) else None

        if len(frame) and parsed.notna().any():
            frame = frame.assign(open_time=parsed)
            frames.append(frame)
            newest = parsed.max()

            if newest < cursor:
                raise CollectorError(
                    f"Twelve Data paging did not advance for {symbol}")

            # A page that stops before the window end may be truncated by
            # the provider (or the market was simply closed). Resuming
            # right after the newest candle costs one extra request but
            # can never silently lose candles.
            cursor = (newest if newest < window_end else window_end) \
                + ONE_MINUTE
        else:
            cursor = window_end + ONE_MINUTE

        if progress:
            progress(symbol, sum(len(f) for f in frames), window_end)

    if not frames:
        return pd.DataFrame(columns=COLUMNS)

    return pd.concat(frames, ignore_index=True)


# ---------------------------------------------------------------------
# Files, manifest, merge
# ---------------------------------------------------------------------

def read_dataset(path):
    frame = pd.read_csv(path)
    needed = set(COLUMNS[:5])

    if not needed <= set(frame.columns):
        raise CollectorError(f"{Path(path).name}: missing columns")

    if "volume" not in frame.columns:
        frame["volume"] = 0.0

    frame["open_time"] = pd.to_datetime(frame["open_time"], utc=True)
    return frame[COLUMNS]


def write_dataset(path, frame):
    """Atomic write: temp file in the same folder, then rename."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    out = frame.copy()
    out["open_time"] = out["open_time"].map(lambda t: t.isoformat())
    handle, temp = tempfile.mkstemp(
        dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    os.close(handle)

    try:
        out.to_csv(temp, index=False)
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def load_manifest(out_dir):
    path = Path(out_dir) / "manifest.json"

    if not path.exists():
        return {"tool_version": TOOL_VERSION, "datasets": {}}

    try:
        data = json.loads(path.read_text())
    except ValueError:
        raise CollectorError("manifest.json is not valid JSON") from None

    data.setdefault("datasets", {})
    return data


def save_manifest(out_dir, manifest):
    path = Path(out_dir) / "manifest.json"
    handle, temp = tempfile.mkstemp(
        dir=out_dir, prefix="manifest.", suffix=".tmp")
    os.close(handle)

    try:
        Path(temp).write_text(
            json.dumps(manifest, indent=2, sort_keys=True))
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


# ---------------------------------------------------------------------
# One instrument
# ---------------------------------------------------------------------

def collect_instrument(market, symbol, out_dir, start, end, *,
                       fetcher, source, mode="new", confirmed=False,
                       now=None, progress=None):
    """
    mode: "new" (refuse if the file exists), "incremental", "overwrite"
    (needs confirmed=True). `fetcher(symbol, start, end_exclusive)` returns
    a raw DataFrame. Returns the quality report entry.
    """
    out_dir = Path(out_dir)
    path = out_dir / file_name(market, symbol)
    key = path.name
    manifest = load_manifest(out_dir)
    downloaded_at = to_utc(now or now_utc())
    end_exclusive = last_closed_minute_end(end if end is not None
                                           else downloaded_at)
    exists = path.exists()
    existing = None

    if exists and mode == "new":
        raise ExistingDatasetError(
            f"{key} already exists; use --incremental to extend it or "
            "--overwrite --yes to replace it")

    if exists and mode == "overwrite" and not confirmed:
        raise ExistingDatasetError(
            f"{key}: overwrite needs explicit confirmation (--yes)")

    if mode == "incremental" and exists:
        recorded = manifest["datasets"].get(key)

        if not recorded:
            raise ExistingDatasetError(
                f"{key} has no manifest entry; cannot prove it is "
                "unchanged. Use --overwrite --yes to rebuild it")

        if recorded.get("sha256") != sha256_file(path):
            raise ExistingDatasetError(
                f"{key} was modified after the manifest was written; "
                "refusing to extend it")

        existing = read_dataset(path)
        existing, _ = clean(existing, to_utc("2262-01-01"))

        if len(existing):
            # re-fetch the last stored candle to detect provider revisions
            start = existing["open_time"].iloc[-1]

    if start is None:
        raise CollectorError("a start (--start or --days) is required")

    start = to_utc(start).floor("min")

    if start >= end_exclusive:
        raise CollectorError(
            f"{key}: nothing to download (start is not before the last "
            "closed minute)")

    raw = fetcher(symbol, start, end_exclusive)
    fresh, counts = clean(raw, end_exclusive)

    if existing is not None and len(existing):
        last = existing.iloc[-1]
        again = fresh[fresh["open_time"] == last["open_time"]]

        if len(again) and not all(
            abs(float(again.iloc[0][c]) - float(last[c]))
            <= 1e-9 * max(1.0, abs(float(last[c])))
            for c in ("open", "high", "low", "close")
        ):
            raise CollectorError(
                f"{key}: provider data for the last stored candle "
                f"({last['open_time'].isoformat()}) differs from the "
                "stored copy; refusing to merge. Re-run with "
                "--overwrite --yes if the revision is intended")

        fresh = fresh[fresh["open_time"] > last["open_time"]]
        combined = pd.concat([existing, fresh], ignore_index=True)
    else:
        combined = fresh

    combined = combined.drop_duplicates("open_time", keep="last") \
        .sort_values("open_time").reset_index(drop=True)

    if combined.empty:
        raise CollectorError(f"{key}: the provider returned no usable "
                             "closed candles")

    requested = (start.isoformat(), end_exclusive.isoformat())
    report = quality_report(market, symbol, combined, counts, source,
                            downloaded_at, requested)
    report["new_candles_added"] = int(len(fresh))
    report["mode"] = mode
    write_dataset(path, combined)
    report["file"] = key
    report["sha256"] = sha256_file(path)
    manifest["tool_version"] = TOOL_VERSION
    manifest["datasets"][key] = report
    save_manifest(out_dir, manifest)
    return report


# ---------------------------------------------------------------------
# Orchestration and CLI
# ---------------------------------------------------------------------

def resolve_range(args, now):
    end = to_utc(args.end) if args.end else None

    if args.start:
        start = to_utc(args.start)
    elif args.days:
        start = last_closed_minute_end(end or now) \
            - pd.Timedelta(days=args.days)
    else:
        start = None

    return start, end


def run(market, symbols, out_dir, start, end, mode, confirmed, *,
        crypto_get=None, twelve_client=None, now=None, log=print):
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    results, failures = {}, {}

    def progress(symbol, rows, stamp):
        log(f"  {symbol}: {rows} rows, up to {to_utc(stamp).isoformat()}")

    for symbol in symbols:
        log(f"{market} {symbol} ...")

        if market == "CRYPTO":
            def fetcher(sym, a, b):
                return fetch_binance(sym, a, b, get=crypto_get,
                                     progress=progress)
            source = CRYPTO_SOURCE
        else:
            client = twelve_client

            def fetcher(sym, a, b, client=client):
                return fetch_twelve(sym, a, b, client, progress=progress)
            source = FOREX_SOURCE

        try:
            results[symbol] = collect_instrument(
                market, symbol, out_dir, start, end, fetcher=fetcher,
                source=source, mode=mode, confirmed=confirmed, now=now,
                progress=progress)
        except ExistingDatasetError as error:
            failures[symbol] = ("REFUSED", str(error))
        except CollectorError as error:
            failures[symbol] = ("FAILED", str(error))

    return results, failures


def coverage_text(results, failures):
    """`results` is {symbol-or-key: quality report}; the CLI passes the
    whole manifest so COVERAGE.md always describes every dataset."""
    lines = ["# Data coverage report", ""]

    for _, r in sorted(results.items()):
        m = r["missing_intervals"]
        symbol = r["symbol"]
        lines += [
            f"## {r['market']} {symbol}",
            f"- source: {r['source']}",
            f"- downloaded at (UTC): {r['downloaded_at']}",
            f"- first / last candle: {r['first_candle']} / "
            f"{r['last_candle']}",
            f"- candles: {r['candles']} (span {r['span_minutes']} min, "
            f"coverage {r['coverage_pct']}%, "
            f"{r['coverage_excluding_weekend_closure_pct']}% excluding "
            "weekend closure)",
            f"- duplicates removed: {r['duplicate_timestamps_removed']}, "
            f"invalid OHLC dropped: {r['invalid_ohlc_dropped']}, "
            f"unfinished excluded: {r['unfinished_excluded']}",
            f"- missing intervals: {m['gaps']} gaps, "
            f"{m['missing_minutes']} min "
            f"(unexplained {m['unexplained_gaps']} gaps / "
            f"{m['unexplained_minutes']} min)",
            f"- sha256: {r['sha256']}", "",
        ]

    for symbol, (kind, message) in failures.items():
        lines.append(f"- {symbol}: {kind}: {message}")

    return "\n".join(lines) + "\n"


def main(argv=None, **injected):
    parser = argparse.ArgumentParser(
        description="Download historical 1m candles for shadow "
        "validation. Never touches the production database.")
    parser.add_argument("market", choices=["crypto", "forex"])
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--symbols", nargs="+")
    parser.add_argument("--start", help="UTC (or with offset), ISO-8601")
    parser.add_argument("--end", help="default: last closed minute")
    parser.add_argument("--days", type=int,
                        help="days back from --end/now")
    parser.add_argument("--incremental", action="store_true")
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--yes", action="store_true",
                        help="confirm --overwrite")
    parser.add_argument("--max-requests", type=int,
                        default=DEFAULT_MAX_FOREX_REQUESTS,
                        help="Twelve Data request budget (forex)")
    args = parser.parse_args(argv)

    if args.incremental and args.overwrite:
        print("REFUSED: choose --incremental or --overwrite",
              file=sys.stderr)
        return EXIT_REFUSED

    market = args.market.upper()
    allowed = config.CRYPTO_SYMBOLS if market == "CRYPTO" \
        else config.FOREX_SYMBOLS
    symbols = args.symbols or list(allowed)
    unknown = [s for s in symbols if s not in allowed]

    if unknown:
        print(f"REFUSED: unsupported symbols {unknown}", file=sys.stderr)
        return EXIT_REFUSED

    now = injected.pop("now", None) or now_utc()

    try:
        start, end = resolve_range(args, now)
    except (ValueError, TypeError):
        print("REFUSED: invalid --start/--end", file=sys.stderr)
        return EXIT_REFUSED

    if start is None and not args.incremental:
        print("REFUSED: give --start or --days (or --incremental)",
              file=sys.stderr)
        return EXIT_REFUSED

    client = injected.pop("twelve_client", None)

    if market == "FOREX" and client is None:
        client = TwelveDataClient(max_requests=args.max_requests)

        if not client.api_key:
            print("REFUSED: TWELVE_DATA_API_KEY is not set",
                  file=sys.stderr)
            return EXIT_REFUSED

    mode = "incremental" if args.incremental else (
        "overwrite" if args.overwrite else "new")
    results, failures = run(
        market, symbols, args.out_dir, start, end, mode, args.yes,
        twelve_client=client, now=now, **injected)
    manifest = load_manifest(args.out_dir)
    text = coverage_text(manifest["datasets"], failures)
    (Path(args.out_dir) / "COVERAGE.md").write_text(text)
    print(text)

    if any(kind == "REFUSED" for kind, _ in failures.values()):
        return EXIT_REFUSED

    return EXIT_INCOMPLETE if failures else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
