# tests/test_market_data_health_missing_heartbeat_is_not_degraded.py
"""
A missing heartbeat must be reported as WHAT IT IS, and a dead duplicate
label of a LIVE market must not keep the health panel red.

Live evidence, 2026-12-01 (production ``GET /api/v1/status``)::

    market_data_streams: degraded --
      "6 live, 2 unknown of 8 kline streams.
       Worst: BTCUSDT@1h (unknown), BTCUSDT@1m (unknown)."

The registry held eight members, all ``okx|futures_usdtm``::

    BTC-USDT 1h   live        BTCUSDT 4h   live
    BTC-USDT 1m   live        ETHUSDT 15m  live
    ETHUSDT  1h   live        ETHUSDT  1m  live
    BTCUSDT  1h   NO HEARTBEAT
    BTCUSDT  1m   NO HEARTBEAT

"BTCUSDT" and "BTC-USDT" are the SAME market (``BTC/USDT:USDT``); the two
members were two labels of one subscription, and only one of them could hold
the exchange channel. The loser never wrote a heartbeat.

Two things were wrong with how that was reported:

  1. The heartbeat key carries a 600 s TTL, so its ABSENCE is not ignorance --
     it is evidence that the stream delivered nothing for more than ten
     minutes. Calling it "unknown" hid a dead stream behind a word that means
     "we do not know".
  2. A member with no heartbeat was forced to "degraded" even when ANOTHER
     member covered the same market and timeframe and WAS live. A leftover
     duplicate label of a flowing market therefore kept the panel red
     forever, with no way for the panel to say "the market has data".

These tests drive the REAL summariser that ``/api/v1/status`` and the
candle-health endpoint share.
"""

import pytest

from api.routes.market_data_health import summarize_kline_stream_health
from bot_module import config as bot_config

NOW_MS = 1_700_000_000_000

# The registry exactly as it stood in production on 2026-12-01.
PRODUCTION_MEMBERS = [
    "okx:futures_usdtm:btc-usdt@kline_1h",
    "okx:futures_usdtm:btc-usdt@kline_1m",
    "okx:futures_usdtm:btcusdt@kline_4h",
    "okx:futures_usdtm:ethusdt@kline_15m",
    "okx:futures_usdtm:ethusdt@kline_1h",
    "okx:futures_usdtm:ethusdt@kline_1m",
    "okx:futures_usdtm:btcusdt@kline_1h",
    "okx:futures_usdtm:btcusdt@kline_1m",
]


def _heartbeat_key(exchange, market_type, symbol, timeframe):
    return (
        f"{bot_config.MARKET_DATA_CANDLE_HEALTH_KEY_PREFIX}:"
        f"{exchange}:{market_type}:{symbol}:{timeframe}"
    )


class _FakeRedis:
    """Just the two Redis calls the summariser makes."""

    def __init__(self, members, heartbeats=None):
        self._members = list(members)
        self._heartbeats = dict(heartbeats or {})

    async def smembers(self, _key):
        return set(self._members)

    async def mget(self, keys):
        return [self._heartbeats.get(key) for key in keys]


def _live_heartbeats(age_ms=10_000):
    """A heartbeat for every member except the two without one."""
    keys = {
        "okx:futures_usdtm:BTC-USDT:1h",
        "okx:futures_usdtm:BTC-USDT:1m",
        "okx:futures_usdtm:BTCUSDT:4h",
        "okx:futures_usdtm:ETHUSDT:15m",
        "okx:futures_usdtm:ETHUSDT:1h",
        "okx:futures_usdtm:ETHUSDT:1m",
    }
    return {
        _heartbeat_key("okx", "futures_usdtm", symbol, timeframe): str(
            NOW_MS - age_ms
        )
        for symbol, timeframe in (
            ("BTC-USDT", "1h"),
            ("BTC-USDT", "1m"),
            ("BTCUSDT", "4h"),
            ("ETHUSDT", "15m"),
            ("ETHUSDT", "1h"),
            ("ETHUSDT", "1m"),
        )
    }


# --- the reported defect -----------------------------------------------------


@pytest.mark.asyncio
async def test_a_dead_duplicate_of_a_live_market_does_not_degrade_the_panel():
    """The exact production state must no longer report "degraded"."""
    summary = await summarize_kline_stream_health(
        _FakeRedis(PRODUCTION_MEMBERS, _live_heartbeats()), now_ms=NOW_MS
    )

    assert summary["status"] == "ok", summary["detail"]
    assert summary["counts"]["live"] == 6
    # The two members with no heartbeat are duplicate labels of a market that
    # IS streaming (BTC-USDT 1m / 1h are live), so they are counted
    # separately instead of being called "unknown".
    assert summary["counts"]["duplicate"] == 2
    assert summary["counts"].get("unknown", 0) == 0
    # And they are not blamed for anything.
    assert summary["worst"] == []


@pytest.mark.asyncio
async def test_the_detail_string_says_what_the_states_are():
    """A red (or green) panel must say WHY."""
    summary = await summarize_kline_stream_health(
        _FakeRedis(PRODUCTION_MEMBERS, _live_heartbeats()), now_ms=NOW_MS
    )

    detail = summary["detail"]
    assert "6 live" in detail
    assert "duplicate" in detail
    assert "8 kline streams" in detail
    # The old wording called a dead stream "unknown"; the word must be gone.
    assert "unknown" not in detail


