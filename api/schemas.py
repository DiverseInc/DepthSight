# api/schemas.py
import re
from enum import Enum
from pydantic import (
    BaseModel,
    Field,
    EmailStr,
    ConfigDict,
    model_validator,
    field_validator,
    computed_field,
)
from pydantic.alias_generators import to_snake, to_camel
from typing import TypeVar, Generic, Optional, List, Any, Dict, Union, Tuple, Literal
from datetime import datetime
from . import schemas
from bot_module.symbol_selection import SymbolSelectionConfig  # noqa: F401
import uuid

BACKTEST_ENGINE_ALIASES = {
    "vector": "vector",
    "turbo": "vector",
    "kline": "kline",
    "precision": "kline",
}


def normalize_backtest_engine(raw_engine: Any, default: str = "vector") -> str:
    normalized = str(raw_engine or "").strip().lower()
    if not normalized:
        return default

    if normalized not in BACKTEST_ENGINE_ALIASES:
        allowed_values = ", ".join(sorted(BACKTEST_ENGINE_ALIASES))
        raise ValueError(
            f"Invalid backtest_engine '{raw_engine}'. Allowed values: {allowed_values}."
        )

    return BACKTEST_ENGINE_ALIASES[normalized]


# --- User Schemas ---
class UserBase(BaseModel):
    username: str
    email: EmailStr


class UserCreate(UserBase):
    password: str
    ref_code: Optional[str] = None
    source: Optional[str] = None  # 'pwa' or 'desktop'
    # Plan the visitor asked for when they signed up (e.g. `?plan=standard`
    # from the pricing page). It is a REQUEST, not a grant: the server only
    # honours it when the new account is actually entitled to start on that
    # tier (the registration trial tier), and otherwise starts the account on
    # the `free` plan. A paid tier is never granted at signup.
    plan: Optional[str] = None

    @field_validator("username")
    def username_must_be_safe(cls, v: str) -> str:
        if not re.match(r"^[a-zA-Z0-9_.-]*$", v):
            raise ValueError("Username contains invalid characters.")
        return v


class EmailRequest(BaseModel):
    email: EmailStr


class PasswordResetRequest(BaseModel):
    email: EmailStr
    source: Optional[str] = None


class PasswordResetConfirm(BaseModel):
    token: str
    new_password: str = Field(min_length=6)


class User(UserBase):
    id: int
    created_at: datetime
    plan: str
    is_active: bool = True
    role: str
    xp: int
    level: int
    referral_code: Optional[str] = None
    affiliate_commission_rate: Optional[float] = None  # Added field

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class PaginatedUsers(BaseModel):
    total: int
    users: List[User]


class AdminUserStats(BaseModel):
    referral_count: int
    paying_referral_count: int
    total_earnings: float
    pending_earnings: float

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class AdminUser(User):
    stats: Optional[AdminUserStats] = None


class PaginatedAdminUsers(BaseModel):
    total: int
    users: List[AdminUser]


# --- Token Schemas ---
class Token(BaseModel):
    access_token: str
    # FIX 2026-09-22: refresh_token is now optional. The admin impersonate
    # endpoint (api/routes/admin.py admin_impersonate_user) intentionally
    # issues short-lived (5-minute) tokens without a refresh token, since
    # impersonation is a temporary admin action. Previously this raised
    # Pydantic ValidationError on every "Login As" attempt because refresh
    # token was required. Regular /api/v1/token login still sets both.
    refresh_token: str | None = None
    token_type: str = "bearer"


class LoginResponse(BaseModel):
    token: Token
    user: User


class GoogleLoginRequest(BaseModel):
    token: str
    # The one-time value the client generated for THIS sign-in attempt. The
    # server consumes it exactly once, so one redirect cannot mint two
    # sessions -- not by a remount, not by a reload, and not by a second tab
    # that received the same redirect.
    #
    # It is optional so a client that does not have one (the PWA popup flow)
    # keeps working; that client is still protected, because the credential
    # itself is consumed by its digest.
    #
    # The bound is the width of the column that stores it: the consumed value
    # is "nonce:" + this value, written into a varchar(160) column
    # (api/models.py, GoogleSignInAttempt.value). "nonce:" is 6 characters,
    # so 154 is what is left. A longer value was accepted by the schema and
    # then refused by the DATABASE -- on PostgreSQL that is a DataError, not
    # the IntegrityError the endpoint catches, so the customer got a 500
    # instead of a clean refusal. The client generates 32 hex characters.
    signin_nonce: Optional[str] = Field(default=None, max_length=154)


class TokenData(BaseModel):
    username: Optional[str] = None


# --- Push Notification Schemas ---


class PushSubscriptionKeys(BaseModel):
    p256dh: str
    auth: str


class PushSubscription(BaseModel):
    endpoint: str
    keys: PushSubscriptionKeys


class PushUnsubscribePayload(BaseModel):
    endpoint: str


class CreatePaymentRequest(BaseModel):
    plan_name: str
    currency: Optional[str] = None


class ApiKeyBase(BaseModel):
    name: str
    exchange: str

    @field_validator("name")
    def name_must_be_safe(cls, v: str) -> str:
        if not re.match(r"^[a-zA-Z0-9_\s.-]*$", v):
            raise ValueError("Name contains invalid characters.")
        return v


class ApiKeyCreate(ApiKeyBase):
    api_key: str
    api_secret: str
    api_password: Optional[str] = None

    model_config = ConfigDict(
        alias_generator=to_snake,
        populate_by_name=True,
    )


class ApiKey(ApiKeyBase):
    id: int
    key_prefix: str
    status: str
    is_active: bool = True
    created_at: datetime
    last_used: Optional[datetime] = None

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class ApiKeyStatusUpdate(BaseModel):
    is_active: bool


class AssetBalance(BaseModel):
    asset: str
    free: float
    locked: float
    total: float

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class AccountBalance(BaseModel):
    api_key_id: int
    api_key_name: str
    exchange: str = "unknown"
    market_type: str = "futures_usdtm"
    balance: float
    available_balance: float
    unrealized_pnl: float
    margin_used: float
    total_equity: float = 0.0
    assets: List[AssetBalance] = Field(default_factory=list)

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class MarketBalanceSummary(BaseModel):
    market_type: str
    total_balance: float
    total_available: float
    total_unrealized_pnl: float
    total_margin_used: float
    total_equity: float
    accounts_count: int

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class MultiAccountOverview(BaseModel):
    market_type: str = "all"
    total_balance: float
    total_available: float
    total_unrealized_pnl: float
    total_margin_used: float = 0.0
    total_equity: float = 0.0
    market_breakdown: List[MarketBalanceSummary] = Field(default_factory=list)
    accounts: List[AccountBalance]

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class PaperWallet(BaseModel):
    asset: str
    balance: float

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


# --- Config Schemas ---


# --- Blacklist Schemas ---
class BlacklistedCoin(BaseModel):
    """Represents a single blacklisted coin."""

    symbol: str  # e.g., "BTCUSDT"
    until: Optional[datetime] = (
        None  # None = permanent, datetime = until specified time
    )
    reason: Optional[str] = None  # Optional reason for blacklisting
    added_at: datetime = Field(default_factory=datetime.utcnow)

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        serialize_by_alias=True,  # Use camelCase during serialization
    )


