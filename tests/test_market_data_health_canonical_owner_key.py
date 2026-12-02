# tests/test_market_data_health_canonical_owner_key.py
"""
The health module's OWNER map must be keyed by the canonical market label --
the same label the registry lookup uses -- or a ccxt-spelled strategy silently
loses its stream ownership in /candle-health.

The health module has two sides that must meet on ONE key:

  * the OWNER map, built from the running strategies' configured symbols
    (api/routes/market_data_health.py, ``_split_symbols`` -> the owner map);
  * the REGISTRY lookup, done per subscribed stream key
    (``canonical_market_symbol(parsed["symbol"])``).

Both sides used to normalise the symbol, but the OWNER side normalised it
TWICE and the two normalisers disagreed. The owner side first pre-stripped
"/" and ":" from the raw spelling and only THEN handed the result to the one
canonicaliser (bot_module/symbol_identity.py):

    "BTC/USDT:USDT"  ->  strip "/"  ->  "BTCUSDT:USDT"
                      ->  strip ":"  ->  "BTCUSDTUSDT"
                      ->  canonicalise -> "BTCUSDTUSDT"

while the canonicaliser itself, given the untouched spelling, says:

    canonical_market_symbol("BTC/USDT:USDT")  ->  "BTCUSDT"

The pre-stripping destroyed the ":USDT" settle suffix that the canonicaliser
recognises, so the owner map was keyed "BTCUSDTUSDT" -- a market that exists
nowhere else -- while the registry lookup asked for "BTCUSDT". A strategy
configured with the ccxt spelling therefore had NO owner for its stream:
/candle-health reported the stream with no strategy_id and no strategy_name,
i.e. the dashboard could not say whose stream it was.

This test drives the REAL endpoint (get_candle_health) and the REAL helpers,
so it fails against the pre-stripping code and passes against the
single-canonicaliser code.
"""

import json
import time

import pytest

from api.routes.market_data_health import (
    _parse_stream_key,
    _split_symbols,
    get_candle_health,
)
from bot_module import config as bot_config
from bot_module.symbol_identity import canonical_market_symbol

# NO module-level timestamp here on purpose: the endpoint takes its own "now"
# when it answers, so a timestamp frozen at import time ages out on a slow
# machine - the CI suite runs for minutes, and there the heartbeat was already
# ten minutes old, so the stream read "silent" instead of "live" and this
# test failed for a reason that had nothing to do with the defect it guards.
# The heartbeat is stamped per call instead.

USER_ID = "7"

# The registry member as the subscriber publishes it: the CANONICAL label.
REGISTRY_MEMBER = "okx:futures_usdtm:BTCUSDT@kline_1m"

# The same market, spelled the way ccxt spells it.
CCXT_SPELLING = "BTC/USDT:USDT"


def _heartbeat_key(exchange, market_type, symbol, timeframe):
    return (
        f"{bot_config.MARKET_DATA_CANDLE_HEALTH_KEY_PREFIX}:"
        f"{exchange}:{market_type}:{symbol}:{timeframe}"
    )


class _FakeRedis:
    """Just the Redis calls the candle-health endpoint makes."""

    def __init__(self, members, strategy_payloads=None, heartbeats=None):
        self._members = list(members)
        self._strategy_payloads = dict(strategy_payloads or {})
        self._heartbeats = dict(heartbeats or {})

    async def smembers(self, _key):
        return set(self._members)

    async def keys(self, _pattern):
        return list(self._strategy_payloads.keys())

    async def mget(self, keys):
        out = []
        for key in keys:
            if key in self._strategy_payloads:
                out.append(json.dumps(self._strategy_payloads[key]))
            else:
                out.append(self._heartbeats.get(key))
        return out


class _FakeUser:
    def __init__(self, user_id):
        self.id = user_id


def _strategy(symbol, name="paper-test"):
    """One running strategy, as the controller publishes it."""
    return {
        "id": "s-1",
        "name": name,
        "mode": "paper",
        "user_id": USER_ID,
        "symbol": symbol,
    }


