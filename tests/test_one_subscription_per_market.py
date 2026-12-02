# tests/test_one_subscription_per_market.py
"""
One market must produce ONE subscription, not two labels of the same market.

Live evidence, 2026-12-01 (production ``GET /api/v1/status``)::

    market_data_streams: degraded --
      "6 live, 2 unknown of 8 kline streams.
       Worst: BTCUSDT@1h (unknown), BTCUSDT@1m (unknown)."

The running strategy ``paper-test-2`` carries TWO identities for ONE market at
the same time:

  * ``config_data["symbol"] = "BTCUSDT"`` -- the pinned symbol, which the
    subscriber always honours, and
  * ``symbols = ["BTC-USDT"]`` -- the mode pool.

The subscriber keyed its streams by the RAW string, so one market became two
subscriptions under two labels --
``okx:futures_usdtm:btcusdt@kline_1m`` and ``okx:futures_usdtm:btc-usdt@kline_1m``.
Both spellings resolve to the SAME okx instrument (``BTC/USDT:USDT``), so only
one of them can hold the exchange channel; the loser never delivers a candle,
never writes a heartbeat, and the health panel reports it as a dead stream
forever.

The fix publishes ONE canonical label per market
(``bot_module/symbol_identity.py``), so both spellings collapse onto one
stream key -- and therefore onto ONE subscription, ONE heartbeat and ONE
registry member.

These tests drive the REAL subscriber and the REAL matcher, so they exercise
the shipped logic rather than a copy of it.
"""

import asyncio
from unittest.mock import AsyncMock

import pytest

from bot_module.controller import TradingController
from bot_module.data_consumer import DataConsumer, _kline_cache_key
from bot_module.exchanges import ExchangeExecutor


def _consumer() -> DataConsumer:
    """A DataConsumer wired like production: okx, futures_usdtm, Redis fan-out."""
    executor = AsyncMock(spec=ExchangeExecutor)
    executor.exchange_id = "okx"
    executor.market_type = "futures_usdtm"
    executor.sandbox = False
    consumer = DataConsumer(
        loop=asyncio.get_event_loop(),
        executor=executor,
        market_data_mode="redis",
    )
    return consumer


# --- the collapse point -----------------------------------------------------


@pytest.mark.parametrize(
    "spelling",
    ["BTCUSDT", "BTC-USDT", "BTC-USDT-SWAP", "BTC/USDT:USDT", "btcusdt"],
)
def test_every_spelling_of_one_market_yields_one_stream_key(spelling):
    """One market, one stream key -- that is what makes the duplicate go away."""
    consumer = _consumer()

    specs = consumer._stream_specs_for_subscription(
        "kline_1m", spelling, market_type="futures_usdtm"
    )

    assert len(specs) == 1
    # The stream key is what the registry, the heartbeat and the pubsub
    # channel are all keyed by, so it must be identical for every spelling.
    assert specs[0]["stream_key"] == "okx:futures_usdtm:btcusdt@kline_1m"
    # And the published symbol must be the canonical label, so the event the
    # strategy sees, the cache key and the heartbeat key all agree.
    assert specs[0]["symbol"] == "BTCUSDT"


def test_different_markets_keep_different_stream_keys():
    """Collapsing must not merge two markets."""
    consumer = _consumer()

    btc = consumer._stream_specs_for_subscription(
        "kline_1m", "BTCUSDT", market_type="futures_usdtm"
    )[0]["stream_key"]
    eth = consumer._stream_specs_for_subscription(
        "kline_1m", "ETH-USDT", market_type="futures_usdtm"
    )[0]["stream_key"]
    btc_usdc = consumer._stream_specs_for_subscription(
        "kline_1m", "BTC-USDC", market_type="futures_usdtm"
    )[0]["stream_key"]

    assert btc != eth
    assert btc != btc_usdc
    assert eth != btc_usdc


# --- end to end: two spellings, ONE subscription ----------------------------