class AutoBlacklistRule(BaseModel):
    """Rule for automatically blacklisting a coin."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    enabled: bool = True
    consecutive_stops: int = Field(
        ge=1, description="Number of consecutive stop-losses to trigger the rule"
    )
    within_period: Optional[Literal["15m", "30m", "1h", "2h", "4h", "8h", "24h"]] = (
        Field(
            default=None,
            description="Time window to track stop-losses. None = no time limit (any consecutive stop-losses)",
        )
    )
    duration: Literal["1h", "4h", "8h", "end_of_day", "permanent"] = Field(
        default="end_of_day",
        description="Lock duration: 1h, 4h, 8h, end_of_day, permanent",
    )

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        serialize_by_alias=True,  # Use camelCase during serialization
    )


class BlacklistSettings(BaseModel):
    """Blacklist settings for coins."""

    coins: List[BlacklistedCoin] = Field(default_factory=list)
    auto_rules: List[AutoBlacklistRule] = Field(
        default_factory=list, description="Rules for automatically blacklisting"
    )

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        serialize_by_alias=True,  # Use camelCase during serialization
    )


class RiskManagementSettings(BaseModel):
    # Existing fields
    maxDrawdown: float
    maxConsecutiveLosses: Optional[int] = None
    dailyMaxLossPercent: Optional[float] = None
    maxConcurrentTrades: int
    stopLossEnabled: bool
    defaultStopLossPercent: Optional[float] = None
    # The stop distance a NEW account is handed. The owner's decision of
    # 2026-11-01: 5% everywhere -- the same as the declared server floor
    # (``SERVER_MAX_STOP_DISTANCE_PCT``). This is the value a new client
    # is given; it is NOT a sweep of the accounts that already exist, and
    # an account that already holds a looser value keeps it.
    maxStopDistancePct: float = Field(
        default=5.0,
        description="Maximum allowed distance to stop-loss in % of entry price",
    )
    riskPerTradePercent: Optional[float] = Field(
        default=1.0, description="Risk per trade in % of balance for live trading"
    )

    # NEW FIELDS for Adaptive RM
    strategySymbolAdjustmentEnabled: bool = Field(
        default=False, description="Enable adaptive risk manager"
    )
    strategySymbolWindowSize: int = Field(
        default=20, gt=0, description="Number of trades for analysis"
    )
    strategySymbolMinTradesForAssessment: int = Field(
        default=10,
        gt=0,
        description="Minimum number of trades for the first evaluation",
    )
    strategySymbolPnlThresholdPct: float = Field(
        default=-150.0, description="PnL threshold to reduce risk (in % of risk)"
    )
    strategySymbolWinRateThresholdPct: float = Field(
        default=35.0, ge=0, le=100, description="WinRate threshold to reduce risk (%)"
    )
    strategySymbolMaxConsecutiveLosses: int = Field(
        default=5, gt=0, description="Max consecutive losses to reduce risk"
    )

    strategySymbolRecoveryConsecutiveWins: int = Field(
        default=3, gt=0, description="Number of wins to restore risk"
    )
    strategy_symbol_recovery_pnl_threshold_pct: float = 50.0
    strategy_symbol_cooldown_after_penalty_seconds: int = 86400

    blacklist: Optional[BlacklistSettings] = Field(
        default=None, description="Coin blacklist for trading"
    )

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class BacktestRiskManagementSettings(BaseModel):
    maxDrawdown: float
    dailyMaxLossPercent: Optional[float] = None
    maxConsecutiveLosses: int
    maxConcurrentTrades: int
    stopLossEnabled: bool
    defaultStopLossPercent: Optional[float] = None
    # The stop distance a NEW account is handed. The owner's decision of
    # 2026-11-01: 5% everywhere -- the same as the declared server floor
    # (``SERVER_MAX_STOP_DISTANCE_PCT``). This is the value a new client
    # is given; it is NOT a sweep of the accounts that already exist, and
    # an account that already holds a looser value keeps it.
    maxStopDistancePct: float = Field(
        default=5.0,
        description="Maximum allowed distance to stop-loss in % of entry price",
    )
    riskPerTradePercent: Optional[float] = Field(
        default=1.0, description="Risk per trade in % of balance"
    )
    leverage: Optional[float] = Field(default=10.0, description="Leverage")
    strategySymbolAdjustmentEnabledForBacktest: bool = Field(
        default=False, description="Enable adaptive risk manager for backtests"
    )

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class ExchangePlatformSettings(BaseModel):
    enabled: bool
    api_key_name: str


class ExchangeSettings(BaseModel):
    binance: Optional[ExchangePlatformSettings] = None
    binance_futures: Optional[ExchangePlatformSettings] = None
    binance_spot: Optional[ExchangePlatformSettings] = None

    model_config = ConfigDict(extra="allow")


class NotificationSettings(BaseModel):
    emailEnabled: bool
    telegramEnabled: bool
    telegramChatId: Optional[str] = None
    telegramUsername: Optional[str] = None

    # Granular Telegram notification settings (all default to True for backward compatibility)
    notifyNewPosition: bool = True
    notifyPositionClosed: bool = True
    notifyPartialTp: bool = True
    notifySlMovedToBe: bool = True
    notifyRiskAlerts: bool = True
    notifyOrderErrors: bool = True
    notifyBotErrors: bool = True
    notifyBlacklistAlerts: bool = True

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class TestNotificationRequest(BaseModel):
    chat_id: str


class SupportTicketCreate(BaseModel):
    subject: str
    category: str
    description: str
    context: Optional[Dict[str, Any]] = None
    screenshot: Optional[str] = None

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class SupportTicketMessageResponse(BaseModel):
    id: int
    ticket_id: str
    sender_name: str
    text: str
    image: Optional[str] = None
    is_admin: bool
    created_at: datetime

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class SupportTicket(BaseModel):
    id: str
    subject: str
    category: str
    description: str
    status: str
    created_at: datetime
    updated_at: datetime
    context: Optional[Dict[str, Any]] = None
    screenshot: Optional[str] = None
    messages: List[SupportTicketMessageResponse] = []

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class SupportTicketUpdate(BaseModel):
    status: Optional[str] = None
    category: Optional[str] = None

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class AdminSupportTicket(SupportTicket):
    user_email: Optional[str] = None

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class SupportTicketMessageCreate(BaseModel):
    text: str
    sender_name: Optional[str] = None
    image: Optional[str] = None

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class SupportTicketStatusResponse(BaseModel):
    id: str
    status: str
    subject: str
    category: str
    created_at: datetime

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class DataSourceStatus(BaseModel):
    name: str
    connected: bool
    lastSync: Optional[datetime] = None
    error: Optional[str] = None


class AppConfigBase(BaseModel):
    risk_management: Optional[RiskManagementSettings] = None
    backtest_risk_management: Optional[BacktestRiskManagementSettings] = None
    notifications: NotificationSettings
    data_sources: Dict[str, Any]
    exchange_settings: Optional[ExchangeSettings] = None


class AppConfigCreate(AppConfigBase):
    pass


class AppConfig(BaseModel):
    user_id: int  # Missing field added
    risk_management: Optional[RiskManagementSettings] = None
    backtest_risk_management: Optional[BacktestRiskManagementSettings] = None
    exchange_settings: Optional[Dict[str, Any]] = None
    notifications: Optional[Dict[str, Any]] = None
    data_sources: Optional[Dict[str, Any]] = None
    api_keys: List[ApiKey] = []

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,  # Removed to make tests pass
        populate_by_name=True,
    )


# --- Task Schemas ---
class BacktestRunRequest(BaseModel):
    name: Optional[str] = None
    strategy_name: str
    symbol: str
    start_date: str  # Keep as string for input
    end_date: str  # Keep as string for input
    market_type: Literal["spot", "futures"] = Field(
        default="futures",
        description="The market type for the backtest ('spot' or 'futures')",
    )
    min_foundation_weight_threshold: Optional[float] = Field(
        default=None,
        description="Override the minimum foundation weight threshold for this specific run.",
    )
    foundation_weights: Optional[Dict[str, float]] = Field(
        default=None,
        description="Override the foundation weights for this specific run.",
    )
    params: Optional[Dict[str, Any]] = None
    l2_storage_path: Optional[str] = Field(
        None, description="Path to L2 historical data storage for DepthSightBacktester."
    )

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )

    @model_validator(mode="after")
    def check_dates(self):
        # Ensure start_date and end_date are present, otherwise validation might have already failed for missing fields
        # This validator runs *after* individual field validation.
        if self.start_date is None or self.end_date is None:
            # This case should ideally be caught by Pydantic's own required field validation
            # if start_date and end_date are not Optional. If they are optional, this check is needed.
            # Assuming they are not Optional as per the original schema.
            return self  # Let Pydantic handle missing field errors

        start_date_str, end_date_str = self.start_date, self.end_date

        # Attempt to parse with or without 'Z' and handle potential timezone awareness
        # Pydantic v2 fromisoformat is generally quite good.
        try:
            # Remove 'Z' if present, as fromisoformat in Python < 3.11 doesn't like 'Z' directly for non-aware datetime
            # For timezone-aware, it's better to ensure 'Z' is handled as UTC.
            # If dates are expected to be timezone-naive locally:
            start_dt_naive = datetime.fromisoformat(start_date_str.replace("Z", ""))
            end_dt_naive = datetime.fromisoformat(end_date_str.replace("Z", ""))

            # If they should be timezone-aware (UTC from 'Z'):
            # start_dt_aware = datetime.fromisoformat(start_date_str) if 'Z' in start_date_str else datetime.fromisoformat(start_date_str+'+00:00')
            # end_dt_aware = datetime.fromisoformat(end_date_str) if 'Z' in end_date_str else datetime.fromisoformat(end_date_str+'+00:00')
            # For this example, let's assume naive datetime comparison or that fromisoformat handles it.
            # The key is consistent handling.
            start_dt = start_dt_naive
            end_dt = end_dt_naive

        except ValueError as e:
            raise ValueError(
                f"Invalid date format for start_date or end_date. Ensure dates are ISO 8601 strings (e.g., YYYY-MM-DDTHH:MM:SS or YYYY-MM-DDTHH:MM:SSZ). Error: {e}"
            )

        if start_dt >= end_dt:
            raise ValueError("start_date must be strictly before end_date")

        if self.params is not None:
            normalized_params = dict(self.params)
            normalized_params["backtest_engine"] = normalize_backtest_engine(
                normalized_params.get("backtest_engine"),
                default="vector",
            )
            self.params = normalized_params
        return self


class OptimizationRunRequest(BaseModel):
    strategy_name: str
    symbol: str
    start_date: str
    end_date: str
    optuna_config: Optional[Dict[str, Any]] = None


class Task(BaseModel):
    task_id: str
    status: str
    task_type: str
    submitted_at: datetime
    completed_at: Optional[datetime] = None
    results: Optional[Any] = None
    error_message: Optional[str] = None
    model_config = ConfigDict(from_attributes=True)


class TradeExecution(BaseModel):
    timestamp: datetime
    price: float
    quantity: float
    type: str  # 'ENTRY' | 'EXIT'

    model_config = ConfigDict(from_attributes=True)


# --- Trade Schema (NEW SCHEMA) ---
class Trade(BaseModel):
    id: int
    trade_uuid: str
    timestamp_close: datetime
    timestamp_entry: Optional[datetime] = None  # When position was actually opened
    timestamp_signal: Optional[datetime] = None  # When signal was generated
    symbol: str
    strategy_config_id: Optional[str] = None
    direction: str
    entry_price: Optional[float] = None  # Can be None for incomplete entries
    exit_price: Optional[float] = None  # Can be None for incomplete entries
    pnl: Optional[float] = None
    commission: Optional[float] = None
    exit_reason: Optional[str] = None
    quantity: Optional[float] = None
    trade_mode: str
    api_key_id: Optional[int] = None
    # New fields for grouping partial exits
    position_entry_id: Optional[str] = None
    exit_type: Optional[str] = None
    is_final_exit: Optional[bool] = False
    # Maximum floating profit and loss during the trade
    max_floating_profit: Optional[float] = None  # MFE - Maximum floating profit in USD
    max_floating_loss: Optional[float] = None  # MAE - Maximum floating loss in USD
    # Realized R-Multiplier: pnl_usd / initial_risk_usd. Positive = winner, negative = loser
    r_multiplier: Optional[float] = None
    # Decision trace for foundation analysis (works for visual and genetic strategies)
    signal_details_json: Optional[Dict[str, Any]] = None
    exchange: Optional[str] = None
    tick_size: Optional[float] = None
    executions: List[TradeExecution] = []

    model_config = ConfigDict(from_attributes=True)

    @model_validator(mode="after")
    def extract_executions(self) -> "Trade":
        if not self.executions and self.signal_details_json:
            # Check both possible keys for executions
            exec_events = self.signal_details_json.get(
                "execution_events"
            ) or self.signal_details_json.get("executions")

            if exec_events and isinstance(exec_events, list):
                extracted = []
                for event in exec_events:
                    try:
                        # Handle potential string or numeric timestamps
                        timestamp = event.get("timestamp") or event.get("time")
                        price = event.get("price") or event.get("fill_price")
                        quantity = event.get("quantity") or event.get("qty")
                        exec_type = event.get("type") or event.get("execution_type")

                        if timestamp and price is not None and quantity is not None:
                            extracted.append(
                                TradeExecution(
                                    timestamp=timestamp,
                                    price=float(price),
                                    quantity=float(quantity),
                                    type=str(exec_type or "ENTRY").upper(),
                                )
                            )
                    except Exception:
                        continue
                self.executions = extracted
        return self


class TradeAnalyticsCreate(BaseModel):
    user_id: int
    source_type: str
    source_trade_id: str
    strategy_config_id: Optional[str] = None
    symbol: str
    direction: str
    timestamp_close: datetime
    pnl_usd: float
    win_rate_contribution: int
    profit_factor_gross_profit: float
    profit_factor_gross_loss: float
    used_foundations: List[
        str
    ]  # Now includes ALL entry conditions (foundations + indicators)
    used_filters: List[str]
    used_management_blocks: List[str]


# 1. Create TypeVar. This is a type variable.
DataType = TypeVar("DataType")


# 2. Modify ApiResponseData to inherit from Generic[DataType]
class ApiResponseData(BaseModel, Generic[DataType]):
    """
    Standardized API response structure with a 'data' field,
    the type of which can be anything (thanks to Generic).
    """

    data: DataType
    error: Optional[str] = None
    detail: Optional[Any] = None  # For additional error information

    model_config = {
        "from_attributes": True,
    }


class ApiResponse(BaseModel):
    """
    Simple wrapper for responses where 'data' is a dictionary
    (compatible with legacy code).
    """

    data: Dict[str, Any]


# Schemas for displaying status and progress of backtest
class ProgressInfoKpis(BaseModel):
    progress: float
    current_date: str
    balance: float
    pnl: float
    trades: int
    wins: Optional[int] = None  # Add field for wins
    losses: Optional[int] = None  # Add field for losses
    win_rate: float
    max_drawdown: float
    equity_curve_live: Optional[List[List[Any]]] = None
    live_trades: List[Trade] = []


class ProgressInfoEvent(BaseModel):
    timestamp: str
    type: str
    message: str


class ProgressInfo(BaseModel):
    kpis: ProgressInfoKpis
    events: List[ProgressInfoEvent]


# --- Add field to BacktestResults ---
class BacktestResults(BaseModel):
    total_pnl: float
    sharpe_ratio: float
    win_rate: float
    max_drawdown: float
    trades_count: int
    equity_curve: Optional[List[List[Any]]] = None
    trades: List[Trade] = []


class BacktestTrade(BaseModel):
    id: int
    direction: str
    timestamp_entry: datetime
    timestamp_exit: datetime
    entry_price: float
    exit_price: float
    quantity: float
    pnl: float
    commission: float
    exit_reason: str
    decision_trace_json: Optional[dict] = None

    executions: List[TradeExecution] = []

    symbol: str
    strategy_name: str
    tick_size: Optional[float] = None

    model_config = ConfigDict(from_attributes=True)


class PaginatedTradesResponse(BaseModel):
    total: int
    trades: List[BacktestTrade]


class BacktestRunListItem(BaseModel):
    """Lightweight schema for the backtests list."""

    id: str
    task_id: str
    strategy_name: str
    symbol: str
    status: str
    created_at: datetime
    completed_at: Optional[datetime] = None
    pnl: Optional[float] = None  # Will be extracted from KPI
    win_rate: Optional[float] = None  # Will be extracted from KPI

    model_config = ConfigDict(from_attributes=True)


class BacktestRunDetails(BacktestRunListItem):
    """Full schema for a single backtest with all details."""

    start_date: datetime  # These are for response, not input
    end_date: datetime
    initial_balance: float
    strategy_params: Dict[str, Any] = Field(alias="parameters_json")
    kpi_results_json: Optional[Dict[str, Any]] = None
    error_message: Optional[str] = None
    equity_curve_json: Optional[List[List[Any]]] = None
    analytics_report_json: Optional[Dict[str, Any]] = None
    trades: List[BacktestTrade] = []
    tick_size: Optional[float] = None
    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


# --- Schemas for Sharing Backtests ---


class ShareCreate(BaseModel):
    """Schema for creating a public backtest link request."""

    is_strategy_name_public: bool = Field(alias="isStrategyNamePublic")
    are_parameters_public: bool = Field(alias="areParametersPublic")
    publish_to_leaderboard: bool = Field(default=False, alias="publishToLeaderboard")

    model_config = ConfigDict(
        populate_by_name=True,
    )


class ShareResponseData(BaseModel):
    """Schema for the public link creation response."""

    share_url: str = Field(alias="shareUrl")
    public_slug: str = Field(alias="publicSlug")

    model_config = ConfigDict(populate_by_name=True, alias_generator=to_camel)


class SharedBacktestPeriod(BaseModel):
    start: datetime
    end: datetime


class SharedBacktestData(BaseModel):
    """Schema for the public backtest results page."""

    strategy_name: str = Field(alias="strategyName")
    symbol: str
    period: SharedBacktestPeriod
    kpis: Dict[str, Any]
    equity_curve: List[Any] = Field(alias="equityCurve")
    parameters: Optional[Dict[str, Any]] = None
    strategy_config: Optional[Dict[str, Any]] = Field(None, alias="strategyConfig")

    model_config = ConfigDict(populate_by_name=True, alias_generator=to_camel)


class PublicPublishedResult(BaseModel):
    """One backtest result that a user published for public comparison.

    This is the payload of the public screener, so it carries NO owner
    identity at all: no user id, no username, no e-mail. A visitor must not
    be able to tell WHO published a result from this payload, only WHAT was
    published. Everything else it does carry is already public on the
    owner's own report page (/s/{slug}).

    `rank` is the POSITION IN THE LIST THIS PAYLOAD RETURNS, not the stored
    leaderboard rank: the stored one counts every entry ever written,
    including the seeded demo accounts, so it describes a list the visitor
    cannot see.

    A metric the backtest never recorded stays None rather than 0, so the
    page can say "not reported" instead of printing a number that was never
    produced.

    `score` is the run's OWN number for the category the feed is ranked by.
    It is None when the run never measured that metric -- never a fake 0.0,
    and never a number borrowed from the leaderboard.
    """

    slug: str
    strategy_name: str = Field(alias="strategyName")
    symbol: str
    period: SharedBacktestPeriod
    category: str
    score: Optional[float] = None
    rank: int
    metrics: Dict[str, Any]
    has_published_backtest: bool = Field(True, alias="hasPublishedBacktest")

    model_config = ConfigDict(populate_by_name=True, alias_generator=to_camel)


class PublicPublishedResults(BaseModel):
    """The public screener feed of published backtest results.

    `basis` states what the numbers are ("backtest"), `period` states the
    window the RANKING covers and `category` states the metric the results are
    ranked by. `total` is how many published results that ranking covers,
    counted over exactly the same filters as the list itself.
    """

    category: str
    period: str
    basis: str
    total: int
    results: List[PublicPublishedResult]

    model_config = ConfigDict(populate_by_name=True, alias_generator=to_camel)


class PortfolioBacktestRunListItem(BaseModel):
    """Lightweight schema for the portfolio backtests list."""

    id: str  # task_id will be used
    name: str
    status: str
    created_at: datetime
    completed_at: Optional[datetime] = None
    pnl: Optional[float] = None
    sharpe_ratio: Optional[float] = None

    model_config = ConfigDict(from_attributes=True)


# Modify TaskStatusResponse for backward compatibility, but new endpoints will use BacktestRun*
# --- Schemas for Optimization Progress ---
class OptimizationTrial(BaseModel):
    trial_number: int
    params: Dict[str, Any]
    value: float  # Objective function value for this trial
    datetime_start: Optional[datetime] = None
    datetime_complete: Optional[datetime] = None
    # Potentially add state like 'COMPLETE', 'FAIL', 'PRUNED' if Optuna provides it easily


class OptimizationProgressInfo(BaseModel):
    current_trial_number: (
        int  # Number of the trial currently being processed or just finished
    )
    total_trials_planned: Optional[int] = (
        None  # If known (e.g., n_trials in Optuna study)
    )
    best_trial_so_far: Optional[OptimizationTrial] = (
        None  # Details of the best trial found up to this point
    )
    recent_trials: List[
        OptimizationTrial
    ] = []  # Optional: keep a list of the last N trials
    status_message: Optional[str] = (
        None  # e.g., "Running trial 15/100", "Study optimization finished."
    )
    # Could also include study.user_attrs or other relevant Optuna study metadata if needed


class TaskStatusResponse(BaseModel):
    task_id: str
    status: str
    submitted_at: datetime
    request_params: Optional[Dict[str, Any]] = None
    progress_info: Optional[
        Union[ProgressInfo, OptimizationProgressInfo, "GeneticRunProgress"]
    ] = None  # MODIFIED
    completed_at: Optional[datetime] = None
    error_message: Optional[str] = None
    # Updated results to accommodate different task result types
    results: Optional[Union["BacktestResults", "PortfolioBacktestResult", Any]] = (
        None  # Forward reference with quotes
    )


class PaginatedTasksResponse(BaseModel):
    total: int
    tasks: List[TaskStatusResponse]


class PortfolioStatus(BaseModel):
    balance: float
    today_pnl: float
    is_trading_allowed: bool
    consecutive_losses: int
    timestamp_utc: datetime
    market_type: str = "all"
    total_available: float = 0.0
    total_unrealized_pnl: float = 0.0
    total_margin_used: float = 0.0
    market_breakdown: List[MarketBalanceSummary] = Field(default_factory=list)
    # WHY THIS IS HERE: the RiskManager records WHY it refused a trade
    # (get_trading_disabled_reason). Without it the API could report that
    # trading is blocked but never say why -- "anything that always reports
    # OK is worse than nothing" (AGENTS.md). Optional with a default so
    # payloads published before this change stay valid.
    trading_disabled_reason: Optional[str] = None


class StrategyStartRequest(BaseModel):
    """
    Schema for launching a saved strategy configuration request.
    Accepts config ID and optional parameters for overriding.
    """

    config_id: str
    mode: str = "paper"
    symbol_selection_mode: Optional[str] = None
    symbols: Optional[List[str]] = None
    params: Optional[Dict[str, Any]] = None  # For dynamic configuration overrides
    api_key_id: Optional[int] = None  # Subaccount ID (API key) for multi-accounts


# --- Position Schemas ---
class PositionResponseItem(BaseModel):
    id: str
    symbol: str
    strategy: str
    direction: str  # 'LONG' | 'SHORT'
    size: float
    entry_price: float
    mark_price: float
    pnl: float
    pnl_percent: float
    entry_time: str  # ISO format datetime string
    stop_loss: Optional[float] = None
    take_profit: Optional[float] = None
    market_type: Optional[str] = None
    api_key_id: Optional[int] = None
    signal_details_json: Optional[Dict[str, Any]] = None
    executions: Optional[List[TradeExecution]] = None
    partial_tp_orders: Optional[List[Dict[str, Any]]] = None
    dca_orders: Optional[List[Dict[str, Any]]] = None


# --- Strategy Operation Schemas (moved from depthsight_api.py) ---
class StrategyRunRequest(BaseModel):
    strategy_name: str = Field(..., json_schema_extra={"example": "VolumeBreakout"})
    symbol: str = Field(..., json_schema_extra={"example": "BTC/USDT"})
    market_type: str = Field(..., json_schema_extra={"example": "futures"})
    params: Dict[str, Any] = Field(
        ...,
        json_schema_extra={
            "example": {"candle_timeframe": "5m", "stop_loss_atr_multiplier": 1.5}
        },
    )
    # user_id will be added to payload in the endpoint, not part of request body from client directly for this schema


class StrategyInfo(StrategyRunRequest):  # For response
    id: str = Field(..., json_schema_extra={"example": "strat_8a3f-b821"})
    status: str = Field(..., json_schema_extra={"example": "running"})
    pnl: Optional[float] = Field(
        None, json_schema_extra={"example": 123.45}
    )  # Made Optional as it might not always be present
    # The breakdown of `pnl`, published so the number can be checked instead
    # of taken on faith. `realized_pnl` is the money the strategy actually
    # kept (finalized trades, net of commission), read from the trades table
    # for THIS strategy config id and THIS trading mode.
    realized_pnl: Optional[float] = Field(
        None,
        description=(
            "Realized net PnL of this strategy (finalized trades, net of "
            "commission). Null when it is unknown, never a fake 0.0."
        ),
    )
    unrealized_pnl: Optional[float] = Field(
        None, description="Open PnL of the positions the engine currently holds"
    )
    # How many finalized trades produced `realized_pnl`.
    trade_count: Optional[int] = Field(
        None, description="Number of finalized trades of this strategy"
    )
    # The strategy's whole effect on the wallet: the net of EVERY trade row
    # of this config id and mode. It therefore includes EVERY commission the
    # strategy paid -- the entry commission of a closed trade as well as the
    # commission of a position that was opened and never closed -- and the
    # PnL of the partial exits, which `realized_pnl` does not carry.
    net_cash_flow: Optional[float] = Field(
        None,
        description=(
            "Net of every trade row of this strategy: all its commissions "
            "(entry fees of closed trades included) and the PnL of the "
            "partial exits"
        ),
    )
    open_positions: Optional[int] = Field(
        None, json_schema_extra={"example": 1}
    )  # Made Optional
    started_at: Optional[datetime] = None  # Made Optional
    user_id: Optional[int] = None  # To store who started it, if available from Redis
    symbol_selection_mode: Optional[str] = Field(None, description="STATIC or DYNAMIC")
    symbols: Optional[List[str]] = Field(
        None, description="List of symbols if STATIC mode"
    )
    mode: Optional[str] = Field("paper", description="Trading mode: live or paper")
    api_key_id: Optional[int] = Field(
        None, description="ID of the API key (subaccount) running this strategy"
    )
    name: Optional[str] = Field(
        None, description="User-defined name for the strategy instance"
    )
    status_detail: Optional[str] = Field(
        None,
        description=(
            "Why this strategy reports a non-running status, when it does. "
            "Set by the bot: 'cannot_trade' when the engine detected a config "
            "that can never signal, 'blocked' when the strategy's resolved "
            "symbol pool is empty (the symbol source is unavailable). Absent "
            "for a healthy running strategy."
        ),
    )
    status_reason_code: Optional[str] = Field(
        None,
        description=(
            "Machine-readable cause behind status='blocked': "
            "'symbol_source_unavailable' (the screener feed is providing no "
            "symbols), 'no_symbols_configured' (the strategy has an empty "
            "symbol list), 'unknown_symbol_mode'. Lets the UI translate the "
            "reason. None for every other status."
        ),
    )

    model_config = ConfigDict(from_attributes=True)


# --- Portfolio Backtest Schemas ---


class PortfolioContractItem(BaseModel):
    id: Optional[str] = Field(
        None,
        description="Optional client-provided unique ID for this contract configuration.",
    )
    strategy_name: str
    symbol: str
    market_type: str = Field(
        default="spot", description="e.g., 'spot', 'futures_usdtm'"
    )
    params: Dict[str, Any]
    # Optional: include exchange rules if they are to be passed per contract
    # min_qty, step_size, tick_size, min_notional etc.
    # These could also be fetched by symbol later if a central exchange_info source exists
    exchange_rules: Optional[Dict[str, Any]] = Field(
        None, description="Optional: min_qty, step_size, tick_size, min_notional"
    )


class PortfolioBacktestRunRequest(BaseModel):
    name: Optional[str] = Field(
        "Portfolio Backtest", description="A descriptive name for the run"
    )
    start_date: str  # ISO format "YYYY-MM-DDTHH:MM:SS" or "YYYY-MM-DD"
    end_date: str  # ISO format
    initial_balance: float
    contracts: List[PortfolioContractItem]
    global_risk_limits: Dict[str, Any] = Field(
        default_factory=lambda: {
            "max_total_exposure_pct": 0.5,
            "max_concurrent_positions": 10,
            "commission_pct": 0.00075,
            "risk_pct_per_trade": 0.01,
            "simple_slippage_pct": 0.0005,  # Default 0.05% slippage for kline-based fallback
        }
    )
    # Potentially add optimization_params or other specific settings later
    l2_storage_path: Optional[str] = Field(
        None, description="Path to L2 historical data storage to enable L2 simulation."
    )

    @model_validator(mode="after")
    def check_portfolio_dates(cls, values):
        # This validator runs *after* individual field validation.
        start_date_str, end_date_str = values.start_date, values.end_date
        if (
            start_date_str is None or end_date_str is None
        ):  # Should be caught by Pydantic if not Optional
            return values
        try:
            # Strip 'Z' if present, as fromisoformat handles UTC offset like +00:00 better
            # Pydantic v2 generally handles ISO strings well.
            start_dt = datetime.fromisoformat(
                start_date_str.replace("Z", "+00:00")
                if "Z" in start_date_str
                else start_date_str
            )
            end_dt = datetime.fromisoformat(
                end_date_str.replace("Z", "+00:00")
                if "Z" in end_date_str
                else end_date_str
            )

        except ValueError as e:
            raise ValueError(
                f"Invalid date format for start_date or end_date. Use ISO 8601 format (e.g., YYYY-MM-DDTHH:MM:SS or YYYY-MM-DDTHH:MM:SSZ). Error: {e}"
            )

        if start_dt >= end_dt:
            raise ValueError(
                "start_date must be strictly before end_date for portfolio backtest"
            )
        return values


class PortfolioBacktestKPIs(
    BaseModel
):  # Matches fields from PortfolioBacktester._calculate_kpis
    total_trades: int
    net_pnl_total: float
    gross_pnl_total: float
    total_commission_paid: float
    win_rate_pct: float
    num_wins: int
    num_losses: int
    profit_factor: float
    average_trade_pnl: float
    average_winning_trade_pnl: float
    average_losing_trade_pnl: float  # Usually positive value for avg loss
    max_drawdown_pct: float
    sharpe_ratio_simplified: float
    final_balance: float
    initial_balance: float
    profit_pct_on_initial: float
    total_entry_slippage_usd: float
    total_exit_slippage_usd: float
    total_slippage_usd: float
    avg_slippage_per_active_trade_usd: float
    avg_total_slippage_pct: float
    # THE DISCLOSURE OF THE WINDOW THE NUMBERS WERE COMPUTED OVER: where
    # the candles came from, and whether the window they cover is the
    # window that was asked for.  A model that does not declare a field
    # DROPS it, so without this the disclosure was computed by the
    # backtester and then thrown away here -- and a portfolio backtest
    # over a shorter window read like a backtest of the window that was
    # asked for.  The single-strategy result carries the same disclosure
    # in the same place, inside the KPI payload.
    data_window: Optional[List[Dict[str, Any]]] = None


class PortfolioBacktestSliceDetail(BaseModel):  # Renamed to avoid conflict
    pnl: float
    trades: int
    win_rate: Optional[float] = None


class PortfolioBacktestSliceAnalytics(BaseModel):  # Renamed to avoid conflict
    by_strategy: Dict[str, PortfolioBacktestSliceDetail]
    by_symbol: Dict[str, PortfolioBacktestSliceDetail]
    by_strategy_symbol: Dict[
        str, PortfolioBacktestSliceDetail
    ]  # Key: "StrategyName_Symbol"


class PortfolioBacktestResult(BaseModel):
    portfolio_kpis: PortfolioBacktestKPIs
    sliced_analytics: PortfolioBacktestSliceAnalytics  # Use the renamed version
    trade_log: List[Dict[str, Any]]  # List of trade records (as dicts for now)
    equity_curve: List[Tuple[str, float]]  # List of (timestamp_iso_string, balance)


class PositionData(BaseModel):
    id: str
    symbol: str
    strategy: str
    direction: str
    size: float
    entry_price: float
    mark_price: float
    pnl: float
    pnl_percent: float
    entry_time: str  # Consider datetime if Redis stores it structured, else str
    stop_loss: Optional[float] = None
    take_profit: Optional[float] = None
    user_id: Optional[Any] = None  # Added to support authorization
    api_key_id: Optional[int] = None

    model_config = ConfigDict(from_attributes=True)


class UpdatePositionRequest(BaseModel):
    stop_loss: Optional[float] = None
    take_profit: Optional[float] = None


# --- Genetic Algorithm Schemas ---


# --- GeneticRun Schemas ---
class GeneticRunBase(BaseModel):
    config_json: Dict[str, Any] = Field(
        ..., description="Full configuration for the genetic run"
    )


class GeneticRunCreate(GeneticRunBase):
    """
    Extended schema for creating genetic runs from Command Center UI.
    All fields map to specific UI modules.
    """

    # === Universe & Data Module ===
    assets: Optional[List[str]] = Field(
        None, description="List of trading pairs (e.g., ['BTCUSDT', 'ETHUSDT'])"
    )
    train_split_pct: int = Field(
        70, ge=50, le=90, description="Time-machine slider: % for training"
    )
    trading_fee: float = Field(0.0004, description="Trading fee as decimal")
    slippage: float = Field(0.0001, description="Slippage model as decimal")
    initial_capital: float = Field(10000, description="Initial capital for backtest")

    # === DNA Architecture Module ===
    indicators: Optional[Dict[str, Dict[str, Any]]] = Field(
        None,
        description="Active indicators config: {id: {active, minPeriod, maxPeriod, timeframes}}",
    )
    filters: Optional[Dict[str, Dict[str, Any]]] = Field(
        None, description="Active filters config"
    )
    logic_tree_depth: int = Field(
        3, ge=1, le=7, description="Logic tree complexity depth"
    )
    correlation_limit: Optional[float] = Field(
        0.7, description="Max correlation between indicators"
    )
    signal_pruning: bool = Field(True, description="Remove redundant logic nodes")
    outlier_rejection: bool = Field(False, description="Ignore outlier strategies")
    diversity_penalty: bool = Field(True, description="Penalize similar strategies")

    # === Execution & Risk Module ===
    sl_range: Optional[List[float]] = Field(
        [1.5, 5.0], description="Stop loss ATR range [min, max]"
    )
    tp_range: Optional[List[float]] = Field(
        [2.0, 8.0], description="Take profit RR range [min, max]"
    )
    trailing_config: Optional[Dict[str, Any]] = Field(
        None, description="Trailing stop config"
    )
    breakeven_config: Optional[Dict[str, Any]] = Field(
        None, description="Breakeven config"
    )
    partial_tps: Optional[List[Dict[str, Any]]] = Field(
        [], description="Partial take profit configs"
    )
    time_stop_candles: int = Field(
        0, ge=0, description="Max hold time in candles (0=disabled)"
    )

    # === Fitness Lab Module ===
    fitness_weights: Optional[Dict[str, int]] = Field(
        {"pnl": 60, "drawdown": 30, "consistency": 10},
        description="Objective weights (should sum to 100)",
    )
    kill_switches: Optional[Dict[str, float]] = Field(
        {"max_dd": 20, "min_trades": 30},
        description="Hard gates for immediate rejection",
    )

    # === Evolution Parameters ===
    population_size: int = Field(100, ge=10, le=500, description="Population size")
    generations: int = Field(50, ge=5, le=200, description="Number of generations")
    crossover_probability: float = Field(0.7, ge=0.0, le=1.0)
    mutation_probability: float = Field(0.3, ge=0.0, le=1.0)

    # === Seed Strategy (for continuation/optimization) ===
    seed_config: Optional["SeedConfig"] = Field(
        None,
        description="Configuration for seeding with existing strategies (continue search or optimize)",
    )


# === Seed Strategy Config ===
class SeedConfig(BaseModel):
    """Configuration for seeding the genetic algorithm with existing strategies."""

    mode: Literal["random", "previous_run", "upload"] = Field(
        default="random",
        description="Seed mode: random (new search), previous_run (continue from old run), upload (user JSON)",
    )
    run_id: Optional[str] = Field(
        None,
        description="ID of the previous run to continue from (for 'previous_run' mode)",
    )
    strategies: Optional[List[Dict[str, Any]]] = Field(
        None, description="List of strategy JSONs to use as seeds (for 'upload' mode)"
    )
    top_n: int = Field(
        default=10, ge=1, le=50, description="Number of top strategies to use as seeds"
    )
    keep_structure: bool = Field(
        default=False,
        description="If True, only mutate numeric parameters, preserve block structure",
    )


class GeneticRunProgress(BaseModel):
    current_generation: Optional[int] = None
    total_generations: Optional[int] = None
    best_fitness_so_far: Optional[float] = None
    average_fitness_this_gen: Optional[float] = (
        None  # Corrected from run_genetic_search_task
    )
    status_message: Optional[str] = None  # General status message from the task


class GeneticRunResponse(GeneticRunBase):
    id: uuid.UUID  # Changed from str to uuid.UUID to match model
    user_id: int
    status: str
    created_at: datetime
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    progress: Optional[GeneticRunProgress] = None  # Using the sub-schema
    error_message: Optional[str] = None
    celery_task_id: Optional[str] = None  # To store the master Celery task ID

    model_config = ConfigDict(from_attributes=True)


class GeneticRunStatusResponse(BaseModel):
    run_id: uuid.UUID
    status: str
    celery_task_id: Optional[str] = None
    message: Optional[str] = None


# --- FoundStrategy Schemas ---
class FoundStrategyBase(BaseModel):
    rank: int
    strategy_json: Dict[str, Any]
    fitness_score: float
    kpis_json: Dict[str, Any]


class FoundStrategyCreate(FoundStrategyBase):
    run_id: uuid.UUID  # Changed from str to uuid.UUID


class FoundStrategyResponse(FoundStrategyBase):
    id: uuid.UUID  # Changed from str to uuid.UUID
    run_id: uuid.UUID  # Changed from str to uuid.UUID
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


# --- DatasetRun Schemas ---
class DatasetRunCreate(BaseModel):
    name: str = Field(
        ..., description="Dataset name, for example, 'My_BTC_Features_2023'"
    )
    symbols: List[str] = Field(
        ..., min_length=1, description="List of symbols to process"
    )
    start_date: str = Field(..., description="Start date in ISO 8601 format")
    end_date: str = Field(..., description="End date in ISO 8601 format")
    feature_data_types: List[str] = Field(
        ..., description="Feature data types, for example, ['kline_1m', 'aggTrade']"
    )
    target_variable: str = Field(..., description="Target variable for prediction")


class DatasetRunResponse(BaseModel):
    id: str
    name: str
    user_id: int
    celery_task_id: Optional[str] = None
    status: str
    parameters_json: Dict[str, Any]
    file_path: Optional[str] = None
    feature_list: Optional[List[str]] = None
    dataset_shape: Optional[Dict[str, int]] = None
    error_message: Optional[str] = None
    created_at: datetime
    completed_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


# --- TrainingRun Schemas ---
class TrainingRunCreate(BaseModel):
    dataset_id: str = Field(..., description="ID of the generated dataset")
    model_type: str = Field(
        ..., description="Model type, for example, 'XGBoost', 'River HoeffdingTree'"
    )
    features_to_use: Optional[List[str]] = Field(
        None,
        description="List of features for training. If None - all from dataset are used.",
    )
    hyperparameters: Optional[Dict[str, Any]] = Field(
        None, description="JSON with model hyperparameters"
    )


class TrainingRunResponse(BaseModel):
    id: str
    user_id: int
    dataset_id: str
    celery_task_id: Optional[str] = None
    status: str
    parameters_json: Dict[str, Any]
    model_path: Optional[str] = None
    report_path: Optional[str] = None
    error_message: Optional[str] = None
    created_at: datetime
    completed_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class ModelTrainingReport(BaseModel):
    # This schema will reflect the structure of the JSON report generated by train_offline_model.py
    # This allows easy validation and display on the frontend.
    timestamp_utc: str
    model_save_path: str
    total_steps: int
    active_features_list: List[str]
    final_metrics: Dict[str, Any]
    feature_importance: Optional[Dict[str, float]] = None  # For tree-based models


# AI_CONTEXT_START: DynamicValues
# REFERENCE: DYNAMIC VALUES
# Some parameters in the JSON configuration may not be static values,
# but dynamic references to data available at runtime.
# This allows creating flexible conditions that adapt to the market.
#
# Dynamic reference structure:
# {
#   "source": "SOURCE_TYPE",
#   "key": "DATA_NAME",
#   "shift": SHIFT (for historical data, default 0)
# }
#
# Examples:
#
# 1. Reference to current close price:
#    {"source": "candle", "key": "close", "shift": 0}
#
# 2. Reference to the previous candle's open price:
#    {"source": "candle", "key": "open", "shift": 1}
#
# 3. Reference to RSI indicator value:
#    {"source": "indicator", "key": "RSI_14"}
#
# 4. Reference to the result of another block in the condition tree (by its ID):
#    {"source": "block_result", "block_id": "some_unique_id", "key": "detected_level"}
#
# 5. Reference to the open position state (only in position management blocks):
#    {"source": "position_state", "key": "unrealized_pnl_pct"}
#
# AI should use this structure when user request mentions
# relative or calculated values (e.g. "price above RSI", "SL 2 ATR below").
# AI_CONTEXT_END


# AI_CONTEXT_START: ConditionBlocks
# Base blocks for building the condition tree
class ConditionLeaf(BaseModel):
    """Describes a 'leaf' node in the condition tree (a specific condition)."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    type: str
    params: Dict[str, Any]

    @model_validator(mode="before")
    @classmethod
    def assemble_params(cls, data: Any) -> Any:
        """
        This validator checks if the 'params' field is present.
        If not, it gathers all "extra" fields into 'params',
        making the schema resilient to "flat" JSON from AI.
        """
        if isinstance(data, dict) and "params" not in data:
            known_fields = {"id", "type", "params", "children"}
            params_dict = {}
            for key in list(data.keys()):
                if key not in known_fields:
                    params_dict[key] = data.pop(key)
            data["params"] = params_dict
        return data