def _redis_with_strategy(symbol):
    return _FakeRedis(
        [REGISTRY_MEMBER],
        strategy_payloads={"depthsight:state:strategies:7:s-1": [_strategy(symbol)]},
        heartbeats={
            # Stamped NOW, when this fake is built: five seconds old, so the
            # stream reads "live" no matter how long the suite has been running.
            _heartbeat_key("okx", "futures_usdtm", "BTCUSDT", "1m"): str(
                int(time.time() * 1000) - 5_000
            )
        },
    )


# --- the owner-map key must be the canonical label ---------------------------


def test_every_spelling_of_one_market_produces_one_owner_map_key():
    """One market, four spellings, ONE key."""
    keys = {
        spelling: _split_symbols(spelling)
        for spelling in ("BTCUSDT", "BTC-USDT", "BTC-USDT-SWAP", CCXT_SPELLING)
    }

    assert keys["BTCUSDT"] == ["BTCUSDT"], keys
    assert keys["BTC-USDT"] == ["BTCUSDT"], keys
    assert keys["BTC-USDT-SWAP"] == ["BTCUSDT"], keys
    # The ccxt spelling is the one that used to be mangled.
    assert keys[CCXT_SPELLING] == ["BTCUSDT"], keys


def test_the_owner_map_key_equals_the_canonical_label_the_registry_lookup_uses():
    """The two sides of the lookup must ask for the SAME key.

    The registry side is the canonicaliser applied to the parsed stream
    symbol. The owner side must produce exactly that key, or the owner map
    and the registry can never meet.
    """
    registry_label = canonical_market_symbol(
        _parse_stream_key(REGISTRY_MEMBER)["symbol"]
    )

    assert registry_label == "BTCUSDT"
    assert _split_symbols(CCXT_SPELLING) == [registry_label]
    assert _split_symbols("BTCUSDT") == [registry_label]


def test_a_different_market_does_not_collapse_into_the_same_owner_map_key():
    """The canonicaliser is canonical-AND-EQUAL, never a prefix test."""
    assert _split_symbols("ETHUSDT") == ["ETHUSDT"]
    assert _split_symbols("BTC-USDC") == ["BTCUSDC"]
    assert _split_symbols("ETHUSDT") != _split_symbols("BTCUSDT")


# --- the consequence: the stream keeps its owner ------------------------------


@pytest.mark.asyncio
async def test_a_ccxt_spelled_strategy_still_owns_its_stream():
    """A ccxt-spelled config must be attributed to its stream.

    Before the fix the owner map was keyed "BTCUSDTUSDT" while the registry
    lookup asked for "BTCUSDT", so no owner was found and the entry came
    back with no strategy at all.
    """
    response = await get_candle_health(
        mode="paper",
        app_redis=_redis_with_strategy(CCXT_SPELLING),
        current_user=_FakeUser(USER_ID),
    )

    assert len(response.streams) == 1, response.streams
    entry = response.streams[0]
    assert entry.strategy_id == "s-1", entry
    assert entry.strategy_name == "paper-test", entry
    assert entry.symbol == "BTCUSDT", entry
    assert entry.status == "live", entry


def _identity(entry):
    """The fields that say WHICH stream this is and WHO owns it."""
    return (
        entry.strategy_id,
        entry.strategy_name,
        entry.exchange,
        entry.market_type,
        entry.symbol,
        entry.timeframe,
        entry.status,
    )


@pytest.mark.asyncio
async def test_the_legacy_spelling_owns_the_same_stream_the_same_way():
    """The two spellings must behave IDENTICALLY on the endpoint."""
    ccxt = await get_candle_health(
        mode="paper",
        app_redis=_redis_with_strategy(CCXT_SPELLING),
        current_user=_FakeUser(USER_ID),
    )
    legacy = await get_candle_health(
        mode="paper",
        app_redis=_redis_with_strategy("BTCUSDT"),
        current_user=_FakeUser(USER_ID),
    )

    assert [_identity(e) for e in ccxt.streams] == [
        _identity(e) for e in legacy.streams
    ]
