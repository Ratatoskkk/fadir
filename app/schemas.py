"""Pydantic request/response models (SPEC §7).

Money crosses the wire as a JSON **string**, not a float. A float would reintroduce at
the serialisation boundary exactly the imprecision the engine works to avoid, and the
frontend formats from strings anyway.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer, field_validator, model_validator

#: Serialise Decimal as a plain string to preserve exactness across the wire.
Money = Annotated[Decimal, PlainSerializer(lambda v: str(v), return_type=str)]
OptMoney = Annotated[Decimal | None, PlainSerializer(lambda v: None if v is None else str(v), return_type=str | None)]


#: Characters a Yahoo symbol may use (1 to 32 long).
YF_SYMBOL_PATTERN = r"^[A-Za-z0-9^][A-Za-z0-9.=^-]{0,31}$"


class AttributionOut(BaseModel):
    local_return: OptMoney = None
    fx_return: OptMoney = None
    total_return: OptMoney = None
    price_effect_try: Money
    fx_effect_try: Money
    weighted_avg_cost_fx_rate: OptMoney = None
    current_fx_rate: Money


class DailyOut(BaseModel):
    """The move since the previous session, split into price and FX like everything else.

    `available` is false when there is no earlier session on file. The UI must render
    nothing in that case — a zero would assert the position did not move, which is a
    different and unsupported claim.
    """

    available: bool
    reference_date: date | None = None
    pnl_try: Money
    price_effect_try: Money
    fx_effect_try: Money
    pnl_native: Money
    return_ratio: OptMoney = None


class RealizedOut(BaseModel):
    quantity: Money
    pnl_native: Money
    pnl_try: Money
    price_effect_try: Money
    fx_effect_try: Money


class PositionOut(BaseModel):
    ticker: str
    name: str
    exchange: str
    currency: str
    quantity: Money

    average_purchase_price_native: OptMoney = None
    cost_native: Money
    cost_try: Money
    market_value_native: Money
    market_value_try: Money
    pnl_native: Money
    pnl_try: Money

    attribution: AttributionOut
    realized: RealizedOut
    daily: DailyOut

    price_native: Money
    price_date: date
    fx_rate_to_try: Money
    fx_rate_date: date
    fx_provider: str
    #: True when the FX rate came from an explicit USD triangulation (docs/FINDINGS.md F-2).
    fx_triangulated: bool = False
    fx_carried_forward: bool = False

    lot_count: int
    ok: bool
    session: Literal["open", "closed"]
    stale: bool
    error: str | None = None


class TotalsOut(BaseModel):
    cost_try: Money
    market_value_try: Money
    pnl_try: Money
    price_effect_try: Money
    fx_effect_try: Money
    total_return: OptMoney = None
    realized_pnl_try: Money
    realized_price_effect_try: Money
    realized_fx_effect_try: Money
    daily: DailyOut


class UserSessionOut(BaseModel):
    public_id: str
    created_at: datetime
    last_access_at: datetime


class UserSessionsOut(BaseModel):
    sessions: list[UserSessionOut]


class UserSessionRevokeOut(BaseModel):
    revoked: bool


class UserSessionRevokeAllOut(BaseModel):
    revoked_count: int


class LiquidationOut(BaseModel):
    gross_proceeds_try: Money
    haircut_pct: Money
    haircut_try: Money
    net_proceeds_try: Money
    total_invested_try: Money
    net_pnl_try: Money
    net_return: OptMoney = None
    excludes_tax: bool = True
    note: str = (
        "Estimate. Assumes every position is sold at the current market price and fully "
        "converted to TRY today. Excludes tax; FX spread and commission only to the "
        "extent of the configured haircut."
    )


class TaxOut(BaseModel):
    """Approximate Turkish capital gains tax. An estimate, not tax advice."""

    applicable: bool
    gross_gain_try: Money
    taxable_gain_try: Money
    tax_try: Money
    net_after_tax_try: Money
    effective_rate: Money
    marginal_rate: Money
    indexing_applied: bool
    indexing_rate: Money
    #: How the taxable base splits. The FX gain is *inside* the base — Turkish law
    #: measures the gain in lira at acquisition- and disposal-date rates — so these
    #: exist to make that visible, not to add a separate charge.
    price_portion_try: Money
    fx_portion_try: Money
    tax_on_price_try: Money
    tax_on_fx_try: Money
    assumptions: list[str] = Field(default_factory=list)
    disclaimer: str
    tax_year: int | None = None
    jurisdiction: str | None = None
    #: The tax in lira, where the Turkish estimate is worked out, when the amounts above
    #: are in another Base Currency; None for a TRY Portfolio.
    tax_in_lira: Money | None = None
    source_url: str | None = None
    source_version: str | None = None


class TaxJurisdictionOut(BaseModel):
    code: str
    currency: str
    years: list[int]


class JurisdictionTaxOut(BaseModel):
    """A Tax Estimate in the jurisdiction's currency. An estimate, not tax advice."""

    jurisdiction: str
    tax_year: int
    currency: str
    period_start: date
    period_end: date
    gross_gain: Money
    taxable_gain: Money
    tax: Money
    net_after_tax: Money
    effective_rate: Money
    marginal_rate: Money
    #: Keys the interface translates, e.g. "gb.exempt".
    assumptions: list[str]
    source_url: str
    source_version: str


