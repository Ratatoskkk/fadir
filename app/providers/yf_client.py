"""Thin, defensive wrapper around yfinance (SPEC §5, §8).

Everything that touches Yahoo goes through here, so the awkward parts are handled once:

* `auto_adjust=False` always. yfinance's default back-adjusts prices, silently rewriting
  history across a split (SPEC §5). Splits are handled explicitly instead.
* `end` is exclusive in yfinance; callers pass an inclusive date and this module adds the
  day.
* NaN closes are dropped, not propagated (docs/FINDINGS.md F-4). Yahoo intermittently returns
  the newest European session with a valid Open/High/Low/Volume but a NaN Close; a NaN
  reaching the calc engine would poison every downstream figure.
* Floats become `Decimal` via `str()`, never `Decimal(float)`, so no binary artefact ever
  enters a money path (SPEC §4).
* Exponential backoff on transient failure, and batched `yf.download` for multi-symbol
  refreshes (SPEC §8 rate limiting).
* yfinance keeps one SQLite connection to its own caches per thread and never closes it,
  so every short-lived worker thread leaked two file handles until the process ran out of
  them (2026-11-24). Each call here closes the calling thread's connections when it ends.
"""

from __future__ import annotations

import logging
import math
import random
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_EVEN, Decimal

import pandas as pd
import yfinance as yf
from yfinance import cache as yf_cache

from app.providers.base import SplitEvent

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
BASE_BACKOFF_SECONDS = 0.6


#: Yahoo serves prices at float32 precision, so a 14.20 close arrives as 14.19999981 and
#: 190.41 as 190.41000366. Carrying that noise into a NUMERIC column would show up in the
#: UI and in every derived figure. Quantizing at the ingestion boundary — the only place
#: floats exist at all — keeps the noise out of the money paths entirely. Four places is
#: far finer than any tick size these instruments trade at.
PRICE_QUANTUM = Decimal("0.0001")
#: FX needs more headroom: a triangulated rate is a product of two quoted legs.
RATE_QUANTUM = Decimal("0.00000001")


def _to_decimal(value: object, quantum: Decimal | None = None) -> Decimal | None:
    """Convert a pandas/numpy scalar to Decimal, rejecting NaN and non-finite values."""
    try:
        f = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    dec = Decimal(str(f))
    return dec.quantize(quantum, rounding=ROUND_HALF_EVEN) if quantum is not None else dec


#: Raised by our own code, not by Yahoo: retrying cannot help, and sleeping on them made
#: an undefined name look like a slow outage for a day (9326e63).
_CODE_ERRORS = (NameError, AttributeError, TypeError)


#: yfinance's cache databases (time zones, cookies, ISINs). Private names, so a release
#: that renames one only stops it being released, never breaks a fetch.
_CACHE_MANAGERS = ("_TzDBManager", "_CookieDBManager", "_ISINDBManager")


def release_cache_connections() -> None:
    """Close the calling thread's connections to yfinance's SQLite caches.

    The next yfinance call on this thread reopens them, so this is always safe to call.
    """
    for name in _CACHE_MANAGERS:
        db = getattr(getattr(yf_cache, name, None), "_db", None)
        if db is None:
            continue
        try:
            db.close()
        except Exception:  # noqa: BLE001 - a cache that will not close must not fail a fetch
            log.debug("could not close yfinance cache %s", name, exc_info=True)


@contextmanager
def yahoo_call() -> Iterator[None]:
    """Wrap every yfinance call so its cache connections do not outlive it."""
    try:
        yield
    finally:
        release_cache_connections()


def _with_backoff(fn, what: str):  # type: ignore[no-untyped-def]
    """Retry `fn` with exponential backoff and jitter. Returns None on final failure."""
    with yahoo_call():
        return _retry(fn, what)


def _retry(fn, what: str):  # type: ignore[no-untyped-def]
    last: Exception | None = None
    for attempt in range(MAX_ATTEMPTS):
        try:
            return fn()
        except _CODE_ERRORS:
            log.exception("%s failed on a code error, not retried", what)
            return None
        except Exception as exc:  # noqa: BLE001 - any Yahoo failure is retryable here
            last = exc
            if attempt == MAX_ATTEMPTS - 1:
                break
            delay = BASE_BACKOFF_SECONDS * (2**attempt) + random.uniform(0, 0.25)
            log.warning(
                "%s failed (attempt %d/%d): %s - retrying in %.2fs",
                what,
                attempt + 1,
                MAX_ATTEMPTS,
                exc,
                delay,
            )
            time.sleep(delay)
    log.error("%s failed after %d attempts: %s", what, MAX_ATTEMPTS, last)
    return None