# --- a genuine outage is still reported --------------------------------------


@pytest.mark.asyncio
async def test_a_dead_stream_with_no_live_sibling_still_degrades_the_panel():
    """When the live member dies too, nothing covers that market any more."""
    members = [m for m in PRODUCTION_MEMBERS if m != "okx:futures_usdtm:btc-usdt@kline_1m"]
    heartbeats = _live_heartbeats()
    heartbeats.pop(_heartbeat_key("okx", "futures_usdtm", "BTC-USDT", "1m"))

    summary = await summarize_kline_stream_health(
        _FakeRedis(members, heartbeats), now_ms=NOW_MS
    )

    assert summary["status"] == "degraded", summary["detail"]
    assert summary["counts"]["expired"] == 1
    # The 1h duplicate is still covered by a live 1h member, so only the
    # genuinely uncovered 1m stream counts as an outage.
    assert summary["counts"]["duplicate"] == 1
    # The offending stream is named, so the panel is actionable.
    assert summary["worst"]
    assert summary["worst"][0]["timeframe"] == "1m"
    assert summary["worst"][0]["status"] == "expired"
    assert "expired" in summary["detail"]


@pytest.mark.asyncio
async def test_a_live_sibling_of_another_timeframe_does_not_cover_the_dead_one():
    """A live 1m stream does not cover a dead 1h stream."""
    members = [m for m in PRODUCTION_MEMBERS if m != "okx:futures_usdtm:btc-usdt@kline_1h"]
    heartbeats = _live_heartbeats()
    heartbeats.pop(_heartbeat_key("okx", "futures_usdtm", "BTC-USDT", "1h"))

    summary = await summarize_kline_stream_health(
        _FakeRedis(members, heartbeats), now_ms=NOW_MS
    )

    assert summary["status"] == "degraded", summary["detail"]
    assert summary["counts"]["expired"] == 1
    # The 1m duplicate is still covered by a live 1m member; the 1h one is
    # not, because no 1h stream is live any more.
    assert summary["counts"]["duplicate"] == 1
    assert summary["worst"][0]["timeframe"] == "1h"


@pytest.mark.asyncio
async def test_a_recently_stopped_stream_is_still_reported_as_a_problem():
    """A stream that stopped minutes ago still has its heartbeat key.

    Its absence is NOT yet evidence of anything -- the key is still inside
    its TTL -- so it is reported as "stale" and it degrades the panel. The
    point of the "expired" state is that it means something DIFFERENT.
    """
    heartbeats = _live_heartbeats()
    # 200 s old on a 1m stream: past 1.5x the timeframe, still inside the
    # 600 s heartbeat TTL, so the key exists.
    heartbeats[_heartbeat_key("okx", "futures_usdtm", "BTC-USDT", "1m")] = str(
        NOW_MS - 200_000
    )
    members = [m for m in PRODUCTION_MEMBERS if m != "okx:futures_usdtm:btcusdt@kline_1m"]

    summary = await summarize_kline_stream_health(
        _FakeRedis(members, heartbeats), now_ms=NOW_MS
    )

    assert summary["status"] == "degraded", summary["detail"]
    assert summary["counts"]["stale"] == 1
    assert summary["counts"]["expired"] == 0


@pytest.mark.asyncio
async def test_an_unreadable_heartbeat_is_unknown_not_expired():
    """A key that exists but cannot be read is genuinely UNKNOWN.

    It must not be softened into "expired" (which is a statement about the
    stream) and it must not be hidden as a duplicate.
    """
    heartbeats = _live_heartbeats()
    heartbeats[_heartbeat_key("okx", "futures_usdtm", "BTC-USDT", "1m")] = (
        "not-a-timestamp"
    )

    summary = await summarize_kline_stream_health(
        _FakeRedis(PRODUCTION_MEMBERS, heartbeats), now_ms=NOW_MS
    )

    assert summary["counts"]["unknown"] == 1
    assert summary["counts"]["duplicate"] == 1  # only the 1h one is shadowed
    assert summary["status"] == "degraded", summary["detail"]


# --- the healthy cases -------------------------------------------------------


@pytest.mark.asyncio
async def test_a_live_member_stays_live():
    members = ["okx:futures_usdtm:btcusdt@kline_1m"]
    heartbeats = {
        _heartbeat_key("okx", "futures_usdtm", "BTCUSDT", "1m"): str(NOW_MS - 5_000)
    }

    summary = await summarize_kline_stream_health(
        _FakeRedis(members, heartbeats), now_ms=NOW_MS
    )

    assert summary["status"] == "ok", summary["detail"]
    assert summary["counts"]["live"] == 1
    assert summary["counts"]["expired"] == 0
    assert summary["counts"]["duplicate"] == 0


@pytest.mark.asyncio
async def test_nothing_subscribed_is_idle_not_ok():
    summary = await summarize_kline_stream_health(_FakeRedis([]), now_ms=NOW_MS)

    assert summary["status"] == "idle"
    assert summary["total"] == 0