class TaxProfileIn(BaseModel):
    tax_year: int = Field(ge=2000)
    source_url: str = Field(max_length=512)
    source_version: str = Field(max_length=128)
    assumptions: list[Annotated[str, Field(max_length=500)]] = Field(default_factory=list, max_length=20)
    disclaimer: str = Field(max_length=4000)


class TaxProfileOut(BaseModel):
    id: int
    jurisdiction: str
    tax_year: int
    currency: str
    source_url: str
    source_version: str
    assumptions: list[str]
    disclaimer: str


class PortfolioOut(BaseModel):
    as_of: datetime
    #: Every `*_try` amount in this view is in this currency (the names predate ADR
    #: 0006); the tax estimate is worked out in TRY and shown in it at today's rate.
    base_currency: str = "USD"
    positions: list[PositionOut]
    totals: TotalsOut
    liquidation: LiquidationOut
    tax: TaxOut
    warnings: list[str] = Field(default_factory=list)
    #: Set only when every exchange is shut. The frontend sleeps until this moment
    #: rather than polling for prices that cannot change.
    next_market_open: datetime | None = None


class PortfolioOptionOut(BaseModel):
    id: int
    name: str
    base_currency: str
    code: str


class AccessOut(BaseModel):
    """What this browser can open, so the interface knows whether to ask for a code."""

    mode: Literal["user", "guest", "code", "none"]
    code_lengths: list[int]


#: The Base Currencies a Portfolio can choose; keep in step with registry.PORTFOLIO_CURRENCIES.
PortfolioCurrency = Literal["USD", "EUR", "GBP", "TRY"]


class PortfolioCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=128)
    base_currency: PortfolioCurrency = "USD"


class PortfolioUpdateIn(BaseModel):
    """A Base Currency change revalues every view; no transaction is rewritten (ADR 0006)."""

    model_config = ConfigDict(extra="forbid")
    base_currency: PortfolioCurrency


class PortfolioCodeIn(BaseModel):
    code: str = Field(min_length=4, max_length=12)


class PortfolioCodeOut(BaseModel):
    code: str


class PortfolioExportTransactionOut(BaseModel):
    id: int
    portfolio_id: int
    instrument_id: int
    ticker: str
    exchange: str
    yf_symbol: str
    currency: str
    instrument_name: str
    instrument_active: bool
    trade_date: str
    side: Literal["BUY", "SELL"]
    quantity: str
    price_native: str
    fees_native: str
    fee_currency: str | None
    fee_fx_rate_to_try: str
    fee_fx_rate_date: str
    fee_fx_provider: str | None
    fx_rate_to_try: str
    fx_rate_date: str
    fx_provider: str
    note: str | None
    created_at: str
    updated_at: str


class PortfolioExportSnapshotOut(BaseModel):
    snapshot_date: str
    payload_json: str
    created_at: str


