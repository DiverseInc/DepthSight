# bot_module/data_consumer.py

import asyncio
import json
import logging
import websockets  # Ensure it is imported
from websockets.protocol import State  # Changed from websockets.enums
from websockets.exceptions import (
    ConnectionClosed,
    ConnectionClosedOK,
    WebSocketException,
    ConnectionClosedError,
    InvalidURI,
)
from typing import List, Dict, Any, Optional, Set, Tuple, TYPE_CHECKING
from collections import defaultdict, deque
from datetime import datetime, timezone, timedelta
import pandas as pd
import pandas_ta as ta  # noqa: F401  # Imported for DataFrame .ta accessor side-effect
import time  # For unique stream IDs
import math
import uuid

from bot_module import config
from bot_module.screener_feed import describe_ws_url_problem, ws_origin_header
from bot_module.symbol_identity import canonical_market_symbol
from .data_loader import download_klines, download_open_interest  # Ensure imported
from .utils import (
    calculate_scalper_natr,
    add_relative_volume,
    add_volume_percentile_rank,
)

try:
    import redis.asyncio as redis_asyncio
except ImportError:  # pragma: no cover
    redis_asyncio = None

if TYPE_CHECKING:
    from bot_module.exchanges import ExchangeExecutor  # Exchange executor type hinting
    from bot_module.controller import TradingController  # Import for type hinting

logger = logging.getLogger("bot_module.data_consumer")
if not logging.getLogger("bot_module").hasHandlers():
    logging.basicConfig(level=logging.INFO, format=config.LOG_FORMAT)
    logger.warning(
        "Root logger 'bot_module' has no handlers for DataConsumer. Basic config applied."
    )

# Constants for caches and WebSocket
DEFAULT_KLINE_CACHE_SIZE_CONFIG = getattr(
    config, "DEFAULT_KLINE_CACHE_SIZE", 5000
)  # Use common parameter
DEFAULT_TRADE_CACHE_SIZE = getattr(
    config, "DEFAULT_TRADE_CACHE_SIZE", 100
)  # For aggTrade
BINANCE_WS_RECONNECT_DELAY_BASE = 5  # Seconds
BINANCE_WS_MAX_RECONNECT_DELAY = 300  # Seconds (5 min). FIX 2026-09-23: raised from 60s so stuck-upstream HTTP 525 from Cloudflare (or any persistent connection-refused) doesn't fill the bot logs every minute across many controllers.

# Minimum spacing between CRITICAL escalations, in failures. At the 300s
# reconnect delay this is roughly one CRITICAL every 50 minutes.
WS_CRITICAL_ESCALATION_MIN_CADENCE = 5


def should_escalate_ws_failure(consecutive_failures: int, threshold: int) -> bool:
    """Should a main_app_ws failure be escalated to CRITICAL?

    Escalation exists so a dead symbol source is not buried under throttled
    reconnects: while SYMBOL_SOURCE_MODE is "MAIN_APP" there is no automatic
    fallback, so every DYNAMIC-mode strategy is blind until this feed returns.

    The original predicate was `consecutive_failures in (t, t*3, t*10)` --
    exact membership. It therefore fired at 10, 30 and 100 and then went
    permanently silent, because the counter only resets on a SUCCESSFUL
    connect. The longer the outage ran, the quieter it got. Observed live on
    2026-10-06: a 50-consecutive-failure outage logging only WARNING, which is
    precisely the burying the escalation was written to prevent.

    So: fire at every multiple of the threshold once past it. `>=` alone would
    flood (every single failure past the threshold), hence the cadence floor.
    """
    try:
        t = int(threshold)
    except (TypeError, ValueError):
        t = 10
    if t < 1:
        t = 1
    n = int(consecutive_failures)
    if n < t:
        return False
    return n % max(t, WS_CRITICAL_ESCALATION_MIN_CADENCE) == 0

# New constants for tape metrics
TAPE_METRIC_WINDOWS = [5, 10, 30, 60, 120]  # Seconds

# ============================================================================================
# GLOBAL WEBSOCKET SUBSCRIPTION REGISTRY (for multi-user mode)
# Prevents duplication of WebSocket connections when multiple users
# trade the same symbols.
# ============================================================================================
_global_ws_registry_lock = asyncio.Lock()
# Format: {stream_key: {'task': asyncio.Task, 'client': websocket, 'ref_count': int, 'consumers': set()}}
_global_ws_registry: Dict[str, Dict[str, Any]] = {}

# event_queue registry for broadcast
# When the global WebSocket receives data, it broadcasts events to ALL
# registered queues, not just the subscription creator's queue.
# Format: {stream_key: Set[asyncio.Queue]}
_global_event_queues: Dict[str, Set[asyncio.Queue]] = defaultdict(set)
_global_event_queues_lock = asyncio.Lock()

# Generation counter per shared ccxt.pro client, keyed by id(client).
#
# The ccxt.pro client comes from the executor (see `_ccxt_pro_data_ws_loop`:
# `ccxt_pro_client = getattr(executor, "_exchange_pro", None)`), so ONE socket
# is shared by every stream on that executor -- BTCUSDT 1m, BTCUSDT 1h,
# BTCUSDT 4h, BTCUSDT openInterest and every other symbol using the same
# market type. When the silence watchdog decides a socket is wedged it has to
# close it to force a fresh connection, and that close is collateral damage:
# the sibling streams are left holding a closed client and silently deliver
# nothing forever.
#
# So closing a client bumps its generation. Every loop records the generation
# it started on and watches for a change; a loop that sees its generation move
# tears itself down and re-subscribes on the fresh socket, instead of hanging
# on a connection that no longer exists.
_client_generation: Dict[int, int] = {}

# Last time ANY stream on a given shared ccxt client received data.
# This is what lets a stream's silence watchdog tell "the socket is dead"
# apart from "this one channel is quiet" — the difference between recycling a
# connection and needlessly killing every sibling on it. Keyed by id(client).
_client_last_data: Dict[int, float] = {}

# Consecutive self-heals per stream, for backoff. Reset on data received.
_stream_reheal_count: Dict[str, int] = {}

# Shared data cache available to all DataConsumer
_global_kline_cache: Dict[str, deque] = defaultdict(
    lambda: deque(maxlen=DEFAULT_KLINE_CACHE_SIZE_CONFIG)
)
_global_kline_df_cache: Dict[str, pd.DataFrame] = {}
_global_depth_cache: Dict[str, Dict[str, Any]] = {}
_global_agg_trade_deques: Dict[str, deque] = defaultdict(lambda: deque())
_global_cache_lock = asyncio.Lock()
_global_history_loaded_keys: Set[str] = set()
_global_history_download_tasks: Dict[str, asyncio.Task] = {}

# Global cache of indicators and pair data
# All DataConsumers will read/write here to see the same indicators (ATR, SMA, etc.)
_global_active_pairs: Dict[str, Dict[str, Any]] = defaultdict(dict)
_global_pairs_lock = asyncio.Lock()


async def _is_global_stream_active(
    stream_key: str, task: Optional[asyncio.Task] = None
) -> bool:
    async with _global_ws_registry_lock:
        entry = _global_ws_registry.get(stream_key)
        if not entry or entry.get("ref_count", 0) <= 0:
            return False
        if task is not None and entry.get("task") is not task:
            return False
        return True


def _build_kline_dataframe_from_cache_rows(
    data_list: List[Tuple[Any, ...]],
) -> pd.DataFrame:
    cols = ["open_time", "open", "high", "low", "close", "volume"]
    if not data_list:
        empty_df = pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
        empty_df.index = pd.DatetimeIndex([], name="open_time", tz="UTC")
        return empty_df

    df = pd.DataFrame(data_list, columns=cols)
    df["open_time"] = pd.to_datetime(df["open_time"], unit="ms", utc=True)
    df = df.set_index("open_time")
    numeric_cols = ["open", "high", "low", "close", "volume"]
    df[numeric_cols] = df[numeric_cols].apply(pd.to_numeric, errors="coerce")
    df.dropna(subset=numeric_cols, inplace=True)
    return df


def _upsert_kline_dataframe_cache(
    df: Optional[pd.DataFrame], candle_tuple: Tuple[Any, ...]
) -> pd.DataFrame:
    ts = pd.to_datetime(int(candle_tuple[0]), unit="ms", utc=True)
    values = [
        float(candle_tuple[1]),
        float(candle_tuple[2]),
        float(candle_tuple[3]),
        float(candle_tuple[4]),
        float(candle_tuple[5]),
    ]
    cols = ["open", "high", "low", "close", "volume"]

    if df is None or df.empty:
        new_df = pd.DataFrame([values], columns=cols)
        new_df.index = pd.DatetimeIndex([ts], name="open_time")
        return new_df

    if df.index[-1] == ts:
        df.iloc[-1] = values
        return df

    df.loc[ts, cols] = values
    if len(df) > DEFAULT_KLINE_CACHE_SIZE_CONFIG:
        return df.iloc[-DEFAULT_KLINE_CACHE_SIZE_CONFIG:].copy()
    return df


def _build_recent_trades_dataframe_from_cache_rows(
    trades_list: List[Dict[str, Any]],
) -> pd.DataFrame:
    if not trades_list:
        empty_df = pd.DataFrame(columns=["price", "quantity", "is_buyer_maker"])
        empty_df.index = pd.DatetimeIndex([], name="timestamp", tz="UTC")
        return empty_df

    df = pd.DataFrame(trades_list)
    df["price"] = pd.to_numeric(df["p"])
    df["quantity"] = pd.to_numeric(df["q"])
    df["timestamp"] = pd.to_datetime(df["T"], unit="ms", utc=True)
    df["is_buyer_maker"] = df["m"]
    df = df[["timestamp", "price", "quantity", "is_buyer_maker"]].copy()
    df.set_index("timestamp", inplace=True)
    return df


def normalize_symbol_for_binance(raw_symbol: str) -> str:
    """Normalizes the symbol name to the standard Binance format (e.g., BTCUSDT)."""
    normalized = raw_symbol.replace("/", "")
    if normalized.endswith(":USDT"):
        normalized = normalized[:-5]
    return normalized.upper()  # Always return in uppercase


def _normalize_market_type_for_cache(market_type: Optional[str]) -> str:
    raw = (
        str(market_type or config.TRADING_MARKET_TYPE or "futures_usdtm")
        .strip()
        .lower()
    )
    if raw in {"futures", "future", "futures_usdtm", "usdtm", "linear"}:
        return "futures_usdtm"
    if raw == "spot":
        return "spot"
    return raw


def _kline_cache_key(
    symbol: str,
    timeframe: str,
    exchange: str = "binance",
    market_type: Optional[str] = None,
) -> str:
    # Canonical label (bot_module/symbol_identity.py): ONE market must have ONE
    # cache key, or the two spellings of it ("BTCUSDT" / "BTC-USDT") read and
    # write different slots and the reader sees an empty series.
    return f"{exchange}:{_normalize_market_type_for_cache(market_type)}:{canonical_market_symbol(symbol)}:{timeframe}"


def _trade_cache_key(
    symbol: str, exchange: str = "binance", market_type: Optional[str] = None
) -> str:
    return (
        f"{exchange}:{_normalize_market_type_for_cache(market_type)}:{canonical_market_symbol(symbol)}"
    )


def _market_data_redis_event_channel(stream_key: str) -> str:
    return f"{getattr(config, 'MARKET_DATA_REDIS_EVENT_CHANNEL_PREFIX', 'depthsight:market_data:events')}:{stream_key}"


def _market_data_redis_snapshot_key(stream_key: str) -> str:
    return f"{getattr(config, 'MARKET_DATA_REDIS_SNAPSHOT_KEY_PREFIX', 'depthsight:market_data:snapshot')}:{stream_key}"


