# api/routes/market_data_health.py
#
# FIX 2026-09-20: per-stream candle-flow health endpoint.
#
# The bot's data_consumer maintains two pieces of Redis state:
#   1. A GLOBAL SET  market_data:active_streams  -> { stream_key, ... }
#      where stream_key = "{exchange}:{market_type}:{uc_symbol}@kline_{tf}"
#      Members are added on local subscribe, removed on unsubscribe.
#   2. PER-STREAM HEARTBEAT KEYS  market_data:candle_received:{exchange}:{market_type}:{uc_symbol}:{timeframe}
#      value: epoch ms; TTL: MARKET_DATA_CANDLE_HEALTH_TTL_SECONDS (default 600s)
#      Written on every kline receive (open OR close) by _update_local_cache.
#
# This endpoint:
#   - Reads the active streams SET to enumerate currently-subscribed streams
#   - Joins against the user's running strategies to annotate owner
#   - MGETs the heartbeat keys to compute "live" / "stale" / "silent" / "unknown"
#
# The dashboard uses these to render a per-strategy candle-flow indicator so
# users can tell at a glance whether their bots are receiving data. Without
# this, "is it actually working?" is guesswork.
#
# FIX 2026-12-01: the system-status summary distinguishes a MISSING heartbeat
# from an unreadable one.
#
# The heartbeat key carries a 600 s TTL, so its ABSENCE is not ignorance --
# it is positive evidence that the stream delivered no candle for more than
# ten minutes. The old code reported that as "unknown" and let it force
# "degraded" forever, which is how one dead DUPLICATE label of a live market
# ("BTCUSDT" beside "BTC-USDT", both meaning BTC/USDT:USDT) kept the panel
# red while the market itself was streaming fine. The summary now says which
# of the two it is:
#
#   live      -- a heartbeat younger than 1.5x the timeframe.
#   stale     -- a heartbeat older than 1.5x the timeframe: the stream
#                stopped RECENTLY and is still inside its TTL. A problem.
#   silent    -- a heartbeat older than 5x the timeframe. A problem.
#   expired   -- NO heartbeat key at all: no candle for more than the 600 s
#                TTL. A problem, UNLESS another member covers the same market
#                and timeframe, in which case it is reported as:
#   duplicate -- no heartbeat, but a LIVE member for the same market and
#                timeframe exists. This member is a leftover label of a
#                stream that IS flowing, so it is counted separately and
#                does NOT degrade the verdict.
#
# A genuine outage is still reported: when the live member dies too, no live
# sibling remains and the expired member degrades the panel.
#
# NOTE: the per-stream endpoint (/candle-health) keeps the older vocabulary
# ("live"/"stale"/"silent"/"unknown") because its `status` field is a
# published, enum-typed API contract (api/schemas.py + the dashboard's
# CandleHealthStatus type). It reports what it knows about THAT member; the
# summary above is what the panel's verdict is made of.

import json
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import redis.asyncio as redis
from fastapi import APIRouter, Depends, Query

from .. import models, schemas
from ..dependencies import get_current_user
from ..redis_client import get_redis_client
from bot_module import config as bot_config
from bot_module.symbol_identity import canonical_market_symbol

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/market-data", tags=["market-data"])


# Parses stream_key = "{exchange}:{market_type}:{sym_lowercase}@kline_{tf}"
# into (exchange, market_type, uc_symbol, timeframe). Returns None if shape
# doesn't match (depth / aggTrade / openInterest streams are ignored — this
# endpoint surfaces kline flows only).
_KLINE_STREAM_RE = re.compile(
    r"^(?P<exchange>[^:]+):(?P<market_type>[^:]+):(?P<symbol>[^@]+)@kline_(?P<tf>[^:]+)$"
)


def _parse_stream_key(stream_key: str) -> Optional[Dict[str, str]]:
    if not isinstance(stream_key, str):
        return None
    m = _KLINE_STREAM_RE.match(stream_key.strip())
    if not m:
        return None
    return {
        "exchange": m.group("exchange"),
        "market_type": m.group("market_type"),
        "symbol": m.group("symbol").upper(),
        "timeframe": m.group("tf"),
    }