class PortfolioExportOut(BaseModel):
    portfolio: dict[str, int | str]
    transactions: list[PortfolioExportTransactionOut]
    snapshots: list[PortfolioExportSnapshotOut]


class HistoryPointOut(BaseModel):
    date: date
    value_try: Money
    value_constant_fx_try: Money
    cost_basis_try: Money
    value_after_tax_try: Money
    pnl_try: Money
    pnl_after_tax_try: Money
    tax_try: Money
    price_effect_try: Money
    fx_effect_try: Money
    price_carried_forward: bool = False
    fx_carried_forward: bool = False
    missing: list[str] = Field(default_factory=list)


class HistoryOut(BaseModel):
    start: date
    end: date
    freq: str
    points: list[HistoryPointOut]
    #: Tickers the series was restricted to; empty means the whole portfolio.
    tickers: list[str] = Field(default_factory=list)


class IntradayPointOut(BaseModel):
    at: datetime
    value_try: Money
    value_constant_fx_try: Money
    cost_basis_try: Money
    value_after_tax_try: Money
    pnl_try: Money
    pnl_after_tax_try: Money
    tax_try: Money
    price_effect_try: Money
    fx_effect_try: Money
    carried_forward: bool = False
    missing: list[str] = Field(default_factory=list)


class IntradayOut(BaseModel):
    interval: str
    session_date: date | None = None
    points: list[IntradayPointOut]
    warnings: list[str] = Field(default_factory=list)
    #: Tickers the series was restricted to; empty means the whole portfolio.
    tickers: list[str] = Field(default_factory=list)
    #: Sessions back from the most recent one: 0 is today (or the last day that traded).
    offset: int = 0
    #: How many sessions Yahoo's retained window actually holds, so the UI knows when
    #: it has reached the end and can stop offering to page further back.
    sessions_available: int = 0


class MarketBarOut(BaseModel):
    at: datetime
    #: The exchange's local trading day the bar belongs to (a weekly bar: its first day).
    day: date
    open: float
    high: float
    low: float
    close: float
    volume: float = 0
    #: "pre" or "post" for a pre-market or after-hours bar; absent for a regular one.
    extended: Literal["pre", "post"] | None = None


class MarketChartOut(BaseModel):
    symbol: str
    name: str | None
    currency: str | None
    exchange: str
    range: str
    interval: str
    market_open: bool
    #: "pre" or "post" while the listing trades outside its regular session.
    extended_session: Literal["pre", "post"] | None = None
    #: Latest regular-session quote; the last bar's close when Yahoo gives none.
    price: float
    #: Bars before this index are indicator lead-in, not part of the shown window.
    warmup: int
    #: Shown bars as [start, end) index pairs; one pair unless weeks were selected.
    segments: list[tuple[int, int]]
    #: 1D only: the shown day as [open, close], when Yahoo reports one; from the pre-market
    #: open to the after-hours close where the listing trades outside its regular session.
    session: tuple[datetime, datetime] | None = None
    #: 1D only: the previous session's official close, closing auction included.
    previous_close: float | None = None
    #: The local date of that session.
    previous_close_date: date | None = None
    bars: list[MarketBarOut]


class MarketDailyOut(BaseModel):
    """Daily closes by the exchange's local date, oldest first, for day-based averages."""

    symbol: str
    days: list[date]
    closes: list[float]


class MarketProfileOut(BaseModel):
    """What the company behind a symbol does, from Yahoo. Display-only."""

    symbol: str
    name: str | None = None
    #: Yahoo's word for the instrument: Equity, ETF, Index, Futures, Cryptocurrency, ...
    kind: str | None = None
    sector: str | None = None
    industry: str | None = None
    #: Funds have a category and a fund family instead of a sector and an industry.
    category: str | None = None
    fund_family: str | None = None
    #: Yahoo's business summary, in English.
    summary: str | None = None
    website: str | None = None
    city: str | None = None
    country: str | None = None
    employees: int | None = None
    market_cap: float | None = None
    #: The market cap's currency.
    currency: str | None = None


class TransactionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    instrument_id: int
    ticker: str
    currency: str
    trade_date: date
    side: Literal["BUY", "SELL"]
    quantity: Money
    price_native: Money
    fees_native: Money
    fee_currency: str | None = None
    fee_fx_rate_to_try: OptMoney = None
    fee_fx_rate_date: date | None = None
    fee_fx_provider: str | None = None
    total_native: Money
    fx_rate_to_try: Money
    fx_rate_date: date
    fx_provider: str
    fx_carried_forward: bool
    #: Derived at read time, never stored (SPEC §0).
    total_try: Money
    note: str | None = None


#: Column precision from app/models.py: QTY and MONEY are (24, 8), PRICE (28, 12), RATE (24, 10).
Qty = Annotated[Decimal, Field(max_digits=24, decimal_places=8)]
PriceIn = Annotated[Decimal, Field(max_digits=28, decimal_places=12)]
RateIn = Annotated[Decimal, Field(max_digits=24, decimal_places=10)]
EARLIEST_TRADE_DATE = date(1970, 1, 1)


def _check_trade_date(value: date | None) -> date | None:
    if value is not None and not (
        EARLIEST_TRADE_DATE <= value <= date.today() + timedelta(days=1)
    ):
        raise ValueError("trade_date is out of range")
    return value


class TransactionCreate(BaseModel):
    #: A known instrument's ticker, or a Yahoo symbol from search, which is added on
    #: first use. Exactly one is required.
    ticker: str | None = None
    yf_symbol: str | None = Field(default=None, pattern=YF_SYMBOL_PATTERN)
    trade_date: date
    side: Literal["BUY", "SELL"] = "BUY"
    quantity: Qty = Field(gt=0)
    price_native: PriceIn = Field(ge=0)
    fees_native: Qty = Field(default=Decimal("0"), ge=0)
    fee_currency: str | None = Field(default=None, min_length=3, max_length=3, pattern="^[A-Za-z]{3}$")
    fee_fx_rate_override: RateIn | None = Field(default=None, gt=0)
    #: When the broker's executed rate is known and differs from the published reference
    #: rate. Setting this forces `fx_provider = 'manual'` so the UI can flag it (SPEC §7).
    fx_rate_override: RateIn | None = Field(default=None, gt=0)
    note: str | None = Field(default=None, max_length=500)

    _trade_date_in_range = field_validator("trade_date")(_check_trade_date)

    @model_validator(mode="after")
    def _one_instrument(self) -> "TransactionCreate":
        if (self.ticker is None) == (self.yf_symbol is None):
            raise ValueError("give exactly one of ticker or yf_symbol")
        return self


class TransactionPatch(BaseModel):
    trade_date: date | None = None
    side: Literal["BUY", "SELL"] | None = None
    quantity: Qty | None = Field(default=None, gt=0)
    price_native: PriceIn | None = Field(default=None, ge=0)
    fees_native: Qty | None = Field(default=None, ge=0)
    fee_currency: str | None = Field(default=None, min_length=3, max_length=3, pattern="^[A-Za-z]{3}$")
    fee_fx_rate_override: RateIn | None = Field(default=None, gt=0)
    fx_rate_override: RateIn | None = Field(default=None, gt=0)
    #: Re-fetch the published rate, discarding a previous manual override.
    refetch_fx: bool = False
    note: str | None = Field(default=None, max_length=500)

    _trade_date_in_range = field_validator("trade_date")(_check_trade_date)


class InstrumentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    ticker: str
    exchange: str
    yf_symbol: str
    currency: str
    name: str
    active: bool


class InstrumentCreate(BaseModel):
    yf_symbol: str = Field(pattern=YF_SYMBOL_PATTERN)


class InstrumentSearchOut(BaseModel):
    yf_symbol: str
    ticker: str
    name: str
    exchange: str
    #: Known only once the instrument has been added.
    currency: str | None
    known: bool
    #: Yahoo's quote type for a symbol found on Yahoo; None for a held instrument.
    kind: str | None = None