class DataConsumer:
    def __init__(
        self,
        loop: Optional[asyncio.AbstractEventLoop] = None,
        executor: Optional["ExchangeExecutor"] = None,
        event_queue: Optional[asyncio.Queue] = None,
        controller: Optional["TradingController"] = None,
        market_data_mode: Optional[str] = None,
        market_data_publish_callback: Optional[Any] = None,
    ):
        self.loop = loop or asyncio.get_event_loop()
        self._executor = executor
        self.trading_market_type = getattr(executor, "market_type", None)
        self._market_executors: Dict[str, "ExchangeExecutor"] = {}
        if executor is not None:
            self._market_executors[
                _normalize_market_type_for_cache(getattr(executor, "market_type", None))
            ] = executor
        self.event_queue = event_queue
        self.controller = controller  # New attribute
        self._running = False
        self._market_data_mode = (
            (
                market_data_mode
                or getattr(config, "MARKET_DATA_FANOUT_MODE", "direct")
                or "direct"
            )
            .strip()
            .lower()
        )
        self._use_redis_market_data = self._market_data_mode in {
            "redis",
            "redis_pubsub",
            "pubsub",
        }
        self._market_data_publish_callback = market_data_publish_callback
        self._market_data_subscriber_id = f"dc-{uuid.uuid4().hex}"
        self._redis_market_client: Optional[Any] = None
        self._redis_market_pubsub: Optional[Any] = None
        self._redis_market_listener_task: Optional[asyncio.Task] = None
        self._redis_market_stream_keys: Set[str] = set()
        self._redis_market_stream_specs: Dict[str, Dict[str, Any]] = {}
        self._redis_market_lock = asyncio.Lock()

        # FIX 2026-09-20: dedicated heartbeat client used by _update_local_cache
        # to write candle-flow health keys for the dashboard. Separate from
        # self._redis_market_client (which is only initialized in Redis-fanout
        # mode) so heartbeats work in both Redis-fanout and legacy-direct modes.
        self._heartbeat_redis_client: Optional[Any] = None
        self._heartbeat_redis_lock = asyncio.Lock()

        # Old caches and states (some will be replaced)
        self._active_pairs_from_main_app: List[
            Dict[str, Any]
        ] = []  # Used to get the list of symbols
        self._active_symbols_set: Set[str] = set()
        self._pairs_lock = asyncio.Lock()
        self.pair_update_queue = asyncio.Queue(maxsize=1)

        # WebSocket and subscription management (leave as is)
        self._main_app_ws_task: Optional[asyncio.Task] = None
        self._main_app_ws: Optional[websockets.WebSocketClientProtocol] = None
        self._main_app_ws_connect_lock = asyncio.Lock()
        self._main_app_ws_url = config.MAIN_APP_WS_URL
        self._required_streams_for_main_app: Set[str] = set()
        self._last_sent_subscriptions_to_main_app: Set[str] = set()
        self._binance_market_data_ws_tasks: Dict[str, asyncio.Task] = {}
        self._binance_market_data_clients: Dict[
            str, websockets.WebSocketClientProtocol
        ] = {}
        self._binance_market_data_ws_lock = asyncio.Lock()
        self._requested_binance_streams: Set[str] = set()

        # Raw data caches
        self.kline_deque_maxlen = DEFAULT_KLINE_CACHE_SIZE_CONFIG
        self._kline_cache: Dict[str, deque] = defaultdict(
            lambda: deque(maxlen=self.kline_deque_maxlen)
        )
        self._latest_depth_cache: Dict[str, Dict[str, Any]] = {}
        self._aggtrade_cache_df: Dict[
            str, pd.DataFrame
        ] = {}  # Leave for backward compatibility if someone is using it
        self._open_interest_cache: Dict[str, pd.DataFrame] = {}
        # Warn ONCE that there is no live open-interest feed, rather than on
        # every gather for every subscribed symbol.
        self._open_interest_unavailable_warned = False
        self._data_cache_lock = asyncio.Lock()
        self._binance_market_data_base_url = (
            config.BINANCE_MARKET_DATA_WS_URL_FOR_CONSUMER
        )

        # Adjust URL for sandbox if necessary
        if self._executor and getattr(self._executor, "sandbox", False):
            if "binance" in getattr(self._executor, "exchange_id", ""):
                if "spot" in self._effective_market_type():
                    self._binance_market_data_base_url = (
                        config.BINANCE_SPOT_TESTNET_MARKET_DATA_WS_URL
                    )
                else:
                    self._binance_market_data_base_url = (
                        config.BINANCE_FUTURES_TESTNET_MARKET_DATA_WS_URL
                    )

        # NEW ATTRIBUTES for Specs
        # Central cache storing ALL data for the pair (price, indicators, metrics)
        self._active_pairs: Dict[str, Dict[str, Any]] = defaultdict(dict)

        # Cache for storing recent trades (aggTrade) in deque format
        self.agg_trade_maxlen_seconds = (
            300  # 5 minutes, maximum window for tape analysis
        )
        self._agg_trade_deques: Dict[str, deque] = defaultdict(lambda: deque())

        # Dictionary for storing necessary metrics and indicators for each symbol
        self._required_metrics: Dict[str, Set[str]] = defaultdict(set)
        self._metrics_lock = asyncio.Lock()  # Lock to protect _required_metrics

        # Loading history (no changes)
        self._history_download_semaphore = asyncio.Semaphore(
            getattr(config, "MAX_CONCURRENT_HISTORY_DOWNLOADS", 3)
        )
        self._history_loaded_keys: Set[str] = set()
        self._history_download_tasks: Dict[str, asyncio.Task] = {}

        # Valid symbol caches (unchanged)
        self._valid_symbols_cache: Dict[str, Set[str]] = {}
        self._valid_symbols_cache_last_update: Dict[str, float] = {}
        self._valid_symbols_cache_ttl: float = 3600.0 * 6
        self._valid_symbols_cache_lock = asyncio.Lock()

        logger.info(
            "DataConsumer initialized with new real-time processing capabilities."
        )

    def _effective_market_type(self) -> str:
        return getattr(self, "trading_market_type", None) or config.TRADING_MARKET_TYPE

    def set_market_executors(self, executors: Dict[str, "ExchangeExecutor"]) -> None:
        if not hasattr(self, "_market_executors"):
            self._market_executors = {}
        if not hasattr(self, "_executor"):
            self._executor = None
        for market_type, executor in (executors or {}).items():
            self._market_executors[_normalize_market_type_for_cache(market_type)] = (
                executor
            )

    def _executor_for_market(
        self, market_type: Optional[str] = None
    ) -> Optional["ExchangeExecutor"]:
        normalized = _normalize_market_type_for_cache(
            market_type or self._effective_market_type()
        )
        return self._market_executors.get(normalized) or self._executor

    async def start(self):
        if self._running:
            logger.warning("DataConsumer is already running.")
            return
        self._running = True
        logger.info(
            "Starting DataConsumer... market_data_mode=%s", self._market_data_mode
        )
        if self._use_redis_market_data:
            started = await self._ensure_redis_market_data_started()
            logger.info(
                "_ensure_redis_market_data_started returned %s (client=%s pubsub=%s listener_task=%s)",
                started,
                self._redis_market_client is not None,
                self._redis_market_pubsub is not None,
                self._redis_market_listener_task is not None
                and not self._redis_market_listener_task.done(),
            )
            if not started:
                self._running = False
                return

        # NEW SOURCE SELECTION LOGIC
        source_mode = getattr(config, "SYMBOL_SOURCE_MODE", "MAIN_APP").upper()
        logger.info(f"Symbol source mode: {source_mode}")

        if source_mode == "MAIN_APP":
            # --- THE FEED'S OWN CONFIGURATION IS CHECKED FIRST ---
            #
            # This fork ships NO default MAIN_APP_WS_URL (see config.py), so
            # an empty value means "the operator has not configured the feed",
            # and the upstream's reserved hostname means "this deployment is
            # pointed at someone else's deployment". Neither may be discovered
            # by a reconnect storm, and neither may reach a DYNAMIC strategy
            # as a silent zero-symbol start.
            #
            # The rules live in bot_module/screener_feed.py and are asked HERE,
            # at the point where the feed is actually started, so the
            # consumer, the API route and the bot's command channel cannot
            # drift apart.
            _ws_enabled = bool(getattr(config, "MAIN_APP_WS_ENABLED", False))
            _ws_url_problem = describe_ws_url_problem(self._main_app_ws_url)

            if _ws_enabled and _ws_url_problem is not None:
                # The feed is supposed to run and it CANNOT. Refuse loudly:
                # the DataConsumer does not start, so the deployment says so
                # instead of reconnecting forever against a host that can
                # never answer.
                logger.critical(
                    "REFUSING TO START the screener WebSocket consumer. %s "
                    "The DataConsumer will NOT start: a symbol source that "
                    "cannot work must fail loudly here, not look healthy "
                    "while every DYNAMIC-mode strategy runs with zero "
                    "symbols and never trades.",
                    _ws_url_problem,
                )
                self._running = False
                return

            # The screener loop can be switched off entirely. When nothing can
            # consume its output (SYMBOL_SELECTION_ALLOW_DYNAMIC is false, so
            # DYNAMIC strategies are refused at start), reconnecting to an
            # unreachable host forever is pure cost and floods the logs with a
            # warning that masks real problems. Pinned-symbol and STATIC/FIXED
            # strategies do not use this feed at all.
            if not _ws_enabled:
                # The feed is off BY CONFIGURATION, not by outage -- and that
                # makes the alarm WORSE, not better.
                #
                # The RISK-CONTROL OUTAGE escalation only fires from inside the
                # reconnect-failure handler (data_consumer.py:3530-3540). This
                # branch never creates the WS task, so that handler can never
                # run and the alarm can never fire. A strategy that depends on
                # the feed would sit UNPROTECTED behind a single WARNING line.
                #
                # "Pinned-symbol and STATIC/FIXED strategies are unaffected" was
                # also false. `breakeven_on_regime_change` is implemented in
                # `check_on_screener_update` (strategy.py:3070-3079), reached
                # only from `_dynamic_symbol_selection_loop`
                # (controller.py:5211), which is fed exclusively by this
                # socket. A disabled feed disarms that stop, permanently and
                # silently.
                #
                # The CRITICAL-vs-WARNING decision follows the SAME predicate
                # as the failure path -- `dynamic_possible or regime_at_risk`
                # -- so this branch is never louder than the established rule.
                dynamic_possible = bool(
                    getattr(config, "SYMBOL_SELECTION_ALLOW_DYNAMIC", False)
                )
                regime_at_risk = self._regime_change_controls_at_risk()
                if dynamic_possible or regime_at_risk:
                    if regime_at_risk:
                        logger.critical(
                            "MAIN_APP_WS_ENABLED is false - the screener "
                            "WebSocket loop is DISABLED BY CONFIGURATION, so no "
                            "screener data will ever reach this bot. THIS IS A "
                            "RISK-CONTROL OUTAGE: at least one running strategy "
                            "has breakeven_on_regime_change=true, and that "
                            "regime-change stop (MOVE_SL / CLOSE_POSITION) is "
                            "fed ONLY by this socket. Those positions are "
                            "currently UNPROTECTED by it. Re-enable "
                            "MAIN_APP_WS_ENABLED or disable the option on those "
                            "strategies."
                        )
                    else:
                        logger.critical(
                            "MAIN_APP_WS_ENABLED is false - the screener "
                            "WebSocket loop is DISABLED BY CONFIGURATION. The "
                            "symbol source is DOWN: DYNAMIC-mode strategies "
                            "cannot trade - they have no symbols to subscribe "
                            "to or match against. Pinned-symbol strategies are "
                            "unaffected. The static list is NOT used "
                            "automatically; set SYMBOL_SOURCE_MODE='STATIC_LIST' "
                            "to fall back deliberately."
                        )
                else:
                    logger.warning(
                        "MAIN_APP_WS_ENABLED is false - the screener WebSocket loop "
                        "is disabled. DYNAMIC symbol selection will not work. "
                        "Pinned-symbol and STATIC/FIXED strategies are unaffected."
                    )
                if _ws_url_problem is not None:
                    # The feed is OFF, so this is not what stopped it -- but a
                    # URL that is missing or points at the upstream deployment
                    # will be the cause the moment the feed is switched on.
                    # Say so now, while the operator is reading this line.
                    #
                    # WARNING, not CRITICAL, on purpose. The established rule
                    # in this branch is that the outage alarm fires ONLY when
                    # something would actually be unprotected
                    # (`dynamic_possible or regime_at_risk`) -- making it
                    # louder than that trains operators to ignore it
                    # (tests/test_disabled_ws_feed_raises_risk_alarm.py).
                    # This line is a configuration note, not an outage alarm.
                    logger.warning(
                        "MAIN_APP_WS_URL is not usable either: %s The screener "
                        "loop is disabled by MAIN_APP_WS_ENABLED=false, so this "
                        "is NOT what stopped it -- but it becomes the cause the "
                        "moment the loop is switched on.",
                        _ws_url_problem,
                    )
            elif (
                websockets
                and self._main_app_ws_url
                and self._main_app_ws_url.startswith(("ws://", "wss://"))
            ):
                self._main_app_ws_task = self.loop.create_task(
                    self._main_app_ws_loop(), name="MainAppWSLoop"
                )
            else:
                # The URL was already checked above, so the only way to get
                # here with a usable URL is a missing `websockets` package.
                # The feed still cannot run: refuse, and say why.
                logger.critical(
                    f"SYMBOL_SOURCE_MODE is 'MAIN_APP' and MAIN_APP_WS_URL ('{self._main_app_ws_url}') is a WebSocket URL, but the 'websockets' package is not available in this process. "
                    "The screener feed cannot run and DataConsumer cannot get symbols."
                )
                self._running = False
                return
        elif source_mode == "STATIC_LIST":
            logger.info("Using STATIC_LIST as symbol source.")
            static_symbols = getattr(config, "SYMBOL_SOURCE_STATIC_LIST", [])
            if not static_symbols:
                logger.error(
                    "STATIC_LIST mode is enabled, but SYMBOL_SOURCE_STATIC_LIST is empty in config."
                )
            else:
                # Convert the list of strings into the format expected by _update_active_pairs_from_ws
                # We don't know all the details (atr, price), so we only pass the symbol
                pairs_data = [{"symbol": sym.upper()} for sym in static_symbols]
                await self._update_active_pairs_from_ws(pairs_data)
                # Signaling the controller that the list is ready
                self.pair_update_queue.put_nowait(True)

        elif source_mode == "JSON_FILE":
            json_path = getattr(config, "SYMBOL_SOURCE_JSON_FILE_PATH", None)
            logger.info(f"Using JSON_FILE ('{json_path}') as symbol source.")
            if not json_path:
                logger.error(
                    "JSON_FILE mode enabled, but SYMBOL_SOURCE_JSON_FILE_PATH is not configured."
                )
            else:
                try:
                    with open(json_path, "r") as f:
                        symbols_from_file = json.load(f)
                    if isinstance(symbols_from_file, list) and all(
                        isinstance(s, str) for s in symbols_from_file
                    ):
                        pairs_data = [
                            {"symbol": sym.upper()} for sym in symbols_from_file
                        ]
                        await self._update_active_pairs_from_ws(pairs_data)
                        self.pair_update_queue.put_nowait(True)
                    else:
                        logger.error(
                            f"Invalid format in {json_path}. Expected a JSON array of strings."
                        )
                except FileNotFoundError:
                    logger.error(f"JSON file not found at path: {json_path}")
                except json.JSONDecodeError:
                    logger.error(f"Error decoding JSON from file: {json_path}")
        else:
            logger.error(
                f"Unknown SYMBOL_SOURCE_MODE: '{source_mode}'. DataConsumer will not receive symbols."
            )
        # END OF NEW LOGIC

        logger.info("DataConsumer started.")

    async def stop(self):
        if not self._running:
            logger.info("DataConsumer is not running.")
            return
        logger.info("Stopping DataConsumer...")
        self._running = False

        # Main App WebSocket Shutdown
        main_app_task_ref: Optional[asyncio.Task] = None
        main_app_client_ref: Optional[websockets.WebSocketClientProtocol] = None

        if self._main_app_ws_task and not self._main_app_ws_task.done():
            self._main_app_ws_task.cancel()
            main_app_task_ref = self._main_app_ws_task

        # Store client ref and clear instance variable to prevent re-use
        main_app_client_ref = self._main_app_ws
        self._main_app_ws = None

        await asyncio.sleep(0)  # Allow cancellation to propagate for main_app_ws_task

        if main_app_client_ref and main_app_client_ref.state == State.OPEN:
            client_path_info = (
                main_app_client_ref.path
                if hasattr(main_app_client_ref, "path")
                else "N/A"
            )
            logger.debug(
                f"Attempting to close Main App WebSocket client (Path: {client_path_info})."
            )
            try:
                await asyncio.wait_for(
                    main_app_client_ref.close(
                        code=1000, reason="DataConsumer stopping"
                    ),
                    timeout=2.0,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    f"Timeout closing Main App WS client (Path: {client_path_info})."
                )
            except Exception as e:
                logger.error(
                    f"Error closing Main App WS client (Path: {client_path_info}): {e}",
                    exc_info=True,
                )

        if main_app_task_ref:
            logger.debug(
                f"DataConsumer waiting for Main App WS task ({main_app_task_ref.get_name()}) to complete cancellation..."
            )
            try:
                # No shield, directly await with gather for consistent error handling
                results = await asyncio.gather(
                    main_app_task_ref, return_exceptions=True
                )
                res = results[0]  # Since it's a single task in gather
                task_name = main_app_task_ref.get_name()
                if isinstance(res, asyncio.CancelledError):
                    logger.debug(f"Task {task_name} was cancelled as expected.")
                elif isinstance(res, Exception):
                    logger.error(
                        f"Error during cancellation of task {task_name}: {res}",
                        exc_info=res
                        if not isinstance(res, asyncio.CancelledError)
                        else False,
                    )
            except (
                Exception
            ) as e_gather_main:  # Should not happen with return_exceptions=True
                logger.error(
                    f"Unexpected error gathering Main App WS task: {e_gather_main}",
                    exc_info=True,
                )

        # Binance Market Data WebSockets Shutdown
        await self.clear_all_subscriptions()

        binance_tasks_to_await_refs: List[asyncio.Task] = []
        binance_clients_to_close_refs: List[websockets.WebSocketClientProtocol] = []

        async with self._binance_market_data_ws_lock:
            for task_id, task in list(
                self._binance_market_data_ws_tasks.items()
            ):  # Iterate over a copy
                if task and not task.done():
                    task.cancel()
                    binance_tasks_to_await_refs.append(task)

                client = self._binance_market_data_clients.pop(task_id, None)
                if client:
                    binance_clients_to_close_refs.append(client)
            self._binance_market_data_ws_tasks.clear()  # Clear the tasks dict

        await asyncio.sleep(0)  # Allow cancellation to propagate for Binance tasks

        # Close Binance clients
        for client in binance_clients_to_close_refs:
            if client and client.state == State.OPEN:
                logger.debug(
                    f"Attempting to close Binance WS client (Path: {client.path})."
                )
                try:
                    await asyncio.wait_for(
                        client.close(code=1000, reason="DataConsumer stopping"),
                        timeout=2.0,
                    )
                except asyncio.TimeoutError:
                    logger.warning(
                        f"Timeout closing a Binance WS client (Path: {client.path})."
                    )
                except Exception as e:
                    logger.error(
                        f"Error closing a Binance WS client (Path: {client.path}): {e}",
                        exc_info=True,
                    )

        # Await Binance tasks
        if binance_tasks_to_await_refs:
            logger.debug(
                f"DataConsumer waiting for {len(binance_tasks_to_await_refs)} Binance WS tasks to complete cancellation..."
            )
            results = await asyncio.gather(
                *binance_tasks_to_await_refs, return_exceptions=True
            )
            for i, res in enumerate(results):
                task = binance_tasks_to_await_refs[i]
                task_name = (
                    task.get_name() if hasattr(task, "get_name") else f"BinanceTask_{i}"
                )
                if isinstance(res, asyncio.CancelledError):
                    logger.debug(f"Task {task_name} was cancelled as expected.")
                elif isinstance(res, Exception):
                    logger.error(
                        f"Error or unexpected result during cancellation of task {task_name}: {res}",
                        exc_info=res
                        if not isinstance(res, asyncio.CancelledError)
                        else False,
                    )

        if hasattr(self, "pair_update_queue"):
            while not self.pair_update_queue.empty():
                try:
                    self.pair_update_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break

        if (
            self._redis_market_listener_task
            and not self._redis_market_listener_task.done()
        ):
            self._redis_market_listener_task.cancel()
            try:
                await asyncio.gather(
                    self._redis_market_listener_task, return_exceptions=True
                )
            except Exception:
                pass
        self._redis_market_listener_task = None
        if self._redis_market_pubsub:
            try:
                await self._redis_market_pubsub.close()
            except Exception:
                logger.debug("Error closing Redis market-data pubsub.", exc_info=True)
            self._redis_market_pubsub = None
        if self._redis_market_client:
            try:
                await self._redis_market_client.close()
            except Exception:
                logger.debug("Error closing Redis market-data client.", exc_info=True)
            self._redis_market_client = None

        logger.info("DataConsumer stopped.")

    async def get_active_pairs(self) -> List[Dict[str, Any]]:
        async with self._pairs_lock:
            return list(self._active_pairs_from_main_app)

    async def get_active_symbols(self) -> Set[str]:
        async with self._pairs_lock:
            return self._active_symbols_set.copy()

    async def _get_kline_history_legacy(
        self, symbol: str, timeframe: str, limit: int = DEFAULT_KLINE_CACHE_SIZE_CONFIG
    ) -> Optional[pd.DataFrame]:
        cache_key = f"{canonical_market_symbol(symbol)}:{timeframe}"
        log_prefix_get = f"[DataConsumerGetKline:{cache_key}]"
        df: Optional[pd.DataFrame] = None
        # Using GLOBAL cache for multi-user mode
        async with _global_cache_lock:
            cache_deque = _global_kline_cache.get(cache_key)
            if cache_deque:
                cols = ["open_time", "open", "high", "low", "close", "volume"]
                try:
                    data_list = list(cache_deque)[-limit:]
                    if not data_list:
                        df = pd.DataFrame(columns=cols).set_index(pd.to_datetime([]))
                    else:
                        df = pd.DataFrame(data_list, columns=cols)
                        df["open_time"] = pd.to_datetime(
                            df["open_time"], unit="ms", utc=True
                        )
                        df = df.set_index("open_time")
                        numeric_cols = ["open", "high", "low", "close", "volume"]
                        df[numeric_cols] = df[numeric_cols].apply(
                            pd.to_numeric, errors="coerce"
                        )
                        df.dropna(subset=numeric_cols, inplace=True)
                except Exception as e:
                    logger.error(
                        f"Error converting kline cache for {cache_key} to DataFrame: {e}"
                    )
                    df = None

                if df is None or df.empty:
                    logger.warning(
                        f"{log_prefix_get} Returning EMPTY or None DataFrame from cache after processing. Deque length was {len(cache_deque) if cache_deque else 'N/A'}."
                    )
                    return df
                else:
                    logger.debug(
                        f"{log_prefix_get} Returning DataFrame with {len(df)} rows from cache. Last candle time: {df.index[-1] if not df.empty else 'N/A'}"
                    )
                    return df.copy()
            else:
                logger.warning(
                    f"{log_prefix_get} No kline data IN CACHE (deque not found). Returning None."
                )
                return None

    async def get_kline_history(
        self,
        symbol: str,
        timeframe: str,
        limit: int = DEFAULT_KLINE_CACHE_SIZE_CONFIG,
        market_type: Optional[str] = None,
    ) -> Optional[pd.DataFrame]:
        executor = self._executor_for_market(market_type)
        exchange_id = (
            getattr(executor, "exchange_id", "binance") if executor else "binance"
        )
        # FIX 2026-09-20: only rename to *_testnet when the executor has real
        # credentials (sandbox=True AND api_key present). Paper-mode executors
        # (sandbox=True but no api_key) keep the mainnet exchange_id so public
        # market-data WS endpoints work — OKX testnet streams go silent after
        # backfill, breaking candle flow for paper strategies.
        if (
            getattr(executor, "sandbox", False)
            and getattr(executor, "api_key", None)
            and not exchange_id.endswith("_testnet")
        ):
            exchange_id = f"{exchange_id}_testnet"
        cache_key = _kline_cache_key(
            canonical_market_symbol(symbol),
            timeframe,
            exchange_id,
            market_type or self._effective_market_type(),
        )
        log_prefix_get = f"[DataConsumerGetKline:{cache_key}]"
        data_list: List[Tuple[Any, ...]] = []
        deque_len = 0

        # Copy raw cache rows under the lock, then build the DataFrame off the event loop.
        async with _global_cache_lock:
            cached_df = _global_kline_df_cache.get(cache_key)
            if cached_df is not None:
                result_df = (
                    cached_df.iloc[-limit:].copy()
                    if limit and limit < len(cached_df)
                    else cached_df.copy()
                )
                if result_df.empty:
                    logger.warning(
                        f"{log_prefix_get} Returning EMPTY or None DataFrame from cached snapshot."
                    )
                else:
                    logger.debug(
                        f"{log_prefix_get} Returning DataFrame with {len(result_df)} rows from cached snapshot. Last candle time: {result_df.index[-1] if not result_df.empty else 'N/A'}"
                    )
                return result_df

            cache_deque = _global_kline_cache.get(cache_key)
            if cache_deque:
                deque_len = len(cache_deque)
                data_list = list(cache_deque)[-limit:]

        if not data_list:
            if deque_len > 0:
                empty_df = _build_kline_dataframe_from_cache_rows(data_list)
                logger.warning(
                    f"{log_prefix_get} Returning EMPTY or None DataFrame from cache after processing. Deque length was {deque_len}."
                )
                return empty_df
            legacy_cache_key = f"{canonical_market_symbol(symbol)}:{timeframe}"
            if legacy_cache_key != cache_key:
                cache_deque = _global_kline_cache.get(legacy_cache_key)
                if cache_deque:
                    data_list = list(cache_deque)[-limit:]
                    deque_len = len(cache_deque)
                else:
                    logger.warning(
                        f"{log_prefix_get} No kline data IN CACHE (deque not found). Returning None."
                    )
                    return None
            else:
                logger.warning(
                    f"{log_prefix_get} No kline data IN CACHE (deque not found). Returning None."
                )
                return None

        try:
            df = await asyncio.to_thread(
                _build_kline_dataframe_from_cache_rows, data_list
            )
        except Exception as e:
            logger.error(
                f"Error converting kline cache for {cache_key} to DataFrame: {e}"
            )
            return None

        async with _global_cache_lock:
            if cache_key not in _global_kline_df_cache and not df.empty:
                _global_kline_df_cache[cache_key] = df.copy()

        if df.empty:
            logger.warning(
                f"{log_prefix_get} Returning EMPTY or None DataFrame from cache after processing. Deque length was {deque_len or 'N/A'}."
            )
            return df

        logger.debug(
            f"{log_prefix_get} Returning DataFrame with {len(df)} rows from cache. Last candle time: {df.index[-1] if not df.empty else 'N/A'}"
        )
        return df.copy()

    def _normalize_depth_levels(
        self, levels: Any, max_levels: Optional[int] = None
    ) -> List[List[float]]:
        """
        Normalize depth levels to [[price, qty], ...] float pairs.
        Invalid rows are skipped.
        """
        if not isinstance(levels, list) or not levels:
            return []

        limit = len(levels) if max_levels is None else min(len(levels), max_levels)
        normalized: List[List[float]] = []
        for i in range(limit):
            level = levels[i]
            if not isinstance(level, (list, tuple)) or len(level) < 2:
                continue
            try:
                price = float(level[0])
                qty = float(level[1])
            except (ValueError, TypeError):
                continue
            if price <= 0 or qty <= 0:
                continue
            normalized.append([price, qty])
        return normalized

    async def get_latest_depth(
        self, symbol: str, market_type_requested: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        uc_symbol = canonical_market_symbol(symbol)

        # Normalization of market_type_requested for the cache key
        market_type_for_cache_lookup = (
            self._effective_market_type().lower()
        )  # By default
        if market_type_requested:
            market_type_for_cache_lookup = market_type_requested.lower()

        if market_type_for_cache_lookup == "futures_usdtm":
            market_type_for_cache_lookup = "futures"

        cache_key = f"{uc_symbol}_{market_type_for_cache_lookup}"

        log_prefix = f"[GetLatestDepth:{symbol}(uc:{uc_symbol},mkt_req:{market_type_requested},mkt_key_lookup:{market_type_for_cache_lookup})->CacheKey:'{cache_key}']"

        async with self._data_cache_lock:
            depth_data = self._latest_depth_cache.get(cache_key)
            if depth_data:
                # Backfill old cache records to enriched format on first read.
                if "full_l2_depth" not in depth_data:
                    bids = self._normalize_depth_levels(depth_data.get("bids", []))
                    asks = self._normalize_depth_levels(depth_data.get("asks", []))
                    full_l2_depth = {
                        "lastUpdateId": depth_data.get("lastUpdateId"),
                        "bids": bids,
                        "asks": asks,
                    }
                    market_price = (
                        (bids[0][0] + asks[0][0]) / 2.0 if bids and asks else 0.0
                    )
                    aggregated_depth = (
                        self._aggregate_depth(full_l2_depth, market_price)
                        if market_price > 0
                        else {"bids": [], "asks": []}
                    )
                    depth_data = {
                        **depth_data,
                        "bids": bids,
                        "asks": asks,
                        "full_l2_depth": full_l2_depth,
                        "aggregated_depth": aggregated_depth,
                        "cached_at_ms": int(
                            depth_data.get("cached_at_ms") or (time.time() * 1000)
                        ),
                    }
                    self._latest_depth_cache[cache_key] = depth_data

                logger.debug(
                    f"{log_prefix} Data FOUND in cache. LastUpdateId: {depth_data.get('lastUpdateId')}, Bids: {len(depth_data.get('bids', []))}, Asks: {len(depth_data.get('asks', []))}"
                )
                return depth_data.copy()
            else:
                logger.debug(
                    f"{log_prefix} Data NOT FOUND in cache for key '{cache_key}'. "
                    f"Known keys in _latest_depth_cache: {list(self._latest_depth_cache.keys())}"
                )
                return None

    async def _get_recent_trades_legacy(
        self, symbol: str, limit: int = DEFAULT_TRADE_CACHE_SIZE
    ) -> Optional[pd.DataFrame]:
        """
        Gets the latest aggTrade deals from the global cache _global_agg_trade_deques.
        IMPORTANT: Data is written to _global_agg_trade_deques, not to _aggtrade_cache_df!
        """
        uc_symbol = canonical_market_symbol(symbol)

        # Reading from the global cache where data is actually written
        trade_deque = _global_agg_trade_deques.get(uc_symbol)

        if trade_deque and len(trade_deque) > 0:
            # Convert deque to DataFrame
            trades_list = list(trade_deque)[-limit:]  # Take the last N records
            if trades_list:
                try:
                    df = pd.DataFrame(trades_list)
                    # Renaming columns for compatibility with the ML model
                    df["price"] = pd.to_numeric(df["p"])
                    df["quantity"] = pd.to_numeric(df["q"])
                    df["timestamp"] = pd.to_datetime(df["T"], unit="ms", utc=True)
                    df["is_buyer_maker"] = df["m"]
                    df = df[["timestamp", "price", "quantity", "is_buyer_maker"]].copy()
                    df.set_index("timestamp", inplace=True)
                    logger.debug(
                        f"[get_recent_trades] Returning {len(df)} trades for {uc_symbol}"
                    )
                    return df
                except Exception as e:
                    logger.error(
                        f"[get_recent_trades] Error converting trade deque to DataFrame for {uc_symbol}: {e}"
                    )
                    return None

        logger.debug(f"[get_recent_trades] No aggTrade data in cache for {uc_symbol}")
        return None

    async def get_recent_trades(
        self,
        symbol: str,
        limit: int = DEFAULT_TRADE_CACHE_SIZE,
        market_type: Optional[str] = None,
    ) -> Optional[pd.DataFrame]:
        """
        Gets the latest aggTrade deals from the global cache _global_agg_trade_deques.
        IMPORTANT: Data is written to _global_agg_trade_deques, not to _aggtrade_cache_df!
        """
        uc_symbol = canonical_market_symbol(symbol)
        executor = self._executor_for_market(market_type)
        exchange_id = (
            getattr(executor, "exchange_id", "binance") if executor else "binance"
        )
        # FIX 2026-09-20: only rename to *_testnet when sandbox+api_key both present.
        if (
            getattr(executor, "sandbox", False)
            and getattr(executor, "api_key", None)
            and not exchange_id.endswith("_testnet")
        ):
            exchange_id = f"{exchange_id}_testnet"

        trade_deque = _global_agg_trade_deques.get(
            _trade_cache_key(
                uc_symbol, exchange_id, market_type or self._effective_market_type()
            )
        )
        if not trade_deque:
            trade_deque = _global_agg_trade_deques.get(uc_symbol)

        if trade_deque and len(trade_deque) > 0:
            # Copy raw rows first, then offload DataFrame construction from the event loop.
            trades_list = list(trade_deque)[-limit:]
            if trades_list:
                try:
                    df = await asyncio.to_thread(
                        _build_recent_trades_dataframe_from_cache_rows, trades_list
                    )
                    logger.debug(
                        f"[get_recent_trades] Returning {len(df)} trades for {uc_symbol}"
                    )
                    return df
                except Exception as e:
                    logger.error(
                        f"[get_recent_trades] Error converting trade deque to DataFrame for {uc_symbol}: {e}"
                    )
                    return None

        logger.debug(f"[get_recent_trades] No aggTrade data in cache for {uc_symbol}")
        return None

    async def get_open_interest(
        self, symbol: str, limit: int = 100
    ) -> Optional[pd.DataFrame]:
        """
        Return real cached open interest, or None.

        There is no live open-interest feed wired up in this repo. The previous
        implementation invented a monotonic ramp,

            open_interest = [100 + i + (i * 0.1) for i in range(100)]

        and -- worse -- CACHED it, so the fabricated series was then served as
        if it were market data. A strategy declaring `open_interest` in its
        required data types was subscribed to it, evaluated its
        open_interest_filter against a made-up number, and reported
        status="running" while doing so. In a paper-trading product whose whole
        purpose is letting someone learn without risk, inventing the data is
        strictly worse than refusing to trade.

        Returning None makes the gather treat open_interest as unavailable, so
        the strategy is SKIPPED and logs why, instead of trading on fiction.
        That is the honest failure.

        A real implementation needs a live open-interest subscription. Note
        data_loader.py::_download_open_interest_from_api already fetches real
        Binance open interest for BACKTESTING, so the capability exists -- it
        was simply never wired into the live consumer.
        """
        async with self._data_cache_lock:
            df = self._open_interest_cache.get(canonical_market_symbol(symbol))
            if df is not None and not df.empty:
                return df.iloc[-limit:].copy()

        if not self._open_interest_unavailable_warned:
            self._open_interest_unavailable_warned = True
            logger.warning(
                "[get_open_interest] No live open-interest feed is wired up for "
                "%s. Returning None so affected strategies are SKIPPED rather "
                "than evaluated against fabricated data. Any strategy "
                "subscribing to 'open_interest' cannot trade until a real feed "
                "is implemented. (Backtests are unaffected -- "
                "data_loader.py fetches real Binance open interest.)",
                symbol.upper(),
            )
        return None

    async def _get_valid_symbols_from_exchange_info(
        self, market_type_to_fetch: str, force_update: bool = False
    ) -> Set[str]:
        log_prefix_val_sym = f"[ValidSymbolsFetch:{market_type_to_fetch}]"
        async with self._valid_symbols_cache_lock:
            now = time.time()
            cached_symbols = self._valid_symbols_cache.get(market_type_to_fetch)
            last_update = self._valid_symbols_cache_last_update.get(
                market_type_to_fetch, 0.0
            )

            if (
                not force_update
                and cached_symbols is not None
                and (now - last_update < self._valid_symbols_cache_ttl)
            ):
                logger.debug(
                    f"{log_prefix_val_sym} Returning {len(cached_symbols)} symbols from cache."
                )
                return cached_symbols.copy()

            executor = self._executor_for_market(market_type_to_fetch)
            if executor is None:
                logger.error(f"{log_prefix_val_sym} Executor instance not available.")
                return cached_symbols.copy() if cached_symbols is not None else set()

            logger.info(
                f"{log_prefix_val_sym} Updating valid symbols cache from exchange info..."
            )
            try:
                exchange_info_data = await executor.fetch_exchange_info(
                    force_update=True, specific_market_type=market_type_to_fetch
                )

                new_symbols_set = set()
                if not exchange_info_data or not isinstance(
                    exchange_info_data.get("symbols"), list
                ):
                    logger.error(
                        f"{log_prefix_val_sym} Failed to fetch or parse valid symbols list for {market_type_to_fetch}. Response: {exchange_info_data}"
                    )
                    return (
                        cached_symbols.copy() if cached_symbols is not None else set()
                    )

                symbols_from_api = exchange_info_data["symbols"]

                if market_type_to_fetch == "spot":
                    for s_data in symbols_from_api:
                        # More robust check for spot symbols
                        is_spot = s_data.get("isSpotTradingAllowed", False)
                        if s_data.get("status") == "TRADING" and is_spot:
                            new_symbols_set.add(s_data["symbol"])

                elif market_type_to_fetch == "futures_usdtm":
                    for s_data in symbols_from_api:
                        if (
                            s_data.get("status") == "TRADING"
                            and s_data.get("contractType") == "PERPETUAL"
                            and s_data.get("quoteAsset") == "USDT"
                            and "symbol" in s_data
                        ):
                            new_symbols_set.add(s_data["symbol"])

                self._valid_symbols_cache[market_type_to_fetch] = new_symbols_set
                self._valid_symbols_cache_last_update[market_type_to_fetch] = (
                    time.time()
                )
                logger.info(
                    f"{log_prefix_val_sym} Cache updated. Found {len(new_symbols_set)} valid TRADING symbols for {market_type_to_fetch}."
                )
                return new_symbols_set.copy()

            except Exception as e:
                logger.error(
                    f"{log_prefix_val_sym} Error updating symbols cache for {market_type_to_fetch}: {e}",
                    exc_info=True,
                )
                return cached_symbols.copy() if cached_symbols is not None else set()

    def _stream_specs_for_subscription(
        self,
        data_type_key: str,
        symbol: str,
        needs_companion_orderbook: bool = False,
        market_type: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        # ONE canonical label per market (bot_module/symbol_identity.py).
        # A strategy can name the same market two ways at once -- the pinned
        # "BTCUSDT" and the pool's "BTC-USDT" -- and keying the stream by the
        # RAW string produced two subscriptions for one market, under two
        # labels. Only one of them can hold the exchange channel, so the
        # loser never delivered a candle and the health panel reported it as
        # a dead stream forever. Canonicalising here collapses both spellings
        # onto ONE stream key, hence ONE subscription and ONE heartbeat.
        uc_symbol = canonical_market_symbol(symbol)
        lc_symbol = uc_symbol.lower()
        effective_market_type = _normalize_market_type_for_cache(
            market_type or self._effective_market_type()
        )
        markets_to_subscribe: Set[str] = set()

        if data_type_key == "depth":
            markets_to_subscribe.add(effective_market_type)
            if needs_companion_orderbook and config.USE_COMPANION_ORDERBOOK_ANALYSIS:
                if (
                    effective_market_type == "futures_usdtm"
                    and config.ANALYZE_SPOT_ORDERBOOK_FOR_FUTURES_TRADES
                ):
                    markets_to_subscribe.add("spot")
                elif (
                    effective_market_type == "spot"
                    and config.ANALYZE_FUTURES_ORDERBOOK_FOR_SPOT_TRADES
                ):
                    markets_to_subscribe.add("futures_usdtm")
        else:
            markets_to_subscribe.add(effective_market_type)

        specs: List[Dict[str, Any]] = []
        for market_type_sub in markets_to_subscribe:
            executor_for_market = self._executor_for_market(market_type_sub)
            exchange_id = (
                getattr(executor_for_market, "exchange_id", "binance")
                if executor_for_market
                else "binance"
            )
            # FIX 2026-09-20: only rename to *_testnet when sandbox+api_key both present.
            if (
                getattr(executor_for_market, "sandbox", False)
                and getattr(executor_for_market, "api_key", None)
                and not exchange_id.endswith("_testnet")
            ):
                exchange_id = f"{exchange_id}_testnet"

            if data_type_key == "depth":
                stream_suffix = getattr(config, "BINANCE_DEPTH_STREAM_NAME", "@depth")
            elif data_type_key.startswith("kline_"):
                timeframe = data_type_key.split("_", 1)[1]
                stream_suffix = f"@kline_{timeframe}"
            elif data_type_key == "aggTrade":
                stream_suffix = "@aggTrade"
            elif data_type_key == "open_interest":
                stream_suffix = "@openInterest"
            else:
                continue

            stream_part = f"{lc_symbol}{stream_suffix}"
            stream_key = f"{exchange_id}:{market_type_sub}:{stream_part}"
            specs.append(
                {
                    "stream_key": stream_key,
                    "stream_part": stream_part,
                    "exchange_id": exchange_id,
                    "market_type": market_type_sub,
                    "data_type_key": data_type_key,
                    "symbol": uc_symbol,
                    "needs_companion_orderbook": needs_companion_orderbook,
                }
            )
        logger.debug(
            "_stream_specs_for_subscription(%s, %s) -> %s", data_type_key, symbol, specs
        )
        return specs

    async def _ensure_redis_market_data_started(self) -> bool:
        if not self._use_redis_market_data:
            return True
        if redis_asyncio is None:
            logger.error(
                "redis.asyncio is not available; Redis market-data fan-out cannot start."
            )
            return False
        async with self._redis_market_lock:
            if self._redis_market_client is None:
                self._redis_market_client = redis_asyncio.Redis(
                    host=config.MARKET_REDIS_HOST,
                    port=config.MARKET_REDIS_PORT,
                    db=config.MARKET_REDIS_DB,
                    username=config.REDIS_USERNAME,
                    password=config.REDIS_PASSWORD,
                    decode_responses=True,
                )
                self._redis_market_pubsub = self._redis_market_client.pubsub()
                # Verify Redis connectivity immediately
                try:
                    await self._redis_market_client.ping()
                    logger.info(
                        "Redis market client PING OK (host=%s port=%s db=%s user=%s)",
                        config.MARKET_REDIS_HOST,
                        config.MARKET_REDIS_PORT,
                        config.MARKET_REDIS_DB,
                        config.REDIS_USERNAME,
                    )
                except Exception as e:
                    logger.error(
                        "Redis market client PING FAILED (host=%s port=%s db=%s user=%s): %s",
                        config.MARKET_REDIS_HOST,
                        config.MARKET_REDIS_PORT,
                        config.MARKET_REDIS_DB,
                        config.REDIS_USERNAME,
                        e,
                        exc_info=True,
                    )
                # FIX 2026-09-20: subscribe to the market_data status channel so we
                # can detect (re)start of market_data and re-emit our local subs.
                # Idempotent — same listener reads both event channels (per stream)
                # and the status channel from the same pubsub connection.
                try:
                    status_ch = getattr(
                        config,
                        "MARKET_DATA_REDIS_STATUS_CHANNEL",
                        "depthsight:market_data:status",
                    )
                    await self._redis_market_pubsub.subscribe(status_ch)
                    logger.info(
                        "[RedisMarketData:%s] subscribed to status channel=%s",
                        self._market_data_subscriber_id,
                        status_ch,
                    )
                except Exception as sub_e:
                    logger.error(
                        "[RedisMarketData:%s] status channel subscribe FAILED: %s",
                        self._market_data_subscriber_id,
                        sub_e,
                        exc_info=True,
                    )
            if (
                self._redis_market_listener_task is None
                or self._redis_market_listener_task.done()
            ):
                self._redis_market_listener_task = self.loop.create_task(
                    self._redis_market_data_listener(),
                    name=f"RedisMarketDataListener_{self._market_data_subscriber_id}",
                )

        # FIX 2026-09-23: one-shot stale-stream cleanup on first start. Runs
        # outside the market lock because it only touches the heartbeat
        # client. Idempotent via _startup_cleanup_done guard.
        if not getattr(self, "_startup_cleanup_done", False):
            await self._cleanup_stale_active_streams_on_startup()
        return True

    async def _publish_market_data_command(self, payload: Dict[str, Any]) -> None:
        if not await self._ensure_redis_market_data_started():
            return
        assert self._redis_market_client is not None
        await self._redis_market_client.publish(
            getattr(
                config,
                "MARKET_DATA_REDIS_COMMAND_CHANNEL",
                "depthsight:market_data:commands",
            ),
            json.dumps(payload),
        )

    async def _redis_market_data_listener(self) -> None:
        log_prefix = f"[RedisMarketData:{self._market_data_subscriber_id}]"
        logger.info(
            "%s listener started. mode=%s host=%s:%s db=%s user=%s",
            log_prefix,
            self._market_data_mode,
            config.MARKET_REDIS_HOST,
            config.MARKET_REDIS_PORT,
            config.MARKET_REDIS_DB,
            config.REDIS_USERNAME,
        )
        last_heartbeat_log = time.monotonic()
        pubsub_broken_since: float = 0.0
        had_subscriptions: bool = False
        try:
            while True:
                if not self._redis_market_pubsub:
                    await asyncio.sleep(0.1)
                    continue
                # Heartbeat log every 30s to confirm listener is alive
                if time.monotonic() - last_heartbeat_log > 30:
                    logger.info(
                        "%s listener alive. stream_keys=%d",
                        log_prefix,
                        len(self._redis_market_stream_keys),
                    )
                    last_heartbeat_log = time.monotonic()
                try:
                    # MUST hold lock: get_message and subscribe share the same pubsub connection.
                    # A real redis-py PubSub read with timeout=0.0 is a pure poll and can
                    # repeatedly return None under load; wait briefly for socket data instead.
                    async with self._redis_market_lock:
                        message = await self._redis_market_pubsub.get_message(
                            ignore_subscribe_messages=True, timeout=1.0
                        )
                    if not message:
                        continue
                except RuntimeError as e:
                    if "pubsub connection not set" in str(e):
                        has_subs = len(self._redis_market_stream_keys) > 0
                        now = time.monotonic()
                        if not has_subs and not had_subscriptions:
                            # Expected: pubsub not subscribed yet — wait silently
                            await asyncio.sleep(0.1)
                            continue
                        # We HAVE subscriptions but connection dropped — track/report
                        had_subscriptions = True
                        if pubsub_broken_since == 0:
                            pubsub_broken_since = now
                            logger.warning(
                                "%s pubsub connection dropped after subscribe, will retry... (stream_keys=%d)",
                                log_prefix,
                                len(self._redis_market_stream_keys),
                            )
                        elif now - pubsub_broken_since > 10:
                            logger.error(
                                "%s pubsub broken for 10s after subscribe. Attempting reconnect... (stream_keys=%d)",
                                log_prefix,
                                len(self._redis_market_stream_keys),
                            )
                            async with self._redis_market_lock:
                                self._redis_market_pubsub = (
                                    self._redis_market_client.pubsub()
                                )
                                # Re-subscribe to per-stream event channels
                                for sk in list(self._redis_market_stream_keys):
                                    ch = _market_data_redis_event_channel(sk)
                                    try:
                                        await self._redis_market_pubsub.subscribe(ch)
                                    except Exception as sub_e:
                                        logger.error(
                                            "%s reconnect subscribe failed for %s: %s",
                                            log_prefix,
                                            sk,
                                            sub_e,
                                        )
                                # FIX 2026-09-20: also re-subscribe to the
                                # market_data status channel so we catch the
                                # next READY announcement (and rehydrate subs)
                                # after market_data comes back online.
                                try:
                                    status_ch = getattr(
                                        config,
                                        "MARKET_DATA_REDIS_STATUS_CHANNEL",
                                        "depthsight:market_data:status",
                                    )
                                    await self._redis_market_pubsub.subscribe(status_ch)
                                except Exception as sub_e:
                                    logger.error(
                                        "%s reconnect status channel subscribe failed: %s",
                                        log_prefix,
                                        sub_e,
                                    )
                            logger.info("%s reconnect attempt finished.", log_prefix)
                            pubsub_broken_since = 0
                            had_subscriptions = False
                        await asyncio.sleep(0.5)
                        continue
                    raise
                else:
                    pubsub_broken_since = 0

                if not message:
                    continue
                msg_type = message.get("type")
                if isinstance(msg_type, bytes):
                    msg_type = msg_type.decode("utf-8")
                if msg_type != "message":
                    logger.debug(
                        "%s ignored Redis pubsub envelope: type=%r channel=%r",
                        log_prefix,
                        msg_type,
                        message.get("channel"),
                    )
                    continue
                try:
                    raw = message.get("data")
                    if isinstance(raw, bytes):
                        raw = raw.decode("utf-8")
                    payload = json.loads(raw) if isinstance(raw, str) else raw
                    await self._handle_redis_market_payload(payload)
                except Exception as e:
                    logger.error(
                        "%s failed to process market payload: %s",
                        log_prefix,
                        e,
                        exc_info=True,
                    )
        except asyncio.CancelledError:
            logger.info("%s listener cancelled.", log_prefix)
        finally:
            logger.info("%s listener stopped.", log_prefix)

    async def _handle_redis_market_payload(self, message: Dict[str, Any]) -> None:
        if not isinstance(message, dict):
            return
        # FIX 2026-09-20: handle market_data "ready" announcements from the
        # status channel. Re-emits all our local subs so candles survive a
        # market_data-only restart without requiring a bot restart.
        if message.get("event") == "ready":
            await self._rehydrate_market_data_subscriptions(reason=str(message.get("reason") or "ready"))
            return
        if message.get("type") == "indicator_update":
            await self._apply_pair_state_update(message)
            return
        if message.get("type") != "market_payload":
            return
        stream_key = message.get("stream_key")
        if stream_key not in self._redis_market_stream_keys:
            logger.warning(
                "[RedisMarketData] Received market_payload for UNSUBSCRIBED stream_key=%s",
                stream_key,
            )
            return
        logger.debug(
            "[RedisMarketData] Received market_payload: stream_key=%s symbol=%s data_type=%s",
            stream_key,
            message.get("symbol"),
            message.get("data_type_key"),
        )
        await self._update_local_cache(
            str(message.get("data_type_key") or ""),
            str(message.get("symbol") or ""),
            message.get("payload"),
            market_type=message.get("market_type"),
            exchange_id=message.get("exchange_id") or "binance",
        )

    async def _rehydrate_market_data_subscriptions(self, reason: str = "ready") -> None:
        """Re-publish every locally-known stream spec to market_data after it
        announces READY (initial start OR pubsub reconnect). Idempotent:
        market_data uses ref counts and ignores duplicate subs.

        No-op if we have no local subs yet (cold-start path is handled by
        controller.py's `_rehydrate_running_strategies_from_redis` which
        drives fresh SUBSCRIBE commands via the normal flow).
        """
        log_prefix = f"[RedisMarketData:{self._market_data_subscriber_id}]"
        async with self._redis_market_lock:
            specs = list(self._redis_market_stream_specs.values())
        if not specs:
            logger.info(
                "%s market_data READY (%s); no local subs to rehydrate (cold-start handled by controller rehydrate).",
                log_prefix,
                reason,
            )
            return
        # Group specs by (data_type_key, symbol, market_type, needs_companion_orderbook)
        # to mirror how `_ensure_subscription_via_redis` batches subs.
        grouped: Dict[Tuple[str, str, str, int], List[Dict[str, Any]]] = {}
        for spec in specs:
            dk = str(spec.get("data_type_key") or "")
            sym = str(spec.get("symbol") or "").upper()
            mt = _normalize_market_type_for_cache(
                spec.get("market_type") or self._effective_market_type()
            )
            ncob = int(bool(spec.get("needs_companion_orderbook", False)))
            key = (dk, sym, mt, ncob)
            grouped.setdefault(key, []).append(spec)
        for (dk, sym, mt, ncob), group_specs in grouped.items():
            await self._publish_market_data_command(
                {
                    "type": "subscribe",
                    "subscriber_id": self._market_data_subscriber_id,
                    "subscription_key": f"{dk}:{sym}:{mt}:{ncob}",
                    "data_type_key": dk,
                    "symbol": sym,
                    "market_type": mt,
                    "required_metrics": [],
                    "needs_companion_orderbook": bool(ncob),
                    "stream_keys": group_specs,
                    "rehydrate": True,
                    "rehydrate_reason": reason,
                }
            )
        logger.info(
            "%s market_data READY (%s); re-emitted %d subscribe command(s) across %d group(s).",
            log_prefix,
            reason,
            len(grouped),
            len(specs),
        )

    async def _apply_pair_state_update(self, message: Dict[str, Any]) -> bool:
        stream_key = message.get("stream_key")
        if stream_key and stream_key not in self._redis_market_stream_keys:
            return False
        symbol = str(message.get("symbol") or "").upper()
        if not symbol:
            return False
        updates: Dict[str, Any] = {}
        for source_key in ("pair_state", "indicators", "metrics"):
            source_value = message.get(source_key)
            if isinstance(source_value, dict):
                updates.update(source_value)
        if not updates:
            return False
        clean_updates: Dict[str, Any] = {}
        for key, value in updates.items():
            if value is None:
                continue
            if isinstance(value, (int, float, str, bool)):
                clean_updates[str(key)] = value
        if not clean_updates:
            return False
        async with _global_pairs_lock:
            _global_active_pairs[symbol].update(clean_updates)
        async with self._pairs_lock:
            local_pair_state = self._active_pairs.get(symbol, {})
            local_pair_state.update(clean_updates)
            self._active_pairs[symbol] = local_pair_state
        return True

    async def _load_market_snapshot_from_redis(self, spec: Dict[str, Any]) -> bool:
        if not self._redis_market_client:
            return False
        stream_key = spec.get("stream_key")
        if not stream_key:
            return False
        raw = await self._redis_market_client.get(
            _market_data_redis_snapshot_key(str(stream_key))
        )
        if not raw:
            return False
        try:
            snapshot = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            logger.warning("[RedisMarketData] Invalid snapshot JSON for %s", stream_key)
            return False
        return await self._apply_market_snapshot(snapshot)

    async def _wait_for_market_snapshot_from_redis(self, spec: Dict[str, Any]) -> bool:
        wait_seconds = float(
            getattr(config, "MARKET_DATA_REDIS_SNAPSHOT_WAIT_SECONDS", 5.0)
        )
        if wait_seconds <= 0:
            return await self._load_market_snapshot_from_redis(spec)
        deadline = time.monotonic() + wait_seconds
        while True:
            if await self._load_market_snapshot_from_redis(spec):
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.1)

    async def _apply_market_snapshot(self, snapshot: Dict[str, Any]) -> bool:
        if not isinstance(snapshot, dict) or snapshot.get("type") != "market_snapshot":
            return False
        data_type_key = str(snapshot.get("data_type_key") or "")
        symbol = str(snapshot.get("symbol") or "").upper()
        market_type = snapshot.get("market_type")
        exchange_id = snapshot.get("exchange_id") or "binance"
        if not data_type_key or not symbol:
            return False

        async with _global_cache_lock:
            if data_type_key.startswith("kline_"):
                timeframe = data_type_key.split("_", 1)[1]
                cache_key = _kline_cache_key(
                    symbol, timeframe, exchange_id, market_type
                )
                rows = []
                for row in snapshot.get("rows") or []:
                    try:
                        rows.append(
                            (
                                int(row[0]),
                                float(row[1]),
                                float(row[2]),
                                float(row[3]),
                                float(row[4]),
                                float(row[5]),
                            )
                        )
                    except (TypeError, ValueError, IndexError):
                        continue
                if not rows:
                    return False
                cache_deque = _global_kline_cache[cache_key]
                # MERGE, do not replace.
                #
                # This used to `clear()` then `extend(rows)`, so a SHORT snapshot
                # would wipe whatever history had already been downloaded or
                # streamed. Once `_ensure_history_loaded` started fetching real
                # history in Redis mode, a later short snapshot would silently
                # undo it and put the cache back to ~103 live rows.
                #
                # Merge by timestamp, same as the download path does at
                # data_consumer.py:2564-2568: snapshot rows win on collision
                # (they are the fresher shared copy), everything else is kept.
                existing_rows = list(cache_deque)
                merged: Dict[int, Any] = {int(r[0]): r for r in existing_rows}
                for row in rows:
                    merged[int(row[0])] = row
                sorted_merged = sorted(merged.values(), key=lambda r: int(r[0]))
                cache_deque.clear()
                cache_deque.extend(sorted_merged)
                _global_kline_df_cache[cache_key] = (
                    _build_kline_dataframe_from_cache_rows(sorted_merged)
                )
                legacy_cache_key = f"{exchange_id}:{symbol}:{timeframe}"
                if legacy_cache_key != cache_key:
                    legacy_deque = _global_kline_cache[legacy_cache_key]
                    # Same merge semantics as the canonical key above -- keep
                    # anything already present rather than replacing it with a
                    # potentially shorter snapshot.
                    legacy_merged: Dict[int, Any] = {
                        int(r[0]): r for r in legacy_deque
                    }
                    for row in sorted_merged:
                        legacy_merged[int(row[0])] = row
                    legacy_deque.clear()
                    legacy_deque.extend(
                        sorted(legacy_merged.values(), key=lambda r: int(r[0]))
                    )
                    _global_kline_df_cache[legacy_cache_key] = _global_kline_df_cache[
                        cache_key
                    ].copy()
                # A snapshot must NOT mark history loaded on its own.
                #
                # This used to add the key unconditionally, on every snapshot,
                # regardless of how many rows it carried. That defeated both
                # the redis-mode fallthrough above AND the "don't stamp on empty"
                # rule in the download path: a download that failed left the key
                # unmarked (correct), then a ~103-row snapshot arrived, marked it
                # loaded anyway, and every later _ensure_history_loaded call
                # short-circuited at the global-cache-hit gate. The retry the
                # download path enables was disarmed the moment a snapshot landed.
                #
                # The set has no TTL and no discard(), so a wrong add here is
                # permanent for the life of the process. Only add the key when
                # the merged cache is actually big enough to satisfy a strategy.
                required_for_snapshot = int(
                    getattr(config, "MIN_STRATEGY_HISTORY_CANDLES", 20)
                )
                merged_total = len(sorted_merged)
                if merged_total >= required_for_snapshot:
                    _global_history_loaded_keys.add(cache_key)
                    _global_history_loaded_keys.add(legacy_cache_key)
                else:
                    logger.info(
                        f"[RedisMarketData] Snapshot for {cache_key} merged "
                        f"{len(rows)} rows but the cache holds {merged_total} of "
                        f"{required_for_snapshot} required candles. NOT marking "
                        f"history loaded, so the next _ensure_history_loaded call "
                        f"falls through to a direct exchange download."
                    )
                async with _global_pairs_lock:
                    _global_active_pairs[symbol]["last_price"] = float(rows[-1][4])
                await self._apply_pair_state_update(
                    {
                        "type": "indicator_update",
                        "symbol": symbol,
                        "pair_state": snapshot.get("pair_state") or {},
                    }
                )
                return True

            if data_type_key == "aggTrade":
                rows = [
                    row for row in (snapshot.get("rows") or []) if isinstance(row, dict)
                ]
                if not rows:
                    return False
                trade_key = _trade_cache_key(symbol, exchange_id, market_type)
                trade_deque = _global_agg_trade_deques[trade_key]
                trade_deque.clear()
                trade_deque.extend(rows)
                legacy_deque = _global_agg_trade_deques[symbol]
                legacy_deque.clear()
                legacy_deque.extend(rows)
                async with _global_pairs_lock:
                    _global_active_pairs[symbol]["last_price"] = float(rows[-1]["p"])
                await self._apply_pair_state_update(
                    {
                        "type": "indicator_update",
                        "symbol": symbol,
                        "pair_state": snapshot.get("pair_state") or {},
                    }
                )
                return True

        if data_type_key == "depth":
            snapshot_payload = snapshot.get("snapshot")
            if not isinstance(snapshot_payload, dict):
                return False
            market_type_for_cache = (
                "futures"
                if "futures" in str(market_type or "")
                else str(market_type or self._effective_market_type()).lower()
            )
            self._latest_depth_cache[f"{symbol}_{market_type_for_cache}"] = (
                snapshot_payload
            )
            await self._apply_pair_state_update(
                {
                    "type": "indicator_update",
                    "symbol": symbol,
                    "pair_state": snapshot.get("pair_state") or {},
                }
            )
            return True

        if data_type_key == "open_interest":
            rows = snapshot.get("rows") or []
            if not rows:
                return False
            try:
                df = pd.DataFrame(rows)
                if "timestamp" in df.columns:
                    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
                    df.set_index("timestamp", inplace=True)
                self._open_interest_cache[symbol] = df
                await self._apply_pair_state_update(
                    {
                        "type": "indicator_update",
                        "symbol": symbol,
                        "pair_state": snapshot.get("pair_state") or {},
                    }
                )
                return True
            except Exception as e:
                logger.warning(
                    "[RedisMarketData] Failed to apply open_interest snapshot for %s: %s",
                    symbol,
                    e,
                )
                return False

        return False

    async def _ensure_subscription_via_redis(
        self,
        data_type_key: str,
        symbol: str,
        required_metrics: Optional[Set[str]] = None,
        needs_companion_orderbook: bool = False,
        market_type: Optional[str] = None,
    ) -> None:
        # Canonical label for the market (see bot_module/symbol_identity.py):
        # the metrics map, the published subscribe command and the stream key
        # must all speak the SAME spelling, or the two labels of one market
        # end up as two subscriptions again.
        uc_symbol = canonical_market_symbol(symbol)
        if required_metrics:
            async with self._metrics_lock:
                self._required_metrics[uc_symbol].update(required_metrics)

        if not await self._ensure_redis_market_data_started():
            return

        specs = self._stream_specs_for_subscription(
            data_type_key, symbol, needs_companion_orderbook, market_type
        )
        new_specs: List[Dict[str, Any]] = []
        for spec in specs:
            stream_key = spec["stream_key"]
            if stream_key in self._redis_market_stream_keys:
                continue
            channel = _market_data_redis_event_channel(stream_key)
            async with self._redis_market_lock:
                if self._redis_market_pubsub:
                    try:
                        await self._redis_market_pubsub.subscribe(channel)
                        logger.info(
                            "[RedisMarketData] subscribed to channel=%s (stream_key=%s)",
                            channel,
                            stream_key,
                        )
                    except Exception as sub_e:
                        logger.error(
                            "[RedisMarketData] subscribe FAILED for channel=%s (stream_key=%s): %s",
                            channel,
                            stream_key,
                            sub_e,
                            exc_info=True,
                        )
                        continue
                else:
                    logger.error(
                        "[RedisMarketData] CANNOT SUBSCRIBE: _redis_market_pubsub is None! stream_key=%s",
                        stream_key,
                    )
                    continue
                self._redis_market_stream_keys.add(stream_key)
                self._redis_market_stream_specs[stream_key] = spec
            new_specs.append(spec)
            logger.info(
                "[RedisMarketData] added stream_key to local set: %s", stream_key
            )
            # FIX 2026-09-23 (replaces 2026-09-20): the SADD to
            # market_data:active_streams used to happen here (fire-and-forget)
            # so candle-health could see the stream immediately. Removed
            # because it fired BEFORE the OKX WebSocket subscription was
            # confirmed — a WS subscribe failure (e.g. "Symbol 'BTCUSDT'
            # is NOT valid for market 'futures_usdtm'") would leave a ghost
            # entry with no heartbeat, surfacing as ``status: unknown``
            # forever (until the next bot restart + startup cleanup).
            #
            # The SADD now lives in ``_write_candle_heartbeat`` — it only
            # fires on confirmed candle receive, which means the OKX WS
            # subscription is actually working. Combined with the
            # one-shot startup cleanup (``_cleanup_stale_active_streams_on_startup``,
            # commit 2b3d8b8), this is a self-healing arrangement: the
            # SADD only ever represents live subscriptions, and any orphans
            # from before this fix get cleaned on next bot startup.

            # Load historical kline data from exchange REST API for cache priming
            dk = spec.get("data_type_key", data_type_key)
            if dk.startswith("kline_"):
                tf = dk.split("_", 1)[1]
                exch = spec.get("exchange_id", "")
                mt = spec.get("market_type", "")
                sym = spec.get("symbol", uc_symbol)
                await self._ensure_history_loaded(dk, sym, tf, mt, exch)

        if new_specs:
            await self._publish_market_data_command(
                {
                    "type": "subscribe",
                    "subscriber_id": self._market_data_subscriber_id,
                    "subscription_key": f"{data_type_key}:{uc_symbol}:{_normalize_market_type_for_cache(market_type or self._effective_market_type())}:{int(bool(needs_companion_orderbook))}",
                    "data_type_key": data_type_key,
                    "symbol": uc_symbol,
                    "market_type": _normalize_market_type_for_cache(
                        market_type or self._effective_market_type()
                    ),
                    "required_metrics": sorted(required_metrics)
                    if required_metrics
                    else [],
                    "needs_companion_orderbook": needs_companion_orderbook,
                    "stream_keys": new_specs,
                }
            )
            for spec in new_specs:
                loaded = await self._wait_for_market_snapshot_from_redis(spec)
                if loaded:
                    logger.info(
                        "[RedisMarketData] loaded shared snapshot for %s",
                        spec["stream_key"],
                    )
                else:
                    logger.info(
                        "[RedisMarketData] shared snapshot not ready for %s; "
                        "live payloads will fill local cache until the exchange "
                        "history download completes.",
                        spec["stream_key"],
                    )

    async def _remove_subscription_via_redis(
        self, data_type_key: str, symbol: str
    ) -> None:
        matching_specs = self._stream_specs_for_subscription(
            data_type_key, symbol, needs_companion_orderbook=True
        )
        matching_keys = {spec["stream_key"] for spec in matching_specs}
        removed_specs: List[Dict[str, Any]] = []
        for stream_key in list(self._redis_market_stream_keys):
            if stream_key not in matching_keys:
                continue
            spec = self._redis_market_stream_specs.get(stream_key) or {}
            channel = _market_data_redis_event_channel(stream_key)
            async with self._redis_market_lock:
                if self._redis_market_pubsub:
                    await self._redis_market_pubsub.unsubscribe(channel)
                self._redis_market_stream_keys.discard(stream_key)
                self._redis_market_stream_specs.pop(stream_key, None)
            removed_specs.append(spec)
            logger.info("[RedisMarketData] unsubscribed locally from %s", stream_key)
            # FIX 2026-09-20: remove from the global active-streams SET.
            self.loop.create_task(
                self._track_active_stream_in_redis(
                    stream_key, add=False
                )
            )

        if removed_specs:
            first = removed_specs[0]
            await self._publish_market_data_command(
                {
                    "type": "unsubscribe",
                    "subscriber_id": self._market_data_subscriber_id,
                    "subscription_key": f"{data_type_key}:{canonical_market_symbol(symbol)}:{_normalize_market_type_for_cache(first.get('market_type'))}:1",
                    "data_type_key": first.get("data_type_key") or data_type_key,
                    "symbol": first.get("symbol") or canonical_market_symbol(symbol),
                    "market_type": first.get("market_type"),
                    "stream_keys": removed_specs,
                }
            )

    async def ensure_subscription(
        self,
        data_type_key: str,
        symbol: str,
        required_metrics: Optional[Set[str]] = None,
        needs_companion_orderbook: bool = False,
        market_type: Optional[str] = None,
    ):
        if self._use_redis_market_data:
            await self._ensure_subscription_via_redis(
                data_type_key,
                symbol,
                required_metrics=required_metrics,
                needs_companion_orderbook=needs_companion_orderbook,
                market_type=market_type,
            )
            return

        """
        Subscribes to data of the specified type for the symbol.
        
        OPTIMIZATION: The needs_companion_orderbook parameter controls the subscription to 
        the spot orderbook for futures trading (and vice versa). Subscription to companion
        occurs ONLY if the strategy explicitly requires it (there are orderbook blocks).
        """
        # Canonical label for the market (see bot_module/symbol_identity.py).
        # The direct (non-Redis) path must publish the SAME spelling as the
        # Redis path, or the two spellings of one market become two
        # subscriptions under two labels -- only one of which can hold the
        # exchange channel.
        uc_symbol = canonical_market_symbol(symbol)
        if required_metrics:
            async with self._metrics_lock:
                self._required_metrics[uc_symbol].update(required_metrics)
                logger.debug(
                    f"[DataSubEnsure:{uc_symbol}] Updated required metrics. Now: {self._required_metrics[uc_symbol]}"
                )
        lc_symbol = uc_symbol.lower()
        log_prefix = f"[DataSubEnsure:{data_type_key}:{uc_symbol}]"

        at_least_one_subscription_made = False

        markets_to_subscribe = set()
        effective_market_type = _normalize_market_type_for_cache(
            market_type or self._effective_market_type()
        )
        if data_type_key == "depth":
            markets_to_subscribe.add(effective_market_type)
            # OPTIMIZATION: Subscribe to the companion orderbook ONLY if the strategy requires it
            if needs_companion_orderbook and config.USE_COMPANION_ORDERBOOK_ANALYSIS:
                # Depending on the settings, add a "paired" market for order book analysis
                if (
                    effective_market_type == "futures_usdtm"
                    and config.ANALYZE_SPOT_ORDERBOOK_FOR_FUTURES_TRADES
                ):
                    markets_to_subscribe.add("spot")
                    logger.info(
                        f"{log_prefix} Strategy requires spot orderbook - adding companion subscription."
                    )
                elif (
                    effective_market_type == "spot"
                    and config.ANALYZE_FUTURES_ORDERBOOK_FOR_SPOT_TRADES
                ):
                    markets_to_subscribe.add("futures_usdtm")
                    logger.info(
                        f"{log_prefix} Strategy requires futures orderbook - adding companion subscription."
                    )
        else:
            # For kline and aggTrade, we subscribe only to the main market
            markets_to_subscribe.add(effective_market_type)

        logger.debug(
            f"{log_prefix} Identified required markets: {list(markets_to_subscribe)}"
        )

        for market_type_sub in markets_to_subscribe:
            executor_for_market = self._executor_for_market(market_type_sub)
            exchange_id = (
                getattr(executor_for_market, "exchange_id", "binance")
                if executor_for_market
                else "binance"
            )
            # FIX 2026-09-20: only rename to *_testnet when sandbox+api_key both present.
            if (
                getattr(executor_for_market, "sandbox", False)
                and getattr(executor_for_market, "api_key", None)
                and not exchange_id.endswith("_testnet")
            ):
                exchange_id = f"{exchange_id}_testnet"
            is_binance = exchange_id.startswith("binance")
            valid_symbols = await self._get_valid_symbols_from_exchange_info(
                market_type_sub
            )
            # FIX 2026-10-14: `valid_symbols` is keyed by LEGACY symbol
            # ("BTCUSDT") -- fetch_exchange_info builds it as base+"USDT" plus a
            # hardcoded top-volume safety net. Stored strategy configs, however,
            # carry whatever form the exchange/UI showed them: "BTC-USDT",
            # "BTC-USDT-SWAP", "BTC/USDT:USDT". Comparing verbatim rejected every
            # dashed config with "Subscription SKIPPED", so the stream was never
            # created and the strategy received ZERO candles while still reporting
            # `running` -- a silent failure with no error anywhere.
            #
            # This gate runs BEFORE _normalize_symbol (applied later, at the
            # watch_ohlcv call), which is why 189600b's dashed-symbol fix could
            # never help: control never reached it.
            #
            # `_to_legacy_symbol` already encodes exactly this canonicalization
            # (BTC-USDT / BTC-USDT-SWAP / BTC/USDT:USDT -> BTCUSDT). Compare
            # canonically. The raw form is still accepted, so nothing that
            # subscribed before this change can stop subscribing.
            symbol_candidates = {uc_symbol}
            _to_legacy = getattr(executor_for_market, "_to_legacy_symbol", None)
            if callable(_to_legacy):
                try:
                    canonical = str(_to_legacy(uc_symbol) or "").strip().upper()
                    if canonical:
                        symbol_candidates.add(canonical)
                except Exception:
                    logger.debug(
                        "%s Could not canonicalise '%s' for the valid-symbols check; "
                        "falling back to the literal form.",
                        log_prefix,
                        uc_symbol,
                        exc_info=True,
                    )
            if not (symbol_candidates & valid_symbols):
                logger.warning(
                    f"{log_prefix} Symbol '{uc_symbol}' is NOT valid for market '{market_type_sub}'. Subscription SKIPPED."
                )
                continue

            # Getting URL dynamically from config
            is_testnet = getattr(self._executor, "sandbox", False)
            ws_base_url = ""

            if market_type_sub == "spot":
                ws_base_url = (
                    config.BINANCE_SPOT_TESTNET_MARKET_DATA_WS_URL
                    if is_testnet
                    else config.BINANCE_SPOT_MAINNET_MARKET_DATA_WS_URL
                )
            elif market_type_sub == "futures_usdtm":
                # For futures, there is no testnet URL in the config; we assume it will be added if needed.
                # It exists for mainnet.
                if is_testnet:
                    ws_base_url = getattr(
                        config, "BINANCE_FUTURES_TESTNET_MARKET_DATA_WS_URL", ""
                    )  # Safe retrieval
                else:  # mainnet
                    ws_base_url = (
                        config.BINANCE_FUTURES_USDTM_MAINNET_MARKET_DATA_WS_URL
                    )

            if is_binance and not ws_base_url:
                logger.error(
                    f"{log_prefix} Could not determine WS base URL for market '{market_type_sub}' and env '{config.ACTIVE_TRADING_ENVIRONMENT}'. Skipping."
                )
                continue

            stream_suffix = ""
            if data_type_key == "depth":
                stream_suffix = getattr(config, "BINANCE_DEPTH_STREAM_NAME", "@depth")
            elif data_type_key.startswith("kline_"):
                timeframe = data_type_key.split("_", 1)[1]
                stream_suffix = f"@kline_{timeframe}"
            elif data_type_key == "aggTrade":
                stream_suffix = "@aggTrade"

            elif data_type_key == "open_interest":
                # Stream for OI is called @openInterest
                stream_suffix = "@openInterest"
            else:
                logger.warning(
                    f"{log_prefix} Unknown data_type_key '{data_type_key}'. Cannot create stream."
                )
                continue

            binance_stream_part = f"{lc_symbol}{stream_suffix}"
            # Unique key including exchange_id to prevent cross-account contamination
            task_and_client_key = (
                f"{exchange_id}:{market_type_sub}:{binance_stream_part}"
            )
            if data_type_key.startswith("kline_"):
                timeframe = data_type_key.split("_", 1)[1]
                history_loaded = await self._ensure_history_loaded(
                    data_type_key, uc_symbol, timeframe, market_type_sub, exchange_id
                )
                if not history_loaded:
                    # History is a WARMUP concern; the websocket is the actual
                    # data source. Do not skip the stream.
                    #
                    # Before the empty-download fix this returned True here even
                    # with zero candles, so the WS started on live-only data.
                    # Once empty downloads stopped stamping the key loaded, that
                    # path began returning False, and this `continue` would kill
                    # the stream outright on a single empty REST response --
                    # with no stream, nothing can ever re-prime the cache.
                    #
                    # Starting the WS is safe: controller.py's
                    # MIN_STRATEGY_HISTORY_CANDLES gate already refuses to run
                    # any strategy that needs more history than the cache holds,
                    # and the next subscription attempt retries the download.
                    logger.warning(
                        f"{log_prefix} Kline history is NOT loaded for exchange "
                        f"'{exchange_id}', market '{market_type_sub}'. Starting the "
                        f"WebSocket anyway on live-only data: strategies needing "
                        f"more history stay blocked by the "
                        f"MIN_STRATEGY_HISTORY_CANDLES gate until a later "
                        f"subscription retries the download."
                    )

            # GLOBAL REGISTRY WITH BROADCAST
            # One WebSocket per unique stream, events are broadcast to ALL queues
            async with _global_ws_registry_lock:
                existing_entry = _global_ws_registry.get(task_and_client_key)
                if existing_entry is not None:
                    # A FINISHED task is a dead stream. Reusing the entry would
                    # bump ref_count against a corpse and the data would never
                    # flow again -- the stream would look subscribed forever
                    # while delivering nothing. Treat a done task as absent so
                    # a fresh task is created below.
                    _existing_task = existing_entry.get("task")
                    if _existing_task is None or _existing_task.done():
                        logger.warning(
                            f"{log_prefix} Registry entry for {task_and_client_key} "
                            f"holds a finished task; discarding it and "
                            f"re-establishing the stream."
                        )
                        _global_ws_registry.pop(task_and_client_key, None)
                        async with _global_event_queues_lock:
                            _global_event_queues.pop(task_and_client_key, None)
                        existing_entry = None
                if existing_entry is not None:
                    # Subscription ALREADY exists — just adding our queue to the broadcast list
                    registry_entry = existing_entry
                    consumer_id = id(self)

                    if consumer_id not in registry_entry["consumers"]:
                        registry_entry["ref_count"] += 1
                        registry_entry["consumers"].add(consumer_id)
                        logger.info(
                            f"{log_prefix} Reusing EXISTING global WebSocket: {task_and_client_key} "
                            f"(ref_count now: {registry_entry['ref_count']})"
                        )

                    at_least_one_subscription_made = True
                else:
                    # Creating a NEW global subscription
                    logger.info(f"{log_prefix} Using CCXT Pro for {exchange_id}")
                    task = self.loop.create_task(
                        self._ccxt_pro_data_ws_loop(
                            uc_symbol,
                            data_type_key,
                            task_and_client_key,
                            market_type_sub,
                            executor_for_market,
                            exchange_id,
                        ),
                        name=f"CcxtProWS_{exchange_id}_{uc_symbol}_{data_type_key}_{market_type_sub}",
                    )

                    _global_ws_registry[task_and_client_key] = {
                        "task": task,
                        "client": None,
                        "ref_count": 1,
                        "consumers": {id(self)},
                    }
                    at_least_one_subscription_made = True

            # Registering event_queue for broadcast (if any)
            if self.event_queue:
                async with _global_event_queues_lock:
                    _global_event_queues[task_and_client_key].add(self.event_queue)
                    logger.debug(
                        f"{log_prefix} Registered event_queue for broadcast on {task_and_client_key}"
                    )

            # Also to the local registry for compatibility
            async with self._binance_market_data_ws_lock:
                if task_and_client_key not in self._binance_market_data_ws_tasks:
                    self._binance_market_data_ws_tasks[task_and_client_key] = (
                        _global_ws_registry.get(task_and_client_key, {}).get("task")
                    )

        if at_least_one_subscription_made:
            async with self._data_cache_lock:
                internal_requested_key = f"{data_type_key}:{uc_symbol}"
                self._requested_binance_streams.add(internal_requested_key)
                logger.debug(
                    f"{log_prefix} Added '{internal_requested_key}' to _requested_binance_streams."
                )

    async def _ensure_history_loaded(
        self,
        data_type_key: str,
        symbol_uc: str,
        timeframe: str,
        market_type: str,
        exchange_id: str = "binance",
    ) -> bool:
        """
        Universal history loading dispatcher.

        Checks if history has already been loaded for the given data type (kline, open_interest).
        If not - starts the corresponding loading task.
        If the task is already in progress - waits for its completion.
        Guarantees that multiple simultaneous downloads will not be started for the same resource.

        Args:
            data_type_key (str): Data type key, for example "kline_5m" or "open_interest".
            symbol_uc (str): Symbol in uppercase (e.g., "BTCUSDT").
            timeframe (str): Timeframe (relevant for kline, ignored for OI).
            market_type (str): Market type (e.g., "futures_usdtm").

        Returns:
            bool: True if history was successfully loaded (or was loaded previously), False in case of error.
        """
        if self._market_data_mode == "redis":
            # THE ROOT CAUSE (2026-10-09)
            # ------------------------------
            # This branch used to `return True` unconditionally, so in Redis
            # mode -- which is how PRODUCTION runs (MARKET_DATA_FANOUT_MODE=redis)
            # -- no kline history was EVER downloaded. The shared Redis snapshot
            # is meant to supply history instead, but when it is absent or short
            # the cache silently degraded to live websocket candles only
            # (~103 rows for kline_1m). Any MIN_STRATEGY_HISTORY_CANDLES above
            # that was then unsatisfiable, and the gate in controller.py
            # blocked every 1m strategy with an ERROR nobody could trace here,
            # because this skip was logged at DEBUG.
            #
            # The snapshot is an OPTIMISATION, not the only source of history.
            # Fall through to the real download whenever the cache is not
            # already adequately primed.
            if data_type_key.startswith("kline_") and timeframe:
                cache_key = _kline_cache_key(
                    symbol_uc, timeframe, exchange_id, market_type
                )
                required = int(
                    getattr(config, "MIN_STRATEGY_HISTORY_CANDLES", 20)
                )
                async with _global_cache_lock:
                    have = len(_global_kline_cache.get(cache_key, ()))
                if have >= required:
                    logger.debug(
                        f"[HistLoadEnsure:{symbol_uc}:{timeframe}] Redis mode but cache "
                        f"already holds {have} >= {required} candles; skipping download."
                    )
                    return True
                logger.info(
                    f"[HistLoadEnsure:{symbol_uc}:{timeframe}] Redis mode, but cache holds "
                    f"only {have} of {required} required candles. Fetching history from the "
                    f"exchange instead of relying on the shared snapshot."
                )
            else:
                logger.debug(
                    f"DataConsumer is in REDIS mode. Skipping local history download for "
                    f"{data_type_key}:{symbol_uc}."
                )
                return True

        # Step 1: Define a unique key for the cache and a prefix for logs
        log_prefix_base = f"[HistLoadEnsure:{symbol_uc}]"
        cache_key = ""

        if data_type_key.startswith("kline_"):
            cache_key = _kline_cache_key(symbol_uc, timeframe, exchange_id, market_type)
            log_prefix = f"[{log_prefix_base}:{timeframe}]"
        elif data_type_key == "open_interest":
            cache_key = f"oi:{symbol_uc}"  # Unique key for Open Interest
            log_prefix = f"[{log_prefix_base}:OI]"
        else:
            # For other data types (aggTrade, depth), history is not loaded by this method
            return True

        logger.debug(
            f"{log_prefix} Called for symbol {symbol_uc}, market: {market_type}."
        )

        # Step 2: Check if the history has already been loaded or if the task is already active (GLOBALLY)
        async with _global_cache_lock:
            if cache_key in _global_history_loaded_keys:
                # INFO, not DEBUG. This short-circuit is why the 2026-10-08
                # investigation produced no log lines at all: a key marked
                # loaded with zero candles makes every later call return here
                # silently, so the failure was invisible at default log level.
                logger.info(
                    f"{log_prefix} History already loaded (global cache hit). Returning True."
                )
                return True
            active_download_task = _global_history_download_tasks.get(cache_key)

        # Step 3: If the task is already running, wait for its completion
        if active_download_task and not active_download_task.done():
            logger.debug(
                f"{log_prefix} History download task already active. Awaiting..."
            )
            try:
                # `shield` protects the task from cancellation if the current coroutine is cancelled
                await asyncio.wait_for(
                    asyncio.shield(active_download_task), timeout=60.0
                )
            except asyncio.TimeoutError:
                logger.warning(
                    f"{log_prefix} Timeout waiting for existing history download task."
                )

            # Re-checking status after waiting (GLOBALLY)
            async with _global_cache_lock:
                is_loaded_after_wait = cache_key in _global_history_loaded_keys
                logger.debug(
                    f"{log_prefix} Existing download task awaited. History loaded: {is_loaded_after_wait}."
                )
                return is_loaded_after_wait

        # Step 4: If we are here, it means the history needs to be loaded
        logger.info(
            f"{log_prefix} Scheduling new history download (market: {market_type})."
        )

        # Step 5: Choosing which coroutine to launch for loading
        task_coro = None
        if data_type_key.startswith("kline_"):
            task_coro = self._download_initial_kline_history_for_key(
                cache_key, symbol_uc, timeframe, market_type, exchange_id
            )
        elif data_type_key == "open_interest":
            task_coro = self._download_initial_oi_history_for_key(
                cache_key, symbol_uc, market_type
            )
        else:
            # We should not get here due to the check in Step 1, but this is a safe fallback
            return True

        # Step 6: Creating and registering a new task (GLOBALLY)
        new_task = self.loop.create_task(
            task_coro, name=f"HistDownload_{cache_key.replace(':', '_')}"
        )
        async with _global_cache_lock:
            _global_history_download_tasks[cache_key] = new_task

        # Step 7: Waiting for the new task to complete
        try:
            await asyncio.wait_for(asyncio.shield(new_task), timeout=60.0)
        except asyncio.TimeoutError:
            logger.warning(
                f"{log_prefix} Timeout waiting for new history download task."
            )

        # Step 8: Final check and return of the result (using GLOBAL cache)
        async with _global_cache_lock:
            is_loaded_after_new_task = cache_key in _global_history_loaded_keys
            logger.debug(
                f"{log_prefix} New download task awaited. History loaded: {is_loaded_after_new_task}."
            )
            return is_loaded_after_new_task

    async def _download_initial_oi_history_for_key(
        self, cache_key: str, symbol_uc: str, market_type_for_loader: str
    ):
        """Loads the initial Open Interest history for a symbol."""
        log_prefix = f"[OIHistDownload:{cache_key}]"
        try:
            async with self._history_download_semaphore:
                logger.info(f"{log_prefix} Starting download...")
                end_dt = datetime.now(timezone.utc)
                start_dt = end_dt - timedelta(days=7)

                df_history = await download_open_interest(
                    symbol=symbol_uc,
                    start_dt=start_dt,
                    end_dt=end_dt,
                    market_type=market_type_for_loader,
                )

                if df_history is None or df_history.empty:
                    logger.warning(f"{log_prefix} No historical OI data downloaded.")

                async with self._data_cache_lock:
                    if df_history is not None:
                        self._open_interest_cache[symbol_uc] = df_history
                        logger.info(
                            f"{log_prefix} Successfully loaded and cached {len(df_history)} OI records."
                        )

                    self._history_loaded_keys.add(cache_key)
        except Exception as e:
            logger.error(f"{log_prefix} Error: {e}", exc_info=True)
        finally:
            async with self._data_cache_lock:
                if cache_key in self._history_download_tasks:
                    del self._history_download_tasks[cache_key]

    async def get_active_pair_by_symbol(self, symbol: str) -> Optional[Dict[str, Any]]:
        """
        Finds information for a specific symbol in the GLOBAL cache `_global_active_pairs`,
        which contains enriched data (indicators, metrics).
        We use the global cache for multi-user mode.
        """
        uc_symbol = canonical_market_symbol(symbol)
        async with _global_pairs_lock:
            if uc_symbol in _global_active_pairs:
                result = _global_active_pairs[uc_symbol].copy()
                # IMPORTANT: Add symbol to the result, as the strategy expects it!
                result["symbol"] = uc_symbol
                return result
        return None

    async def get_latest_price(self, symbol: str) -> Optional[float]:
        """
        Helper method for quickly getting the last known price for a symbol.
        """
        pair_data = await self.get_active_pair_by_symbol(symbol)
        if pair_data and "last_price" in pair_data:
            return pair_data["last_price"]
        return None

    async def _download_initial_oi_history_for_key(
        self, cache_key: str, symbol_uc: str, market_type_for_loader: str
    ):
        """Loads the initial Open Interest history for a symbol."""
        log_prefix = f"[OIHistDownload:{cache_key}]"
        try:
            async with self._history_download_semaphore:
                if not self._executor:
                    logger.error(
                        f"{log_prefix} Executor not available. Cannot download OI history."
                    )
                    return

                logger.info(f"{log_prefix} Starting download...")
                # Assume that the executor has a method for loading OI history
                # It should return a list of dictionaries or a DataFrame
                df_history = await self._executor.fetch_open_interest_history(
                    symbol=symbol_uc,
                    period="5m",  # Most frequent interval for OI
                    limit=1000,  # Loading the last 1000 points (approximately 3.5 days)
                )

                if df_history is None or df_history.empty:
                    logger.warning(f"{log_prefix} No historical OI data downloaded.")
                    # Even if there is no data, mark it as "loaded" so as not to try again
                    async with self._data_cache_lock:
                        self._history_loaded_keys.add(cache_key)
                    return

                # Converting DataFrame to the required format
                df_history = df_history.rename(
                    columns={"sumOpenInterest": "open_interest"}
                )
                df_history = df_history[
                    ["open_interest"]
                ]  # Keeping only the required column
                df_history.index.name = "timestamp"

                async with self._data_cache_lock:
                    self._open_interest_cache[symbol_uc] = df_history
                    self._history_loaded_keys.add(cache_key)
                    logger.info(
                        f"{log_prefix} Successfully loaded and cached {len(df_history)} OI records."
                    )
        except Exception as e:
            logger.error(f"{log_prefix} Error: {e}", exc_info=True)
        finally:
            async with self._data_cache_lock:
                if cache_key in self._history_download_tasks:
                    del self._history_download_tasks[cache_key]

    async def _download_initial_kline_history_for_key(
        self,
        cache_key: str,
        symbol_uc: str,
        timeframe: str,
        market_type_for_loader: str,
        exchange_id: str = "binance",
    ):
        log_prefix = f"[HistDownload:{cache_key}]"
        import re as _re  # local: the module-level `re` import is not aliased

        try:
            async with self._history_download_semaphore:
                logger.info(
                    f"{log_prefix} Starting download... Market type for DataLoader: {market_type_for_loader}"
                )
                end_dt = datetime.now(timezone.utc)
                lookback_days = getattr(config, "REALTIME_HISTORY_LOOKBACK_DAYS", 3)

                # A fixed DAY count is the wrong unit for this decision.
                #
                # Derive the lookback from the timeframe AND from what the
                # strategies subscribed to this symbol actually need
                # (2026-10-10). The global constant alone cannot serve both 1m
                # (1000 candles) and a 200-period average on 4h -- and a
                # strategy configured for a 300-period indicator would be
                # permanently unsatisfiable: reporting "running" and never
                # trading.
                #
                # `self._required_metrics[symbol]` already holds the union of
                # every subscribed strategy's required indicator keys (populated
                # at controller.py:7551 from `instance.required_indicators`), so
                # the requirement needs no new plumbing. It is the SAME
                # computation the read gate uses
                # (bot_module.strategy_requirements), so the two cannot drift.
                _min_candles = int(
                    getattr(config, "MIN_STRATEGY_HISTORY_CANDLES", 20)
                )
                try:
                    from .strategy_requirements import (
                        required_candles_for_indicator_keys,
                    )

                    _derived = required_candles_for_indicator_keys(
                        (self._required_metrics or {}).get(symbol_uc)
                    )
                    if _derived > _min_candles:
                        logger.info(
                            "%s Raising candle requirement from %d to %d: a "
                            "subscribed strategy needs %d candles at this "
                            "timeframe.",
                            log_prefix,
                            _min_candles,
                            _derived,
                            _derived,
                        )
                    _min_candles = max(_min_candles, _derived)
                except Exception as exc:  # never block history on this
                    logger.debug(
                        "%s per-strategy history requirement unavailable (%s); "
                        "using the global floor",
                        log_prefix,
                        exc,
                    )
                _tf_match = _re.match(r"^(\d+)([mhd])$", str(timeframe).strip().lower())
                # Initialised here so the pagination loop below can read it
                # unconditionally; it stays 0 when the timeframe does not match
                # the simple <n><m|h|d> pattern.
                _secs_per_candle = 0
                if _tf_match:
                    _n = int(_tf_match.group(1))
                    _unit = _tf_match.group(2)
                    _secs_per_candle = (
                        _n * 60 if _unit == "m" else _n * 3600 if _unit == "h" else _n * 86400
                    )
                    _needed_days = (_min_candles * _secs_per_candle) / 86400.0
                    if _needed_days > lookback_days:
                        lookback_days = int(_needed_days) + 1
                        logger.info(
                            f"{log_prefix} Lookback raised from "
                            f"{getattr(config, 'REALTIME_HISTORY_LOOKBACK_DAYS', 3)} "
                            f"to {lookback_days} day(s): {timeframe} needs "
                            f"{_min_candles} candles and {lookback_days - 1}d "
                            f"yields fewer."
                        )
                start_dt = end_dt - timedelta(days=lookback_days)

                executor_for_market = self._executor_for_market(market_type_for_loader)
                exchange_id = (
                    getattr(executor_for_market, "exchange_id", "binance")
                    if executor_for_market
                    else "binance"
                )
                # FIX 2026-09-20: only rename to *_testnet when sandbox+api_key both present.
                if (
                    getattr(executor_for_market, "sandbox", False)
                    and getattr(executor_for_market, "api_key", None)
                    and not exchange_id.endswith("_testnet")
                ):
                    exchange_id = f"{exchange_id}_testnet"
                is_binance = exchange_id.startswith("binance")
                if not is_binance and hasattr(executor_for_market, "fetch_ohlcv"):
                    since_ms = int(start_dt.timestamp() * 1000)
                    end_ms = int(end_dt.timestamp() * 1000)

                    # PAGINATE (2026-10-09)
                    # --------------------
                    # A single fetch_ohlcv call cannot fill the requested window.
                    # OKX's GET /api/v5/market/candles caps `limit` at 300 per
                    # request and serves at most the latest 1,440 entries per bar.
                    # Measured live on 2026-10-09: kline_1m returned exactly 100
                    # candles -- OKX's *default*, not its 300 maximum -- so `limit`
                    # was not reaching the exchange on that path at all. Every 1m
                    # strategy was therefore capped at 100 candles, which makes a
                    # 205-candle requirement (a 200-period EMA) unsatisfiable BY
                    # CONSTRUCTION. That is the real ceiling, not the constant.
                    #
                    # 15m/1h/4h looked fine only because their 3-day windows
                    # (288 / 72 / 24 rows) already fit inside one page. 1m's
                    # 3-day window is 4320 rows and never could.
                    _PAGE = 300  # documented OKX per-request maximum
                    _MAX_PAGES = 10  # hard bound: <= 3000 candles per fetch
                    _window_rows = (
                        max(1, (end_ms - since_ms) // 1000 // _secs_per_candle)
                        if _secs_per_candle > 0
                        else _PAGE
                    )
                    _target_rows = min(_window_rows, _PAGE * _MAX_PAGES)

                    # Keyed by timestamp so that (a) duplicates from an
                    # overlapping page cannot inflate the count and falsely
                    # satisfy the target, and (b) the cursor can advance by the
                    # MAXIMUM timestamp seen rather than the last row's.
                    collected_by_ts: Dict[int, Any] = {}
                    cursor_ms = since_ms
                    pages_used = 0
                    short_pages = 0
                    for _page in range(_MAX_PAGES):
                        if cursor_ms >= end_ms:
                            # The window is fully covered; no point asking for
                            # candles at or after the end of the range.
                            break
                        batch = await executor_for_market.fetch_ohlcv(
                            symbol_uc, timeframe, since=cursor_ms, limit=_PAGE
                        )
                        batch = list(batch or [])
                        pages_used += 1
                        if not batch:
                            break
                        for row in batch:
                            try:
                                collected_by_ts[int(row[0])] = row
                            except (TypeError, ValueError, IndexError):
                                continue
                        if len(collected_by_ts) >= _target_rows:
                            break
                        # A SHORT PAGE IS NOT END-OF-DATA. Measured live
                        # 2026-10-10: OKX returns only 100 rows for kline_1m even
                        # when 300 were requested, so treating "fewer than asked"
                        # as "no more data" stopped after ONE page and left 1m
                        # capped at exactly 100 -- the very ceiling this loop
                        # exists to remove. Keep paging while the cursor still
                        # advances; the real terminators are an empty page, an
                        # exhausted window, or a stuck cursor.
                        if len(batch) < _PAGE:
                            short_pages += 1
                        # Advance by the MAX timestamp in the page, never by
                        # the last row's. Advancing by batch[-1] assumes the
                        # exchange returns rows ascending; if it does not, the
                        # cursor moves backwards, refetching rows already held
                        # and skipping the window in between.
                        try:
                            page_max = max(int(r[0]) for r in batch)
                        except (TypeError, ValueError, IndexError):
                            break
                        if page_max <= cursor_ms:
                            # The exchange ignored `since` and returned the same
                            # page forever. Stop rather than spin.
                            logger.warning(
                                f"{log_prefix} Exchange ignored `since` while "
                                f"paginating {cache_key}; stopping after "
                                f"{len(collected_by_ts)} candles."
                            )
                            break
                        cursor_ms = page_max + 1

                    ohlcv_rows = list(collected_by_ts.values())
                    if short_pages:
                        logger.info(
                            f"{log_prefix} {short_pages} short page(s) for "
                            f"{cache_key}; the exchange serves fewer rows than "
                            f"requested ({_PAGE}) and paging continued."
                        )
                    if len(collected_by_ts) >= _target_rows or (
                        _window_rows > _PAGE * _MAX_PAGES
                    ):
                        logger.info(
                            f"{log_prefix} Fetched {len(collected_by_ts)} {timeframe} candles "
                            f"for {cache_key} across {pages_used} page(s) "
                            f"(target {_target_rows}, window holds {_window_rows})."
                        )
                    historical_candles_tuples = []
                    for row in ohlcv_rows or []:
                        try:
                            ts_ms, o, h, l_val, c, v = (
                                int(row[0]),
                                float(row[1]),
                                float(row[2]),
                                float(row[3]),
                                float(row[4]),
                                float(row[5]),
                            )
                            if not any(map(math.isnan, [o, h, l_val, c, v])):
                                historical_candles_tuples.append(
                                    (ts_ms, o, h, l_val, c, v)
                                )
                        except (TypeError, ValueError, IndexError) as e:
                            logger.warning(
                                f"{log_prefix} Error parsing CCXT OHLCV row: {row}, error: {e}"
                            )

                    if not historical_candles_tuples:
                        # Same reasoning as the binance branch below: never
                        # stamp a key as loaded when the fetch produced nothing,
                        # or the "global cache hit" gate blocks every retry for
                        # the life of the process (no TTL, no discard()).
                        logger.error(
                            f"{log_prefix} CCXT fetch returned NO candles for {cache_key}. "
                            f"Not marking history as loaded so a later call can retry."
                        )
                        return

                    async with _global_cache_lock:
                        cache_deque = _global_kline_cache[cache_key]
                        existing_live_candles = list(cache_deque)
                        merged_map = {
                            int(candle[0]): candle
                            for candle in historical_candles_tuples
                        }
                        for live_candle in existing_live_candles:
                            merged_map[int(live_candle[0])] = live_candle
                        sorted_merged_candles = sorted(
                            list(merged_map.values()), key=lambda x: int(x[0])
                        )
                        cache_deque.clear()
                        cache_deque.extend(sorted_merged_candles)
                        _global_kline_df_cache[cache_key] = (
                            _build_kline_dataframe_from_cache_rows(
                                sorted_merged_candles
                            )
                        )
                        legacy_cache_key = f"{exchange_id}:{symbol_uc}:{timeframe}"
                        if legacy_cache_key != cache_key:
                            legacy_deque = _global_kline_cache[legacy_cache_key]
                            legacy_deque.clear()
                            legacy_deque.extend(sorted_merged_candles)
                            _global_kline_df_cache[legacy_cache_key] = (
                                _global_kline_df_cache[cache_key].copy()
                            )
                        _global_history_loaded_keys.add(cache_key)
                        _global_history_loaded_keys.add(legacy_cache_key)
                    logger.info(
                        f"{log_prefix} Successfully loaded/cached {len(historical_candles_tuples)} CCXT hist klines (merged with {len(existing_live_candles)} live, total in cache: {len(cache_deque)})."
                    )
                    return

                df_history = await download_klines(
                    symbol_uc,
                    timeframe,
                    start_dt,
                    end_dt,
                    market_type=market_type_for_loader,
                )

                if df_history is None:
                    logger.error(
                        f"{log_prefix} download_klines returned None. History download FAILED."
                    )
                    return
                if df_history.empty:
                    logger.warning(
                        f"{log_prefix} No historical data downloaded (empty DataFrame). Processing will continue, and history will be marked as loaded (empty)."
                    )

                historical_candles_tuples = []
                for index_ts, row in df_history.iterrows():
                    try:
                        ts_ms = int(index_ts.timestamp() * 1000)
                        o, h, l_val, c, v = (
                            float(row["open"]),
                            float(row["high"]),
                            float(row["low"]),
                            float(row["close"]),
                            float(row["volume"]),
                        )
                        if not any(map(math.isnan, [o, h, l_val, c, v])):
                            historical_candles_tuples.append((ts_ms, o, h, l_val, c, v))
                    except (TypeError, ValueError, KeyError) as e:
                        logger.warning(
                            f"{log_prefix} Error parsing row: {row}, error: {e}"
                        )
                        continue

                if not historical_candles_tuples:
                    # Never mark this key loaded on a fetch that yielded nothing
                    # usable. BOTH sub-cases have to return.
                    #
                    # The non-empty-but-unparseable case used to only log a
                    # warning and then fall through to the merge/marking block
                    # below, which added the key with ZERO candles -- silently
                    # disarming every future retry for the life of the process.
                    # Unparseable rows usually mean a column/schema mismatch,
                    # which is precisely the case worth retrying.
                    if df_history.empty:
                        logger.error(
                            f"{log_prefix} Download returned NO candles for {cache_key}. "
                            f"Not marking history as loaded, so a later call can retry. "
                            f"The cache will be served from live websocket candles only "
                            f"until then, and any strategy needing more history than that "
                            f"will be blocked by the MIN_STRATEGY_HISTORY_CANDLES gate."
                        )
                    else:
                        logger.error(
                            f"{log_prefix} Download returned {len(df_history)} rows for "
                            f"{cache_key} but none could be parsed (expected OHLCV columns). "
                            f"Not marking history as loaded, so a later call can retry. "
                            f"Downloaded df head:\n{df_history.head().to_string()}"
                        )
                    return

            # Using GLOBAL cache for multi-user mode
            async with _global_cache_lock:
                cache_deque = _global_kline_cache[cache_key]

                existing_live_candles = list(cache_deque)

                merged_map = {
                    int(candle[0]): candle for candle in historical_candles_tuples
                }
                for live_candle in existing_live_candles:
                    merged_map[int(live_candle[0])] = live_candle

                sorted_merged_candles = sorted(
                    list(merged_map.values()), key=lambda x: int(x[0])
                )

                cache_deque.clear()
                cache_deque.extend(sorted_merged_candles)
                _global_kline_df_cache[cache_key] = (
                    _build_kline_dataframe_from_cache_rows(sorted_merged_candles)
                )
                legacy_cache_key = f"{exchange_id}:{symbol_uc}:{timeframe}"
                if legacy_cache_key != cache_key:
                    legacy_deque = _global_kline_cache[legacy_cache_key]
                    legacy_deque.clear()
                    legacy_deque.extend(sorted_merged_candles)
                    _global_kline_df_cache[legacy_cache_key] = _global_kline_df_cache[
                        cache_key
                    ].copy()

                _global_history_loaded_keys.add(cache_key)
                _global_history_loaded_keys.add(legacy_cache_key)
                logger.info(
                    f"{log_prefix} Successfully loaded/cached {len(historical_candles_tuples)} hist klines (merged with {len(existing_live_candles)} live, total in cache: {len(cache_deque)})."
                )
        except asyncio.CancelledError:
            logger.info(f"{log_prefix} Download task cancelled.")
        except Exception as e:
            logger.error(f"{log_prefix} Error: {e}", exc_info=True)
        finally:
            async with _global_cache_lock:
                if cache_key in _global_history_download_tasks:
                    del _global_history_download_tasks[cache_key]

    async def remove_subscription(
        self, data_type_key: str, symbol: str, market_type: Optional[str] = None
    ):
        if self._use_redis_market_data:
            await self._remove_subscription_via_redis(data_type_key, symbol)
            return

        uc_symbol = canonical_market_symbol(symbol)
        lc_symbol = uc_symbol.lower()
        log_prefix = f"[DataSubRemove:{data_type_key}:{uc_symbol}]"

        stream_ids_to_stop: List[str] = []
        target_market_type = _normalize_market_type_for_cache(
            market_type or self._effective_market_type()
        )

        if data_type_key == "depth":
            possible_markets = {target_market_type}
            if market_type is None and config.USE_COMPANION_ORDERBOOK_ANALYSIS:
                possible_markets.add("spot")
                possible_markets.add("futures_usdtm")

            stream_suffix = getattr(config, "BINANCE_DEPTH_STREAM_NAME", "@depth")
            for mkt_type in possible_markets:
                stream_part = f"{lc_symbol}{stream_suffix}"
                # Try both formats for unsubscription
                stream_ids_to_stop.append(f"{stream_part}:{mkt_type}")
                executor_for_mkt = self._executor_for_market(mkt_type)
                mkt_exchange_id = (
                    getattr(executor_for_mkt, "exchange_id", "binance")
                    if executor_for_mkt
                    else "binance"
                )
                stream_ids_to_stop.append(f"{mkt_exchange_id}:{mkt_type}:{stream_part}")

        elif (
            data_type_key.startswith("kline_")
            or data_type_key == "aggTrade"
            or data_type_key == "open_interest"
        ):
            stream_suffix = ""
            if data_type_key.startswith("kline_"):
                timeframe = data_type_key.split("_", 1)[1]
                stream_suffix = f"@kline_{timeframe}"
            elif data_type_key == "aggTrade":
                stream_suffix = "@aggTrade"
            elif data_type_key == "open_interest":
                stream_suffix = "@openInterest"  # Stream name from Binance

            stream_part = f"{lc_symbol}{stream_suffix}"
            # For these types, unsubscription occurs only from the main market
            stream_ids_to_stop.append(f"{stream_part}:{target_market_type}")
            executor_for_mkt = self._executor_for_market(target_market_type)
            mkt_exchange_id = (
                getattr(executor_for_mkt, "exchange_id", "binance")
                if executor_for_mkt
                else "binance"
            )
            stream_ids_to_stop.append(
                f"{mkt_exchange_id}:{target_market_type}:{stream_part}"
            )
        else:
            logger.warning(
                f"{log_prefix} Unknown data_type_key for unsubscription: {data_type_key}"
            )
            return

        logger.info(f"{log_prefix} Identified stream IDs to stop: {stream_ids_to_stop}")

        for task_and_client_key in stream_ids_to_stop:
            should_actually_close = False
            task_to_cancel: Optional[asyncio.Task] = None
            client_to_close: Optional[websockets.WebSocketClientProtocol] = None

            # Remove our queue from the broadcast list
            if self.event_queue:
                async with _global_event_queues_lock:
                    if task_and_client_key in _global_event_queues:
                        _global_event_queues[task_and_client_key].discard(
                            self.event_queue
                        )
                        logger.debug(
                            f"{log_prefix} Removed event_queue from broadcast for {task_and_client_key}"
                        )

            # === GLOBAL REGISTRY CHECK ===
            async with _global_ws_registry_lock:
                if task_and_client_key in _global_ws_registry:
                    registry_entry = _global_ws_registry[task_and_client_key]
                    # Remove this consumer from the list
                    registry_entry["consumers"].discard(id(self))
                    registry_entry["ref_count"] -= 1

                    if registry_entry["ref_count"] <= 0:
                        # No one else is using this subscription - closing
                        should_actually_close = True
                        task_to_cancel = registry_entry.get("task")
                        client_to_close = registry_entry.get("client")
                        del _global_ws_registry[task_and_client_key]
                        # Clear the queue list as well
                        async with _global_event_queues_lock:
                            _global_event_queues.pop(task_and_client_key, None)
                        logger.info(
                            f"{log_prefix} Ref count reached 0 for {task_and_client_key}. Closing WebSocket."
                        )
                    else:
                        # Other users are still using this subscription
                        logger.info(
                            f"{log_prefix} Decreased ref_count for {task_and_client_key} "
                            f"(ref_count now: {registry_entry['ref_count']}). WebSocket stays open."
                        )
                else:
                    # Not in the global registry - possibly an old format
                    should_actually_close = True

            # Remove from local registry
            async with self._binance_market_data_ws_lock:
                local_task = self._binance_market_data_ws_tasks.pop(
                    task_and_client_key, None
                )
                local_client = self._binance_market_data_clients.pop(
                    task_and_client_key, None
                )
                if not task_to_cancel:
                    task_to_cancel = local_task
                if not client_to_close:
                    client_to_close = local_client

            # Closing WebSocket ONLY if ref_count reached 0
            if should_actually_close:
                if client_to_close and client_to_close.state == State.OPEN:
                    logger.info(
                        f"{log_prefix} Attempting to gracefully close WebSocket client for {task_and_client_key}."
                    )
                    try:
                        await asyncio.wait_for(
                            client_to_close.close(
                                code=1000, reason="Client unsubscribing"
                            ),
                            timeout=2.0,
                        )
                        await asyncio.sleep(0.01)
                    except asyncio.TimeoutError:
                        logger.warning(
                            f"{log_prefix} Timeout closing WebSocket client for {task_and_client_key}."
                        )
                    except Exception as e_close:
                        logger.error(
                            f"{log_prefix} Error closing WebSocket client for {task_and_client_key}: {e_close}"
                        )

                if task_to_cancel and not task_to_cancel.done():
                    logger.info(
                        f"{log_prefix} Cancelling WebSocket task: {task_and_client_key}"
                    )
                    task_to_cancel.cancel()
                    try:
                        await asyncio.wait_for(task_to_cancel, timeout=2.0)
                    except asyncio.TimeoutError:
                        logger.warning(
                            f"{log_prefix} Timeout waiting for task {task_and_client_key} to cancel."
                        )
                    except asyncio.CancelledError:
                        logger.debug(
                            f"{log_prefix} Task {task_and_client_key} confirmed cancelled."
                        )
                    except Exception as e:
                        logger.error(
                            f"{log_prefix} Error awaiting cancelled task {task_and_client_key}: {e}"
                        )
                else:
                    logger.debug(
                        f"{log_prefix} No active task found for {task_and_client_key} or task already done."
                    )

        # Clearing caches
        if data_type_key.startswith("kline_"):
            timeframe = data_type_key.split("_", 1)[1]
            executor_for_mkt = self._executor_for_market(target_market_type)
            mkt_exchange_id = (
                getattr(executor_for_mkt, "exchange_id", "binance")
                if executor_for_mkt
                else "binance"
            )
            # FIX 2026-09-20: only rename to *_testnet when sandbox+api_key both present.
            if (
                getattr(executor_for_mkt, "sandbox", False)
                and getattr(executor_for_mkt, "api_key", None)
                and not mkt_exchange_id.endswith("_testnet")
            ):
                mkt_exchange_id = f"{mkt_exchange_id}_testnet"
            cache_key = _kline_cache_key(
                uc_symbol, timeframe, mkt_exchange_id, target_market_type
            )
            async with self._data_cache_lock:
                self._history_loaded_keys.discard(cache_key)
                if cache_key in self._kline_cache:
                    del self._kline_cache[cache_key]
                    logger.info(f"{log_prefix} Cleared kline cache for {cache_key}.")
        elif data_type_key == "aggTrade":
            async with self._data_cache_lock:
                if uc_symbol in self._aggtrade_cache_df:
                    del self._aggtrade_cache_df[uc_symbol]
                    logger.info(f"{log_prefix} Cleared aggTrade cache for {uc_symbol}.")
        elif data_type_key == "open_interest":
            async with self._data_cache_lock:
                if uc_symbol in self._open_interest_cache:
                    del self._open_interest_cache[uc_symbol]
                    logger.info(
                        f"{log_prefix} Cleared open_interest cache for {uc_symbol}."
                    )

        logger.info(
            f"{log_prefix} Unsubscription process finished for {data_type_key}:{uc_symbol}."
        )

    async def remove_all_subscriptions_for_symbol(self, symbol: str):
        if self._use_redis_market_data:
            uc_symbol = canonical_market_symbol(symbol)
            for stream_key, spec in list(self._redis_market_stream_specs.items()):
                # Compared CANONICALLY: a subscription created before the
                # one-label-per-market fix carries the raw spelling
                # ("BTC-USDT"), and it must still be removable.
                if canonical_market_symbol(str(spec.get("symbol", ""))) == uc_symbol:
                    await self._remove_subscription_via_redis(
                        str(spec.get("data_type_key") or ""), uc_symbol
                    )
            return

        uc_symbol = canonical_market_symbol(symbol)
        logger.info(f"[DataSubMgmt] Removing ALL subscriptions for symbol: {uc_symbol}")
        binance_stream_ids_to_remove = []
        async with self._binance_market_data_ws_lock:  # Collecting keys under lock
            for stream_id in list(
                self._binance_market_data_ws_tasks.keys()
            ):  # list() for copy
                parts = stream_id.split(":")
                stream_part = parts[-1] if len(parts) >= 3 else stream_id
                if stream_part.startswith(uc_symbol.lower() + "@"):
                    binance_stream_ids_to_remove.append(stream_id)
        for stream_id in binance_stream_ids_to_remove:
            try:
                parts = stream_id.split(":")
                stream_name_part = parts[-1] if len(parts) >= 3 else stream_id

                symbol_lower, type_part = stream_name_part.split("@", 1)

                dt_key = ""
                if type_part.startswith("kline_"):
                    dt_key = type_part
                elif type_part == "aggTrade":
                    dt_key = "aggTrade"
                elif type_part == "openInterest":  # Note the stream name from Binance
                    dt_key = "open_interest"
                elif type_part == "depth":
                    dt_key = "depth"

                if dt_key:
                    await self.remove_subscription(dt_key, symbol_lower.upper())
            except Exception as e:
                logger.error(
                    f"Error parsing stream_id '{stream_id}' for clear_all: {e}"
                )

    async def clear_all_subscriptions(self):
        if self._use_redis_market_data:
            for stream_key, spec in list(self._redis_market_stream_specs.items()):
                await self._publish_market_data_command(
                    {
                        "type": "unsubscribe",
                        "subscriber_id": self._market_data_subscriber_id,
                        "stream_key": stream_key,
                        "data_type_key": spec.get("data_type_key"),
                        "symbol": spec.get("symbol"),
                        "market_type": spec.get("market_type"),
                        "exchange_id": spec.get("exchange_id") or "binance",
                    }
                )
                channel = _market_data_redis_event_channel(stream_key)
                if self._redis_market_pubsub:
                    await self._redis_market_pubsub.unsubscribe(channel)
                # FIX 2026-09-23: SREM from the global market_data:active_streams
                # SET. The single-stream path at _remove_subscription_via_redis
                # (line 1777) does this correctly via _track_active_stream_in_redis,
                # but the bulk-clear path here only published the unsubscribe to
                # market_data and cleared local dicts — it never SREM'd from the
                # global SET. This caused leftover entries (e.g. okx_testnet
                # streams after alex_trader deleted the testnet key) to show up
                # as `status: unknown` in candle-health forever.
                #
                # Await directly (not fire-and-forget) because controller.stop()
                # is tearing down the data_consumer immediately after; we want
                # the SET consistent before that happens.
                await self._track_active_stream_in_redis(
                    stream_key, add=False
                )
            self._redis_market_stream_keys.clear()
            self._redis_market_stream_specs.clear()
            return

        logger.info("[DataSubMgmt] Clearing ALL subscriptions.")
        all_binance_stream_ids_copy = []
        async with self._binance_market_data_ws_lock:
            all_binance_stream_ids_copy = list(
                self._binance_market_data_ws_tasks.keys()
            )
        for stream_id in all_binance_stream_ids_copy:
            try:
                parts = stream_id.split(":")
                stream_name_part = parts[-1] if len(parts) >= 3 else stream_id
                symbol_lower, type_part = stream_name_part.split("@", 1)
                dt_key = (
                    type_part
                    if type_part == "aggTrade"
                    else type_part.replace("kline_", "kline_")
                )
                if dt_key:
                    await self.remove_subscription(dt_key, symbol_lower.upper())
            except Exception as e:
                logger.error(
                    f"Error parsing stream_id '{stream_id}' for clear_all: {e}"
                )
        main_app_streams_to_clear_copy = []
        async with self._main_app_ws_connect_lock:
            main_app_streams_to_clear_copy = list(self._required_streams_for_main_app)
            self._required_streams_for_main_app.clear()
        if (
            main_app_streams_to_clear_copy
        ):  # If there were any subscriptions to main_app
            logger.info(
                "[DataSubMgmt] Cleared all required streams for main_app. Sending empty subscription list."
            )
            self.loop.create_task(
                self._send_subscriptions_to_main_app(force_send=True),
                name="SendClearSubMainApp",
            )

    def _regime_change_controls_at_risk(self) -> bool:
        """True if a running strategy depends on this feed for a risk control.

        `breakeven_on_regime_change` is implemented in `check_on_screener_update`
        (strategy.py:3070-3079), which is only ever reached from
        `_dynamic_symbol_selection_loop` -- fed exclusively by this socket. With
        the feed down, any such strategy's regime-change stop is inert.

        Deliberately total. This runs inside the reconnect failure handler: an
        exception here must never propagate into the WS loop or take down market
        data, so every lookup is guarded and the answer degrades to False. A
        logger must never be able to break trading -- the same rule the codebase
        already applies around position re-checks.
        """
        try:
            controller = getattr(self, "controller", None)
            instances = getattr(controller, "running_strategy_instances", None)
            if not instances:
                return False
            for entry in list(instances.values()):
                # The controller stores `(strategy_instance, ...)` tuples. An
                # empty tuple would IndexError below, so test it explicitly
                # rather than leaning on the outer except.
                strategy = entry[0] if isinstance(entry, tuple) and entry else entry
                if getattr(strategy, "breakeven_on_regime_change", False):
                    return True
            return False
        except Exception:  # noqa: BLE001 - logging must never break trading
            return False

    async def _main_app_ws_loop(self):
        reconnect_delay = BINANCE_WS_RECONNECT_DELAY_BASE
        # FIX 2026-09-23: track consecutive failures + last warning timestamp
        # so HTTP 525 (Cloudflare origin unreachable, retrying won't help) and
        # other stuck-upstream failures don't flood the bot logs every
        # reconnect cycle. One warning per failure class, plus a heartbeat
        # summary every ~5 min so on-call still sees the loop is alive.
        consecutive_failures = 0
        last_warn_ts: Dict[str, float] = {}
        WARN_THROTTLE_SECONDS = 300  # 5 minutes
        logger.info(f"Starting main_app_ws_loop. Connecting to {self._main_app_ws_url}")
        while self._running:
            websocket = None
            if not self._main_app_ws_url or not self._main_app_ws_url.startswith(
                ("ws://", "wss://")
            ):
                logger.warning(
                    f"MAIN_APP_WS_URL ('{self._main_app_ws_url}') is invalid or not set. Loop will pause."
                )
                await asyncio.sleep(reconnect_delay)
                continue

            try:
                async with self._main_app_ws_connect_lock:
                    logger.debug(
                        f"Attempting WS connection to {self._main_app_ws_url} (MainApp)"
                    )

                    # BROWSER MASKING
                    # This will make Cloudflare think we are Chrome and let us through
                    # even without configuring IP whitelists.
                    #
                    # The Origin is DERIVED from MAIN_APP_WS_URL, so it names the
                    # host this client is actually connecting to.  It used to be
                    # hardcoded to the UPSTREAM's reserved hostname (the one
                    # listed in bot_module/screener_feed.py), which is not this fork's
                    # deployment and disagreed with the host being contacted.
                    extra_headers = {
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                        "Origin": ws_origin_header(self._main_app_ws_url),
                        "Accept-Language": "en-US,en;q=0.9",
                    }

                    connect_kwargs = {
                        "ping_interval": 20,
                        "ping_timeout": 10,
                        "open_timeout": 10,
                    }
                    # Robust compatibility for websockets v13+ (additional_headers)
                    # and older versions (extra_headers)
                    import websockets

                    if hasattr(websockets, "asyncio"):
                        connect_kwargs["additional_headers"] = extra_headers
                    else:
                        connect_kwargs["extra_headers"] = extra_headers

                    try:
                        websocket = await websockets.connect(
                            self._main_app_ws_url, **connect_kwargs
                        )
                    except TypeError as e:
                        # Fallback if our detection was wrong
                        if (
                            "additional_headers" in str(e)
                            and "extra_headers" not in connect_kwargs
                        ):
                            connect_kwargs.pop("additional_headers", None)
                            connect_kwargs["extra_headers"] = extra_headers
                            websocket = await websockets.connect(
                                self._main_app_ws_url, **connect_kwargs
                            )
                        elif (
                            "extra_headers" in str(e)
                            and "additional_headers" not in connect_kwargs
                        ):
                            connect_kwargs.pop("extra_headers", None)
                            connect_kwargs["additional_headers"] = extra_headers
                            websocket = await websockets.connect(
                                self._main_app_ws_url, **connect_kwargs
                            )
                        else:
                            raise
                    self._main_app_ws = websocket
                    logger.info(f"Connected to main_app_ws at {self._main_app_ws_url}")
                    reconnect_delay = BINANCE_WS_RECONNECT_DELAY_BASE
                    # FIX 2026-09-23: reset failure state on successful connect
                    consecutive_failures = 0
                    last_warn_ts.clear()
                    # No longer sending depth subscriptions upon connection,
                    # since the controller itself will call ensure_subscription,
                    # which will update kline/aggTrade/depth subscriptions directly from Binance.
                    # self.loop.create_task(self._send_subscriptions_to_main_app(force_send=True), name="SendInitialSubMainApp")

                async for message in websocket:
                    if not self._running:
                        break
                    try:
                        data = json.loads(message)
                        msg_type = data.get("type")

                        if msg_type == "active_pairs_update":
                            pairs_data = data.get("data")
                            if isinstance(pairs_data, list):
                                # Pass the full screener data to the controller's queue
                                if (
                                    self.controller
                                    and self.controller._screener_update_queue
                                ):
                                    try:
                                        # Clear queue to ensure only the latest update is processed
                                        while not self.controller._screener_update_queue.empty():
                                            self.controller._screener_update_queue.get_nowait()
                                        await (
                                            self.controller._screener_update_queue.put(
                                                {"data": pairs_data}
                                            )
                                        )
                                        logger.debug(
                                            "[MainAppWS] Sent active_pairs_update to controller's screener queue."
                                        )
                                    except asyncio.QueueFull:
                                        logger.warning(
                                            "[MainAppWS] Controller's screener update queue full. Dropping update."
                                        )
                                else:
                                    logger.warning(
                                        "[MainAppWS] Controller or its screener_update_queue not available. Cannot pass active_pairs_update."
                                    )

                                # Also update local cache for compatibility with other parts of DataConsumer
                                await self._update_active_pairs_from_ws(pairs_data)
                        else:
                            logger.debug(
                                f"Unhandled message type from main_app_ws: {msg_type}"
                            )

                    except json.JSONDecodeError:
                        logger.warning(
                            f"Non-JSON from main_app_ws: {str(message)[:100]}"
                        )
                    except Exception as e_proc:
                        logger.error(
                            f"Error processing main_app_ws message: {e_proc}",
                            exc_info=True,
                        )

            except InvalidURI:
                logger.error(
                    f"Invalid URI for MainApp WS: {self._main_app_ws_url}. Loop will pause."
                )
                consecutive_failures += 1
            except websockets.exceptions.InvalidStatusCode as e_status:
                logger.error(
                    f"Main_app_ws connection FAILED with HTTP status {e_status.status_code}. "
                    f"This usually means the URL '{self._main_app_ws_url}' is a regular HTTP endpoint, not a WebSocket. "
                    f"Please check your server and the 'MAIN_APP_WS_URL' config."
                )
                consecutive_failures += 1
            except (
                ConnectionClosed,
                ConnectionClosedOK,
                WebSocketException,
                OSError,
                asyncio.TimeoutError,
            ) as e_conn:
                # FIX 2026-09-23: throttled warning. Without this, a stuck
                # upstream service (HTTP 525 from Cloudflare, or any
                # connection-refused storm) floods bot logs every reconnect
                # cycle — several log lines per second across all bot
                # containers. Log first occurrence + a heartbeat summary
                # every WARN_THROTTLE_SECONDS so on-call can still see the
                # loop is alive but isn't drowned in noise.
                err_key = type(e_conn).__name__
                now = asyncio.get_event_loop().time()
                first_seen = last_warn_ts.get(err_key) is None
                if first_seen or (now - last_warn_ts[err_key]) >= WARN_THROTTLE_SECONDS:
                    logger.warning(
                        f"Main_app_ws {err_key}: {e_conn} "
                        f"(consecutive_failures={consecutive_failures + 1}, "
                        f"next retry in {reconnect_delay:.0f}s)"
                    )
                    last_warn_ts[err_key] = now
                consecutive_failures += 1

                # Escalate once the outage stops looking transient.
                #
                # SYMBOL_SOURCE_MODE is "MAIN_APP" and there is NO automatic
                # fallback: the static list is only read when the mode is
                # literally "STATIC_LIST". So while this feed is down,
                # currently_managed_symbols stays empty and every DYNAMIC-mode
                # strategy has nothing to match or subscribe to. Pinned-symbol
                # strategies are unaffected, which makes this failure mode
                # look "mostly fine" and easy to miss.
                #
                # A dead symbol source is therefore not a WARNING, it is a
                # trading outage for DYNAMIC strategies. Say so, periodically,
                # instead of leaving it buried under throttled reconnects.
                # A dead symbol source is only a trading outage if a DYNAMIC
                # strategy can actually EXIST. It usually cannot:
                # SYMBOL_SELECTION_ALLOW_DYNAMIC defaults to false and DYNAMIC
                # starts are refused outright, so in the default configuration
                # there is no DYNAMIC strategy to starve.
                #
                # Escalating anyway produced a CRITICAL that had been firing
                # every ~25 minutes for four consecutive days describing a
                # state that cannot occur. For an operator who does not read
                # the code, a permanent CRITICAL alarm means "the platform is
                # broken" -- and it trains them to ignore the alarms that
                # matter. Escalate only when DYNAMIC is actually enabled.
                dynamic_possible = bool(
                    getattr(config, "SYMBOL_SELECTION_ALLOW_DYNAMIC", False)
                )
                threshold = getattr(
                    config, "MAIN_APP_WS_CRITICAL_AFTER_FAILURES", 10
                )
                if should_escalate_ws_failure(consecutive_failures, threshold):
                    # The CRITICAL used to key off DYNAMIC alone. That was
                    # wrong: this feed is not symbol-discovery-only.
                    # `_dynamic_symbol_selection_loop` (controller.py:5211)
                    # runs for EVERY controller and calls
                    # `check_on_screener_update()` on open positions, which
                    # is what implements `breakeven_on_regime_change`
                    # (strategy.py:3070-3079). So an outage silently disarms
                    # that stop on any STATIC/FIXED strategy using it.
                    regime_at_risk = self._regime_change_controls_at_risk()
                    if dynamic_possible or regime_at_risk:
                        if regime_at_risk:
                            logger.critical(
                                f"Main_app_ws has failed {consecutive_failures} consecutive "
                                f"times ({err_key}: {e_conn}). THIS IS A RISK-CONTROL "
                                f"OUTAGE: at least one running strategy has "
                                f"breakeven_on_regime_change=true, and that regime-change "
                                f"stop (MOVE_SL / CLOSE_POSITION) is fed ONLY by this "
                                f"socket. Those positions are currently UNPROTECTED by it. "
                                f"Restore the feed or disable the option on those "
                                f"strategies."
                            )
                        else:
                            logger.critical(
                                f"Main_app_ws has failed {consecutive_failures} consecutive "
                                f"times ({err_key}: {e_conn}). The symbol source is DOWN: "
                                f"DYNAMIC-mode strategies cannot trade — they have no symbols "
                                f"to subscribe to or match against. Pinned-symbol strategies "
                                f"are unaffected. The static list is NOT used automatically; "
                                f"set SYMBOL_SOURCE_MODE='STATIC_LIST' to fall back deliberately."
                            )
                    else:
                        logger.info(
                            f"Main_app_ws has failed {consecutive_failures} consecutive "
                            f"times ({err_key}: {e_conn}). Not escalated: DYNAMIC "
                            f"strategies are disabled "
                            f"(SYMBOL_SELECTION_ALLOW_DYNAMIC=false), so none can run "
                            f"and symbol discovery is unaffected. "
                            f"⚠ ONE EXCEPTION, added 2026-10-18: this feed is NOT "
                            f"symbol-discovery-only. _dynamic_symbol_selection_loop "
                            f"(controller.py:5211) runs for EVERY controller, STATIC "
                            f"and FIXED included, and calls "
                            f"strategy_instance.check_on_screener_update() on open "
                            f"positions. That is what implements "
                            f"'breakeven_on_regime_change' — it returns MOVE_SL / "
                            f"CLOSE_POSITION (strategy.py:3070-3079). So while this "
                            f"feed is down, ANY running strategy with "
                            f"breakeven_on_regime_change=true has that regime-change "
                            f"stop silently inert. This message previously claimed "
                            f"'Pinned / STATIC / FIXED strategies are unaffected', "
                            f"which was false. The escalation LOGIC is deliberately "
                            f"unchanged here — whether a feed outage should raise a "
                            f"CRITICAL when DYNAMIC is off but a regime-change "
                            f"strategy is running is a product decision, not a "
                            f"logging fix."
                        )
            except asyncio.CancelledError:
                logger.info("Main_app_ws_loop cancelled.")
                break
            except Exception as e_outer:
                logger.error(
                    f"Unexpected error in main_app_ws_loop: {e_outer}", exc_info=True
                )
            finally:
                async with self._main_app_ws_connect_lock:
                    if self._main_app_ws is websocket:
                        self._main_app_ws = None
                if (
                    websocket
                    and hasattr(websocket, "protocol")
                    and websocket.protocol.state == State.OPEN
                ):  # Check hasattr
                    try:
                        await websocket.close(code=1001)
                    except Exception:
                        pass
                logger.debug("Main_app_ws connection cleaned up from loop.")

            if self._running:
                logger.info(f"Reconnecting to main_app_ws in {reconnect_delay:.1f}s...")
                await asyncio.sleep(reconnect_delay)
                reconnect_delay = min(
                    reconnect_delay * 1.5, BINANCE_WS_MAX_RECONNECT_DELAY
                )
            else:
                break
        logger.info("Main_app_ws_loop finished.")

    async def _update_active_pairs_from_ws(
        self, new_pairs_data: List[Dict[str, Any]]
    ) -> bool:
        log_prefix = "[UpdateActivePairs]"
        new_symbols_set = set()
        validated_pairs_temp = []
        skipped_count = 0

        # NATR filtering removed
        # We accept ALL data from the screener and update the cache.
        # The decision on what to trade (and what to subscribe to) is made by the Controller.
        logger.info(
            f"{log_prefix} Received {len(new_pairs_data)} pairs from screener. Updating cache for ALL pairs."
        )

        # Using the full list
        pairs_to_process = new_pairs_data

        for item_raw in pairs_to_process:
            if not isinstance(item_raw, dict) or "symbol" not in item_raw:
                skipped_count += 1
                continue

            item = item_raw.copy()
            raw_symbol_name = item["symbol"]
            normalized_symbol_name = normalize_symbol_for_binance(raw_symbol_name)
            item["symbol"] = normalized_symbol_name
            symbol = item["symbol"]

            if not symbol:
                skipped_count += 1
                continue

            # Saving raw data for backward compatibility
            validated_pairs_temp.append(item)
            new_symbols_set.add(symbol)

            # Updating our new central cache
            async with self._pairs_lock:
                # Transfer only key information, the rest will be calculated
                current_pair_state = self._active_pairs[symbol]
                current_pair_state["symbol"] = symbol

                # Updating last_price if it was received
                last_price_from_ranking = item.get("last_price")
                if (
                    isinstance(last_price_from_ranking, (int, float))
                    and last_price_from_ranking > 0
                ):
                    current_pair_state["last_price"] = last_price_from_ranking

                # Save NATR if it came from the screener
                # Screener uses the key "NATR 1/30 (1m)", but we save under both keys
                natr_from_screener = item.get("NATR 1/30 (1m)")
                if isinstance(natr_from_screener, (int, float)):
                    current_pair_state["NATR 1/30 (1m)"] = (
                        natr_from_screener  # Original key
                    )
                    current_pair_state["natr"] = natr_from_screener  # Standardized key

                # Save oracle data if it arrived
                oracle_regime_from_screener = item.get("oracle_regime")
                if oracle_regime_from_screener is not None:
                    current_pair_state["oracle_regime"] = oracle_regime_from_screener

                oracle_confidence_from_screener = item.get("oracle_confidence")
                if isinstance(oracle_confidence_from_screener, (int, float)):
                    current_pair_state["oracle_confidence"] = (
                        oracle_confidence_from_screener
                    )

                # Other basic fields can be added if they come from main_app
                # For example, 24h volume, etc.
                volume_usd_val = item.get("_numeric_volume_24h")
                if volume_usd_val:
                    current_pair_state["volume_24h_usd"] = volume_usd_val

        if skipped_count > 0:
            logger.warning(
                f"{log_prefix} Skipped {skipped_count} invalid items from pairs data."
            )

        updated = False
        symbols_added_now = set()
        symbols_removed_now = set()

        async with self._pairs_lock:
            # Check if the list has changed OR if this is the first load of a non-empty list
            is_first_non_empty_load = not self._active_symbols_set and new_symbols_set
            if new_symbols_set != self._active_symbols_set or is_first_non_empty_load:
                symbols_added_now = new_symbols_set - self._active_symbols_set
                symbols_removed_now = self._active_symbols_set - new_symbols_set

                self._active_pairs_from_main_app = validated_pairs_temp
                self._active_symbols_set = new_symbols_set.copy()

                for symbol_to_remove in symbols_removed_now:
                    if symbol_to_remove in self._active_pairs:
                        del self._active_pairs[symbol_to_remove]
                    if symbol_to_remove in self._agg_trade_deques:
                        del self._agg_trade_deques[symbol_to_remove]

                updated = True
                logger.info(
                    f"{log_prefix} Active symbols list UPDATED. New count: {len(self._active_symbols_set)}"
                )
                if symbols_added_now:
                    logger.info(f"  Added symbols: {len(symbols_added_now)}")
                if symbols_removed_now:
                    logger.info(f"  Removed symbols: {len(symbols_removed_now)}")

            elif self._active_pairs_from_main_app != validated_pairs_temp:
                self._active_pairs_from_main_app = validated_pairs_temp
                updated = True
                logger.info(
                    f"{log_prefix} Active pairs data REFRESHED (symbols unchanged)."
                )

        # Automatic unsubscription removed
        # DataConsumer should not decide on its own when to unsubscribe, as this breaks the Controller's logic.
        # Controller will call remove_subscription itself when it no longer needs the symbol.
        # if updated and symbols_removed_now:
        #     for symbol_to_remove in symbols_removed_now:
        #         await self.remove_all_subscriptions_for_symbol(symbol_to_remove)

        return updated

    async def _recalculate_tape_metrics(
        self,
        symbol: str,
        current_time_ms: int,
        market_type: Optional[str] = None,
        exchange_id: str = "binance",
    ):
        """Recalculates all tape metrics for the given symbol."""
        uc_symbol = canonical_market_symbol(symbol)
        normalized_market_type = _normalize_market_type_for_cache(
            market_type or self._effective_market_type()
        )
        trade_deque = _global_agg_trade_deques.get(
            _trade_cache_key(uc_symbol, exchange_id, normalized_market_type)
        )
        if not trade_deque:
            trade_deque = _global_agg_trade_deques.get(uc_symbol)
        if not trade_deque:
            return

        # 1. Removing old trades from deque
        min_time_ms = current_time_ms - (self.agg_trade_maxlen_seconds * 1000)
        while trade_deque and trade_deque[0]["T"] < min_time_ms:
            trade_deque.popleft()

        # 2. Calculate metrics
        if not trade_deque:  # If deque is empty after clearing
            return

        trades_df = pd.DataFrame(list(trade_deque))
        trades_df["price"] = pd.to_numeric(trades_df["p"])
        trades_df["quantity"] = pd.to_numeric(trades_df["q"])
        trades_df["volume_usd"] = trades_df["price"] * trades_df["quantity"]
        trades_df["timestamp"] = pd.to_datetime(trades_df["T"], unit="ms")
        trades_df.set_index("timestamp", inplace=True)

        # Delta: buy volume (maker - seller) minus sell volume (maker - buyer)
        trades_df["signed_volume"] = trades_df.apply(
            lambda row: -row["volume_usd"] if row["m"] else row["volume_usd"], axis=1
        )

        calculated_metrics = {}
        now = pd.to_datetime(current_time_ms, unit="ms")

        for window in TAPE_METRIC_WINDOWS:
            start_time = now - timedelta(seconds=window)
            window_df = trades_df[trades_df.index >= start_time]

            if not window_df.empty:
                calculated_metrics[f"tape_count_{window}s"] = len(window_df)
                calculated_metrics[f"tape_volume_{window}s"] = window_df[
                    "volume_usd"
                ].sum()
                calculated_metrics[f"tape_delta_{window}s"] = window_df[
                    "signed_volume"
                ].sum()
                calculated_metrics[f"tape_avg_volume_per_sec_{window}s"] = (
                    window_df["volume_usd"].sum() / window
                )
                calculated_metrics[f"tape_avg_count_per_sec_{window}s"] = (
                    len(window_df) / window
                )
            else:
                calculated_metrics[f"tape_count_{window}s"] = 0
                calculated_metrics[f"tape_volume_{window}s"] = 0.0
                calculated_metrics[f"tape_delta_{window}s"] = 0.0
                calculated_metrics[f"tape_avg_volume_per_sec_{window}s"] = 0.0
                calculated_metrics[f"tape_avg_count_per_sec_{window}s"] = 0.0

        # 3. Update central cache
        async with _global_pairs_lock:
            _global_active_pairs[uc_symbol].update(calculated_metrics)
        async with self._pairs_lock:
            self._active_pairs[uc_symbol].update(calculated_metrics)

        if self._market_data_publish_callback and calculated_metrics:
            try:
                await self._market_data_publish_callback(
                    {
                        "type": "indicator_update",
                        "stream_key": f"{exchange_id}:{normalized_market_type}:{uc_symbol.lower()}@aggTrade",
                        "data_type_key": "aggTrade",
                        "symbol": uc_symbol,
                        "market_type": normalized_market_type,
                        "exchange_id": exchange_id,
                        "metrics": calculated_metrics,
                        "pair_state": calculated_metrics,
                        "published_at_ms": int(time.time() * 1000),
                    }
                )
            except Exception as e:
                logger.error(
                    "[DataConsumer] Failed to publish tape metric update for %s: %s",
                    uc_symbol,
                    e,
                    exc_info=True,
                )

    def _parse_indicator_string(self, indicator_name: str) -> Optional[Dict[str, Any]]:
        """Parses the indicator string into parameters for pandas_ta."""
        if not indicator_name or not isinstance(indicator_name, str):
            return None

        parts = indicator_name.lower().split("_")
        kind = parts[0]

        try:
            # 1. Simple indicators (one parameter - length)
            # ADX ADDED HERE
            if kind in ["sma", "ema", "rsi", "atr", "wma", "hma", "rma", "adx"]:
                if len(parts) > 1 and parts[1].isdigit():
                    return {"kind": kind, "length": int(parts[1])}

            # 2. Bollinger Bands (BB_20_2.0)
            elif kind == "bb":
                if len(parts) > 2:
                    return {
                        "kind": "bbands",
                        "length": int(parts[1]),
                        "std": float(parts[2]),
                    }

            # 3. Bollinger Width (BBW_20_2.0) - sometimes used separately
            elif kind == "bbw":
                if len(parts) > 2:
                    return {
                        "kind": "bbands",
                        "length": int(parts[1]),
                        "std": float(parts[2]),
                    }

            # 4. Stochastic (STOCH_14_3_3)
            elif kind == "stoch" or kind.startswith("stoch"):
                # Format: STOCH_k_d_smooth (e.g., STOCH_14_3_3)
                if len(parts) >= 4:
                    return {
                        "kind": "stoch",
                        "k": int(parts[1]),
                        "d": int(parts[2]),
                        "smooth_k": int(parts[3]),
                    }

            # 5. MACD (MACD_12_26_9)
            elif kind == "macd":
                # Trying to find digits in parts
                nums = [int(p) for p in parts if p.isdigit()]
                if len(nums) >= 3:
                    return {
                        "kind": "macd",
                        "fast": nums[0],
                        "slow": nums[1],
                        "signal": nums[2],
                    }

        except (ValueError, IndexError):
            logger.warning(f"Could not parse indicator string: {indicator_name}")
            return None
        return None

    def _find_col_in_df(self, df: pd.DataFrame, indicator_name: str) -> Optional[str]:
        """Searches for a column name in the DataFrame generated by pandas_ta."""
        # 1. Direct match (ideal case)
        up_name = indicator_name.upper()
        if up_name in df.columns:
            return up_name

        # 2. Prefix search for composite indicators
        parts = indicator_name.lower().split("_")
        kind = parts[0]

        # ADX (pandas_ta creates ADX_14, DMP_14, DMN_14. We need ADX_14)
        if kind == "adx":
            # If just ADX was requested, look for any ADX_ column
            candidates = [c for c in df.columns if c.startswith("ADX_")]
            if candidates:
                return candidates[0]

        # MACD (MACD_..., MACDh_..., MACDs_...)
        elif kind == "macd":
            # If looking for a histogram
            if "hist" in indicator_name.lower():
                candidates = [c for c in df.columns if c.startswith("MACDh_")]
                if candidates:
                    return candidates[0]
            # If looking for the MACD line
            else:
                candidates = [c for c in df.columns if c.startswith("MACD_")]
                if candidates:
                    return candidates[0]

        # Bollinger Bands (BBL_..., BBU_..., BBB_...)
        elif kind == "bb":
            # BB creates several columns. This method is called when we are looking for a specific value.
            # But if we subscribed to 'BB_20_2', all columns BBL, BBU, BBB will fall into the cache.
            # Here we return None because 'BB_20_2' is not a single column, but a group.
            # The saving logic in _recalculate_kline_indicators should be smarter (see below).
            pass

        # Stochastic (STOCHk_..., STOCHd_...)
        elif kind == "stoch":
            # Same thing, this is a column group.
            pass

        # Attempting to find by partial match (for STOCHk, etc.)
        # If the strategy requested specifically 'STOCHk_14_3_3'
        if kind.startswith("stoch"):
            if up_name in df.columns:
                return up_name

        return None

    async def _recalculate_kline_indicators(
        self,
        symbol: str,
        timeframe: str,
        market_type: Optional[str] = None,
        exchange_id: str = "binance",
    ):
        """
        [FLEXIBLE VERSION]
        Recalculates only the necessary indicators for the symbol and timeframe.
        """
        uc_symbol = canonical_market_symbol(symbol)

        async with self._metrics_lock:
            required_for_symbol = self._required_metrics.get(uc_symbol, set())

        required_indicators = {
            m for m in required_for_symbol if not m.startswith("tape_")
        }
        if not required_indicators:
            return

        normalized_market_type = _normalize_market_type_for_cache(
            market_type or self._effective_market_type()
        )
        kline_df_orig = await self.get_kline_history(
            uc_symbol, timeframe, market_type=normalized_market_type
        )
        if kline_df_orig is None or kline_df_orig.empty:
            return

        kline_df = kline_df_orig.copy()
        calculated_indicators = {}

        # 1. Calculation of indicators via pandas_ta
        ta_indicators_to_run = []
        custom_indicators = set()
        for ind_name in required_indicators:
            parsed = self._parse_indicator_string(ind_name)
            if parsed:
                ta_indicators_to_run.append(parsed)
            elif ind_name.upper() in ["NATR_30", "RELATIVE_VOLUME", "IS_VOLUME_SPIKE"]:
                custom_indicators.add(ind_name.upper())

        if ta_indicators_to_run:
            try:
                # Replacing ta.Strategy with an iterative call
                # This approach is more compatible with older versions of pandas-ta, where the Strategy class might not exist.
                # Original code with error:
                # ta_strategy = ta.Strategy(name="DynamicIndicators", ta=ta_indicators_to_run)
                # kline_df.ta.strategy(ta_strategy)

                for indicator_definition in ta_indicators_to_run:
                    params = indicator_definition.copy()
                    kind = params.pop("kind", None)
                    if not kind:
                        logger.warning(
                            f"[IndicatorCalc:{uc_symbol}] Missing indicator without 'kind': {indicator_definition}"
                        )
                        continue

                    # Ensure the indicator will be added to the DataFrame
                    params["append"] = True

                    # Get the required function from the .ta accessor (e.g., kline_df.ta.sma)
                    indicator_function = getattr(kline_df.ta, kind, None)

                    if indicator_function and callable(indicator_function):
                        # Call the function with its parameters (e.g., indicator_function(length=50, append=True))
                        indicator_function(**params)
                    else:
                        logger.warning(
                            f"[IndicatorCalc:{uc_symbol}] Failed to find function for indicator 'ta.{kind}'"
                        )
            except Exception as e:
                logger.error(
                    f"[IndicatorCalc:{uc_symbol}] Failed to calculate pandas_ta indicators: {e}",
                    exc_info=True,
                )

        # 2. Calculation of custom indicators
        if "NATR_30" in custom_indicators:
            try:
                # Calculating scalping NATR using the methodology from utils.py
                kline_df = calculate_scalper_natr(kline_df, period=30)
                logger.debug(
                    f"[IndicatorCalc:{uc_symbol}] NATR_30 calculated (scalper formula)."
                )
            except Exception as e:
                logger.error(
                    f"[IndicatorCalc:{uc_symbol}] Error calculating NATR_30: {e}",
                    exc_info=True,
                )

        if "RELATIVE_VOLUME" in custom_indicators:
            try:
                kline_df = add_relative_volume(kline_df, period=20)
                logger.debug(
                    f"[IndicatorCalc:{uc_symbol}] relative_volume calculated (period=20)."
                )
            except Exception as e:
                logger.error(
                    f"[IndicatorCalc:{uc_symbol}] Error calculating relative_volume: {e}",
                    exc_info=True,
                )

        if "IS_VOLUME_SPIKE" in custom_indicators:
            try:
                kline_df = add_volume_percentile_rank(
                    kline_df, period=1000, percentile=90
                )
                logger.debug(
                    f"[IndicatorCalc:{uc_symbol}] is_volume_spike calculated (period=1000, pct=90)."
                )
            except Exception as e:
                logger.error(
                    f"[IndicatorCalc:{uc_symbol}] Error calculating is_volume_spike: {e}",
                    exc_info=True,
                )

        # 3. Saving calculated indicators to the GLOBAL cache
        # This is critically important for multi-user mode
        publish_update: Optional[Dict[str, Any]] = None
        try:
            if not kline_df.empty:
                last_candle = kline_df.iloc[-1]

                # Use the GLOBAL cache so that all DataConsumers see the indicators
                async with _global_pairs_lock:
                    global_pair_state = _global_active_pairs[uc_symbol]

                    # Also update the LOCAL cache of the current instance for backward compatibility and tests
                    async with self._pairs_lock:
                        local_pair_state = self._active_pairs.get(uc_symbol, {})

                    for col in kline_df.columns:
                        if col.lower() in [
                            "open",
                            "high",
                            "low",
                            "close",
                            "volume",
                            "open_time",
                        ]:
                            continue

                        val = last_candle[col]
                        if pd.notna(val):
                            val_float = float(val)
                            calculated_indicators[col.lower()] = val_float
                            global_pair_state[col.lower()] = val_float
                            local_pair_state[col.lower()] = val_float

                            # Accounting for ATRr and ATR
                            col_upper = col.upper()
                            # pandas_ta may name the column ATR_14 or ATRr_14
                            if col_upper.startswith("ATR_") or col_upper.startswith(
                                "ATRR_"
                            ):
                                calculated_indicators["atr"] = val_float
                                global_pair_state["atr"] = val_float
                                local_pair_state["atr"] = val_float

                    # Saving local cache back (in case it was created as a new dictionary)
                    async with self._pairs_lock:
                        self._active_pairs[uc_symbol] = local_pair_state

                    if self._market_data_publish_callback and calculated_indicators:
                        publish_update = {
                            "type": "indicator_update",
                            "stream_key": f"{exchange_id}:{normalized_market_type}:{uc_symbol.lower()}@kline_{timeframe}",
                            "data_type_key": f"kline_{timeframe}",
                            "symbol": uc_symbol,
                            "market_type": normalized_market_type,
                            "exchange_id": exchange_id,
                            "indicators": calculated_indicators,
                            "pair_state": calculated_indicators,
                            "published_at_ms": int(time.time() * 1000),
                        }

        except Exception as e:
            logger.error(f"Error saving indicators to global cache: {e}")
            return

        if publish_update:
            await self._market_data_publish_callback(publish_update)

    def _aggregate_depth(
        self, full_depth: Dict[str, Any], market_price: float
    ) -> Dict[str, List[Dict[str, Any]]]:
        """
        Aggregates the full L2 order book into 10 percent "buckets".
        """
        if not market_price or market_price <= 0:
            return {"bids": [], "asks": []}

        # Defining bin boundaries (from -5% to +5% with 1% step)
        percentages = [-5, -4, -3, -2, -1, 1, 2, 3, 4, 5]
        buckets = {p: {"notional": 0.0, "volume": 0.0} for p in percentages}

        # Bids aggregation
        for price_str, qty_str in full_depth.get("bids", []):
            try:
                price = float(price_str)
                qty = float(qty_str)
                deviation = ((price / market_price) - 1) * 100

                # Finding the nearest "bucket" from below
                bucket_key = max(
                    [p for p in percentages if p <= deviation], default=None
                )
                if bucket_key is not None:
                    buckets[bucket_key]["notional"] += price * qty
                    buckets[bucket_key]["volume"] += qty
            except (ValueError, TypeError):
                continue

        # Asks aggregation
        for price_str, qty_str in full_depth.get("asks", []):
            try:
                price = float(price_str)
                qty = float(qty_str)
                deviation = ((price / market_price) - 1) * 100

                # Finding the nearest "bucket" from above
                bucket_key = min(
                    [p for p in percentages if p >= deviation], default=None
                )
                if bucket_key is not None:
                    buckets[bucket_key]["notional"] += price * qty
                    buckets[bucket_key]["volume"] += qty
            except (ValueError, TypeError):
                continue

        aggregated_bids = []
        aggregated_asks = []
        for p in sorted(buckets.keys()):
            avg_price = (
                (buckets[p]["notional"] / buckets[p]["volume"])
                if buckets[p]["volume"] > 0
                else 0
            )

            record = {
                "percentage": p,
                "depth": buckets[p]["notional"],  # Use notional as "depth"
                "notional": buckets[p]["notional"],
                "avg_price": avg_price,
            }
            if p < 0:
                aggregated_bids.append(record)
            else:
                aggregated_asks.append(record)

        return {
            "bids": sorted(
                aggregated_bids, key=lambda x: x["percentage"], reverse=True
            ),
            "asks": sorted(aggregated_asks, key=lambda x: x["percentage"]),
        }

    # ------------------------------------------------------------------ #
    # FIX 2026-09-20: candle-flow heartbeat writer                       #
    #                                                                    #
    # Called from _update_local_cache on every kline receive. Writes a    #
    # short-TTL Redis key tagged by (exchange, market_type, symbol,      #
    # timeframe). The /api/v1/market-data/candle-health endpoint reads   #
    # these to surface a per-stream GREEN/YELLOW/RED dot on the dashboard.#
    # ------------------------------------------------------------------ #
    async def _get_heartbeat_redis_client(self) -> Any:
        if self._heartbeat_redis_client is not None:
            return self._heartbeat_redis_client
        async with self._heartbeat_redis_lock:
            if self._heartbeat_redis_client is not None:
                return self._heartbeat_redis_client
            try:
                # FIX 2026-09-22 (rev): heartbeat keys (market_data:candle_received:*,
                # market_data:active_streams) live in APP redis alongside running_strategies.
                # The 2-redis split (app vs market) is sound for high-throughput market
                # streams, but candle-health is the only consumer that crosses both
                # containers. Keeping heartbeat keys in APP redis lets the API endpoint
                # use a single Redis client with no cross-container auth to maintain.
                # Also: redis-py's from_url() defaults to user='default' when the URL
                # has no username component, and our ACL has 'default' OFF. So we must
                # pass username= explicitly via the kwarg form.
                from bot_module.config import (
                    REDIS_HOST,
                    REDIS_PORT,
                    REDIS_DB,
                    REDIS_USERNAME,
                    REDIS_PASSWORD,
                )

                self._heartbeat_redis_client = redis_asyncio.Redis(
                    host=REDIS_HOST,
                    port=REDIS_PORT,
                    db=REDIS_DB,
                    username=REDIS_USERNAME,
                    password=REDIS_PASSWORD,
                    decode_responses=True,
                    socket_connect_timeout=2,
                    socket_timeout=2,
                )
                # Quick liveness check; if it fails, log and return None
                # so we don't keep retrying on every candle (which would
                # amplify latency into the WS loop).
                try:
                    await asyncio.wait_for(
                        self._heartbeat_redis_client.ping(),
                        timeout=2.0,
                    )
                except Exception as e:
                    logger.warning(
                        f"[CandleHeartbeat] Redis ping failed at startup, "
                        f"heartbeats disabled: {e}"
                    )
                    self._heartbeat_redis_client = None
                    return None
                return self._heartbeat_redis_client
            except Exception as e:
                logger.warning(
                    f"[CandleHeartbeat] Could not create heartbeat client: {e}"
                )
                self._heartbeat_redis_client = None
                return None

    async def _write_candle_heartbeat(
        self,
        exchange_id: str,
        market_type: Optional[str],
        uc_symbol: str,
        timeframe: str,
    ) -> None:
        """Fire-and-forget write of a candle-flow heartbeat key.

        Key format: market_data:candle_received:{exchange}:{market_type}:{uc_symbol}:{timeframe}
        Value: epoch milliseconds (as a decimal string)
        TTL: MARKET_DATA_CANDLE_HEALTH_TTL_SECONDS (default 600s).

        FIX 2026-09-23: also SADDs the canonical stream_key to
        ``market_data:active_streams`` so candle-health can list it. Doing
        the SADD here (on confirmed candle receive) instead of in
        ``_ensure_subscription_via_redis`` (which fires on subscribe intent
        before the OKX WebSocket subscription has actually started) prevents
        ghost ``status: unknown`` entries when the WS subscribe fails.
        """
        try:
            from bot_module.config import (
                MARKET_DATA_ACTIVE_STREAMS_SET_KEY,
                MARKET_DATA_CANDLE_HEALTH_KEY_PREFIX,
                MARKET_DATA_CANDLE_HEALTH_TTL_SECONDS,
            )

            effective_market_type = (
                market_type or self._effective_market_type() or "unknown"
            )
            key = (
                f"{MARKET_DATA_CANDLE_HEALTH_KEY_PREFIX}:"
                f"{exchange_id}:{effective_market_type}:{uc_symbol}:{timeframe}"
            )
            # Canonical stream_key format matches _parse_stream_key() in
            # api/routes/market_data_health.py: "{exchange}:{market_type}:
            # {symbol_lc}@kline_{tf}". Only kline streams call this writer,
            # so constructing the kline-shaped key is always correct.
            stream_key = (
                f"{exchange_id}:{effective_market_type}:"
                f"{uc_symbol.lower()}@kline_{timeframe}"
            )
            client = await self._get_heartbeat_redis_client()
            if client is None:
                return
            now_ms = int(time.time() * 1000)
            # Pipeline the SET + SADD so they happen atomically from the
            # caller's perspective. Either both land or neither does.
            pipe = client.pipeline()
            pipe.set(key, str(now_ms), ex=MARKET_DATA_CANDLE_HEALTH_TTL_SECONDS)
            pipe.sadd(MARKET_DATA_ACTIVE_STREAMS_SET_KEY, stream_key)
            await pipe.execute()
        except Exception as e:
            # Heartbeats are best-effort — never let them break the candle
            # pipeline. Just log at debug level so we don't spam logs.
            logger.debug(
                f"[CandleHeartbeat] Write failed for "
                f"{exchange_id}:{market_type}:{uc_symbol}:{timeframe}: {e}"
            )

    async def _track_active_stream_in_redis(
        self, stream_key: str, add: bool
    ) -> None:
        """Best-effort mirror of local `_redis_market_stream_keys` into a
        Redis SET so the candle-health API can enumerate active streams.

        Called fire-and-forget from subscribe (add=True) and unsubscribe
        (add=False). Errors are silently logged at debug — never block the
        WS loop on this.
        """
        try:
            from bot_module.config import MARKET_DATA_ACTIVE_STREAMS_SET_KEY

            client = await self._get_heartbeat_redis_client()
            if client is None:
                return
            if add:
                await client.sadd(MARKET_DATA_ACTIVE_STREAMS_SET_KEY, stream_key)
            else:
                await client.srem(MARKET_DATA_ACTIVE_STREAMS_SET_KEY, stream_key)
        except Exception as e:
            logger.debug(
                f"[ActiveStreamsSet] {'SADD' if add else 'SREM'} failed for "
                f"{stream_key}: {e}"
            )

    async def _cleanup_stale_active_streams_on_startup(self) -> int:
        """SREM any market_data:active_streams kline member whose heartbeat
        key is missing.

        Called once per bot instance on first start (guarded by
        ``_startup_cleanup_done``). Prevents stale entries from prior
        incarnations (timeframe config changes, deleted strategies, removed
        API keys) from lingering as ``status: unknown`` in the candle-health
        endpoint forever — ``clear_all_subscriptions`` only iterates the
        in-memory spec dict which is empty after a restart.

        Only kline streams are inspected: non-kline types (openInterest,
        aggTrade, depth) don't have heartbeat keys and may be legitimately
        active via other code paths.

        Returns the number of stale entries removed (best-effort, 0 on error).
        """
        if getattr(self, "_startup_cleanup_done", False):
            return 0
        self._startup_cleanup_done = True
        try:
            from bot_module.config import (
                MARKET_DATA_ACTIVE_STREAMS_SET_KEY,
                MARKET_DATA_CANDLE_HEALTH_KEY_PREFIX,
            )

            client = await self._get_heartbeat_redis_client()
            if client is None:
                logger.warning(
                    "[ActiveStreamsCleanup] No heartbeat client; skipping cleanup."
                )
                return 0
            members = await client.smembers(MARKET_DATA_ACTIVE_STREAMS_SET_KEY)
            if not members:
                return 0
            stale: List[str] = []
            for sk in members:
                # Only inspect kline streams; other types don't have
                # heartbeats and are managed via separate code paths.
                if "@kline_" not in sk:
                    continue
                try:
                    head, _, tail = sk.partition("@kline_")
                    exchange, market_type, symbol_lc = head.split(":", 2)
                    timeframe = tail
                    symbol = symbol_lc.upper()
                except ValueError:
                    continue
                hb_key = (
                    f"{MARKET_DATA_CANDLE_HEALTH_KEY_PREFIX}:"
                    f"{exchange}:{market_type}:{symbol}:{timeframe}"
                )
                if not await client.exists(hb_key):
                    stale.append(sk)
            if not stale:
                return 0
            removed = await client.srem(
                MARKET_DATA_ACTIVE_STREAMS_SET_KEY, *stale
            )
            logger.warning(
                f"[ActiveStreamsCleanup] Removed {removed} stale stream_key(s) "
                f"on bot startup (no heartbeat key): {stale}"
            )
            return int(removed or 0)
        except Exception as e:
            logger.warning(
                f"[ActiveStreamsCleanup] Failed (non-fatal): {e}", exc_info=True
            )
            return 0

    async def _update_local_cache(
        self,
        data_type_key: str,
        symbol: str,
        payload: Any,
        market_type: Optional[str] = None,
        exchange_id: str = "binance",
    ):
        uc_symbol = canonical_market_symbol(symbol)
        log_prefix_base = f"[CacheUpdate:{data_type_key}:{uc_symbol}]"

        # 1. UPDATING GLOBAL CACHES (for multi-user mode)
        # Using global caches so that all DataConsumer see the same data
        async with _global_cache_lock:
            # Kline processing
            if data_type_key.startswith("kline_"):
                timeframe = data_type_key.split("_", 1)[1]
                cache_key = _kline_cache_key(
                    uc_symbol,
                    timeframe,
                    exchange_id,
                    market_type or self._effective_market_type(),
                )
                kline_cache_deque = _global_kline_cache[cache_key]

                if (
                    isinstance(payload, dict)
                    and payload.get("e") == "kline"
                    and payload.get("k")
                ):
                    k_data = payload["k"]
                    try:
                        candle_tuple = (
                            int(k_data["t"]),
                            float(k_data["o"]),
                            float(k_data["h"]),
                            float(k_data["l"]),
                            float(k_data["c"]),
                            float(k_data["v"]),
                        )

                        # Updating or adding a candle to the deque
                        if (
                            kline_cache_deque
                            and kline_cache_deque[-1][0] == candle_tuple[0]
                        ):
                            kline_cache_deque[-1] = candle_tuple
                        else:
                            kline_cache_deque.append(candle_tuple)

                        # FIX 2026-09-20: write candle-flow heartbeat so the
                        # /api/v1/market-data/candle-health endpoint can show
                        # users which streams are receiving data. Fire-and-forget
                        # so the WS loop doesn't block on Redis latency.
                        # Fire on BOTH open and closed candles — if the stream
                        # is alive, we'll see at least one update per timeframe.
                        self.loop.create_task(
                            self._write_candle_heartbeat(
                                exchange_id=exchange_id,
                                market_type=market_type
                                or self._effective_market_type(),
                                uc_symbol=uc_symbol,
                                timeframe=timeframe,
                            )
                        )
                        _global_kline_df_cache[cache_key] = (
                            _upsert_kline_dataframe_cache(
                                _global_kline_df_cache.get(cache_key), candle_tuple
                            )
                        )
                        legacy_cache_key = f"{exchange_id}:{uc_symbol}:{timeframe}"
                        if legacy_cache_key != cache_key:
                            legacy_deque = _global_kline_cache[legacy_cache_key]
                            if legacy_deque and legacy_deque[-1][0] == candle_tuple[0]:
                                legacy_deque[-1] = candle_tuple
                            else:
                                legacy_deque.append(candle_tuple)
                            _global_kline_df_cache[legacy_cache_key] = (
                                _upsert_kline_dataframe_cache(
                                    _global_kline_df_cache.get(legacy_cache_key),
                                    candle_tuple,
                                )
                            )

                        # Updating last_price in the GLOBAL cache
                        async with _global_pairs_lock:
                            _global_active_pairs[uc_symbol]["last_price"] = (
                                candle_tuple[4]
                            )  # close price

                        # If the candle is closed, trigger indicator recalculation
                        if k_data.get("x", False) and not self._use_redis_market_data:
                            self.loop.create_task(
                                self._recalculate_kline_indicators(
                                    uc_symbol,
                                    timeframe,
                                    market_type=market_type
                                    or self._effective_market_type(),
                                    exchange_id=exchange_id,
                                )
                            )

                    except (ValueError, TypeError, KeyError) as e:
                        logger.warning(
                            f"{log_prefix_base} Error parsing Binance kline payload: {e}"
                        )

            # AggTrade processing
            elif data_type_key == "aggTrade":
                if isinstance(payload, dict) and payload.get("e") == "aggTrade":
                    try:
                        trade_data = {
                            "T": int(payload["T"]),  # Timestamp
                            "p": payload["p"],  # Price
                            "q": payload["q"],  # Quantity
                            "m": bool(payload["m"]),  # Is buyer maker
                        }
                        _global_agg_trade_deques[
                            _trade_cache_key(
                                uc_symbol,
                                exchange_id,
                                market_type or self._effective_market_type(),
                            )
                        ].append(trade_data)
                        _global_agg_trade_deques[uc_symbol].append(trade_data)

                        # Updating last_price in the GLOBAL cache
                        async with _global_pairs_lock:
                            _global_active_pairs[uc_symbol]["last_price"] = float(
                                trade_data["p"]
                            )

                        # Starting recalculation of tape metrics
                        if not self._use_redis_market_data:
                            self.loop.create_task(
                                self._recalculate_tape_metrics(
                                    uc_symbol,
                                    trade_data["T"],
                                    market_type=market_type
                                    or self._effective_market_type(),
                                    exchange_id=exchange_id,
                                )
                            )

                    except (ValueError, TypeError, KeyError) as e:
                        logger.warning(
                            f"{log_prefix_base} Error parsing aggTrade payload: {e}"
                        )

            # Depth processing (remains unchanged)
            elif data_type_key == "depth":
                # Restored logic for processing and caching the L2 order book
                if (
                    isinstance(payload, dict)
                    and payload.get("e") == "depthUpdate"
                    and market_type
                ):
                    uc_symbol_local = payload["s"].upper()

                    market_type_for_cache = (
                        "futures" if "futures" in market_type else market_type.lower()
                    )
                    cache_key = f"{uc_symbol_local}_{market_type_for_cache}"

                    bids = self._normalize_depth_levels(payload.get("b", []))
                    asks = self._normalize_depth_levels(payload.get("a", []))
                    full_l2_depth = {
                        "lastUpdateId": payload.get("u"),
                        "bids": bids,
                        "asks": asks,
                    }
                    market_price = (
                        (bids[0][0] + asks[0][0]) / 2.0 if bids and asks else 0.0
                    )
                    aggregated_depth = (
                        self._aggregate_depth(full_l2_depth, market_price)
                        if market_price > 0
                        else {"bids": [], "asks": []}
                    )

                    # Enriched format keeps backward compatibility:
                    # - bids/asks/lastUpdateId for legacy users
                    # - full_l2_depth/aggregated_depth for advanced orderbook logic
                    self._latest_depth_cache[cache_key] = {
                        "lastUpdateId": payload.get("u"),
                        "bids": bids,
                        "asks": asks,
                        "full_l2_depth": full_l2_depth,
                        "aggregated_depth": aggregated_depth,
                        "event_time_ms": int(payload.get("E") or 0),
                        "cached_at_ms": int(time.time() * 1000),
                    }

        # 2. BROADCAST EVENTS TO ALL REGISTERED QUEUES
        # Defining stream_key to get the list of queues
        stream_key = None
        if data_type_key.startswith("kline_"):
            timeframe = data_type_key.split("_", 1)[1]
            stream_key = f"{exchange_id}:{market_type or self._effective_market_type()}:{uc_symbol.lower()}@kline_{timeframe}"
        elif data_type_key == "aggTrade":
            stream_key = f"{exchange_id}:{market_type or self._effective_market_type()}:{uc_symbol.lower()}@aggTrade"
        elif data_type_key == "depth":
            stream_key = f"{exchange_id}:{market_type or self._effective_market_type()}:{uc_symbol.lower()}{getattr(config, 'BINANCE_DEPTH_STREAM_NAME', '@depth')}"
        elif data_type_key == "open_interest":
            stream_key = f"{exchange_id}:{market_type or self._effective_market_type()}:{uc_symbol.lower()}@openInterest"

        if self._market_data_publish_callback and stream_key:
            logger.info(
                "[BroadcastCheck] stream_key=%s data_type_key=%s",
                stream_key,
                data_type_key,
            )
            try:
                await self._market_data_publish_callback(
                    {
                        "type": "market_payload",
                        "stream_key": stream_key,
                        "data_type_key": data_type_key,
                        "symbol": uc_symbol,
                        "market_type": _normalize_market_type_for_cache(
                            market_type or self._effective_market_type()
                        ),
                        "exchange_id": exchange_id,
                        "payload": payload,
                        "published_at_ms": int(time.time() * 1000),
                    }
                )
            except Exception as e:
                logger.error(
                    "[DataConsumer] Failed to publish market payload for %s: %s",
                    stream_key,
                    e,
                    exc_info=True,
                )

        event_to_push = None
        if data_type_key.startswith("kline_"):
            k_data = payload.get("k", {})
            if k_data.get("x", False):
                timeframe = data_type_key.split("_", 1)[1]
                event_to_push = {
                    "type": "CANDLE_CLOSE",
                    "symbol": uc_symbol,
                    "timeframe": timeframe,
                    "market_type": _normalize_market_type_for_cache(
                        market_type or self._effective_market_type()
                    ),
                    "timestamp_ms": int(k_data["t"]),
                }
        elif data_type_key == "aggTrade":
            event_to_push = {
                "type": "TICK",
                "symbol": uc_symbol,
                "market_type": _normalize_market_type_for_cache(
                    market_type or self._effective_market_type()
                ),
                "price": float(payload["p"]),
                "quantity": float(payload["q"]),
                "timestamp_ms": int(payload["T"]),
            }

        if event_to_push and stream_key:
            # DEBUG, not INFO: one line per market event, and TICK events arrive
            # at aggTrade rate. At INFO this filled all 100 slots of the
            # Critical Events buffer within seconds, so any genuine WARNING or
            # ERROR was pushed out before a human could read it.
            logger.debug(
                "[DataConsumer] Enqueue market event: type=%s stream_key=%s symbol=%s timeframe=%s market_type=%s",
                event_to_push.get("type"),
                stream_key,
                event_to_push.get("symbol"),
                event_to_push.get("timeframe"),
                event_to_push.get("market_type"),
            )
            # Broadcast to ALL registered queues
            async with _global_event_queues_lock:
                queues_to_notify = _global_event_queues.get(stream_key, set()).copy()

            for queue in queues_to_notify:
                try:
                    queue.put_nowait(event_to_push)
                except asyncio.QueueFull:
                    logger.warning(
                        "[DataConsumer] Event queue full during broadcast. Event dropped."
                    )
            if (
                self._use_redis_market_data
                and self.event_queue
                and self.event_queue not in queues_to_notify
            ):
                try:
                    self.event_queue.put_nowait(event_to_push)
                except asyncio.QueueFull:
                    logger.warning(
                        "[DataConsumer] Local event queue full during market-data update. Event dropped."
                    )

    async def _send_subscriptions_to_main_app(self, force_send: bool = False):
        log_prefix = "[SendSubMainApp]"
        async with self._main_app_ws_connect_lock:
            current_required_main_app_actual = (
                self._required_streams_for_main_app.copy()
            )
            ws = self._main_app_ws
            send_needed = (
                current_required_main_app_actual
                != self._last_sent_subscriptions_to_main_app
            ) or force_send
            if send_needed:
                if not ws or not ws.open:
                    logger.warning(
                        f"{log_prefix} Cannot send: Main app WS not connected."
                    )
                    return
                streams_to_send_now = [
                    s
                    for s in current_required_main_app_actual
                    if s.startswith("depth:")
                ]
                if (
                    not streams_to_send_now
                    and not self._last_sent_subscriptions_to_main_app
                    and not force_send
                ):
                    return
                logger.info(
                    f"{log_prefix} Updating subscriptions to main_app. Sending {len(streams_to_send_now)} depth streams: {streams_to_send_now if streams_to_send_now else 'EMPTY LIST (to clear)'}"
                )
                message = {"action": "subscribe", "streams": streams_to_send_now}
                try:
                    await asyncio.wait_for(ws.send(json.dumps(message)), timeout=5.0)
                    self._last_sent_subscriptions_to_main_app = (
                        current_required_main_app_actual
                    )
                    logger.info(
                        f"{log_prefix} Sent subscription request to main_app successfully."
                    )
                except Exception as e:
                    logger.error(
                        f"{log_prefix} Error sending subscriptions to main_app: {e}"
                    )

    async def _binance_data_ws_loop(
        self,
        symbol_uc: str,
        data_type_key: str,
        binance_stream_id: str,
        ws_url_to_use: str,
        market_type_for_cache: str,
        exchange_id: str = "binance",
    ):
        log_prefix = f"[BinanceWS:{data_type_key}:{symbol_uc}:{market_type_for_cache}]"
        logger.info(
            f"{log_prefix} Task started. Initial self._running: {self._running}. Target URL: {ws_url_to_use}"
        )  # New log
        reconnect_delay = getattr(config, "BINANCE_WS_RECONNECT_DELAY_BASE", 5)
        current_task = asyncio.current_task()

        # logger.info(f"{log_prefix} Starting WebSocket loop. URL: {ws_url_to_use}.") # Replaced by the one above
        for _ in range(20):
            if await _is_global_stream_active(binance_stream_id, current_task):
                break
            await asyncio.sleep(0)

        while await _is_global_stream_active(binance_stream_id, current_task):
            websocket = None
            try:
                logger.info(
                    f"{log_prefix} Attempting actual connection to URL: {ws_url_to_use} with ping_interval=20, ping_timeout=10, open_timeout=15"
                )
                try:
                    websocket = await websockets.connect(
                        ws_url_to_use,
                        ping_interval=20,
                        ping_timeout=10,
                        open_timeout=15,
                    )
                except Exception as e_connect:
                    logger.error(
                        f"{log_prefix} DIRECT connect attempt FAILED: {type(e_connect).__name__} - {e_connect}",
                        exc_info=True,
                    )
                    # Re-raise or handle to ensure the outer loop's reconnect logic is triggered
                    raise  # This will be caught by the outer try-except block

                logger.info(
                    f"{log_prefix} Successfully connected to Binance WS. websocket_state={websocket.state}"
                )
                async with self._binance_market_data_ws_lock:
                    if (
                        self._binance_market_data_ws_tasks.get(binance_stream_id)
                        is asyncio.current_task()
                    ):
                        self._binance_market_data_clients[binance_stream_id] = websocket
                async with _global_ws_registry_lock:
                    registry_entry = _global_ws_registry.get(binance_stream_id)
                    if registry_entry and registry_entry.get("task") is current_task:
                        registry_entry["client"] = websocket

                reconnect_delay = getattr(config, "BINANCE_WS_RECONNECT_DELAY_BASE", 5)

                logger.info(f"{log_prefix} Starting message loop.")
                async for message in websocket:
                    if not await _is_global_stream_active(
                        binance_stream_id, current_task
                    ):
                        logger.info(
                            f"{log_prefix} Stream removed from global registry. Closing WS."
                        )
                        break

                    try:
                        parsed_message = json.loads(message)
                        payload_to_process = (
                            parsed_message if "e" in parsed_message else None
                        )

                        if payload_to_process:
                            await self._update_local_cache(
                                data_type_key,
                                symbol_uc,
                                payload_to_process,
                                market_type=market_type_for_cache,
                                exchange_id=exchange_id,
                            )
                            logger.info(
                                "%s UpdateLocalCache called for msg_type=%s",
                                log_prefix,
                                parsed_message.get("e", "?"),
                            )
                        else:
                            logger.warning(
                                f"{log_prefix} Unknown message structure: {str(parsed_message)[:300]}"
                            )

                    except json.JSONDecodeError:
                        logger.warning(
                            f"{log_prefix} Non-JSON message: {str(message)[:100]}"
                        )
                    except Exception as e_proc:
                        logger.error(
                            f"{log_prefix} Error processing message: {e_proc}",
                            exc_info=True,
                        )

            except (
                ConnectionRefusedError,
                InvalidURI,
            ) as e:  # InvalidURI is already imported
                logger.error(
                    f"{log_prefix} Unrecoverable WS error: {type(e).__name__} - {e}. The loop for this task will stop."
                )
                break  # Exiting the while self._running loop

            except (
                ConnectionClosed,
                ConnectionClosedOK,
                ConnectionClosedError,
                OSError,
                asyncio.TimeoutError,
                WebSocketException,
            ) as e:  # More specific WS exceptions, InvalidStatus is a subclass of WebSocketException
                logger.warning(
                    f"{log_prefix} WS connection closed/error: {type(e).__name__} - {e}."
                )
                # Log state BEFORE deciding to reconnect
                is_task_still_active = await _is_global_stream_active(
                    binance_stream_id, current_task
                )

                logger.debug(
                    f"{log_prefix} State before reconnect decision: task_active_in_global_registry={is_task_still_active}"
                )

                if is_task_still_active:
                    # Reconnect logic is handled by the loop continuing and re-attempting connection after a delay
                    logger.info(
                        f"{log_prefix} Will attempt to reconnect on the next iteration if conditions allow."
                    )
                else:
                    logger.info(
                        f"{log_prefix} Not attempting reconnect because stream was removed from global registry."
                    )
                    break  # Break from the main while self._running loop

            except asyncio.CancelledError:
                logger.info(f"{log_prefix} WS task explicitly cancelled.")
                break  # Exit the loop

            except Exception as e_outer:
                logger.error(
                    f"{log_prefix} Unexpected WS error in outer loop: {e_outer}",
                    exc_info=True,
                )

            finally:
                if websocket and websocket.state == State.OPEN:
                    if self.loop.is_running():
                        try:
                            await websocket.close()
                        except RuntimeError as e:
                            if "Event loop is closed" in str(e):
                                logger.warning(
                                    f"{log_prefix} Could not close websocket, event loop is already closed."
                                )
                            else:
                                raise  # Re-raise other RuntimeErrors
                    else:
                        logger.warning(
                            f"{log_prefix} Event loop not running, cannot close websocket for {binance_stream_id}."
                        )
                async with self._binance_market_data_ws_lock:
                    self._binance_market_data_clients.pop(binance_stream_id, None)
                async with _global_ws_registry_lock:
                    registry_entry = _global_ws_registry.get(binance_stream_id)
                    if registry_entry and registry_entry.get("client") is websocket:
                        registry_entry["client"] = None

            if not await _is_global_stream_active(binance_stream_id, current_task):
                break

            logger.info(f"{log_prefix} Reconnecting in {reconnect_delay:.1f}s...")
            await asyncio.sleep(reconnect_delay)
            reconnect_delay = min(reconnect_delay * 1.5, 60)

        logger.info(f"{log_prefix} WS loop finished.")
        async with _global_ws_registry_lock:
            registry_entry = _global_ws_registry.get(binance_stream_id)
            if registry_entry and registry_entry.get("task") is current_task:
                logger.warning(
                    f"{log_prefix} Removing stale global registry entry for finished stream task: {binance_stream_id}"
                )
                del _global_ws_registry[binance_stream_id]
                async with _global_event_queues_lock:
                    _global_event_queues.pop(binance_stream_id, None)
        async with self._binance_market_data_ws_lock:
            self._binance_market_data_ws_tasks.pop(binance_stream_id, None)

    async def _ccxt_pro_data_ws_loop(
        self,
        symbol: str,
        data_type_key: str,
        stream_id: str,
        market_type: str,
        executor: Optional["ExchangeExecutor"] = None,
        exchange_id: str = "binance",
    ):
        log_prefix = f"[CcxtProWS:{data_type_key}:{symbol}:{market_type}]"
        logger.info(f"{log_prefix} Task started for CCXT Pro streaming.")

        executor = executor or self._executor_for_market(market_type)
        # We need the ccxt.pro exchange instance. It is usually inside self._executor._exchange_pro
        ccxt_pro_client = getattr(executor, "_exchange_pro", None)
        if ccxt_pro_client is None:
            logger.error(
                f"{log_prefix} CCXT Pro client is NOT available on the executor. Cannot stream."
            )
            return

        # Does the loop below have a data branch for this type at all?
        #
        # It only serves kline_*, aggTrade and depth. For anything else the
        # `if/elif` chain falls through, `last_data_at` is never updated, and
        # the silence watchdog fires on a perfectly HEALTHY socket after
        # `silence_threshold_s` -- closing the SHARED client and taking every
        # sibling stream down with it, every 90 seconds, forever.
        #
        # That is precisely what `open_interest` did on 2026-10-05: subscribed,
        # no branch, silently spinning, recycling the BTCUSDT client every 90s
        # so kline_1m/1h/4h never produced a candle. ETHUSDT was unaffected
        # because nothing on its client had this problem.
        #
        # (`get_open_interest()` returns a synthetic ramp regardless, so this
        # subscription was never needed in the first place -- but that is a
        # separate honesty problem, and fixing it silently here would hide it.)
        if not (
            data_type_key.startswith("kline_")
            or data_type_key in ("aggTrade", "depth")
        ):
            logger.error(
                "%s No CCXT Pro data branch exists for data type '%s', so this "
                "stream could never receive anything. Not subscribing: a "
                "stream that cannot produce data would trip the silence "
                "watchdog on a healthy socket and recycle the SHARED client, "
                "killing every other stream on it.",
                log_prefix,
                data_type_key,
            )
            return

        # This socket is shared with every other stream on the same executor.
        # Remember which generation of it we started on so that a sibling's
        # watchdog recycling the socket also recycles us, rather than leaving
        # this stream parked on a closed connection forever.
        client_key = id(ccxt_pro_client)
        my_generation = _client_generation.get(client_key, 0)

        ccxt_symbol = symbol.upper()
        # Some exchanges need CCXT format like "BTC/USDT" or "BTC/USDT:USDT"
        if hasattr(executor, "_normalize_symbol"):
            ccxt_symbol = executor._normalize_symbol(symbol)

        last_emitted_closed_ts = (
            set()
        )  # Using a local set to track emitted closures in this task
        prev_last_candle_data = None
        is_first_batch = True

        # FIX 2026-09-20: WS-silence watchdog. ccxt.pro's watch_ohlcv can
        # return an empty list (or hang past the wait_for timeout) when the
        # underlying WS has died silently — e.g. OKX closing the socket
        # after the historical backfill completes without raising. The outer
        # while loop will retry, but if ccxt keeps returning empty in a tight
        # loop, candles stop flowing with no diagnostic trace. Track the
        # last time we received any data and force-close the client if
        # we've been silent past the threshold for this timeframe. The outer
        # `while self._running` then re-enters the try block, ccxt opens a
        # fresh WS, and candles resume.
        import re as _re
        last_data_at = time.monotonic()
        silence_threshold_s = 90  # default for non-kline streams
        if data_type_key.startswith("kline_"):
            tf_match = _re.match(r"kline_(\d+)([mh])$", data_type_key)
            if tf_match:
                n = int(tf_match.group(1))
                unit = tf_match.group(2)
                interval_s = n * 60 if unit == "m" else n * 3600
                # 1.5× candle interval, min 90s. 1m → 90s, 15m → 1350s,
                # 1h → 5400s, 4h → 21600s.
                silence_threshold_s = max(90, int(interval_s * 1.5))

        # Set when the watchdog tears this stream down while it is still wanted,
        # so the post-loop block can re-request it. See the self-heal below.
        exited_for_watchdog = False
        # Set when a SIBLING stream recycled the shared ccxt client out from
        # under us. We are still wanted, we just need to move to the new socket.
        exited_for_client_reset = False

        while self._running:
            try:
                # A sibling stream decided this shared socket was wedged and
                # closed it. Everything we have on it is gone; get off it and
                # let the self-heal below re-subscribe on the fresh connection.
                if _client_generation.get(client_key, 0) != my_generation:
                    logger.warning(
                        "%s Shared CCXT Pro client was recycled by another "
                        "stream (generation %d -> %d); re-subscribing.",
                        log_prefix,
                        my_generation,
                        _client_generation.get(client_key, 0),
                    )
                    exited_for_client_reset = True
                    break

                # FIX 2026-09-20: silence-watchdog check. If we've been silent
                # for more than `silence_threshold_s`, force-close the WS so
                # ccxt opens a fresh one on the next watch_ohlcv call. This
                # catches the "OKX WS dies silently after backfill" bug
                # where watch_ohlcv returns empty in a tight loop with no
                # diagnostic trace.
                #
                # FIX 2026-09-20 v2: also break out of the loop and pop
                # ourselves from _global_ws_registry. Just calling close()
                # leaves a half-open socket for some streams (openInterest,
                # ETH klines on OKX ccxt 4.4.89) — the next watch_ohlcv call
                # also goes silent and the watchdog fires again every 90s
                # in a tight loop. Mimicking the natural ref_count=0 exit
                # path (line 4271 below) lets the controller's
                # DataSubEnsure path create a fresh task from scratch.
                now_mono = time.monotonic()
                if now_mono - last_data_at > silence_threshold_s:
                    # Is the SOCKET dead, or is this one channel just quiet?
                    #
                    # These are different problems with opposite fixes, and
                    # treating them as one is what caused the 2026-10-05
                    # incident: `open_interest` on OKX updates far less often
                    # than the flat 90s non-kline threshold, so it tripped the
                    # watchdog on a perfectly healthy socket. Because the ccxt
                    # client is SHARED, that close took kline_1m and kline_1h
                    # down with it, every 90 seconds, forever -- which is why
                    # BTCUSDT never produced a candle while ETHUSDT did.
                    #
                    # A generation counter made that collateral damage VISIBLE
                    # (siblings re-subscribe) but it was still collateral
                    # damage, and all it achieved was converting a silently
                    # dead stream into a loudly thrashing one. The fix is to
                    # not close a socket that other streams are actively using.
                    client_last = _client_last_data.get(client_key)
                    client_alive = (
                        client_last is not None
                        and (now_mono - client_last) <= silence_threshold_s
                    )
                    if client_alive:
                        logger.warning(
                            "%s Quiet for %.0fs (threshold=%ds) but the shared "
                            "CCXT client received data %.0fs ago, so the socket "
                            "is alive -- this channel is just slow. Dropping "
                            "only this subscription instead of recycling the "
                            "client.",
                            log_prefix,
                            now_mono - last_data_at,
                            silence_threshold_s,
                            now_mono - client_last,
                        )
                        exited_for_watchdog = True
                        break

                    logger.warning(
                        "%s Silent for %.0fs (threshold=%ds) with no data anywhere on the shared client; force-closing WS and tearing down task to trigger fresh resubscribe.",
                        log_prefix,
                        now_mono - last_data_at,
                        silence_threshold_s,
                    )
                    try:
                        await ccxt_pro_client.close()
                    except Exception as close_exc:
                        logger.debug(
                            "%s ccxt close() raised (ignored): %s",
                            log_prefix,
                            close_exc,
                        )
                    # Bump AFTER the close so siblings do not race onto the
                    # socket we are in the middle of shutting down. They pick
                    # the change up on their next loop iteration and re-subscribe.
                    _client_generation[client_key] = (
                        _client_generation.get(client_key, 0) + 1
                    )
                    # Break out of the while loop; the post-loop cleanup
                    # pops our registry entry and the self-heal block
                    # re-requests the subscription.
                    exited_for_watchdog = True
                    break

                if data_type_key.startswith("kline_"):
                    timeframe = data_type_key.split("_", 1)[1]
                    # watch_ohlcv returns an array of arrays: [[timestamp, open, high, low, close, volume], ...]
                    ohlcv_list = await asyncio.wait_for(
                        ccxt_pro_client.watch_ohlcv(ccxt_symbol, timeframe),
                        timeout=30.0,
                    )
                    if ohlcv_list:
                        last_data_at = time.monotonic()
                        _client_last_data[client_key] = time.monotonic()
                        _stream_reheal_count[stream_id] = 0
                        logger.info(
                            f"{log_prefix} Received {len(ohlcv_list)} candles from {ccxt_symbol}, "
                            f"last_ts={ohlcv_list[-1][0]}"
                        )
                        current_last_ts = ohlcv_list[-1][0]

                        # 1. Checking if the previous 'last' candle has closed
                        if (
                            prev_last_candle_data is not None
                            and current_last_ts > prev_last_candle_data[0]
                        ):
                            # The previous 'current' candle is now definitely closed.
                            prev_ts = prev_last_candle_data[0]

                            if prev_ts not in last_emitted_closed_ts:
                                # Emitting close using saved data
                                payload = {
                                    "e": "kline",
                                    "k": {
                                        "t": prev_ts,
                                        "o": str(prev_last_candle_data[1]),
                                        "h": str(prev_last_candle_data[2]),
                                        "l": str(prev_last_candle_data[3]),
                                        "c": str(prev_last_candle_data[4]),
                                        "v": str(prev_last_candle_data[5]),
                                        "x": True,
                                    },
                                }
                                await self._update_local_cache(
                                    data_type_key,
                                    symbol,
                                    payload,
                                    market_type,
                                    exchange_id,
                                )
                                last_emitted_closed_ts.add(prev_ts)

                        # 2. Processing the current (open) candle and missed closed ones (if any)
                        for i, candle in enumerate(ohlcv_list):
                            candle_ts = candle[0]
                            is_closed = candle_ts < current_last_ts

                            if is_closed:
                                if candle_ts in last_emitted_closed_ts:
                                    continue
                                last_emitted_closed_ts.add(candle_ts)

                                # IMPORTANT: If this is the FIRST packet after subscription, we emit only
                                # The MOST RECENT closed candle from the list (the one immediately before the current one),
                                # to avoid spamming with the entire old history (e.g., 500 candles).
                                if is_first_batch and i < len(ohlcv_list) - 2:
                                    continue

                            # Reformat to Binance Payload
                            payload = {
                                "e": "kline",
                                "k": {
                                    "t": candle_ts,
                                    "o": str(candle[1]),
                                    "h": str(candle[2]),
                                    "l": str(candle[3]),
                                    "c": str(candle[4]),
                                    "v": str(candle[5]),
                                    "x": is_closed,
                                },
                            }
                            logger.info(
                                f"{log_prefix} Updating local cache for candle ts={candle_ts} is_closed={is_closed}"
                            )
                            await self._update_local_cache(
                                data_type_key, symbol, payload, market_type, exchange_id
                            )

                        # Clear old TS from the set if it is too large
                        if len(last_emitted_closed_ts) > 100:
                            min_ts = min(last_emitted_closed_ts)
                            last_emitted_closed_ts.remove(min_ts)

                        prev_last_candle_data = ohlcv_list[-1]
                        is_first_batch = False  # Subsequent updates will emit closes

                elif data_type_key == "aggTrade":
                    # watch_trades returns a list of trade dictionaries
                    trades = await ccxt_pro_client.watch_trades(ccxt_symbol)
                    if trades:
                        last_data_at = time.monotonic()
                        _client_last_data[client_key] = time.monotonic()
                        _stream_reheal_count[stream_id] = 0
                        for trade in trades:
                            # Reformat to Binance payload
                            payload = {
                                "e": "aggTrade",
                                "T": trade.get("timestamp", int(time.time() * 1000)),
                                "p": str(trade.get("price", "0")),
                                "q": str(trade.get("amount", "0")),
                                "m": trade.get("side", "").lower()
                                == "sell",  # Sell order filled
                            }
                            await self._update_local_cache(
                                data_type_key, symbol, payload, market_type, exchange_id
                            )

                elif data_type_key == "depth":
                    # watch_order_book returns unified orderbook
                    limit = 50 if exchange_id == "bybit" else None
                    orderbook = await ccxt_pro_client.watch_order_book(
                        ccxt_symbol, limit
                    )
                    if orderbook:
                        last_data_at = time.monotonic()
                        _client_last_data[client_key] = time.monotonic()
                        _stream_reheal_count[stream_id] = 0
                        # Reformat to Binance payload
                        payload = {
                            "e": "depthUpdate",
                            "s": symbol,
                            "E": int(time.time() * 1000),
                            "u": orderbook.get("nonce"),
                            "b": [
                                [str(level[0]), str(level[1])]
                                for level in orderbook.get("bids", [])
                            ],
                            "a": [
                                [str(level[0]), str(level[1])]
                                for level in orderbook.get("asks", [])
                            ],
                        }
                        await self._update_local_cache(
                            data_type_key, symbol, payload, market_type, exchange_id
                        )

                # Check stream is still relevant
                async with _global_ws_registry_lock:
                    if stream_id not in _global_ws_registry:
                        break

            except asyncio.CancelledError:
                break
            except asyncio.TimeoutError:
                # `watch_ohlcv` produced nothing inside its wait_for window.
                # This is NOT a stream error -- it is the normal "no update
                # arrived yet" case, and the silence watchdog above is what
                # decides whether the socket is genuinely dead. Logging it as
                # an error buried the real cause under an empty-message
                # "Error in CCXT Pro stream:" line every 30s and printed a
                # CancelledError traceback pointing into ccxt internals rather
                # than at the dead socket.
                logger.warning(
                    "%s No CCXT Pro update within the watch window; "
                    "re-checking socket liveness.",
                    log_prefix,
                )
                await asyncio.sleep(2)
            except Exception as e:
                logger.error(
                    f"{log_prefix} Error in CCXT Pro stream: {e}", exc_info=True
                )
                await asyncio.sleep(5)

        logger.info(f"{log_prefix} CCXT Pro stream finished.")
        async with self._binance_market_data_ws_lock:
            self._binance_market_data_ws_tasks.pop(stream_id, None)

        # --- Drop the corpse, then self-heal --------------------------------
        # Two independent gates prevented any recovery, and a comment here
        # claimed a third path handled it:
        #   * the bot skips republishing, because the stream key is still in
        #     its local _redis_market_stream_keys set (see
        #     _ensure_subscription_via_redis);
        #   * MarketDataService._handle_subscribe only re-subscribes when a
        #     stream has ZERO subscribers, but its subscriber set still holds
        #     the bot's id;
        #   * the old comment here asserted "the controller's
        #     _ensure_subscription_via_redis path will see the missing task and
        #     spawn a fresh one" -- that path skips known keys, so it never ran.
        # Observed 2026-10-04 21:38:48 UTC: BTCUSDT@kline_1m went silent, the
        # watchdog tore it down, and it never returned. The strategy then had
        # no 1m data and no visible cause -- "running" forever, zero trades.
        #
        # A previous attempt at this self-heal guarded the corpse removal with
        # "if the registry task is not done, someone else owns it now, skip".
        # That condition is never false when checked from inside the stream
        # task itself: the registry's task IS this task, and this task is by
        # definition not done while it is running the check. So the guard
        # always skipped and the self-heal was unreachable -- it logged
        # "a live task already owns this stream" on the one occasion it was
        # supposed to fire. The correct question is not "is it done" but "is it
        # ME", which is what the binance loop above already does correctly.
        current = asyncio.current_task()
        async with _global_ws_registry_lock:
            entry = _global_ws_registry.get(stream_id)
            if entry is not None and entry.get("task") is current:
                _global_ws_registry.pop(stream_id, None)
                async with _global_event_queues_lock:
                    _global_event_queues.pop(stream_id, None)

        # Only self-heal a teardown we did not ask for. Exiting because the
        # registry entry disappeared means it was unsubscribed, and exiting via
        # CancelledError means shutdown -- resubscribing there would resurrect
        # a stream the operator deliberately stopped.
        torn_down_unexpectedly = exited_for_watchdog or exited_for_client_reset
        if torn_down_unexpectedly and self._running:
            try:
                logger.warning(
                    "%s Torn down (%s) while still wanted; re-requesting "
                    "subscription (self-heal).",
                    log_prefix,
                    "socket silent"
                    if exited_for_watchdog
                    else "shared client recycled",
                )
                # Back off before re-requesting. A channel that is simply
                # quiet (see the open_interest case above) would otherwise
                # re-subscribe every 90s forever, burning a task slot and
                # filling the log. Reset to zero the moment data arrives.
                _reheals = _stream_reheal_count.get(stream_id, 0) + 1
                _stream_reheal_count[stream_id] = _reheals
                _backoff = min(300, 5 * (2 ** min(_reheals - 1, 6)))
                if _backoff > 5:
                    logger.warning(
                        "%s Self-heal attempt %d; waiting %ds before "
                        "re-subscribing to avoid thrashing.",
                        log_prefix,
                        _reheals,
                        _backoff,
                    )
                    await asyncio.sleep(_backoff)
                await self.ensure_subscription(
                    data_type_key, symbol, market_type=market_type
                )
            except Exception as heal_exc:
                logger.error(
                    "%s Self-heal resubscribe failed: %s", log_prefix, heal_exc
                )