def _classify(seconds: Optional[float], timeframe: str) -> str:
    """Map seconds-since-last-candle to live/stale/silent.

    Thresholds scale with timeframe so a 1m stream is judged by seconds while
    a 4h stream is judged by hours. This is a UX indicator, not a circuit breaker.

    `seconds is None` means "no usable heartbeat" -- the key is missing
    (expired) or its value is unreadable. The caller decides what that means:
    the per-stream endpoint publishes it as "unknown", while the system-status
    summary distinguishes a missing key ("expired": evidence of silence) from
    an unreadable one ("unknown": genuinely not known).
    """
    if seconds is None:
        return "unknown"
    try:
        unit = timeframe[-1]
        num = int(timeframe[:-1])
        if unit == "m":
            tf_secs = num * 60
        elif unit == "h":
            tf_secs = num * 3600
        elif unit == "d":
            tf_secs = num * 86400
        else:
            tf_secs = 60
    except (ValueError, IndexError):
        tf_secs = 60
    if seconds <= tf_secs * 1.5:
        return "live"
    if seconds <= tf_secs * 5:
        return "stale"
    return "silent"


def _split_symbols(s: str) -> List[str]:
    """Static-mode strategies store symbols as "BTCUSDT, ETHUSDT".
    Return a clean list of UC symbols when possible.

    The other published labels are NOT symbol lists and must never be
    mistaken for one: "Dynamic (All)" (a screener-fed strategy) and
    "No symbols" (the publisher's honest label for a strategy whose
    resolved pool is empty). Parsing either as a symbol would tag a
    stream with a symbol that does not exist.

    The symbols are returned in their CANONICAL form (bot_module/symbol_identity.py)
    so they can be compared with the registry members, which are published
    under the canonical label. A strategy configured with "BTC-USDT" and a
    stream published as "BTCUSDT" are the SAME market and must find each
    other.

    FIX 2026-12-01: the canonicaliser is applied to the RAW spelling, never
    to a pre-stripped one. The owner map and the registry lookup must ask for
    the SAME key, and the pre-stripping broke that: it removed "/" and ":"
    first, so the ":USDT" settle suffix the canonicaliser recognises was gone
    before it ever saw the symbol --

        "BTC/USDT:USDT" -> "BTCUSDT:USDT" -> "BTCUSDTUSDT" -> "BTCUSDTUSDT"

    -- a market that exists nowhere else, while the registry lookup asked for
    "BTCUSDT". A ccxt-spelled strategy therefore lost its stream ownership in
    /candle-health (the entry came back with no strategy_id and no
    strategy_name). One canonicaliser, one key.
    """
    if not isinstance(s, str):
        return []
    if "Dynamic" in s or s.strip() in ("No symbols", "None"):
        return []
    out: List[str] = []
    for part in s.split(","):
        canonical = canonical_market_symbol(part.strip())
        if canonical:
            out.append(canonical)
    return out