class HoldingOut(BaseModel):
    ticker: str
    yf_symbol: str
    name: str
    currency: str
    quantity: Money


class ProviderHealth(BaseModel):
    name: str
    ok: bool
    detail: dict[str, Any] = Field(default_factory=dict)


class HealthOut(BaseModel):
    status: Literal["ok", "degraded"]
    now: datetime
    providers: list[ProviderHealth]
    instruments: list[dict[str, Any]]
    cache: dict[str, Any]
    settings: dict[str, Any]


class RefreshOut(BaseModel):
    ok: bool
    price_rows_written: int
    splits_found: int
    splits_applied: int
    errors: list[str] = Field(default_factory=list)
    per_instrument: dict[str, Any] = Field(default_factory=dict)


class GuestBootstrapGuestOut(BaseModel):
    active: bool
    last_access_at: datetime
    expires_at: datetime
    notice_due: bool = False


class GuestBootstrapOut(BaseModel):
    mode: Literal["guest"] = "guest"
    created: bool
    guest: GuestBootstrapGuestOut
    user: None = None
    portfolios: list[Any] = Field(default_factory=list)
    migration_required: bool = False


class GoogleLoginStartOut(BaseModel):
    client_id: str
    nonce: str
    expires_at: datetime


class GoogleLoginVerifyIn(BaseModel):
    credential: str
    nonce: str


class GoogleLoginVerifyOut(BaseModel):
    expires_at: datetime
    #: False only when there is nothing to decide: an existing User and no Guest data,
    #: where signing in is a Portfolio Transfer of an empty Guest Workspace.
    choice_needed: bool = True
    #: The verified Google identity already belongs to a User (Claim is then refused;
    #: Transfer and Merge need one).
    account_exists: bool = False
    #: Portfolios in this browser's Guest Workspace.
    guest_portfolios: int = 0
    #: Guest Portfolio names already used in the User's Workspace; a Transfer must rename.
    name_conflicts: list[str] = Field(default_factory=list)


class GoogleLoginTransitionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["claim", "transfer", "merge"]
    rename: str | None = Field(default=None, max_length=128)


class GoogleLoginTransitionOut(BaseModel):
    action: Literal["claim", "transfer", "merge"]


class PortfolioMergeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_portfolio_id: int = Field(gt=0)
    target_portfolio_id: int = Field(gt=0)


class PortfolioMergeDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_transaction_id: int = Field(gt=0)
    action: Literal["keep", "skip"]


class PortfolioMergeConfirmIn(PortfolioMergeRequest):
    revision_token: str = Field(min_length=32, max_length=128)
    decisions: list[PortfolioMergeDecision]


class PortfolioMergeTransactionOut(BaseModel):
    id: int
    instrument_id: int
    currency: str
    trade_date: date
    side: Literal["BUY", "SELL"]
    quantity: Money
    price_native: Money
    fees_native: Money
    fx_rate_to_try: Money
    fx_rate_date: date
    fx_provider: str
    note: str | None = None
    created_at: datetime
    updated_at: datetime


class PortfolioMergeDifference(BaseModel):
    field: Literal["fees_native", "fx_rate_to_try", "fx_rate_date", "fx_provider"]
    source: str | None
    target: str | None


class PortfolioMergeCandidateOut(BaseModel):
    source: PortfolioMergeTransactionOut
    target: PortfolioMergeTransactionOut
    source_count: int
    target_count: int
    differences: list[PortfolioMergeDifference]


class PortfolioMergePreviewOut(BaseModel):
    source_portfolio_id: int
    target_portfolio_id: int
    source_base_currency: str
    target_base_currency: str
    candidates: list[PortfolioMergeCandidateOut]
    movable_source_rows: list[PortfolioMergeTransactionOut]
    revision_token: str


class PortfolioMergeConfirmOut(BaseModel):
    moved_count: int
    skipped_count: int


class PortfolioMergeOptionOut(BaseModel):
    id: int
    name: str
    base_currency: str


class PortfolioMergeOptionsOut(BaseModel):
    source: list[PortfolioMergeOptionOut]
    target: list[PortfolioMergeOptionOut]
