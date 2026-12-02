# bot_module/symbol_identity.py
"""ONE canonical label per market.

The SAME market is written several different ways in this system:

  * the visual editor stores the legacy form   -- "BTCUSDT"
  * the exchange and the screener publish the
    native form                                   -- "BTC-USDT"
  * OKX native instrument ids carry a suffix     -- "BTC-USDT-SWAP"
  * ccxt speaks the unified form                 -- "BTC/USDT:USDT"

Live evidence, 2026-12-01 (production ``GET /api/v1/status``)::

    market_data_streams: degraded --
      "6 live, 2 unknown of 8 kline streams.
       Worst: BTCUSDT@1h (unknown), BTCUSDT@1m (unknown)."

The running strategy ``paper-test-2`` carries TWO identities for ONE market at
the same time: ``config_data["symbol"] = "BTCUSDT"`` (the pinned symbol, which
the subscriber always honours) and ``symbols = ["BTC-USDT"]`` (the mode pool).
The subscriber keyed its subscriptions by the RAW string, so one market became
two subscriptions under two labels --
``okx:futures_usdtm:btcusdt@kline_1m`` and ``okx:futures_usdtm:btc-usdt@kline_1m``
-- and only one of them can hold the exchange channel. The loser never
receives a candle, so its heartbeat key never appears and the health panel
reports it as a dead stream forever.

Why the LEGACY form is the canonical one:

  * it is the form the pinned symbol in a strategy config already uses;
  * it is the form the strategy data keys are hardcoded in
    (``market_data.get("kline_1m_BTCUSDT")`` in bot_module/strategy.py), so
    the BTC series is only found in the cache when it is published as
    "BTCUSDT";
  * it is the form the valid-symbols gate compares against
    (bot_module/data_consumer.py), and the form positions carry
    (``CcxtExecutor._to_legacy_symbol``).

This module is the SINGLE place that maps a spelling to a market identity, so
the subscriber, the event matcher and the health panel cannot drift apart the
way the raw-string comparison did. ``CcxtExecutor._to_legacy_symbol`` --
the historical home of this rule -- delegates here.
"""

from typing import Optional

__all__ = ["canonical_market_symbol"]


def canonical_market_symbol(symbol: Optional[str]) -> str:
    """Return the canonical (legacy) label for a market.

    ``"BTCUSDT"``, ``"BTC-USDT"``, ``"BTC-USDT-SWAP"`` and
    ``"BTC/USDT:USDT"`` all become ``"BTCUSDT"``.

    Deliberately CANONICAL-AND-EQUAL, never a prefix or substring test:
    ``"BTCUSDT"`` must not collapse into ``"BTC-USDC"``, and a BTCUSDT-pinned
    strategy must still refuse ETHUSDT. Everything that shares a base asset
    but names a different quote stays a different market.

    An empty/None symbol returns "" -- it never canonicalises into a market.
    """
    if not symbol:
        return ""
    # The order of these replacements is the historical
    # CcxtExecutor._to_legacy_symbol order: the ":USDT"/":USDC" suffixes are
    # stripped BEFORE the "-" separator is removed, and the "-" separator is
    # removed BEFORE the trailing "SWAP" check below.
    #
    # FIX 2026-12-01 (panel-proven): the symbol is upper-cased FIRST.
    # The historical order stripped a CASE-SENSITIVE ":USDT" and only upper-cased
    # afterwards, so a lowercase ccxt spelling kept its ":usdt" and was
    # canonicalised into a market that exists nowhere else:
    #
    #     "btc/usdt:usdt" -> "BTCUSDT:USDT"   (not "BTCUSDT")
    #
    # That breaks this module's own contract -- ONE canonical label per market --
    # because the same market then has two identities ("BTCUSDT" from a pinned
    # config and "BTCUSDT:USDT" from the ccxt spelling), which is exactly the
    # duplicate-subscription defect this module exists to remove. It also
    # silently broke the /candle-health owner map when commit 25964b9 removed the
    # ".upper()" that _split_symbols used to apply before calling in here.
    # Upper-casing first makes the settle-suffix strip case-insensitive and
    # changes NOTHING for any uppercase spelling, which is the normal case.
    s = symbol.upper().replace("/", "").replace(":USDT", "").replace(":USDC", "")
    s = s.replace("-", "")
    if s.endswith("SWAP"):
        s = s[:-4]
    return s