@router.get("/candle-health", response_model=schemas.CandleHealthResponse)
async def get_candle_health(
    mode: str = Query("paper", json_schema_extra={"enum": ["live", "paper"]}),
    app_redis: redis.Redis = Depends(get_redis_client),
    current_user: models.User = Depends(get_current_user),
):
    """Return candle-flow health for the user's active streams.

    All Redis state for this endpoint lives in APP redis (single client):
      - market_data:active_streams SET + market_data:candle_received:* STRING
        heartbeat keys (written by the bot's heartbeat writer in data_consumer.py).
      - running_strategies:{user_id} SET + per-strategy STRING keys
        (written by the bot's strategy-start handler).

    The candle-health state was originally placed in a separate market redis
    container for throughput isolation, but candle-health is the only consumer
    that crosses both containers — keeping all of this in APP redis removes
    the cross-container auth complexity.
    """
    now_ms = int(time.time() * 1000)
    entries: List[schemas.CandleHealthEntry] = []

    try:
        # 1. Read the GLOBAL active-streams set to learn what's subscribed.
        raw_streams = await app_redis.smembers(
            bot_config.MARKET_DATA_ACTIVE_STREAMS_SET_KEY
        )
        active_streams: List[Dict[str, str]] = []
        for sk in raw_streams or []:
            parsed = _parse_stream_key(sk)
            if parsed:
                active_streams.append(parsed)

        # 2. Build a lookup of (user-relevant) symbols per user — read their
        #    running strategies so we can tag entries with strategy_name.
        #    NOTE: the controller publishes market_type as "futures" / "spot"
        #    while stream_keys encode it as "futures_usdtm" / "spot" / etc.
        #    Match loosely by symbol only — for static strategies we don't
        #    need to nail the exact market_type since the dashboard only
        #    cares about "is data flowing for this user's symbols".
        user_symbol_to_strategy: Dict[str, Dict[str, Any]] = {}
        base_strategies_key = (
            f"{bot_config.REDIS_STATE_KEY_STRATEGIES}:{current_user.id}"
        )
        pattern = f"{base_strategies_key}:*"
        keys = await app_redis.keys(pattern)
        if keys:
            values = await app_redis.mget(keys)
            for raw in values:
                if not raw:
                    continue
                try:
                    arr = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    continue
                for strat in arr or []:
                    if not isinstance(strat, dict):
                        continue
                    if strat.get("mode") != mode:
                        continue
                    if str(strat.get("user_id")) != str(current_user.id):
                        continue
                    syms = _split_symbols(strat.get("symbol", ""))
                    owner = {
                        "id": str(strat.get("id")),
                        "name": strat.get("name")
                        or strat.get("strategy_name"),
                    }
                    for s in syms:
                        # First strategy wins per symbol — keeps the chip
                        # labeled with the owning strategy on the dashboard.
                        user_symbol_to_strategy.setdefault(s, owner)

        # 3. Filter active streams to ones that are relevant to this user.
        #    A stream is "relevant" if its symbol matches one of the user's
        #    running strategies (DYNAMIC-mode strategies don't have a
        #    concrete symbol list so they won't match anything here — we'll
        #    still show all active streams below if no static matches).
        relevant: List[Tuple[Dict[str, str], Optional[Dict[str, Any]]]] = []
        for parsed in active_streams:
            # Canonical identity for the OWNER lookup: the strategy list and
            # the registry speak different spellings of the same market
            # ("BTC-USDT" in a config, "BTCUSDT" in the stream key).
            sym = canonical_market_symbol(parsed["symbol"])
            owner = user_symbol_to_strategy.get(sym)
            if owner:
                relevant.append((parsed, owner))

        # If we couldn't match any stream against user symbols but there
        # are active streams, surface them all (anonymous). This covers:
        #  - dynamic-mode strategies where symbol list is "Dynamic (All)"
        #  - users whose running strategy list briefly emptied
        if not relevant and active_streams:
            relevant = [(p, None) for p in active_streams]

        # 4. MGET heartbeats for relevant streams.
        if relevant:
            redis_keys = [
                (
                    f"{bot_config.MARKET_DATA_CANDLE_HEALTH_KEY_PREFIX}:"
                    f"{p['exchange']}:{p['market_type']}:{p['symbol']}:{p['timeframe']}"
                )
                for p, _ in relevant
            ]
            raw_values = await app_redis.mget(redis_keys)
            for (parsed, owner), raw in zip(relevant, raw_values):
                last_ts_ms: Optional[int] = None
                seconds: Optional[float] = None
                if raw:
                    try:
                        last_ts_ms = int(raw)
                        seconds = max(0.0, (now_ms - last_ts_ms) / 1000.0)
                    except (TypeError, ValueError):
                        pass
                entries.append(
                    schemas.CandleHealthEntry(
                        strategy_id=(owner or {}).get("id"),
                        strategy_name=(owner or {}).get("name"),
                        exchange=parsed["exchange"],
                        market_type=parsed["market_type"],
                        symbol=parsed["symbol"],
                        timeframe=parsed["timeframe"],
                        last_candle_ts_ms=last_ts_ms,
                        seconds_since_last_candle=(
                            round(seconds, 1) if seconds is not None else None
                        ),
                        status=_classify(seconds, parsed["timeframe"]),
                    )
                )

        # Sort: live first, then stale, then silent, then unknown; tie-break
        # by symbol then timeframe.
        _ORDER = {"live": 0, "stale": 1, "silent": 2, "unknown": 3}
        entries.sort(
            key=lambda e: (
                _ORDER.get(e.status, 9),
                e.symbol,
                e.timeframe,
            )
        )

    except Exception as e:
        logger.error(f"[/market-data/candle-health] failed: {e}", exc_info=True)

    return schemas.CandleHealthResponse(streams=entries, evaluated_at_ms=now_ms)