def _closes_from_frame(
    frame: pd.DataFrame | None, quantum: Decimal = PRICE_QUANTUM
) -> dict[date, Decimal]:
    if frame is None or frame.empty or "Close" not in frame:
        return {}
    out: dict[date, Decimal] = {}
    for idx, value in frame["Close"].items():
        dec = _to_decimal(value, quantum)
        if dec is None:
            continue  # docs/FINDINGS.md F-4
        out[idx.date() if hasattr(idx, "date") else idx] = dec
    return out


def fetch_close_series(
    symbol: str, start: date, end: date, *, quantum: Decimal = PRICE_QUANTUM
) -> dict[date, Decimal]:
    """Daily unadjusted closes for one symbol, inclusive of `end`. Empty dict on failure."""

    def _do() -> pd.DataFrame:
        return yf.Ticker(symbol).history(
            start=start.isoformat(),
            end=(end + timedelta(days=1)).isoformat(),
            auto_adjust=False,
            actions=False,
            raise_errors=True,
        )

    frame = _with_backoff(_do, f"history({symbol})")
    closes = _closes_from_frame(frame, quantum)
    if not closes:
        log.warning("no usable closes for %s over %s..%s", symbol, start, end)
    return closes


def fetch_close_series_batch(
    symbols: list[str], start: date, end: date
) -> dict[str, dict[date, Decimal]]:
    """Batch all symbols into a single `yf.download` call (SPEC §8 rate limiting).

    A symbol that errors or returns nothing yields an empty dict for that symbol rather
    than failing the batch — "never fail the whole dashboard because one symbol errored".
    """
    if not symbols:
        return {}

    unique = sorted(set(symbols))

    def _do() -> pd.DataFrame:
        return yf.download(
            tickers=unique,
            start=start.isoformat(),
            end=(end + timedelta(days=1)).isoformat(),
            auto_adjust=False,
            actions=False,
            group_by="ticker",
            progress=False,
            # yfinance's own threads would each leak a cache connection we cannot close.
            threads=False,
        )

    frame = _with_backoff(_do, f"download({len(unique)} symbols)")
    results: dict[str, dict[date, Decimal]] = {s: {} for s in unique}

    if frame is None or frame.empty:
        log.warning("batch download returned nothing; falling back to per-symbol fetches")
        for symbol in unique:
            results[symbol] = fetch_close_series(symbol, start, end)
        return results

    for symbol in unique:
        try:
            if isinstance(frame.columns, pd.MultiIndex):
                if symbol not in frame.columns.get_level_values(0):
                    sub = None
                else:
                    sub = frame[symbol]
            else:
                sub = frame  # single symbol - yfinance flattens the columns
            results[symbol] = _closes_from_frame(sub)
        except Exception as exc:  # noqa: BLE001 - isolate per symbol
            log.error("failed extracting %s from batch: %s", symbol, exc)
            results[symbol] = {}

        if not results[symbol]:
            # One retry alone, in case the batch dropped it.
            results[symbol] = fetch_close_series(symbol, start, end)

    return results


def fetch_last_close(symbol: str, lookback_days: int = 10) -> tuple[Decimal, date] | None:
    """Most recent valid close and the session it belongs to."""
    today = date.today()
    closes = fetch_close_series(symbol, today - timedelta(days=lookback_days), today)
    if not closes:
        return None
    last_date = max(closes)
    return closes[last_date], last_date


#: Yahoo's intraday retention: 5-minute bars go back about 60 days but only ~5 days are
#: reliably populated; hourly covers roughly two years. Asking for more than the window
#: allows returns an empty frame, so the caller must respect these.
INTRADAY_INTERVALS: dict[str, str] = {"5m": "5d", "15m": "1mo", "1h": "1mo"}


def fetch_intraday_closes(
    symbol: str,
    interval: str = "5m",
    period: str | None = None,
    *,
    quantum: Decimal = PRICE_QUANTUM,
) -> dict[datetime, Decimal]:
    """Intraday closes for one symbol, keyed by timezone-aware UTC timestamps.

    Normalising to UTC here is what makes the four exchanges combinable: a Taipei bar and
    a New York bar only line up on a common clock. Empty dict on failure, so one dead
    symbol degrades one row rather than the chart (SPEC §8).
    """
    if interval not in INTRADAY_INTERVALS:
        raise ValueError(f"unsupported intraday interval {interval!r}")
    period = period or INTRADAY_INTERVALS[interval]

    def _do() -> pd.DataFrame:
        return yf.Ticker(symbol).history(
            period=period,
            interval=interval,
            auto_adjust=False,
            actions=False,
            raise_errors=True,
        )

    frame = _with_backoff(_do, f"intraday({symbol},{interval})")
    if frame is None or frame.empty or "Close" not in frame:
        log.warning("no intraday data for %s at %s", symbol, interval)
        return {}

    out: dict[datetime, Decimal] = {}
    for idx, value in frame["Close"].items():
        dec = _to_decimal(value, quantum)
        if dec is None:
            continue  # docs/FINDINGS.md F-4 applies intraday too
        stamp = idx.to_pydatetime() if hasattr(idx, "to_pydatetime") else idx
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        out[stamp.astimezone(timezone.utc)] = dec
    return out