class ConditionNode(BaseModel):
    """Describes a logical node (AND/OR) in the condition tree."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    type: Literal["AND", "OR"]
    children: List[Union[ConditionLeaf, "ConditionNode"]]


ConditionNode.model_rebuild()  # For handling recursive dependency
# AI_CONTEXT_END


# AI_CONTEXT_START: EntryTriggerBlock
# Block for entry trigger
class EntryTrigger(BaseModel):
    type: Literal["on_candle_close", "on_tick", "on_condition_met"]
    timeframe: Optional[str] = None
    params: Dict[str, Any] = Field(default_factory=dict)


# AI_CONTEXT_END


# AI_CONTEXT_START: InitializationBlock
# Block for trade initialization
class InitializationBlock(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    type: Literal["open_position"]
    params: Dict[str, Any]


# AI_CONTEXT_END


# AI_CONTEXT_START: ManagementBlocks
# Blocks for position management
class DCAManagementBlock(BaseModel):
    """DCA (Dollar Cost Averaging) management block."""

    max_safety_orders: int = Field(5, ge=1)
    volume_multiplier: float = Field(2.0, ge=1.0)
    step_type: Literal["percentage", "custom_condition"] = "percentage"
    step_value: Union[float, Dict[str, Any]] = 1.0


class GridManagementBlock(BaseModel):
    """Grid trading (GRID) block."""

    range_type: Literal["percentage", "atr", "fixed_prices"] = "percentage"
    grid_levels: int = Field(10, ge=2)
    upper_bound: Union[float, Dict[str, Any]]
    lower_bound: Union[float, Dict[str, Any]]


class ManagementBlock(BaseModel):
    """Base class for all position management blocks."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    type: str
    params: Optional[Dict[str, Any]] = None
    # Add children for conditional blocks
    children: Optional[List[Union["schemas.ConditionNode", "ManagementBlock"]]] = None
    if_conditions: Optional["schemas.ConditionNode"] = None
    then_actions: Optional[List["ManagementBlock"]] = None