# Severity ordering for a stream's candle-flow state. `silent` is the worst
# (a subscribed stream that is delivering nothing); `expired` means the
# heartbeat key is gone, which is evidence of silence rather than ignorance;
# `unknown` means the heartbeat exists but could not be read. `duplicate`
# is a leftover label of a stream that IS flowing -- it is not a problem, so
# it sorts with the healthy streams.
_STREAM_SEVERITY = {
    "live": 0,
    "duplicate": 0,
    "stale": 1,
    "expired": 2,
    "unknown": 2,
    "silent": 3,
}

# How each state is named in the human-readable detail string.
_STREAM_STATE_LABELS = {
    "live": "live",
    "stale": "stale",
    "silent": "silent",
    "expired": "expired",
    "duplicate": "duplicate label of a live stream",
    "unknown": "unknown",
}

# The order the states are listed in the detail string.
_STREAM_STATE_ORDER = ("live", "stale", "silent", "expired", "duplicate", "unknown")

# The states that mean "something is wrong with this stream".
_STREAM_PROBLEM_STATES = ("silent", "stale", "expired", "unknown")


async def summarize_kline_stream_health(
    app_redis: redis.Redis, now_ms: Optional[int] = None
) -> Dict[str, Any]:
    """Aggregate every subscribed kline stream into one health verdict.

    Single source of truth for BOTH this module's per-stream endpoint and the
    system-status panel, so the two can never disagree about whether the feed
    is alive.

    Returns a dict with:
      status  -- "ok" | "degraded" | "error" | "idle"
      counts  -- per-state stream counts
      detail  -- a human-readable reason, so a red panel is actionable
      worst   -- the specific offending streams (bounded)

    Status rules, and the reasoning behind each:
      idle     -- nothing is subscribed. A fresh install, or nobody trading.
                 Deliberately NOT "ok": we have no evidence either way, and
                 reporting "ok" would be a health line that always agrees
                 with itself.
      ok       -- every subscribed stream is live, or is a duplicate label of
                 a live stream.
      degraded -- some stream is stale, or its heartbeat key expired with no
                 live stream covering the same market and timeframe.
      error    -- at least one subscribed stream is silent: it is marked
                 active but is delivering nothing. This is the exact failure
                 that left strategies "running" with a frozen balance.

    FIX 2026-12-01: a member whose heartbeat key is MISSING is not "unknown".
    The key carries a 600 s TTL, so its absence proves the stream delivered no
    candle for more than ten minutes. When another member covers the same
    market and timeframe and IS live, the missing member is a leftover
    duplicate label of a flowing stream and is reported separately
    ("duplicate") instead of forcing the panel to "degraded" forever.
    """
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms

    raw_streams = await app_redis.smembers(
        bot_config.MARKET_DATA_ACTIVE_STREAMS_SET_KEY
    )
    parsed_list = []
    for sk in raw_streams or []:
        parsed = _parse_stream_key(sk)
        if parsed:
            parsed_list.append(parsed)

    total = len(parsed_list)
    if total == 0:
        return {
            "status": "idle",
            "counts": {
                "live": 0,
                "stale": 0,
                "silent": 0,
                "expired": 0,
                "duplicate": 0,
                "unknown": 0,
            },
            "total": 0,
            "detail": "No kline streams subscribed (no strategies running).",
            "worst": [],
        }

    redis_keys = [
        (
            f"{bot_config.MARKET_DATA_CANDLE_HEALTH_KEY_PREFIX}:"
            f"{p['exchange']}:{p['market_type']}:{p['symbol']}:{p['timeframe']}"
        )
        for p in parsed_list
    ]
    raw_values = await app_redis.mget(redis_keys)

    counts = {
        "live": 0,
        "stale": 0,
        "silent": 0,
        "expired": 0,
        "duplicate": 0,
        "unknown": 0,
    }
    per_stream = []
    market_keys: List[Tuple[str, str, str, str]] = []
    states: List[str] = []
    for parsed, raw in zip(parsed_list, raw_values):
        seconds: Optional[float] = None
        if raw is not None:
            try:
                seconds = max(0.0, (now_ms - int(raw)) / 1000.0)
            except (TypeError, ValueError):
                seconds = None
        if raw is None:
            # The heartbeat key is GONE. It carries a TTL of
            # MARKET_DATA_CANDLE_HEALTH_TTL_SECONDS (600 s), so a missing key
            # is positive EVIDENCE that this stream delivered no candle for
            # more than that -- not "we do not know". An unreadable value
            # (raw is not None but does not parse) stays "unknown".
            state = "expired"
        else:
            state = _classify(seconds, parsed["timeframe"])
        states.append(state)
        market_keys.append(
            (
                parsed["exchange"],
                parsed["market_type"],
                canonical_market_symbol(parsed["symbol"]),
                parsed["timeframe"],
            )
        )
        per_stream.append(
            {
                "symbol": parsed["symbol"],
                "timeframe": parsed["timeframe"],
                "status": state,
                "seconds_since_last_candle": round(seconds, 1)
                if seconds is not None
                else None,
            }
        )

    # A member with no heartbeat is only an OUTAGE if nothing else covers its
    # market and timeframe. If a LIVE member exists for the same market (the
    # canonical label, so "BTCUSDT" and "BTC-USDT" are the same market) and
    # the same timeframe, this member is a leftover DUPLICATE label of a
    # stream that IS flowing: the market has data, so it must not keep the
    # panel red.
    live_markets = {
        market_key
        for market_key, state in zip(market_keys, states)
        if state == "live"
    }
    for index, state in enumerate(states):
        if state == "expired" and market_keys[index] in live_markets:
            states[index] = "duplicate"
            per_stream[index]["status"] = "duplicate"

    for state in states:
        counts[state] = counts.get(state, 0) + 1

    worst_states = sorted(
        per_stream, key=lambda s: _STREAM_SEVERITY.get(s["status"], 9), reverse=True
    )

    if counts.get("silent"):
        status = "error"
    elif counts.get("stale") or counts.get("expired") or counts.get("unknown"):
        status = "degraded"
    else:
        status = "ok"

    parts = [
        f"{counts[k]} {_STREAM_STATE_LABELS.get(k, k)}"
        for k in _STREAM_STATE_ORDER
        if counts.get(k)
    ]
    detail = f"{', '.join(parts)} of {total} kline streams."
    offenders = [s for s in worst_states if s["status"] in _STREAM_PROBLEM_STATES][:3]
    if offenders:
        named = ", ".join(
            f"{o['symbol']}@{o['timeframe']} ({o['status']})" for o in offenders
        )
        detail = f"{detail} Worst: {named}."

    return {
        "status": status,
        "counts": counts,
        "total": total,
        "detail": detail,
        "worst": offenders,
    }