def fetch_splits(symbol: str) -> list[SplitEvent]:
    """All split events Yahoo knows about for `symbol` (SPEC §5 step 1)."""

    def _do() -> pd.Series:
        return yf.Ticker(symbol).splits

    series = _with_backoff(_do, f"splits({symbol})")
    if series is None or len(series) == 0:
        return []

    events: list[SplitEvent] = []
    for idx, value in series.items():
        ratio = _to_decimal(value)
        if ratio is None or ratio <= 0 or ratio == 1:
            continue
        events.append(
            SplitEvent(
                action_date=idx.date() if hasattr(idx, "date") else idx,
                ratio=ratio,
            )
        )
    return sorted(events, key=lambda e: e.action_date)


def fetch_currency(symbol: str) -> str | None:
    """Reported trading currency, or None if Yahoo does not say."""

    def _do() -> str | None:
        ticker = yf.Ticker(symbol)
        try:
            currency = ticker.fast_info.get("currency")
        except Exception:  # noqa: BLE001
            currency = None
        if not currency:
            currency = ticker.info.get("currency")
        return currency

    currency = _with_backoff(_do, f"currency({symbol})")
    return currency.upper() if currency else None


#: Yahoo quote types a Portfolio can hold.
SEARCHABLE_TYPES = frozenset({"EQUITY", "ETF"})
#: Quote types the Ticker view can chart: anything Yahoo serves bars for.
CHARTABLE_TYPES = SEARCHABLE_TYPES | {"INDEX", "FUTURE", "CRYPTOCURRENCY", "CURRENCY", "MUTUALFUND"}
SEARCH_TTL_SECONDS = 600
_search_cache: dict[str, tuple[float, list[dict[str, str]]]] = {}


def search_symbols(
    query: str, limit: int = 8, types: frozenset[str] = SEARCHABLE_TYPES
) -> list[dict[str, str]]:
    """Yahoo symbol search: [{symbol, name, exchange, type}] for the given quote types.

    One attempt, no backoff: this runs as the user types, and an empty answer is better
    than a stalled field. Results are cached briefly per query to spare Yahoo.
    """
    key = query.strip().upper()
    now = time.monotonic()
    hit = _search_cache.get(key)
    if hit is not None and now - hit[0] < SEARCH_TTL_SECONDS:
        quotes = hit[1]
    else:
        try:
            with yahoo_call():
                raw = yf.Search(
                    key, max_results=20, news_count=0, lists_count=0, enable_fuzzy_query=False
                ).quotes
        except Exception as exc:  # noqa: BLE001 - a failed search returns nothing
            log.warning("symbol search failed: %s", exc)
            return []
        quotes = [
            {
                "symbol": str(q["symbol"]),
                "name": str(q.get("longname") or q.get("shortname") or q["symbol"]),
                "exchange": str(q.get("exchange") or ""),
                "type": str(q.get("quoteType") or ""),
            }
            for q in raw
            if q.get("symbol")
        ]
        if len(_search_cache) >= 512:
            _search_cache.clear()
        _search_cache[key] = (now, quotes)
    matches = [
        {"symbol": q["symbol"], "name": q["name"], "exchange": q["exchange"], "type": q["type"]}
        for q in quotes
        if q["type"] in types
    ]
    return matches[:limit]


@dataclass(frozen=True)
class Bar:
    """One price bar. Display-only: bars never reach the calc engine, so they stay floats."""

    at: datetime  # bar open, timezone-aware in the exchange's zone
    open: float
    high: float
    low: float
    close: float
    #: Shares traded in the bar; 0 where Yahoo reports none (indices, currencies).
    volume: float = 0.0
    #: "pre" or "post" for a bar outside the regular session (US pre-market and after
    #: hours); None for a regular bar.
    extended: str | None = None


@dataclass(frozen=True)
class BarSeries:
    bars: list[Bar]
    name: str | None
    currency: str | None
    exchange: str
    #: The exchange's current regular session, when Yahoo reports one.
    session_start: datetime | None
    session_end: datetime | None
    #: Yahoo's latest regular-session quote; it can differ from the last bar's close,
    #: which misses the closing auction.
    price: float | None
    #: The current day's pre-market open and after-hours close, for a listing that
    #: trades outside its regular session and whose extended bars were asked for.
    extended_start: datetime | None = None
    extended_end: datetime | None = None