# AI_CONTEXT_END


# AI_CONTEXT_START: StrategyV2ConfigDataBlock
# Main schema for 'config_data' field in the new version
class StrategyV2ConfigData(BaseModel):
    enabled: Optional[bool] = True
    strategy_name: str = Field(
        default="VisualBuilderStrategy", description="System name of the strategy"
    )
    symbol: str
    timeframe: Optional[str] = Field(
        None, description="Timeframe for the strategy (e.g. 1m, 5m, 15m, 1h)"
    )
    start_date: Optional[str] = Field(
        None, description="Start date for backtesting (YYYY-MM-DD)"
    )
    end_date: Optional[str] = Field(
        None, description="End date for backtesting (YYYY-MM-DD)"
    )
    marketType: Literal["FUTURES", "SPOT"]
    reasoning: Optional[str] = Field(
        None,
        description="Detailed explanation of why these parameters/changes were chosen, based on the previous iteration's feedback.",
    )
    signal_source: Literal["internal", "tradingview_webhook"] = "internal"
    min_foundation_weight_threshold: Optional[float] = 0.0
    foundation_weights: Optional[Dict[str, float]] = None
    filters: ConditionNode
    entryTrigger: EntryTrigger
    entryConditions: ConditionNode
    initialization: InitializationBlock
    positionManagement: List[ManagementBlock]
    unsupported_features: Optional[List[str]] = None
    oracle_regime: Optional[int] = None
    oracle_confidence: Optional[float] = None
    use_ml_confirmation: Optional[bool] = False
    breakeven_on_regime_change: Optional[bool] = False
    # The client's strategy PICK parameters and RISK limits.
    #
    # These two blocks are part of the contract the API validates
    # (bot_module/strategy_registry.py). They MUST be declared fields here:
    # `model_dump()` drops every key that is not a declared field, so an
    # undeclared `risk_settings` was silently removed from the payload the
    # routes persist -- the client set a risk limit and the server stored
    # nothing.
    risk_settings: Optional[Dict[str, Any]] = Field(
        None,
        description=(
            "The client's risk limits, validated against the server floor by "
            "bot_module/strategy_registry.py. Every key is optional; omitting "
            "one means 'leave the account's current value alone'."
        ),
    )
    strategy_params: Optional[Dict[str, Any]] = Field(
        None,
        description=(
            "The per-strategy parameter set merged into the params the strategy "
            "instance is constructed with."
        ),
    )
    #: The per-trade risk, as a FRACTION of the balance (0.01 is 1%).
    #:
    #: It is declared so it survives ``model_dump()`` and so it is visible in
    #: the OpenAPI schema. The server bounds it against the floor in
    #: bot_module/strategy_registry.py and never stores a value above it.
    risk_pct_per_trade: Optional[float] = Field(
        None,
        description=(
            "Risk per trade as a fraction of the balance (0.01 is 1%). "
            "Bounded by the server floor; a looser value is refused."
        ),
    )

    # The client's own strategy parameters are placed at the TOP LEVEL of
    # ``config_data``, because that is where ``BaseStrategy._get_param``
    # reads them from (bot_module/strategy.py:2386-2404) -- the controller
    # hands the strategy the client's ``config_data`` verbatim
    # (bot_module/controller.py:2386-2391).
    #
    # ``model_dump()`` drops every key that is not a declared field, so those
    # parameters were silently removed on the way into the database: the
    # client set them and the strategy never saw them. ``extra="allow"``
    # keeps them.
    model_config = ConfigDict(extra="allow")


