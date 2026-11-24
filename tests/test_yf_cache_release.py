"""yfinance's cache connections must not outlive the call that opened them.

yfinance opens one SQLite connection per thread to its own caches and never closes it, so
each short-lived worker thread leaked file handles until the process ran out of them and
stopped answering (2026-11-24).
"""

from __future__ import annotations

import threading

import pandas as pd
import pytest
import yfinance as yf
from yfinance import cache as yf_cache

from app.providers import yf_client


@pytest.fixture
def tz_cache(tmp_path):
    original = yf_cache._TzDBManager._cache_dir
    yf.set_tz_cache_location(str(tmp_path))
    yf_cache._TzCacheManager._tz_cache = None
    yield yf_cache.get_tz_cache()
    yf.set_tz_cache_location(original)
    yf_cache._TzCacheManager._tz_cache = None


def _in_thread(fn):
    out: dict[str, object] = {}

    def run() -> None:
        out["value"] = fn()

    t = threading.Thread(target=run)
    t.start()
    t.join()
    return out["value"]


def test_yahoo_call_closes_the_threads_cache_connection(tz_cache) -> None:
    def touch_inside_call() -> bool:
        with yf_client.yahoo_call():
            tz_cache.store("SYNTH", "UTC")
            assert tz_cache.lookup("SYNTH") == "UTC"
            assert not tz_cache.get_db().is_closed()
        return tz_cache.get_db().is_closed()

    assert _in_thread(touch_inside_call)


def test_cache_still_works_after_release(tz_cache) -> None:
    with yf_client.yahoo_call():
        tz_cache.store("SYNTH", "Europe/Stockholm")
    with yf_client.yahoo_call():
        assert tz_cache.lookup("SYNTH") == "Europe/Stockholm"


def test_backoff_releases_even_when_every_attempt_fails(tz_cache, monkeypatch) -> None:
    monkeypatch.setattr(yf_client.time, "sleep", lambda _s: None)

    def failing() -> None:
        tz_cache.lookup("SYNTH")
        raise ConnectionError("synthetic outage")

    def run() -> bool:
        assert yf_client._with_backoff(failing, "synthetic") is None
        return tz_cache.get_db().is_closed()

    assert _in_thread(run)


def test_release_without_any_cache_open_is_a_no_op(monkeypatch) -> None:
    monkeypatch.setattr(yf_cache._TzDBManager, "_db", None)
    yf_client.release_cache_connections()


def test_batch_download_does_not_start_yfinance_threads(monkeypatch) -> None:
    seen: dict[str, object] = {}

    def fake_download(**kwargs):
        seen.update(kwargs)
        return pd.DataFrame()

    monkeypatch.setattr(yf_client.yf, "download", fake_download)
    monkeypatch.setattr(yf_client, "fetch_close_series", lambda *_a, **_k: {})
    from datetime import date

    yf_client.fetch_close_series_batch(["AAA", "BBB"], date(2026, 1, 2), date(2026, 1, 9))
    assert seen["threads"] is False