def _display_float(value: object) -> float | None:
    """Seven significant digits: drops Yahoo's float32 noise at any price magnitude."""
    try:
        f = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return float(f"{f:.7g}")


def _volume(value: object) -> float:
    """A share count as Yahoo gives it: not rounded like a price; NaN or negative is 0."""
    try:
        v = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    return v if math.isfinite(v) and v > 0 else 0.0


def _stamp(value: object) -> datetime | None:
    return value.to_pydatetime() if isinstance(value, pd.Timestamp) else None


def fetch_bars(
    symbol: str,
    interval: str,
    period: str | None = None,
    *,
    start: date | None = None,
    end: date | None = None,
    prepost: bool = False,
) -> BarSeries | None:
    """OHLC bars plus the quote metadata Yahoo returns alongside them. None on failure.

    Pass either `period` or `start` and an exclusive `end`. With `prepost`, intraday bars
    include pre-market and after hours where the listing has them, each tagged by session.
    """
    ticker = yf.Ticker(symbol)
    window = (
        {"period": period}
        if period is not None
        else {"start": start.isoformat(), "end": end.isoformat()}
    )

    def _do() -> pd.DataFrame:
        return ticker.history(
            **window,
            interval=interval,
            auto_adjust=False,
            actions=False,
            prepost=prepost,
            raise_errors=True,
        )

    frame = _with_backoff(_do, f"bars({symbol},{interval},{period or f'{start}..{end}'})")
    if frame is None or frame.empty or "Close" not in frame:
        return None

    bars: list[Bar] = []
    for idx, row in frame.iterrows():
        close = _display_float(row["Close"])
        if close is None:
            continue  # docs/FINDINGS.md F-4
        stamp = idx.to_pydatetime() if hasattr(idx, "to_pydatetime") else idx
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        # A bar with a close but no range (Yahoo's partial newest bar) is a flat bar.
        high = _display_float(row.get("High")) or close
        low = _display_float(row.get("Low")) or close
        bars.append(
            Bar(
                at=stamp,
                open=_display_float(row.get("Open")) or close,
                high=max(high, close),
                low=min(low, close),
                close=close,
                volume=_volume(row.get("Volume")),
            )
        )
    if not bars:
        return None

    meta = ticker.history_metadata or {}
    periods = meta.get("currentTradingPeriod") or {}
    regular = periods.get("regular") or {}
    extended = prepost and bool(meta.get("hasPrePostMarketData"))
    if extended:
        bars = _tag_sessions(bars, meta.get("tradingPeriods"), regular)
    currency = meta.get("currency")
    return BarSeries(
        bars=bars,
        name=meta.get("longName") or meta.get("shortName"),
        currency=str(currency).upper() if currency else None,
        exchange=str(meta.get("exchangeName") or ""),
        session_start=_stamp(regular.get("start")),
        session_end=_stamp(regular.get("end")),
        price=_display_float(meta.get("regularMarketPrice")),
        extended_start=_stamp((periods.get("pre") or {}).get("start")) if extended else None,
        extended_end=_stamp((periods.get("post") or {}).get("end")) if extended else None,
    )


def _tag_sessions(bars: list[Bar], periods: object, current: dict) -> list[Bar]:
    """Tag each bar that opens before its day's regular session "pre", at or after its
    close "post".

    Yahoo's `tradingPeriods` gives each day's regular hours (half days included); a day it
    leaves out takes the current session's hours.
    """
    hours: dict[date, tuple[datetime, datetime]] = {}
    if isinstance(periods, pd.DataFrame) and {"start", "end"} <= set(periods.columns):
        for start, end in zip(periods["start"], periods["end"]):
            opens, closes = _stamp(start), _stamp(end)
            if opens is not None and closes is not None:
                hours[opens.date()] = (opens, closes)
    opens, closes = _stamp(current.get("start")), _stamp(current.get("end"))
    out = []
    for bar in bars:
        day = hours.get(bar.at.date())
        if day is None and opens is not None and closes is not None:
            zone = bar.at.tzinfo
            day = (
                datetime.combine(bar.at.date(), opens.astimezone(zone).time(), tzinfo=zone),
                datetime.combine(bar.at.date(), closes.astimezone(zone).time(), tzinfo=zone),
            )
        # A session that crosses midnight (futures, some FX) has no single local date to
        # place its hours on, so its bars are never tagged.
        if day is None or day[1] <= day[0] or day[0].date() != day[1].date():
            out.append(bar)
            continue
        tag = "pre" if bar.at < day[0] else "post" if bar.at >= day[1] else None
        out.append(replace(bar, extended=tag) if tag else bar)
    return out