# AI_CONTEXT_END


# NEW SCHEMAS FOR AI ASSISTANT
class GenerateStrategyRequest(BaseModel):
    text_prompt: str = Field(
        ..., description="Text description of the strategy from the user."
    )
    current_config_json: Optional[Dict[str, Any]] = Field(
        None, description="Complete current strategy configuration for modification."
    )
    context: Optional[Dict[str, Any]] = Field(
        None, description="Additional context for future improvements."
    )
    image_base64: Optional[str] = Field(
        None,
        description="Chart image in raw base64 format (JPEG/PNG/WebP). Data URL is also accepted.",
    )
    image_mime_type: Optional[str] = Field(
        None, description="MIME type of the image, e.g. 'image/jpeg'"
    )
    memory_summary: Optional[str] = Field(
        None, description="Pre-synthesized memory summary to bypass agent memory tool."
    )


class TradingViewWebhookPayloadBase(BaseModel):
    action: Literal["buy", "sell"]
    symbol: str
    api_key_id: Optional[int] = None
    event_id: Optional[str] = None
    sent_at: Optional[datetime] = None
    price: Optional[float] = None
    timeframe: Optional[str] = None
    bar_time: Optional[str] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)


class TradingViewWebhookPayload(TradingViewWebhookPayloadBase):
    strategy_id: str