@pytest.mark.asyncio
async def test_subscribing_to_two_spellings_publishes_one_subscription(monkeypatch):
    """The defect was TWO subscriptions for ONE market. Prove there is one.

    This drives the real ``ensure_subscription`` in Redis fan-out mode -- the
    mode production runs in -- and counts the subscribe commands it publishes.
    """
    consumer = _consumer()

    monkeypatch.setattr(
        consumer, "_ensure_redis_market_data_started", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(consumer, "_publish_market_data_command", AsyncMock())
    monkeypatch.setattr(
        consumer, "_wait_for_market_snapshot_from_redis", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        consumer, "_ensure_history_loaded", AsyncMock(return_value=True)
    )
    consumer._redis_market_pubsub = AsyncMock()

    # The pinned symbol and the pool symbol of the SAME market.
    await consumer.ensure_subscription(
        "kline_1m", "BTCUSDT", market_type="futures_usdtm"
    )
    await consumer.ensure_subscription(
        "kline_1m", "BTC-USDT", market_type="futures_usdtm"
    )

    assert consumer._publish_market_data_command.await_count == 1, (
        "one market must produce one subscription, not two -- two is what "
        "starved one of the labels and kept the health panel degraded"
    )
    command = consumer._publish_market_data_command.await_args.args[0]
    published = [spec["stream_key"] for spec in command["stream_keys"]]
    assert published == ["okx:futures_usdtm:btcusdt@kline_1m"]


@pytest.mark.asyncio
async def test_removing_a_subscription_by_either_spelling_removes_the_same_one(
    monkeypatch,
):
    """The unsubscribe path must find the subscription it created.

    The controller still holds the RAW spelling ("BTC-USDT") while the
    subscription is published under the canonical one ("BTCUSDT"), so a
    verbatim comparison here would leak the stream forever.
    """
    consumer = _consumer()

    monkeypatch.setattr(
        consumer, "_ensure_redis_market_data_started", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(consumer, "_publish_market_data_command", AsyncMock())
    monkeypatch.setattr(
        consumer, "_wait_for_market_snapshot_from_redis", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        consumer, "_ensure_history_loaded", AsyncMock(return_value=True)
    )
    consumer._redis_market_pubsub = AsyncMock()

    await consumer.ensure_subscription(
        "kline_1m", "BTCUSDT", market_type="futures_usdtm"
    )
    assert consumer._redis_market_stream_keys == {
        "okx:futures_usdtm:btcusdt@kline_1m"
    }

    await consumer.remove_all_subscriptions_for_symbol("BTC-USDT")

    assert consumer._redis_market_stream_keys == set()


# --- the strategy still receives the data it requires -----------------------


def _stub_controller():
    """Minimal stand-in exposing only what the matcher touches."""

    class _Stub:
        _symbols_refer_to_same_market = staticmethod(
            TradingController._symbols_refer_to_same_market
        )
        _select_applicable_instances = TradingController._select_applicable_instances

        def _market_type_for_strategy_config(self, config_dict):
            return "futures_usdtm"

        def _resolve_symbol_pool_for_strategy(self, config_dict):
            mode = str(
                config_dict.get("symbol_selection_mode") or "DYNAMIC"
            ).strip().upper()
            if mode in ("STATIC", "FIXED"):
                return mode, list(config_dict.get("symbols") or []), True
            return mode, [], True

    return _Stub()


def _config(pinned=None, symbols=("BTCUSDT",)):
    return {
        "symbol_selection_mode": "FIXED",
        "symbols": list(symbols),
        "config_data": {
            "symbol": pinned,
            "entryTrigger": {"timeframe": "1m"},
        },
    }


def _select(config, event_symbol):
    stub = _stub_controller()
    instance = type("VisualBuilderStrategy", (), {"NAME": "VisualBuilderStrategy"})()
    applicable, rejections = stub._select_applicable_instances(
        [(instance, config)],
        event_symbol,
        {"type": "CANDLE_CLOSE", "timeframe": "1m"},
        "futures_usdtm",
    )
    return applicable, rejections


def test_a_pinned_strategy_still_matches_its_market():
    """The pinned symbol is still honoured after the collapse."""
    applicable, rejections = _select(
        _config(pinned="BTCUSDT", symbols=("BTC-USDT",)), "BTCUSDT"
    )
    assert applicable, rejections


def test_a_pool_only_strategy_still_matches_its_market_spelled_differently():
    """A strategy with no pin matches through its POOL.

    The subscriber publishes the canonical label, so the event carries
    "BTCUSDT" for a market whose pool spells it "BTC-USDT". The pool must be
    compared canonically too, or that strategy would receive the data and
    never match it -- the exact defect the pinned branch was fixed for.
    """
    applicable, rejections = _select(
        _config(pinned=None, symbols=("BTC-USDT",)), "BTCUSDT"
    )
    assert applicable, rejections


def test_a_pool_only_strategy_still_refuses_another_market():
    """Canonicalising the pool must not widen it to another market."""
    applicable, rejections = _select(
        _config(pinned=None, symbols=("BTC-USDT",)), "ETHUSDT"
    )
    assert not applicable
    assert rejections


def test_the_btc_series_is_found_under_the_canonical_label():
    """The hardcoded "kline_1m_BTCUSDT" data key must find the BTC series.

    bot_module/strategy.py reads ``market_data.get("kline_1m_BTCUSDT")`` for
    the btc_state_filter and correlation blocks. That lookup resolves to the
    cache slot of the symbol "BTCUSDT", so the BTC stream has to be cached
    under the canonical label or the block silently reads nothing.
    """
    assert _kline_cache_key(
        "BTCUSDT", "1m", "okx", "futures_usdtm"
    ) == _kline_cache_key("BTC-USDT", "1m", "okx", "futures_usdtm")