class TradingViewStrategyScopedWebhookPayload(TradingViewWebhookPayloadBase):
    strategy_id: Optional[str] = None


class TradingViewWebhookTestRequest(BaseModel):
    config_id: str
    action: Literal["buy", "sell"]
    api_key_id: Optional[int] = None


class TradingViewWebhookStatus(BaseModel):
    config_id: str
    status: str
    updated_at: str
    message: Optional[str] = None
    source: Optional[str] = None
    action: Optional[str] = None
    symbol: Optional[str] = None
    event_id: Optional[str] = None
    api_key_id: Optional[int] = None
    trace: Optional[Dict[str, Any]] = None


class TradingViewWebhookInfo(BaseModel):
    url: str
    user_secret_token_masked: str
    sample_payload: Dict[str, Any]
    requires_strategy_id: bool = True
    strategy_id: Optional[str] = None
    symbol: Optional[str] = None


class AIChatRequest(BaseModel):
    text_prompt: str
    session_id: str = Field(..., min_length=1, max_length=36, description="AI Co-Pilot chat session id.")
    backtest_id: Optional[str] = None
    history: Optional[List[Dict[str, str]]] = None
    strategy_json: Optional[Dict[str, Any]] = None
    mode: Optional[str] = (
        "advisor"  # 'advisor' or 'generator' # [{"role": "user", "content": "..."}, {"role": "assistant", "content": "..."}]
    )
    analytics_context: Optional[Dict[str, Any]] = None

    # NEW FIELDS FOR VISION
    image_base64: Optional[str] = Field(
        None,
        description="Chart image in raw base64 format (JPEG/PNG/WebP). Data URL is also accepted for backward compatibility.",
    )
    image_mime_type: Optional[str] = Field(
        None, description="MIME type of the image, e.g. 'image/jpeg'"
    )


class AIChatResponse(BaseModel):
    text_response: str
    session_id: str
    strategy_json: Optional[Dict[str, Any]] = None


class AIChatMessageBase(BaseModel):
    role: Literal["user", "assistant"]
    content: str
    image_base64: Optional[str] = None
    image_mime_type: Optional[str] = None


class AIChatMessageCreate(AIChatMessageBase):
    session_id: str = Field(..., min_length=1, max_length=36, description="AI chat message session id.")


class AIChatMessage(AIChatMessageBase):
    id: str
    user_id: int
    session_id: str
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AIChatInitSessionRequest(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=36, description="AI chat session id to initialize.")
    initial_message: str


# --- END: NEW SCHEMAS FOR AI ASSISTANT ---


class AgentMemoryBase(BaseModel):
    memory_type: str
    content: str
    relevance_score: float = 1.0
    expires_at: Optional[datetime] = None
    tags: Optional[List[str]] = None
    symbol: Optional[str] = None
    strategy_type: Optional[str] = None
    outcome: Optional[str] = None
    confidence: float = 1.0
    validated_count: int = 1
    config_hash: Optional[str] = None


class AgentMemoryCreate(AgentMemoryBase):
    pass


class AgentMemory(AgentMemoryBase):
    id: str
    user_id: int
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


# AI_CONTEXT_START: StrategyConfigBlock
# --- StrategyConfig Schemas ---
# 1. New schema for describing a strategy template (for "Library")
class StrategyTemplate(BaseModel):
    """A curated, verified strategy template shown on the Discovery Hub.

    NOTE: This is the Pydantic response schema for the local strategy-templates
    feature added in 2026-08-15. It lives in the same module as an older,
    unused stub of the same name further down (line ~1827 in earlier versions).
    If you see a duplicate, delete the dead stub — this is the canonical one.
    """
    id: str
    slug: str
    name: str
    description: Optional[str] = None
    archetype: str
    config_data: Dict[str, Any]
    risk_profile: Dict[str, Any]
    tier_required: str = "free"
    sort_order: int = 100
    is_active: bool = True

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


# 2. Update existing StrategyConfig schemas
class StrategyConfigBase(BaseModel):
    name: str
    description: Optional[str] = None
    config_data: Union[StrategyV2ConfigData, Dict[str, Any]]
    symbol_selection_mode: str = "DYNAMIC"
    symbols: Optional[List[str]] = None
    use_ml_confirmation: bool = False
    foundation_weights: Optional[Dict[str, float]] = None
    oracle_regime: Optional[int] = None
    oracle_confidence: Optional[float] = None


class StrategyConfigCreate(StrategyConfigBase):
    pass


class StrategyConfigUpdate(BaseModel):  # Make all fields optional for PUT/PATCH
    name: Optional[str] = None
    description: Optional[str] = None
    config_data: Optional[Union[StrategyV2ConfigData, Dict[str, Any]]] = None
    symbol_selection_mode: Optional[str] = None
    symbols: Optional[List[str]] = None
    use_ml_confirmation: Optional[bool] = None
    foundation_weights: Optional[Dict[str, float]] = None
    oracle_regime: Optional[int] = None
    oracle_confidence: Optional[float] = None


class StrategyConfig(StrategyConfigBase):
    id: str
    user_id: int
    created_at: datetime
    updated_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


# AI_CONTEXT_END


class QuotaStatus(BaseModel):
    name: str
    used: int
    limit: int
    period: Literal["day", "month", "week"]


class BonusInfo(BaseModel):
    """User bonuses information"""

    feature_name: str
    quantity: int
    status: str

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, from_attributes=True
    )


class AccountStatusData(BaseModel):
    plan_name: str = Field(..., alias="planName")
    plan_expires_at: Optional[datetime] = Field(None, alias="planExpiresAt")
    quotas: List[QuotaStatus]
    bonuses: List[BonusInfo] = []
    referral_program: Optional[Dict[str, Any]] = None

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, from_attributes=True
    )


class AppConfigUpdate(BaseModel):
    """Schema for partial application configuration update."""

    risk_management: Optional[RiskManagementSettings] = None
    backtest_risk_management: Optional[BacktestRiskManagementSettings] = None
    notifications: Optional[NotificationSettings] = None
    data_sources: Optional[Dict[str, Any]] = None
    exchange_settings: Optional[ExchangeSettings] = None
    status_message: Optional[str] = None  # For UI feedback

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


# --- Affiliate Program Schemas ---


class Commission(BaseModel):
    id: str
    affiliate_user_id: int
    referred_user_id: int = Field(
        ..., validation_alias="referred_user_id", serialization_alias="referralId"
    )
    source_payment_id: str
    amount: float = Field(
        ..., validation_alias="commission_amount_usd", serialization_alias="amount"
    )
    status: str
    description: Optional[str] = "Subscription Payment"
    created_at: datetime
    becomes_available_at: datetime

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class AffiliateStats(BaseModel):
    referral_count: int
    paying_referral_count: int
    total_earnings: float


class AffiliateWithStats(User):
    stats: AffiliateStats


class PaginatedCommissions(BaseModel):
    total: int
    commissions: List[Commission]


class AffiliateDashboardStats(BaseModel):
    pending_amount: float
    available_amount: float
    total_paid_out: float
    clicks: int  # For now it will be 0, but serves as preparation for the future
    registrations: int
    paying_customers: int

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class AffiliateReferral(BaseModel):
    id: int
    username: str
    registered_at: datetime = Field(
        ..., validation_alias="created_at", serialization_alias="registeredAt"
    )
    is_paying: bool

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class AdminAffiliateReferral(BaseModel):
    id: int
    username: str
    email: str
    registered_at: datetime = Field(
        ..., validation_alias="created_at", serialization_alias="registeredAt"
    )
    plan: str

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class PaginatedAdminAffiliateReferrals(BaseModel):
    total: int
    referrals: List[AdminAffiliateReferral]


class PaginatedAffiliateReferrals(BaseModel):
    total: int
    referrals: List[AffiliateReferral]


class AffiliatePayout(BaseModel):
    id: str
    created_at: datetime
    amount: float
    status: str
    transaction_id: Optional[str] = None

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class PaginatedAffiliatePayouts(BaseModel):
    total: int
    payouts: List[AffiliatePayout]


class PayoutDetailsPayload(BaseModel):
    usdt_trc20_address: str = Field(..., alias="usdtTrc20Address")


# --- Admin Schemas ---


class AdminUserUpdate(BaseModel):
    """Schema for updating user data by administrator."""

    plan: Optional[str] = None
    is_active: Optional[bool] = None
    role: Optional[str] = None
    affiliate_commission_rate: Optional[float] = None

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class AdminBonusCreate(BaseModel):
    """Schema for granting a bonus to a user."""

    feature_name: str
    quantity: int

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class DashboardStats(BaseModel):
    """Schema for the dashboard statistics response."""

    new_users_last_7_days: int
    tasks_run_last_7_days: int
    task_counts_by_type: Dict[str, int]

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class Bonus(BaseModel):
    id: int
    user_id: int
    feature_name: str
    quantity: int
    status: str
    source_user_id: Optional[int] = None

    model_config = ConfigDict(from_attributes=True)


class AdminUserExtendedDetails(BaseModel):
    """Schema for extended user info in admin panel."""

    user: User
    recent_tasks: List["Task"]
    paper_wallets: List[PaperWallet]

    bonuses: List[Bonus]  # Was: List[Any]

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class AvailableBonus(BaseModel):
    """Schema for describing a bonus available for granting."""

    feature_name: str
    description: str
    default_quantity: int

    # ADD THIS BLOCK
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,  # Allows accepting both snake_case and camelCase
    )


class FoundationStat(BaseModel):
    foundation_id: str
    count: int
    avg_win_rate_contribution: float
    total_gross_profit: float
    total_gross_loss: float
    profit_factor: float

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class MarketSentimentStat(BaseModel):
    direction: str
    total_pnl: float

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


# --- Schemas for Foundation Visualizer ---


class VisualizationLevel(BaseModel):
    time: int
    price: float
    type: str
    label: str

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class VisualizationMarker(BaseModel):
    time: int
    type: str  # Added field
    position: str
    color: str
    shape: str
    text: Optional[str] = None

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class VisualizationZone(BaseModel):
    start_time: int
    end_time: int
    type: str
    label: str

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class KlineForChart(BaseModel):
    time: int
    open: float
    high: float
    low: float
    close: float
    volume: float  # Add volume


class VisualizationsData(BaseModel):
    levels: List[VisualizationLevel]
    markers: List[VisualizationMarker]
    zones: List[VisualizationZone]
    subcharts: Dict[str, Any]


class FoundationPreviewResponse(BaseModel):
    klines: List[KlineForChart]
    visualizations: VisualizationsData


class Achievement(BaseModel):
    id: str
    name: str
    description: str
    icon: str
    xp_reward: int
    rarity: str

    model_config = ConfigDict(from_attributes=True)


class UserAchievement(BaseModel):
    id: int
    user_id: int
    achievement_id: str
    unlocked_at: datetime
    achievement: Achievement

    model_config = ConfigDict(from_attributes=True)


class LeaderboardEntry(BaseModel):
    id: str
    rank: int
    score: float
    user: User
    backtest_run_id: str
    shared_backtest_slug: str
    is_config_public: bool = False
    meta_data: Optional[Dict[str, Any]] = None

    model_config = ConfigDict(
        from_attributes=True, alias_generator=to_camel, populate_by_name=True
    )


# Genome Project Schemas


class GeneBase(BaseModel):
    id: str
    name: str
    description: Optional[str] = None
    components: List[str]
    rarity: float
    discovered_at: datetime
    metadata: Optional[Dict[str, Any]] = None

    model_config = ConfigDict(
        from_attributes=True, alias_generator=to_camel, populate_by_name=True
    )


class Gene(GeneBase):
    first_discovered_by: Optional[int] = None


class UserGeneBase(BaseModel):
    gene_id: str
    unlocked_at: datetime
    source_strategy_id: Optional[str] = None
    source_type: Optional[str] = None

    model_config = ConfigDict(
        from_attributes=True, alias_generator=to_camel, populate_by_name=True
    )


class UserGene(UserGeneBase):
    id: int
    user_id: int
    gene: Gene


class UserGenesResponse(BaseModel):
    total: int
    genes: List[UserGene]


class GeneStatsResponse(BaseModel):
    total_genes_discovered: int
    total_genes_in_system: int
    rarity_breakdown: Dict[str, int]  # COMMON, RARE, EPIC, LEGENDARY
    recent_discoveries: List[UserGene]


# Evolution Tree Schemas
class StrategyNode(BaseModel):
    id: str
    name: str
    generation: int
    source_mutation: Optional[str] = None
    created_at: Optional[str] = None
    is_current: bool = False


class StrategyEdge(BaseModel):
    from_: str = Field(alias="from")
    to: str

    model_config = ConfigDict(populate_by_name=True)


class StrategyLineageResponse(BaseModel):
    nodes: List[StrategyNode]
    edges: List[StrategyEdge]
    root_id: str


class RootStrategy(BaseModel):
    id: str
    name: str
    generation: int
    created_at: datetime
    descendants_count: Optional[int] = None

    model_config = ConfigDict(from_attributes=True)


# Strategy Breeding Schemas
class StrategyBreedRequest(BaseModel):
    parent_a_id: str
    parent_b_id: str
    mode: str  # 'entry_a_exit_b', 'entry_b_exit_a', 'filters_a_entry_b', 'filters_b_entry_a', 'balanced_merge', 'best_of_both'
    mutation_rate: Optional[float] = 0.1  # 0.0 to 1.0

    @field_validator("mutation_rate")
    @classmethod
    def validate_mutation_rate(cls, v):
        if v < 0.0 or v > 1.0:
            raise ValueError("mutation_rate must be between 0.0 and 1.0")
        return v


class StrategyBreedResponse(BaseModel):
    hybrid_config: StrategyV2ConfigData
    parent_a_name: str
    parent_b_name: str
    mode: str
    suggested_name: str


# ==============================================================================
# Phantom Trade Tracker Schemas (Post-BE Analysis)
# ==============================================================================


class PhantomTradeBase(BaseModel):
    """Base schema for a phantom trade."""

    real_trade_id: str
    symbol: str
    direction: str
    entry_price: float
    entry_time: datetime
    initial_stop_loss: float
    initial_take_profit: float
    be_trigger_time: datetime
    be_exit_price: float
    real_pnl_pct: float
    real_pnl_usd: Optional[float] = None

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class PhantomTradeResponse(PhantomTradeBase):
    """Full schema of a phantom trade for API response."""

    id: int
    user_id: int
    strategy_config_id: Optional[str] = None
    phantom_status: str  # TRACKING, TP_HIT, SL_HIT, TIMEOUT
    phantom_exit_time: Optional[datetime] = None
    phantom_exit_price: Optional[float] = None
    phantom_pnl_pct: Optional[float] = None
    phantom_pnl_usd: Optional[float] = None
    mfe_after_be: Optional[float] = None  # Maximum Favorable Excursion
    mae_after_be: Optional[float] = None  # Maximum Adverse Excursion
    mfe_price: Optional[float] = None
    mae_price: Optional[float] = None
    candles_to_resolution: Optional[int] = None
    timeout_candles: Optional[int] = None
    created_at: datetime


class BEStatsByOutcome(BaseModel):
    """Statistics for a single outcome (TP_HIT, SL_HIT, TIMEOUT)."""

    count: int
    avg_phantom_pnl_pct: float
    total_phantom_pnl_pct: float
    avg_candles_to_resolution: Optional[float] = None


class BEAnalysisStats(BaseModel):
    """Aggregated statistics for BE-trades."""

    total_be_trades: int
    tp_would_hit: int  # BE "stole" profit
    sl_would_hit: int  # BE "saved" from loss
    timeout: int  # Reached neither TP nor SL

    # Key metrics
    be_saved_pct: float  # % of trades where BE saved from loss
    be_stolen_pct: float  # % of trades where BE stole profit

    # Average values
    avg_mfe_after_be: float  # Average MFE after BE
    avg_mae_after_be: float  # Average MAE after BE
    avg_phantom_pnl_if_tp: float  # Average potential PnL for TP_HIT
    avg_phantom_pnl_if_sl: float  # Average potential PnL for SL_HIT

    # Breakdown by outcomes
    by_outcome: Dict[str, BEStatsByOutcome]

    # Data-driven recommendations
    recommendation: Optional[str] = None

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class BEScatterDataPoint(BaseModel):
    """A single point for a scatter plot."""

    trade_id: str
    symbol: str
    direction: str
    entry_time: datetime
    phantom_status: str
    real_pnl_pct: float
    phantom_pnl_pct: Optional[float] = None
    mfe_after_be: Optional[float] = None
    mae_after_be: Optional[float] = None
    candles_to_resolution: Optional[int] = None

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class BEScatterDataResponse(BaseModel):
    """Data for scatter plots on the BE Analysis page."""

    points: List[BEScatterDataPoint]

    # Aggregates for visualization
    total_points: int
    avg_mfe: float
    avg_mae: float

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class PaginatedPhantomTradesResponse(BaseModel):
    """Paginated response with a list of phantom trades."""

    total: int
    trades: List[PhantomTradeResponse]

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class TelegramBindingLink(BaseModel):
    url: str


class BlockRestrictionsConfig(BaseModel):
    pro_only: List[str]
    kline_only: List[str]

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


# --- Federation Hub Schemas ---
class HubStrategy(BaseModel):
    name: str
    author: str
    tags: List[str]
    description: str
    strategy_json: Dict[str, Any]


class HubStrategyResponse(HubStrategy):
    id: int
    model_config = ConfigDict(from_attributes=True)


class HubNews(BaseModel):
    title: str
    date: str
    text: str
    is_pinned: Optional[bool] = False


class HubNewsResponse(HubNews):
    id: int
    likes_count: int = 0
    comments_count: int = 0
    is_pinned: bool = False
    model_config = ConfigDict(from_attributes=True)


class HubNewsCommentCreate(BaseModel):
    author_name: str = Field(..., max_length=50)
    text: str = Field(..., max_length=1000)


class HubNewsCommentResponse(BaseModel):
    id: int
    news_id: int
    author_name: str
    text: str
    created_at: datetime
    is_admin: bool = False
    model_config = ConfigDict(from_attributes=True)


class HubFeedbackCreate(BaseModel):
    category: str = Field(..., max_length=50)
    text: str
    contact_email: Optional[str] = Field(None, max_length=255)


class HubTopicCreate(BaseModel):
    topic_type: Literal["strategy", "discussion"]
    title: str = Field(..., max_length=255)
    description: str
    author_name: str = Field(..., max_length=50)
    symbol: Optional[str] = Field(None, max_length=50)
    period_start: Optional[str] = Field(None, max_length=50)
    period_end: Optional[str] = Field(None, max_length=50)
    kpis: Optional[Dict[str, Any]] = None
    equity_curve: Optional[List[Any]] = None
    strategy_json: Optional[Dict[str, Any]] = None
    tags: Optional[List[str]] = None


class HubTopicResponse(BaseModel):
    id: str
    topic_type: Literal["strategy", "discussion"]
    title: str
    description: str
    author_name: str
    symbol: Optional[str] = None
    period_start: Optional[str] = None
    period_end: Optional[str] = None
    kpis: Optional[Dict[str, Any]] = None
    equity_curve: Optional[List[Any]] = None
    strategy_json: Optional[Dict[str, Any]] = None
    likes_count: int
    comments_count: int = 0
    is_verified: bool = False
    tags: Optional[List[str]] = None
    created_at: datetime
    is_admin: bool = False

    @computed_field
    @property
    def name(self) -> str:
        return self.title

    @computed_field
    @property
    def author(self) -> str:
        return self.author_name

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class HubTopicCreateResponse(HubTopicResponse):
    delete_token: Optional[str] = None


class HubCommentCreate(BaseModel):
    author_name: str = Field(..., max_length=50)
    text: str


class HubCommentResponse(BaseModel):
    id: int
    topic_id: str
    author_name: str
    text: str
    created_at: datetime
    is_admin: bool = False

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class HubNodeRegister(BaseModel):
    node_uuid: str = Field(..., max_length=36)
    name: str = Field(..., max_length=100)
    node_secret: str = Field(..., max_length=255)
    version: Optional[str] = Field(None, max_length=50)


class HubNodePing(BaseModel):
    latency_ms: float
    version: Optional[str] = Field(None, max_length=50)


class HubNodeResponse(BaseModel):
    name: str
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    city: Optional[str] = None
    country: Optional[str] = None
    latency_ms: Optional[float] = None
    version: Optional[str] = None
    is_master: bool = False


class ClientConfigurationModel(BaseModel):
    risk_management: RiskManagementSettings
    exchange_settings: ExchangeSettings
    notifications: Optional[NotificationSettings] = None
    data_sources: Optional[Dict[str, Any]] = None


class TaskStatusEnum(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class TaskResponse(BaseModel):
    task_id: str = Field(
        ..., json_schema_extra={"example": "d290f1ee-6c54-4b01-90e6-d701748f0851"}
    )
    status: TaskStatusEnum = Field(..., json_schema_extra={"example": "pending"})
    message: str = Field(
        ..., json_schema_extra={"example": "Task has been queued for execution."}
    )


class ComponentStatus(BaseModel):
    name: str = Field(..., json_schema_extra={"example": "database_connection"})
    status: str = Field(..., json_schema_extra={"example": "ok"})
    # Human-readable reason for this status. A bare "error" is not actionable:
    # it converts "something is wrong" into "something is wrong, good luck".
    detail: Optional[str] = Field(
        default=None,
        json_schema_extra={"example": "7 live, 2 stale, 1 silent of 10 kline streams"},
    )


class SystemStatus(BaseModel):
    status: str = Field(..., json_schema_extra={"example": "ok"})
    version: str = Field(..., json_schema_extra={"example": "1.0.0"})
    # The exact commit this deployment was built from, recorded by the deploy
    # script. It makes the AGPL-3.0 section 13 Corresponding Source of the
    # RUNNING version locatable from a public URL, with no human in the loop.
    commit: Optional[str] = Field(
        default=None,
        json_schema_extra={"example": "a660767664d8950f4123d9ee53d2ddbbaafcbbc5"},
    )
    timestamp_utc: datetime = Field(
        ..., json_schema_extra={"example": "2024-06-14T12:00:00Z"}
    )
    components: List[ComponentStatus]


class SystemMetrics(BaseModel):
    """Platform metrics, as measured -- or explicitly not measured.

    Every field is Optional and is None when the platform could not measure
    it. None means "not collected": it never means zero, and it is never
    replaced by a placeholder, a default or an estimate. A console that
    reports a reading it never took is stating something false about the
    production system.

    `metric_status` names the state of each metric, keyed by field name:
    "measured" when the value is a real measurement, "not_collected" when
    the platform does not collect that metric at all. A null with no
    status is indistinguishable from a broken client.
    """

    average_response_time_ms: Optional[float] = Field(
        None,
        description=(
            "Mean time the API took to answer the requests it handled in the "
            "last 24 hours. Null when the platform does not collect it."
        ),
    )
    uptime_30_days_percent: Optional[float] = Field(
        None,
        description=(
            "Share of the last 30 days in which the API was demonstrably up. "
            "Null when the platform does not collect it."
        ),
    )
    total_requests_24h: Optional[int] = Field(
        None,
        description=(
            "Requests the API handled in the last 24 hours. Null when the "
            "platform does not collect it."
        ),
    )
    error_rate_24h: Optional[float] = Field(
        None,
        description=(
            "Percentage of those responses that failed. Null when the "
            "platform does not collect it."
        ),
    )
    metric_status: Dict[str, str] = Field(
        description=(
            "State of each metric, keyed by field name: 'measured' when the "
            "value is a real measurement, 'not_collected' when the platform "
            "does not collect that metric. Required, not defaulted: a "
            "response that omits it cannot say which metrics were never "
            "collected, and an empty map would leave a null metric "
            "ambiguous."
        ),
    )

    @model_validator(mode="after")
    def metric_status_must_agree_with_the_values(self):
        """A metric may not be described as measured when it was not.

        The console decides what to show from the VALUE: a null renders as
        "Not measured", a number renders as a reading. The status map is the
        API's own account of the same metric, and the two must not tell the
        operator different stories. A map that says "measured" beside a null
        value would claim a measurement that never happened, and a number
        beside "not_collected" would publish a reading the platform says it
        never took.

        The endpoint builds the values and the map together, so this never
        fires in normal operation. It is here so that a future endpoint which
        forgets one of the two fails loudly, at the schema boundary, instead
        of shipping a response that quietly mislabels a metric.
        """
        values = {
            "average_response_time_ms": self.average_response_time_ms,
            "uptime_30_days_percent": self.uptime_30_days_percent,
            "total_requests_24h": self.total_requests_24h,
            "error_rate_24h": self.error_rate_24h,
        }
        missing = [key for key in values if key not in self.metric_status]
        if missing:
            raise ValueError(
                f"metric_status does not describe {missing}: a null with no "
                f"status is indistinguishable from a broken client"
            )
        unknown = [key for key in self.metric_status if key not in values]
        if unknown:
            raise ValueError(
                f"metric_status names {unknown}, which is not one of the "
                f"metrics this response carries: a status may only describe "
                f"a metric that is actually there"
            )
        for key, value in values.items():
            status = self.metric_status[key]
            if status not in ("measured", "not_collected"):
                raise ValueError(
                    f"{key} has an unknown metric_status {status!r}: expected "
                    f"'measured' or 'not_collected'"
                )
            if value is None:
                if status == "measured":
                    raise ValueError(
                        f"{key} is null but its metric_status says it was measured"
                    )
            elif status != "measured":
                raise ValueError(
                    f"{key} has a value but its metric_status is {status!r}: "
                    f"a value may only be published as 'measured'"
                )
        return self


# FIX 2026-09-20: candle-flow health endpoint schemas.
# Each entry describes a single (exchange, market_type, symbol, timeframe)
# stream the user is subscribed to, plus the last time we observed a candle
# for it. `status` is a derived field used by the dashboard's status dot:
#   "live"   → heartbeat < 1.5x timeframe
#   "stale"  → heartbeat < 5x timeframe but > 1.5x timeframe
#   "silent" → no heartbeat, or older than 5x timeframe
#   "unknown"→ no running strategy references this stream
class CandleHealthEntry(BaseModel):
    strategy_id: Optional[str] = Field(
        None, description="Strategy that owns this subscription, if known."
    )
    strategy_name: Optional[str] = Field(
        None, description="Display name of the owning strategy."
    )
    exchange: str = Field(..., json_schema_extra={"example": "okx"})
    market_type: str = Field(
        ..., json_schema_extra={"example": "futures_usdtm"}
    )
    symbol: str = Field(..., json_schema_extra={"example": "BTCUSDT"})
    timeframe: str = Field(..., json_schema_extra={"example": "15m"})
    last_candle_ts_ms: Optional[int] = Field(
        None,
        description=(
            "Epoch milliseconds of the most recent candle for this stream. "
            "Null if no heartbeat has been observed yet."
        ),
    )
    seconds_since_last_candle: Optional[float] = Field(
        None,
        description="Computed on the server as now_ms - last_candle_ts_ms / 1000.",
    )
    status: str = Field(
        ...,
        json_schema_extra={"example": "live", "enum": ["live", "stale", "silent", "unknown"]},
    )

    model_config = ConfigDict(populate_by_name=True)


class CandleHealthResponse(BaseModel):
    streams: List[CandleHealthEntry]
    evaluated_at_ms: int


class SymbolPayload(BaseModel):
    symbol: str


class RefreshTokenRequest(BaseModel):
    refresh_token: str


class AddToBlacklistPayload(BaseModel):
    """Payload for adding a coin to the blacklist."""

    symbol: str
    duration: Optional[Literal["end_of_day", "permanent", "custom"]] = "permanent"
    custom_until: Optional[datetime] = None  # Used only if duration == "custom"
    reason: Optional[str] = None

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class UpdateAutoBlacklistRulesPayload(BaseModel):
    """Payload for updating automatic block rules."""

    autoRules: List[AutoBlacklistRule] = Field(default_factory=list)
