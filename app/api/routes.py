"""API routes (SPEC §7)."""

from __future__ import annotations

import dataclasses
import ipaddress
import logging
from datetime import date, timedelta, timezone
from decimal import Decimal
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.calc.attribution import DailyChange, PositionMetrics
from app.config import Settings, get_settings
from app.api.csrf import (
    CSRF_COOKIE_NAME,
    CsrfError,
    CookiePolicy,
    issue_csrf_token,
    set_csrf_cookie,
    validate_request_csrf,
)
from app.api.request_authority import (
    GUEST_COOKIE_MAX_AGE,
    GUEST_COOKIE_NAME,
    PASS_COOKIE_NAME,
    RequestAuthority,
    RequestAuthorityConfigurationError,
    RequestAuthorityError,
    RequestAuthorityUnavailable,
    USER_COOKIE_NAME,
    _user_cookie,
    delete_guest_cookie,
    delete_pass_cookie,
    delete_user_cookie,
    get_request_authority,
    recover_invalid_user_cookie,
    resolve_request_authority,
    set_pass_cookie,
    set_user_cookie,
    set_guest_cookie,
)
from app.api.request_transaction import RequestTransactionRoute, request_session
from app.db import get_session
from app.models import FxCache, GuestAccess, Instrument, LoginIdentity, Portfolio, Side, Transaction, Workspace, utcnow
from app.providers import company_profile, market_chart, market_hours, yf_client
from app.providers.base import ProviderError, RateUnavailable
from app.providers.fx_service import MANUAL_PROVIDER, FxService
from app.providers.price_service import PriceService
from app.registry import DEFAULT_PORTFOLIO_CURRENCY
from app.schemas import (
    JurisdictionTaxOut,
    TaxJurisdictionOut,
    AccessOut,
    PortfolioCodeIn,
    PortfolioCodeOut,
    PortfolioCreateIn,
    PortfolioCurrency,
    PortfolioUpdateIn,
    AttributionOut,
    DailyOut,
    GuestBootstrapOut,
    HealthOut,
    HistoryOut,
    HistoryPointOut,
    HoldingOut,
    InstrumentCreate,
    InstrumentOut,
    InstrumentSearchOut,
    IntradayOut,
    IntradayPointOut,
    LiquidationOut,
    MarketBarOut,
    MarketChartOut,
    MarketDailyOut,
    MarketProfileOut,
    PortfolioOut,
    PortfolioOptionOut,
    PositionOut,
    ProviderHealth,
    RealizedOut,
    RefreshOut,
    TaxOut,
    TotalsOut,
    TransactionCreate,
    TransactionOut,
    TransactionPatch,
    TaxProfileIn,
    TaxProfileOut,
    GoogleLoginStartOut,
    GoogleLoginVerifyIn,
    GoogleLoginVerifyOut,
    GoogleLoginTransitionIn,
    GoogleLoginTransitionOut,
    PortfolioMergeRequest,
    PortfolioMergeConfirmIn,
    PortfolioMergePreviewOut,
    PortfolioMergeConfirmOut,
    PortfolioMergeOptionsOut,
    UserSessionOut,
    UserSessionRevokeAllOut,
    UserSessionRevokeOut,
    UserSessionsOut,
)
from app.services.portfolio import PortfolioService
from app.services.portfolio_scope import PortfolioScope, PortfolioScopeNotFound
from app.services.tax_profile import TaxProfileData, TaxProfileService
from app.calc.tax_sources import TURKEY_TAX_YEARS, turkey_tax_year, with_official_brackets
from app.calc.jurisdictions import JURISDICTIONS
import json
from app.services import guest_access
from app.services import portfolio_codes
from app.services import holdings as holdings_service
from app.services import instruments as instruments_service
from app.services import login_transactions
from app.services import google_login_transition as google_login_transition_service
from app.services import portfolio_merge as portfolio_merge_service
from app.services import user_sessions
from app.services.portfolio_merge import PortfolioMergeError
from app.services.privacy import PrivacyError, PrivacyNotFound, PrivacyService
from app.services.google_identity import GoogleIdentityError, verify_google_identity_from_settings

log = logging.getLogger(__name__)
privacy_service = PrivacyService()
router = APIRouter(prefix="/api")
private_router = APIRouter(prefix="/api", route_class=RequestTransactionRoute)
HISTORY_EARLIEST = date(1970, 1, 1)
MAX_TRANSACTIONS_PER_PORTFOLIO = 10000
GOOGLE_STATE_COOKIE_NAME = "__Host-fadir-google-state"
GOOGLE_STATE_COOKIE_POLICY = CookiePolicy(max_age=600)

SessionDep = Annotated[Session, Depends(get_session)]
RequestSessionDep = Annotated[Session, Depends(request_session)]
AuthorityDep = Annotated[RequestAuthority, Depends(get_request_authority)]


def _write_guard(request: Request, authority: AuthorityDep) -> None:
    validate_request_csrf(request)


def _csrf_guard(request: Request) -> None:
    validate_request_csrf(request)


def _tax_user(authority: RequestAuthority) -> int:
    if authority.user_id is None:
        raise HTTPException(403, "Tax Profile requires a signed-in User")
    return authority.user_id


def _tax_profile_out(profile) -> TaxProfileOut:
    return TaxProfileOut(id=profile.id, jurisdiction=profile.jurisdiction, tax_year=profile.tax_year, currency=profile.currency, source_url=profile.source_url, source_version=profile.source_version, assumptions=json.loads(profile.assumptions_json), disclaimer=profile.disclaimer)


@private_router.get("/tax/profile", response_model=TaxProfileOut)
def get_tax_profile(session: RequestSessionDep, authority: AuthorityDep, year: int = Query(..., ge=2000)) -> TaxProfileOut:
    user_id = _tax_user(authority)
    profile = TaxProfileService(session).ensure_turkey(user_id, year)
    if profile is None:
        raise HTTPException(404, "Tax Profile not found")
    return _tax_profile_out(profile)


@private_router.put("/tax/profile", response_model=TaxProfileOut, dependencies=[Depends(_write_guard)])
def put_tax_profile(payload: TaxProfileIn, session: RequestSessionDep, authority: AuthorityDep) -> TaxProfileOut:
    user_id = _tax_user(authority)
    if turkey_tax_year(payload.tax_year) is None:
        raise HTTPException(422, "no official tariff for that tax year")
    try:
        profile = TaxProfileService(session).save(user_id, TaxProfileData("TR", payload.tax_year, "TRY", payload.source_url, payload.source_version, payload.assumptions, payload.disclaimer))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return _tax_profile_out(profile)


@private_router.get("/tax/estimate", response_model=TaxOut)
def get_tax_estimate(session: RequestSessionDep, authority: AuthorityDep, year: int = Query(..., ge=2000)) -> TaxOut:
    user_id = _tax_user(authority)
    service = TaxProfileService(session)
    profile = service.ensure_turkey(user_id, year)
    source = turkey_tax_year(year)
    if profile is None or source is None:
        raise HTTPException(404, "Tax Profile not found")
    config = with_official_brackets(get_settings().tax, year)
    estimate = service.estimate_for_user(user_id, None, config, year)
    return TaxOut(applicable=estimate.applicable, gross_gain_try=estimate.gross_gain_try, taxable_gain_try=estimate.taxable_gain_try, tax_try=estimate.tax_try, net_after_tax_try=estimate.net_after_tax_try, effective_rate=estimate.effective_rate, marginal_rate=estimate.marginal_rate, indexing_applied=estimate.indexing_applied, indexing_rate=estimate.indexing_rate, price_portion_try=estimate.price_portion_try, fx_portion_try=estimate.fx_portion_try, tax_on_price_try=estimate.tax_on_price_try, tax_on_fx_try=estimate.tax_on_fx_try, assumptions=estimate.assumptions, disclaimer=profile.disclaimer, tax_year=profile.tax_year, jurisdiction=profile.jurisdiction, source_url=profile.source_url, source_version=profile.source_version)


@router.get("/tax/jurisdictions", response_model=list[TaxJurisdictionOut])
def list_tax_jurisdictions() -> list[TaxJurisdictionOut]:
    """Every Tax Jurisdiction with published rules, and the years it covers."""
    return [
        TaxJurisdictionOut(
            code=j.code,
            currency=j.currency,
            years=sorted(TURKEY_TAX_YEARS if j.code == "TR" else j.years),
        )
        for j in JURISDICTIONS.values()
    ]


TURKEY_ASSUMPTION_KEYS = ["tr.tariff", "tr.fifo", "tr.no_exemption"]


@private_router.get("/tax/estimates", response_model=JurisdictionTaxOut)
def get_jurisdiction_tax_estimate(
    session: RequestSessionDep,
    authority: AuthorityDep,
    jurisdiction: str = Query(..., min_length=2, max_length=2, pattern="^[A-Z]{2}$"),
    year: int = Query(..., ge=2000, le=2100),
) -> JurisdictionTaxOut:
    """Load one Tax Profile (jurisdiction and year) and estimate the User's tax under it."""
    user_id = _tax_user(authority)
    known = JURISDICTIONS.get(jurisdiction)
    if known is None:
        raise HTTPException(404, "Tax Jurisdiction not found")
    service = TaxProfileService(session)
    profile = service.ensure_profile(user_id, jurisdiction, year)
    if profile is None:
        raise HTTPException(404, "Tax Profile not found")
    start, end = known.period(year)
    if jurisdiction == "TR":
        config = with_official_brackets(get_settings().tax, year)
        e = service.estimate_for_user(user_id, None, config, year)
        gross, taxable, tax, marginal = e.gross_gain_try, e.taxable_gain_try, e.tax_try, e.marginal_rate
        net, assumptions = e.net_after_tax_try, TURKEY_ASSUMPTION_KEYS
    else:
        fx = FxService(session, get_settings())
        try:
            result, proceeds = service.estimate_jurisdiction(
                user_id, jurisdiction, year, lambda ccy, on: fx.quote(ccy, on).rate
            )
        except (RateUnavailable, ProviderError) as exc:
            raise HTTPException(503, "exchange rate unavailable") from exc
        gross, taxable, tax, marginal = result.gross_gain, result.taxable_gain, result.tax, result.marginal_rate
        net, assumptions = proceeds - result.tax, list(result.assumptions)
    effective = tax / taxable if taxable > 0 else Decimal("0")
    return JurisdictionTaxOut(
        jurisdiction=jurisdiction, tax_year=year, currency=known.currency,
        period_start=start, period_end=end,
        gross_gain=gross, taxable_gain=taxable, tax=tax, net_after_tax=net,
        effective_rate=effective, marginal_rate=marginal, assumptions=assumptions,
        source_url=profile.source_url, source_version=profile.source_version,
    )


def _settings() -> Settings:
    return get_settings()


SettingsDep = Annotated[Settings, Depends(_settings)]


def _service(session: Session, settings: Settings) -> PortfolioService:
    return PortfolioService(session, settings)


# -- serialisation helpers ---------------------------------------------------------


def _known_tickers(session: Session, requested: list[str] | None) -> list[str] | None:
    """Validate a `ticker` filter against the instruments on file.

    An unknown ticker is rejected rather than quietly ignored: silently returning the
    whole portfolio for `?ticker=TYPO` would look like a working filter that disagrees
    with the positions table.
    """
    if not requested:
        return None

    wanted = {t.strip().upper() for t in requested if t.strip()}
    if not wanted:
        return None

    known = {t.upper() for t in session.execute(select(Instrument.ticker)).scalars()}
    unknown = sorted(wanted - known)
    if unknown:
        raise HTTPException(404, f"unknown ticker(s): {', '.join(unknown)}")
    return sorted(wanted)


def _daily_out(daily: DailyChange) -> DailyOut:
    return DailyOut(
        available=daily.available,
        reference_date=daily.reference_date,
        pnl_try=daily.pnl_try,
        price_effect_try=daily.price_effect_try,
        fx_effect_try=daily.fx_effect_try,
        pnl_native=daily.pnl_native,
        return_ratio=daily.return_ratio,
    )


def _position_out(metrics: PositionMetrics, instrument: Instrument | None) -> PositionOut:
    a = metrics.attribution
    return PositionOut(
        ticker=metrics.ticker,
        name=instrument.name if instrument else metrics.ticker,
        exchange=instrument.exchange if instrument else "",
        currency=metrics.currency,
        quantity=metrics.quantity,
        average_purchase_price_native=metrics.average_purchase_price_native,
        cost_native=metrics.cost_native,
        cost_try=metrics.cost_try,
        market_value_native=metrics.market_value_native,
        market_value_try=metrics.market_value_try,
        pnl_native=metrics.pnl_native,
        pnl_try=metrics.pnl_try,
        attribution=AttributionOut(
            local_return=a.local_return,
            fx_return=a.fx_return,
            total_return=a.total_return,
            price_effect_try=a.price_effect_try,
            fx_effect_try=a.fx_effect_try,
            weighted_avg_cost_fx_rate=a.weighted_avg_cost_fx_rate,
            current_fx_rate=a.current_fx_rate,
        ),
        realized=RealizedOut(
            quantity=metrics.realized.quantity,
            pnl_native=metrics.realized.pnl_native,
            pnl_try=metrics.realized.pnl_try,
            price_effect_try=metrics.realized.price_effect_try,
            fx_effect_try=metrics.realized.fx_effect_try,
        ),
        daily=_daily_out(metrics.daily),
        price_native=metrics.price_native,
        price_date=metrics.price_date,
        fx_rate_to_try=metrics.fx_rate_to_try,
        fx_rate_date=metrics.fx_rate_date,
        fx_provider=metrics.fx_provider,
        fx_triangulated="*" in metrics.fx_provider,
        fx_carried_forward=metrics.fx_carried_forward,
        lot_count=metrics.lot_count,
        ok=metrics.ok,
        session=metrics.session,  # type: ignore[arg-type]
        stale=metrics.stale,
        error=metrics.error,
    )


def _transaction_out(txn: Transaction) -> TransactionOut:
    total_native = txn.quantity * txn.price_native
    return TransactionOut(
        id=txn.id,
        instrument_id=txn.instrument_id,
        ticker=txn.instrument.ticker,
        currency=txn.instrument.currency,
        trade_date=txn.trade_date,
        side=txn.side.value,  # type: ignore[arg-type]
        quantity=txn.quantity,
        price_native=txn.price_native,
        fees_native=txn.fees_native,
        fee_currency=txn.fee_currency,
        fee_fx_rate_to_try=txn.fee_fx_rate_to_try,
        fee_fx_rate_date=txn.fee_fx_rate_date,
        fee_fx_provider=txn.fee_fx_provider,
        total_native=total_native,
        fx_rate_to_try=txn.fx_rate_to_try,
        fx_rate_date=txn.fx_rate_date,
        fx_provider=txn.fx_provider,
        fx_carried_forward=txn.fx_carried_forward,
        # Always derived, never stored (SPEC §0).
        total_try=total_native * txn.fx_rate_to_try + txn.fees_native * (txn.fee_fx_rate_to_try or txn.fx_rate_to_try),
        note=txn.note,
    )


def _empty_portfolio_out() -> PortfolioOut:
    zero = Decimal("0")
    daily = DailyOut(
        available=False,
        reference_date=None,
        pnl_try=zero,
        price_effect_try=zero,
        fx_effect_try=zero,
        pnl_native=zero,
        return_ratio=None,
    )
    return PortfolioOut(
        as_of=utcnow(),
        positions=[],
        totals=TotalsOut(
            cost_try=zero,
            market_value_try=zero,
            pnl_try=zero,
            price_effect_try=zero,
            fx_effect_try=zero,
            total_return=None,
            realized_pnl_try=zero,
            realized_price_effect_try=zero,
            realized_fx_effect_try=zero,
            daily=daily,
        ),
        liquidation=LiquidationOut(
            gross_proceeds_try=zero,
            haircut_pct=zero,
            haircut_try=zero,
            net_proceeds_try=zero,
            total_invested_try=zero,
            net_pnl_try=zero,
            net_return=None,
        ),
        tax=TaxOut(
            applicable=False,
            gross_gain_try=zero,
            taxable_gain_try=zero,
            tax_try=zero,
            net_after_tax_try=zero,
            effective_rate=zero,
            marginal_rate=zero,
            indexing_applied=False,
            indexing_rate=zero,
            price_portion_try=zero,
            fx_portion_try=zero,
            tax_on_price_try=zero,
            tax_on_fx_try=zero,
            assumptions=[],
            disclaimer="No Portfolio selected.",
        ),
        warnings=[],
        next_market_open=None,
    )


def _bootstrap_origin_guard(request: Request) -> None:
    configured = getattr(request.app.state, "configured_origin", None)
    if type(configured) is not str or not configured:
        raise CsrfError()
    expected = configured.rstrip("/")
    origin = request.headers.get("origin")
    if origin is None:
        referer = request.headers.get("referer")
        parsed = urlsplit(referer) if referer else None
        origin = (
            f"{parsed.scheme}://{parsed.netloc}"
            if parsed and parsed.scheme in {"http", "https"} and parsed.netloc
            else None
        )
    if origin != expected:
        raise CsrfError()


def _guest_bootstrap_context(session: Session, row: GuestAccess) -> dict[str, object]:
    now = utcnow()
    last_access = row.last_access_at
    if last_access.tzinfo is None:
        last_access = last_access.replace(tzinfo=timezone.utc)
    expires_at = last_access + timedelta(days=90)
    has_saved_portfolio = session.execute(
        select(Portfolio.id).where(Portfolio.workspace_id == row.workspace_id).limit(1)
    ).first() is not None
    return {
        "active": row.revoked_at is None and now < expires_at,
        "last_access_at": last_access,
        "expires_at": expires_at,
        "notice_due": has_saved_portfolio,
    }


def _client_key(request: Request) -> str:
    """The caller's address; behind the local tunnel, the header it forwards."""
    host = request.client.host if request.client else "unknown"
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    forwarded = request.headers.get("cf-connecting-ip", "").strip()[:64]
    return forwarded if loopback and forwarded else host


@private_router.post("/guest/bootstrap", response_model=GuestBootstrapOut)
def bootstrap_guest(
    request: Request,
    response: Response,
    session: RequestSessionDep,
) -> GuestBootstrapOut | Response:
    """Issue or revalidate one Guest Workspace without exposing its authority."""
    _bootstrap_origin_guard(request)
    token = request.cookies.get(GUEST_COOKIE_NAME)
    created = token is None
    if created:
        if not guest_access.allow_issue(_client_key(request)):
            raise HTTPException(429, "too many new guests")
        issued = guest_access.issue(
            session, clock=utcnow
        )
        workspace_id = issued.workspace_id
    else:
        try:
            authority = guest_access.require(
                session, token, clock=utcnow
            )
        except guest_access.GuestAccessBusy:
            raise RequestAuthorityUnavailable() from None
        except guest_access.GuestAccessDenied:
            delete_guest_cookie(response)
            response.status_code = 401
            response.body = b'{"detail":"request rejected"}'
            response.media_type = "application/json"
            return response
        workspace_id = authority.workspace_id

    row = session.get(GuestAccess, workspace_id)
    if row is None:
        raise RequestAuthorityError()
    if created:
        set_guest_cookie(response, issued.secret.get_secret_value())
    if CSRF_COOKIE_NAME not in request.cookies:
        set_csrf_cookie(
            response,
            issue_csrf_token(),
            policy=CookiePolicy(max_age=GUEST_COOKIE_MAX_AGE),
        )
    if created:
        response.status_code = 201
    return GuestBootstrapOut(
        created=created, guest=_guest_bootstrap_context(session, row)
    )


@private_router.post(
    "/auth/recover-user-cookie",
    dependencies=[Depends(_csrf_guard)],
    status_code=204,
)
def recover_user_cookie(
    request: Request,
    response: Response,
    session: RequestSessionDep,
) -> Response:
    """Explicitly clear an unusable User cookie after valid Guest proof."""
    if recover_invalid_user_cookie(session, request.cookies):
        delete_user_cookie(response)
    response.status_code = 204
    return response


@private_router.post(
    "/auth/google/start",
    response_model=GoogleLoginStartOut,
    dependencies=[Depends(_write_guard)],
)
def google_login_start(
    response: Response,
    session: RequestSessionDep,
    _authority: AuthorityDep,
    settings: SettingsDep,
) -> GoogleLoginStartOut:
    """Begin a browser-bound Google login transaction."""
    google = getattr(settings, "google", None)
    client_id = getattr(google, "web_client_id", None)
    if not client_id:
        raise RequestAuthorityConfigurationError()
    issued = login_transactions.issue(
        session, clock=utcnow
    )
    response.set_cookie(
        GOOGLE_STATE_COOKIE_NAME,
        issued.state.get_secret_value(),
        max_age=GOOGLE_STATE_COOKIE_POLICY.max_age,
        path=GOOGLE_STATE_COOKIE_POLICY.path,
        domain=GOOGLE_STATE_COOKIE_POLICY.domain,
        secure=GOOGLE_STATE_COOKIE_POLICY.secure,
        httponly=GOOGLE_STATE_COOKIE_POLICY.httponly,
        samesite=GOOGLE_STATE_COOKIE_POLICY.samesite,
    )
    return GoogleLoginStartOut(
        client_id=client_id,
        nonce=issued.nonce.get_secret_value(),
        expires_at=issued.expires_at,
    )


@private_router.post(
    "/auth/google/verify",
    response_model=GoogleLoginVerifyOut,
    dependencies=[Depends(_write_guard)],
)
def google_login_verify(
    payload: GoogleLoginVerifyIn,
    request: Request,
    session: RequestSessionDep,
    _authority: AuthorityDep,
    settings: SettingsDep,
) -> GoogleLoginVerifyOut:
    """Verify Google identity and stage it without consuming the login transaction."""
    state = request.cookies.get(GOOGLE_STATE_COOKIE_NAME)
    if state is None:
        raise RequestAuthorityError()
    try:
        identity = verify_google_identity_from_settings(
            payload.credential,
            expected_nonce=payload.nonce,
            settings=settings,
        )
        verified = login_transactions.verify_pending(
            session,
            state,
            payload.nonce,
            identity,
            clock=utcnow,
        )
    except (GoogleIdentityError, login_transactions.LoginTransactionError):
        raise RequestAuthorityError() from None
    return _verified_context(session, request, _authority, verified)


def _names_in(session: Session, workspace_id: int) -> set[str]:
    return set(session.scalars(select(Portfolio.name).where(Portfolio.workspace_id == workspace_id)))


def _verified_context(session, request, authority, verified) -> GoogleLoginVerifyOut:
    """What the verified person may choose: the identity is found by issuer and subject."""
    owner = session.scalar(
        select(LoginIdentity.user_id).where(
            LoginIdentity.issuer == verified.issuer, LoginIdentity.subject == verified.subject
        )
    )
    guest_workspace_id = authority.workspace_id if authority.mode == "guest" else None
    if guest_workspace_id is None and authority.mode == "user":
        secret = request.cookies.get(GUEST_COOKIE_NAME)
        if secret is not None:
            try:
                guest_workspace_id = guest_access.require(
                    session, secret, clock=utcnow
                ).workspace_id
            except guest_access.GuestAccessError:
                guest_workspace_id = None
    guest_names = _names_in(session, guest_workspace_id) if guest_workspace_id else set()
    conflicts: set[str] = set()
    if owner is not None:
        user_workspace_id = session.scalar(select(Workspace.id).where(Workspace.user_id == owner))
        if user_workspace_id is not None:
            conflicts = guest_names & _names_in(session, user_workspace_id)
    return GoogleLoginVerifyOut(
        expires_at=verified.expires_at,
        choice_needed=not (owner is not None and not guest_names),
        account_exists=owner is not None,
        guest_portfolios=len(guest_names),
        name_conflicts=sorted(conflicts),
    )


@private_router.post(
    "/auth/sign-out",
    status_code=204,
    dependencies=[Depends(_csrf_guard)],
)
def sign_out(request: Request, response: Response, session: RequestSessionDep) -> Response:
    """End this browser's User session and forget every access it holds."""
    now = utcnow()
    raw = request.cookies.get(USER_COOKIE_NAME)
    if raw is not None:
        try:
            public_id, secret = _user_cookie(raw)
            owner = user_sessions.authenticate(session, public_id, secret, clock=lambda: now)
            user_sessions.revoke(session, owner.user_id, public_id, clock=lambda: now)
        except (RequestAuthorityError, user_sessions.UserSessionError):
            pass
    passed = request.cookies.get(PASS_COOKIE_NAME)
    if passed is not None:
        portfolio_codes.revoke(session, passed, now=now)
    delete_user_cookie(response)
    delete_guest_cookie(response)
    delete_pass_cookie(response)
    response.status_code = 204
    return response


@private_router.post(
    "/auth/google/transition",
    response_model=GoogleLoginTransitionOut,
    dependencies=[Depends(_write_guard)],
)
def google_login_transition(
    payload: GoogleLoginTransitionIn,
    request: Request,
    response: Response,
    session: RequestSessionDep,
    authority: AuthorityDep,
) -> GoogleLoginTransitionOut:
    """Apply an explicit Claim, Portfolio Transfer, or Portfolio Merge choice."""
    state = request.cookies.get(GOOGLE_STATE_COOKIE_NAME)
    guest_secret = request.cookies.get(GUEST_COOKIE_NAME)
    if state is None or guest_secret is None:
        raise RequestAuthorityError()
    if authority.mode == "code":
        raise RequestAuthorityError()
    try:
        transition_authority = authority
        if authority.mode == "user":
            try:
                guest = guest_access.require(
                    session,
                    guest_secret,
                    clock=utcnow,
                )
            except guest_access.GuestAccessError:
                raise RequestAuthorityError() from None
            transition_authority = RequestAuthority(
                mode="guest",
                user_id=None,
                workspace_id=guest.workspace_id,
            )
        result = google_login_transition_service.transition(
            session,
            transition_authority,
            state,
            guest_secret,
            payload.action,
            rename=payload.rename,
            clock=utcnow,
        )
    except google_login_transition_service.GoogleLoginTransitionError:
        raise RequestAuthorityError() from None
    set_user_cookie(response, result.public_id, result.secret.get_secret_value())
    if result.action != "merge":
        delete_guest_cookie(response)
    return GoogleLoginTransitionOut(action=result.action)


def _scope(
    session: Session,
    authority: RequestAuthority,
    portfolio_id: int | None,
    *,
    for_write: bool = False,
    base_currency: str = DEFAULT_PORTFOLIO_CURRENCY,
) -> PortfolioScope | None:
    if authority.mode == "code":
        # A Portfolio Pass reaches exactly one Portfolio and never creates another.
        if portfolio_id is not None and portfolio_id != authority.portfolio_id:
            raise HTTPException(404, "Portfolio not found")
        try:
            return PortfolioScope.require(
                session,
                workspace_id=authority.workspace_id,
                portfolio_id=authority.portfolio_id,
            )
        except PortfolioScopeNotFound as exc:
            raise HTTPException(404, "Portfolio not found") from exc
    try:
        if for_write:
            return PortfolioScope.select_for_write(
                session,
                workspace_id=authority.workspace_id,
                portfolio_id=portfolio_id,
                base_currency=base_currency,
            )
        return PortfolioScope.select(
            session,
            workspace_id=authority.workspace_id,
            portfolio_id=portfolio_id,
        )
    except PortfolioScopeNotFound as exc:
        raise HTTPException(404, "Portfolio not found") from exc


# -- portfolio ---------------------------------------------------------------------


def _require_user(authority: RequestAuthority) -> int:
    if authority.user_id is None:
        raise RequestAuthorityError()
    return authority.user_id


@private_router.get("/user/sessions", response_model=UserSessionsOut)
def list_user_sessions(
    session: RequestSessionDep,
    authority: AuthorityDep,
) -> UserSessionsOut:
    user_id = _require_user(authority)
    rows = user_sessions.list_active(
        session, user_id, clock=utcnow
    )
    return UserSessionsOut(
        sessions=[UserSessionOut(**row.model_dump()) for row in rows]
    )


@private_router.delete(
    "/user/sessions",
    response_model=UserSessionRevokeAllOut,
    dependencies=[Depends(_write_guard)],
)
def revoke_all_user_sessions(
    session: RequestSessionDep,
    authority: AuthorityDep,
) -> UserSessionRevokeAllOut:
    user_id = _require_user(authority)
    revoked_count = user_sessions.revoke_all(
        session, user_id, clock=utcnow
    )
    return UserSessionRevokeAllOut(revoked_count=revoked_count)


@private_router.delete(
    "/user/sessions/{public_id}",
    response_model=UserSessionRevokeOut,
    dependencies=[Depends(_write_guard)],
)
def revoke_user_session(
    public_id: str,
    session: RequestSessionDep,
    authority: AuthorityDep,
) -> UserSessionRevokeOut:
    user_id = _require_user(authority)
    try:
        revoked = user_sessions.revoke(
            session, user_id, public_id, clock=utcnow
        )
    except user_sessions.UserSessionDenied:
        return UserSessionRevokeOut(revoked=False)
    return UserSessionRevokeOut(revoked=revoked)


@private_router.get("/portfolios/{portfolio_id}/export")
def export_portfolio(
    portfolio_id: int,
    session: RequestSessionDep,
    authority: AuthorityDep,
    format: Literal["json", "csv"] = Query(default="json"),
) -> Response:
    try:
        document = privacy_service.export(
            session,
            user_id=_require_user(authority),
            workspace_id=authority.workspace_id,
            portfolio_id=portfolio_id,
            format=format,
        )
    except PrivacyNotFound:
        raise HTTPException(404, "request rejected") from None
    except PrivacyError:
        raise RequestAuthorityError() from None
    return Response(
        content=document.body,
        media_type=document.media_type,
        headers={"Content-Disposition": f'attachment; filename="{document.filename}"'},
    )


@private_router.delete(
    "/portfolios/{portfolio_id}",
    status_code=204,
    dependencies=[Depends(_write_guard)],
)
def delete_portfolio(
    portfolio_id: int,
    session: RequestSessionDep,
    authority: AuthorityDep,
) -> None:
    try:
        privacy_service.delete_portfolio(
            session,
            user_id=_require_user(authority),
            workspace_id=authority.workspace_id,
            portfolio_id=portfolio_id,
        )
    except PrivacyNotFound:
        raise HTTPException(404, "request rejected") from None
    except PrivacyError:
        raise RequestAuthorityError() from None


@private_router.delete(
    "/account",
    status_code=204,
    dependencies=[Depends(_write_guard)],
)
def delete_account(
    response: Response,
    session: RequestSessionDep,
    authority: AuthorityDep,
) -> None:
    try:
        privacy_service.delete_account(
            session,
            user_id=_require_user(authority),
            workspace_id=authority.workspace_id,
        )
    except PrivacyNotFound:
        raise HTTPException(404, "request rejected") from None
    except PrivacyError:
        raise RequestAuthorityError() from None
    delete_user_cookie(response)


@private_router.get("/portfolios", response_model=list[PortfolioOptionOut])
def list_portfolios(
    session: RequestSessionDep,
    authority: AuthorityDep,
) -> list[PortfolioOptionOut]:
    statement = (
        select(Portfolio.id, Portfolio.name, Portfolio.base_currency, Portfolio.code)
        .where(Portfolio.workspace_id == authority.workspace_id)
        .order_by(Portfolio.id)
    )
    if authority.mode == "code":
        statement = statement.where(Portfolio.id == authority.portfolio_id)
    rows = session.execute(statement)
    return [PortfolioOptionOut.model_validate(row._mapping) for row in rows]


def _require_owner(authority: RequestAuthority) -> None:
    """Workspace owners (User or Guest) only; a Portfolio Pass cannot manage codes."""
    if authority.mode == "code":
        raise HTTPException(403, "request rejected")


@private_router.post(
    "/portfolios/start",
    response_model=PortfolioOptionOut,
    dependencies=[Depends(_write_guard)],
)
def start_portfolio(
    session: RequestSessionDep,
    authority: AuthorityDep,
) -> PortfolioOptionOut:
    """Create the Default Portfolio now, so a new visitor has a code at once."""
    _require_owner(authority)
    scope = _scope(session, authority, None, for_write=True)
    portfolio = scope.portfolio
    return PortfolioOptionOut(
        id=portfolio.id, name=portfolio.name, base_currency=portfolio.base_currency, code=portfolio.code
    )


#: Enough for any personal use; stops a script from filling the code space.
MAX_PORTFOLIOS_PER_WORKSPACE = 20


@private_router.post(
    "/portfolios",
    response_model=PortfolioOptionOut,
    status_code=201,
    dependencies=[Depends(_write_guard)],
)
def create_portfolio(
    payload: PortfolioCreateIn,
    session: RequestSessionDep,
    authority: AuthorityDep,
) -> PortfolioOptionOut:
    """Add a named Portfolio to the caller's Workspace; it gets its own code."""
    _require_owner(authority)
    name = payload.name.strip()
    if not name:
        raise HTTPException(422, "name required")
    workspace = session.scalar(
        select(Workspace).where(Workspace.id == authority.workspace_id).with_for_update()
    )
    if workspace is None:
        raise RequestAuthorityError()
    names = _names_in(session, workspace.id)
    if name in names:
        raise HTTPException(409, "name taken")
    if len(names) >= MAX_PORTFOLIOS_PER_WORKSPACE:
        raise HTTPException(422, "portfolio limit reached")
    portfolio = Portfolio(workspace_id=workspace.id, name=name, base_currency=payload.base_currency)
    session.add(portfolio)
    session.flush()
    return PortfolioOptionOut(
        id=portfolio.id, name=portfolio.name, base_currency=portfolio.base_currency, code=portfolio.code
    )


@private_router.patch(
    "/portfolios/{portfolio_id}",
    response_model=PortfolioOptionOut,
    dependencies=[Depends(_write_guard)],
)
def update_portfolio(
    portfolio_id: int,
    payload: PortfolioUpdateIn,
    session: RequestSessionDep,
    authority: AuthorityDep,
) -> PortfolioOptionOut:
    """Change the Base Currency. Views revalue; transactions keep their own rates."""
    scope = _scope(session, authority, portfolio_id)
    portfolio = scope.portfolio
    portfolio.base_currency = payload.base_currency
    session.flush()
    return PortfolioOptionOut(
        id=portfolio.id, name=portfolio.name, base_currency=portfolio.base_currency, code=portfolio.code
    )


@private_router.post(
    "/portfolios/{portfolio_id}/code",
    response_model=PortfolioCodeOut,
    dependencies=[Depends(_write_guard)],
)
def regenerate_portfolio_code(
    portfolio_id: int,
    session: RequestSessionDep,
    authority: AuthorityDep,
) -> PortfolioCodeOut:
    _require_owner(authority)
    scope = _scope(session, authority, portfolio_id)
    try:
        code = portfolio_codes.regenerate(
            session, scope.portfolio, now=utcnow()
        )
    except portfolio_codes.PortfolioCodesExhausted as exc:
        raise HTTPException(503, "request unavailable") from exc
    return PortfolioCodeOut(code=code)


# -- access ------------------------------------------------------------------------


@private_router.get("/access", response_model=AccessOut)
def read_access(
    request: Request,
    response: Response,
    session: RequestSessionDep,
) -> AccessOut:
    """Name this browser's authority without creating one; clears a dead pass."""
    cookies = dict(request.cookies)
    now = utcnow()
    if PASS_COOKIE_NAME in cookies:
        try:
            portfolio_codes.authenticate(session, cookies[PASS_COOKIE_NAME], now=now)
        except portfolio_codes.PortfolioCodeError:
            cookies.pop(PASS_COOKIE_NAME)
            delete_pass_cookie(response)
    try:
        mode = resolve_request_authority(session, cookies, clock=lambda: now).mode
    except RequestAuthorityUnavailable:
        raise
    except RequestAuthorityError:
        mode = "none"
    return AccessOut(mode=mode, code_lengths=portfolio_codes.lengths_in_use(session))


@private_router.post("/access/code", response_model=AccessOut)
def redeem_portfolio_code(
    payload: PortfolioCodeIn,
    request: Request,
    response: Response,
    session: RequestSessionDep,
) -> AccessOut:
    """Open the Portfolio that owns this code on this browser."""
    _bootstrap_origin_guard(request)
    try:
        issued = portfolio_codes.redeem(
            session, payload.code, _client_key(request), now=utcnow()
        )
    except portfolio_codes.PortfolioCodeThrottled as exc:
        raise HTTPException(429, "too many attempts") from exc
    except portfolio_codes.PortfolioCodeRejected as exc:
        raise HTTPException(404, "code not found") from exc
    previous = request.cookies.get(PASS_COOKIE_NAME)
    if previous is not None:
        portfolio_codes.revoke(session, previous, now=utcnow())
    set_pass_cookie(response, issued.secret)
    if CSRF_COOKIE_NAME not in request.cookies:
        set_csrf_cookie(
            response,
            issue_csrf_token(),
            policy=CookiePolicy(max_age=GUEST_COOKIE_MAX_AGE),
        )
    return AccessOut(mode="code", code_lengths=portfolio_codes.lengths_in_use(session))


@private_router.delete(
    "/access/code",
    status_code=204,
    dependencies=[Depends(_csrf_guard)],
)
def leave_portfolio_code(request: Request, response: Response, session: RequestSessionDep) -> Response:
    """Close the code-opened Portfolio on this browser."""
    secret = request.cookies.get(PASS_COOKIE_NAME)
    if secret is not None:
        portfolio_codes.revoke(session, secret, now=utcnow())
    delete_pass_cookie(response)
    response.status_code = 204
    return response


@private_router.get("/portfolio", response_model=PortfolioOut)
def get_portfolio(
    session: RequestSessionDep,
    authority: AuthorityDep,
    settings: SettingsDep,
    portfolio_id: int | None = Query(default=None),
) -> PortfolioOut:
    scope = _scope(session, authority, portfolio_id)
    if scope is None:
        return _empty_portfolio_out()
    service = _service(session, settings)
    service = service.scoped(scope)
    view = service.build_view()

    return PortfolioOut(
        as_of=view.as_of,
        base_currency=service.base_currency,
        # The view already loaded these; re-querying them here was a third pass over
        # the same table for data that is sitting in hand.
        positions=[_position_out(p, view.instruments.get(p.ticker)) for p in view.positions],
        totals=TotalsOut(
            cost_try=view.totals.cost_try,
            market_value_try=view.totals.market_value_try,
            pnl_try=view.totals.pnl_try,
            price_effect_try=view.totals.price_effect_try,
            fx_effect_try=view.totals.fx_effect_try,
            total_return=view.totals.total_return,
            realized_pnl_try=view.totals.realized_pnl_try,
            realized_price_effect_try=view.totals.realized_price_effect_try,
            realized_fx_effect_try=view.totals.realized_fx_effect_try,
            daily=_daily_out(view.totals.daily),
        ),
        liquidation=LiquidationOut(
            gross_proceeds_try=view.liquidation.gross_proceeds_try,
            haircut_pct=view.liquidation.haircut_pct,
            haircut_try=view.liquidation.haircut_try,
            net_proceeds_try=view.liquidation.net_proceeds_try,
            total_invested_try=view.liquidation.total_invested_try,
            net_pnl_try=view.liquidation.net_pnl_try,
            net_return=view.liquidation.net_return,
        ),
        tax=TaxOut(
            tax_in_lira=view.tax_in_lira,
            applicable=view.tax.applicable,
            gross_gain_try=view.tax.gross_gain_try,
            taxable_gain_try=view.tax.taxable_gain_try,
            tax_try=view.tax.tax_try,
            net_after_tax_try=view.tax.net_after_tax_try,
            effective_rate=view.tax.effective_rate,
            marginal_rate=view.tax.marginal_rate,
            indexing_applied=view.tax.indexing_applied,
            indexing_rate=view.tax.indexing_rate,
            price_portion_try=view.tax.price_portion_try,
            fx_portion_try=view.tax.fx_portion_try,
            tax_on_price_try=view.tax.tax_on_price_try,
            tax_on_fx_try=view.tax.tax_on_fx_try,
            assumptions=view.tax.assumptions,
            disclaimer=view.tax.disclaimer,
        ),
        warnings=view.warnings,
        next_market_open=view.next_market_open,
    )


@private_router.get("/portfolio/history", response_model=HistoryOut)
def get_history(
    session: RequestSessionDep,
    authority: AuthorityDep,
    settings: SettingsDep,
    from_: date | None = Query(default=None, alias="from"),
    to: date | None = Query(default=None),
    freq: str = Query(default="D", pattern="^[DWMdwm]$"),
    ticker: list[str] | None = Query(default=None),
    portfolio_id: int | None = Query(default=None),
) -> HistoryOut:
    if (from_ is not None and from_ < HISTORY_EARLIEST) or (
        to is not None and to > date.today() + timedelta(days=1)
    ):
        raise HTTPException(422, "history range is out of bounds")
    scope = _scope(session, authority, portfolio_id)
    if scope is None:
        start = from_ or date.today()
        end = to or start
        if start > end:
            raise HTTPException(422, "`from` must not be after `to`")
        return HistoryOut(
            start=start, end=end, freq=freq.upper(), tickers=[], points=[]
        )
    service = _service(session, settings).scoped(scope)
    start = from_ or service.inception()
    end = to or date.today()
    if start > end:
        raise HTTPException(422, "`from` must not be after `to`")

    tickers = _known_tickers(session, ticker)
    points = service.build_history(start, end, freq.upper(), tickers=tickers)
    return HistoryOut(
        start=start,
        end=end,
        freq=freq.upper(),
        tickers=tickers or [],
        points=[
            HistoryPointOut(
                date=p.point_date,
                value_try=p.value_try,
                value_constant_fx_try=p.value_constant_fx_try,
                cost_basis_try=p.cost_basis_try,
                value_after_tax_try=p.value_after_tax_try,
                pnl_try=p.pnl_try,
                pnl_after_tax_try=p.pnl_after_tax_try,
                tax_try=p.tax_try,
                price_effect_try=p.price_effect_try,
                fx_effect_try=p.fx_effect_try,
                price_carried_forward=p.price_carried_forward,
                fx_carried_forward=p.fx_carried_forward,
                missing=list(p.missing),
            )
            for p in points
        ],
    )


@private_router.get("/portfolio/intraday", response_model=IntradayOut)
def get_intraday(
    session: RequestSessionDep,
    authority: AuthorityDep,
    settings: SettingsDep,
    interval: str = Query(default="5m", pattern="^(5m|15m|1h)$"),
    force: bool = Query(default=False),
    ticker: list[str] | None = Query(default=None),
    offset: int = Query(default=0, ge=0, le=30),
    portfolio_id: int | None = Query(default=None),
) -> IntradayOut:
    """The 1G view (SPEC §9 range selector, extended).

    Intraday bars are not persisted — see `app/providers/intraday.py` for why. `force`
    bypasses the short in-process TTL so the manual refresh button gets fresh bars.
    `ticker` narrows the series to a subset, as on the daily history.
    """
    scope = _scope(session, authority, portfolio_id)
    if scope is None:
        return IntradayOut(interval=interval, tickers=[], offset=offset, points=[])
    service = _service(session, settings).scoped(scope)
    tickers = _known_tickers(session, ticker)
    points, warnings, sessions_available = service.build_intraday(
        interval, force=force, tickers=tickers, session_offset=offset
    )

    return IntradayOut(
        interval=interval,
        session_date=points[0].at.date() if points else None,
        tickers=tickers or [],
        offset=offset,
        sessions_available=sessions_available,
        points=[
            IntradayPointOut(
                at=p.at,
                value_try=p.value_try,
                value_constant_fx_try=p.value_constant_fx_try,
                cost_basis_try=p.cost_basis_try,
                value_after_tax_try=p.value_after_tax_try,
                pnl_try=p.pnl_try,
                pnl_after_tax_try=p.value_after_tax_try - p.cost_basis_try,
                tax_try=p.value_try - p.value_after_tax_try,
                price_effect_try=p.price_effect_try,
                fx_effect_try=p.fx_effect_try,
                carried_forward=p.carried_forward,
                missing=list(p.missing),
            )
            for p in points
        ],
        warnings=warnings,
    )


# -- transactions ------------------------------------------------------------------


def _merge_guest_secret(request: Request) -> str:
    token = request.cookies.get(GUEST_COOKIE_NAME)
    if not token:
        raise RequestAuthorityError()
    return token


@private_router.get(
    "/portfolio/merge/options",
    response_model=PortfolioMergeOptionsOut,
)
def portfolio_merge_options(
    request: Request,
    session: RequestSessionDep,
    authority: AuthorityDep,
) -> PortfolioMergeOptionsOut:
    try:
        return portfolio_merge_service.options(
            session,
            authority=authority,
            guest_secret=_merge_guest_secret(request),
        )
    except PortfolioMergeError:
        raise RequestAuthorityError() from None


@private_router.post(
    "/portfolio/merge/preview",
    response_model=PortfolioMergePreviewOut,
    dependencies=[Depends(_write_guard)],
)
def portfolio_merge_preview(
    payload: PortfolioMergeRequest,
    request: Request,
    session: RequestSessionDep,
    authority: AuthorityDep,
) -> PortfolioMergePreviewOut:
    try:
        return portfolio_merge_service.preview(
            session,
            authority=authority,
            guest_secret=_merge_guest_secret(request),
            source_portfolio_id=payload.source_portfolio_id,
            target_portfolio_id=payload.target_portfolio_id,
        )
    except PortfolioMergeError as exc:
        raise HTTPException(409, "request rejected") from exc


@private_router.post(
    "/portfolio/merge/confirm",
    response_model=PortfolioMergeConfirmOut,
    dependencies=[Depends(_write_guard)],
)
def portfolio_merge_confirm(
    payload: PortfolioMergeConfirmIn,
    request: Request,
    session: RequestSessionDep,
    authority: AuthorityDep,
) -> PortfolioMergeConfirmOut:
    try:
        return portfolio_merge_service.confirm(
            session,
            authority=authority,
            guest_secret=_merge_guest_secret(request),
            source_portfolio_id=payload.source_portfolio_id,
            target_portfolio_id=payload.target_portfolio_id,
            revision_token=payload.revision_token,
            decisions=payload.decisions,
        )
    except PortfolioMergeError as exc:
        raise HTTPException(409, "request rejected") from exc


@private_router.get("/transactions", response_model=list[TransactionOut])
def list_transactions(
    session: RequestSessionDep,
    authority: AuthorityDep,
    portfolio_id: int | None = Query(default=None),
) -> list[TransactionOut]:
    scope = _scope(session, authority, portfolio_id)
    if scope is None:
        return []
    return [_transaction_out(t) for t in scope.all(Transaction, selectinload(Transaction.instrument))]


def _resolve_fx(
    fx: FxService, currency: str, trade_date: date, override: Decimal | None
) -> tuple[Decimal, date, str]:
    """Published rate for the trade date, or the caller's executed rate.

    An override is the broker's actual executed rate, so it is recorded against the trade
    date itself with `fx_provider='manual'` — the UI flags it (SPEC §7).
    """
    if override is not None:
        return override, trade_date, MANUAL_PROVIDER
    try:
        quote = fx.quote(currency, trade_date)
    except (RateUnavailable, ProviderError) as exc:
        raise HTTPException(
            502,
            f"could not resolve {currency}/TRY for {trade_date}: {exc}. "
            f"Supply fx_rate_override to record the executed rate instead.",
        ) from exc
    return quote.rate, quote.rate_date, quote.provider


@private_router.post(
    "/transactions",
    response_model=TransactionOut,
    status_code=201,
    dependencies=[Depends(_write_guard)],
)
def create_transaction(
    payload: TransactionCreate,
    session: RequestSessionDep,
    authority: AuthorityDep,
    settings: SettingsDep,
    portfolio_id: int | None = Query(default=None),
    #: Only for the first save, which creates the Default Portfolio in this currency.
    base_currency: PortfolioCurrency | None = Query(default=None),
) -> TransactionOut:
    # Scope and cap first: a refused write must not spend Yahoo calls or the budget.
    scope = _scope(
        session,
        authority,
        portfolio_id,
        for_write=True,
        base_currency=base_currency or DEFAULT_PORTFOLIO_CURRENCY,
    )
    assert scope is not None
    held = session.scalar(
        select(func.count()).select_from(Transaction).where(Transaction.portfolio_id == scope.portfolio.id)
    )
    if held >= MAX_TRANSACTIONS_PER_PORTFOLIO:
        raise HTTPException(422, "portfolio transaction limit reached")
    if payload.yf_symbol is not None:
        try:
            instrument = instruments_service.ensure_instrument(
                session, payload.yf_symbol, authority.workspace_id
            )
        except instruments_service.InstrumentBudgetExceeded as exc:
            raise HTTPException(429, str(exc)) from exc
        except instruments_service.InstrumentRejected as exc:
            raise HTTPException(422, str(exc)) from exc
    else:
        instrument = session.execute(
            select(Instrument).where(Instrument.ticker == payload.ticker)
        ).scalar_one_or_none()
        if instrument is None:
            raise HTTPException(404, f"unknown ticker {payload.ticker!r}")

    fx = FxService(session, settings)
    rate, rate_date, provider = _resolve_fx(
        fx, instrument.currency, payload.trade_date, payload.fx_rate_override
    )
    fee_currency = (payload.fee_currency or instrument.currency).upper()
    fee_rate = fee_rate_date = fee_provider = None
    if payload.fees_native and fee_currency != instrument.currency:
        fee_rate, fee_rate_date, fee_provider = _resolve_fx(
            fx, fee_currency, payload.trade_date, payload.fee_fx_rate_override
        )

    txn = Transaction(
        instrument_id=instrument.id,
        trade_date=payload.trade_date,
        side=Side(payload.side),
        quantity=payload.quantity,
        price_native=payload.price_native,
        fees_native=payload.fees_native,
        fx_rate_to_try=rate,
        fx_rate_date=rate_date,
        fx_provider=provider,
        fee_currency=None if fee_currency == instrument.currency else fee_currency,
        fee_fx_rate_to_try=fee_rate,
        fee_fx_rate_date=fee_rate_date,
        fee_fx_provider=fee_provider,
        note=payload.note,
    )
    scope.add(txn)
    session.flush()
    _reject_oversell(session, scope.portfolio.id, instrument.id)
    session.refresh(txn)
    return _transaction_out(txn)


def _reject_oversell(session: Session, portfolio_id: int, instrument_id: int) -> None:
    try:
        holdings_service.check_no_oversell(session, portfolio_id, instrument_id)
    except holdings_service.Oversold as exc:
        raise HTTPException(422, str(exc)) from exc


@private_router.patch(
    "/transactions/{txn_id}",
    response_model=TransactionOut,
    dependencies=[Depends(_write_guard)],
)
def update_transaction(
    txn_id: int,
    payload: TransactionPatch,
    session: RequestSessionDep,
    authority: AuthorityDep,
    settings: SettingsDep,
    portfolio_id: int | None = Query(default=None),
) -> TransactionOut:
    scope = _scope(session, authority, portfolio_id)
    if scope is None:
        raise HTTPException(404, f"transaction {txn_id} not found")
    txn = scope.get(Transaction, txn_id)
    if txn is None:
        raise HTTPException(404, f"transaction {txn_id} not found")

    # Clients resend unchanged fields; only a value that differs may replace a rate the
    # user recorded by hand.
    def changed(field: str) -> bool:
        value = getattr(payload, field)
        if value is None:
            return False
        current = getattr(txn, field)
        if field == "fee_currency":
            current = (current or txn.instrument.currency).upper()
            value = value.upper()
        return value != current

    date_changed = changed("trade_date")
    fee_changed = (
        date_changed
        or changed("fees_native")
        or changed("fee_currency")
        or payload.fee_fx_rate_override is not None
    )
    for field in ("trade_date", "quantity", "price_native", "fees_native", "note", "fee_currency"):
        value = getattr(payload, field)
        if value is not None:
            setattr(txn, field, value)
    if payload.side is not None:
        txn.side = Side(payload.side)

    if payload.fee_currency is not None:
        txn.fee_currency = payload.fee_currency.upper()
    effective_fee_currency = txn.fee_currency or txn.instrument.currency
    if fee_changed and txn.fees_native and effective_fee_currency != txn.instrument.currency:
        fee_rate, fee_rate_date, fee_provider = _resolve_fx(
            FxService(session, settings), effective_fee_currency, txn.trade_date, payload.fee_fx_rate_override
        )
        txn.fee_fx_rate_to_try = fee_rate
        txn.fee_fx_rate_date = fee_rate_date
        txn.fee_fx_provider = fee_provider
    elif fee_changed:
        txn.fee_currency = None
        txn.fee_fx_rate_to_try = None
        txn.fee_fx_rate_date = None
        txn.fee_fx_provider = None

    fx = FxService(session, settings)
    if payload.fx_rate_override is not None:
        txn.fx_rate_to_try = payload.fx_rate_override
        txn.fx_rate_date = txn.trade_date
        txn.fx_provider = MANUAL_PROVIDER
    elif payload.refetch_fx or date_changed:
        # The trade date moved, so the previously recorded rate belongs to the wrong day.
        rate, rate_date, provider = _resolve_fx(fx, txn.instrument.currency, txn.trade_date, None)
        txn.fx_rate_to_try = rate
        txn.fx_rate_date = rate_date
        txn.fx_provider = provider

    session.flush()
    _reject_oversell(session, scope.portfolio.id, txn.instrument_id)
    session.refresh(txn)
    return _transaction_out(txn)


@private_router.delete(
    "/transactions/{txn_id}",
    status_code=204,
    dependencies=[Depends(_write_guard)],
)
def delete_transaction(
    txn_id: int,
    session: RequestSessionDep,
    authority: AuthorityDep,
    portfolio_id: int | None = Query(default=None),
) -> None:
    scope = _scope(session, authority, portfolio_id)
    if scope is None:
        raise HTTPException(404, f"transaction {txn_id} not found")
    txn = scope.get(Transaction, txn_id)
    if txn is None:
        raise HTTPException(404, f"transaction {txn_id} not found")
    instrument_id = txn.instrument_id
    session.delete(txn)
    session.flush()
    _reject_oversell(session, scope.portfolio.id, instrument_id)


# -- instruments -------------------------------------------------------------------


@router.get("/instruments", response_model=list[InstrumentOut])
def list_instruments(session: SessionDep) -> list[InstrumentOut]:
    stmt = select(Instrument).order_by(Instrument.ticker)
    return [InstrumentOut.model_validate(i) for i in session.execute(stmt).scalars()]


@private_router.get("/instruments/search", response_model=list[InstrumentSearchOut])
def search_instruments(
    session: RequestSessionDep,
    _authority: AuthorityDep,
    q: str = Query(min_length=1, max_length=40),
) -> list[InstrumentSearchOut]:
    """Known instruments first, then Yahoo equities and ETFs that can be added by symbol."""
    return [
        InstrumentSearchOut(
            yf_symbol=r.yf_symbol,
            ticker=r.ticker,
            name=r.name,
            exchange=r.exchange,
            currency=r.currency,
            known=r.known,
        )
        for r in instruments_service.search(session, q)
    ]


@private_router.get("/market/search", response_model=list[InstrumentSearchOut])
def search_market(
    session: RequestSessionDep,
    _authority: AuthorityDep,
    q: str = Query(min_length=1, max_length=40),
) -> list[InstrumentSearchOut]:
    """Like instrument search, but also indices, futures, currencies and crypto: the
    Ticker view charts anything Yahoo has bars for, not only what a Portfolio can hold."""
    return [
        InstrumentSearchOut(
            yf_symbol=r.yf_symbol,
            ticker=r.ticker,
            name=r.name,
            exchange=r.exchange,
            currency=r.currency,
            known=r.known,
            kind=r.kind,
        )
        for r in instruments_service.search(session, q, types=yf_client.CHARTABLE_TYPES)
    ]


@private_router.get("/market/chart", response_model=MarketChartOut)
def get_market_chart(
    _authority: AuthorityDep,
    symbol: str = Query(min_length=1, max_length=32),
    range_: Literal["1D", "5D", "1M", "6M", "1Y", "5Y", "W"] = Query(default="1D", alias="range"),
    week: list[str] | None = Query(default=None),
) -> MarketChartOut:
    """`range=W` charts the ISO weeks given as repeated `week=2026-W03` parameters."""
    symbol = symbol.strip().upper()
    if not instruments_service.SYMBOL_PATTERN.fullmatch(symbol):
        raise HTTPException(422, "invalid symbol")
    try:
        if range_ == "W":
            weeks = market_chart.parse_weeks(week or [], date.today())
            result = market_chart.week_chart(symbol, weeks, date.today())
        else:
            result = market_chart.chart(symbol, range_)
    except market_chart.InvalidWeeks as exc:
        raise HTTPException(422, str(exc)) from exc
    except market_chart.ChartUnavailable as exc:
        raise HTTPException(404, str(exc)) from exc
    series = result.series
    day = result.day_session()
    return MarketChartOut(
        symbol=symbol,
        name=series.name,
        currency=series.currency,
        exchange=instruments_service.exchange_code(series.exchange),
        range=range_,
        interval=result.interval,
        market_open=result.market_open(utcnow()),
        extended_session=result.extended_session(utcnow()),
        # A past week ends at its own last close, not today's quote.
        price=series.price if series.price is not None and result.reaches_now else series.bars[-1].close,
        warmup=result.warmup,
        segments=[list(s) for s in result.segments],
        session=None if day is None else tuple(t.astimezone(timezone.utc) for t in day),
        previous_close=result.previous_close,
        previous_close_date=result.previous_close_on,
        bars=[
            MarketBarOut(
                at=b.at.astimezone(timezone.utc), day=b.at.date(), open=b.open, high=b.high, low=b.low, close=b.close,
                volume=b.volume, extended=b.extended,
            )
            for b in series.bars
        ],
    )


@private_router.get("/market/daily", response_model=MarketDailyOut)
def get_market_daily(
    _authority: AuthorityDep,
    symbol: str = Query(min_length=1, max_length=32),
    since: date = Query(),
) -> MarketDailyOut:
    """Daily closes from about 200 trading days before `since` (the first shown day) to today."""
    symbol = symbol.strip().upper()
    if not instruments_service.SYMBOL_PATTERN.fullmatch(symbol):
        raise HTTPException(422, "invalid symbol")
    today = date.today()
    if since > today + timedelta(days=1) or since < today - timedelta(days=366 * market_chart.MAX_DAILY_YEARS):
        raise HTTPException(422, "since out of range")
    try:
        rows = market_chart.daily_history(symbol, min(since, today), today)
    except market_chart.ChartUnavailable as exc:
        raise HTTPException(404, str(exc)) from exc
    return MarketDailyOut(symbol=symbol, days=[d for d, _ in rows], closes=[c for _, c in rows])


@private_router.get("/market/profile", response_model=MarketProfileOut)
def get_market_profile(
    _authority: AuthorityDep,
    symbol: str = Query(min_length=1, max_length=32),
) -> MarketProfileOut:
    """What the company behind `symbol` does: sector, industry and Yahoo's business summary.
    404 when Yahoo has no profile (indices, futures), 503 when Yahoo could not be reached."""
    symbol = symbol.strip().upper()
    if not instruments_service.SYMBOL_PATTERN.fullmatch(symbol):
        raise HTTPException(422, "invalid symbol")
    try:
        found = company_profile.profile(symbol)
    except company_profile.ProfileUnavailable as exc:
        raise HTTPException(404, str(exc)) from exc
    except company_profile.ProfileFailed as exc:
        raise HTTPException(503, str(exc)) from exc
    return MarketProfileOut(**dataclasses.asdict(found))


@private_router.post(
    "/instruments",
    response_model=InstrumentOut,
    status_code=201,
    dependencies=[Depends(_write_guard)],
)
def create_instrument(
    payload: InstrumentCreate,
    session: RequestSessionDep,
    authority: AuthorityDep,
) -> InstrumentOut:
    """Add an instrument from its Yahoo symbol after checking Yahoo has prices for it."""
    try:
        instrument = instruments_service.ensure_instrument(
            session, payload.yf_symbol, authority.workspace_id
        )
    except instruments_service.InstrumentBudgetExceeded as exc:
        raise HTTPException(429, str(exc)) from exc
    except instruments_service.InstrumentRejected as exc:
        raise HTTPException(422, str(exc)) from exc
    return InstrumentOut.model_validate(instrument)


@private_router.get("/holdings", response_model=list[HoldingOut])
def list_holdings(
    session: RequestSessionDep,
    authority: AuthorityDep,
    portfolio_id: int | None = Query(default=None),
    as_of: date | None = Query(default=None),
) -> list[HoldingOut]:
    """What can be sold: each instrument held on `as_of` (default today) and its quantity."""
    scope = _scope(session, authority, portfolio_id)
    if scope is None:
        return []
    return [
        HoldingOut(
            ticker=h.instrument.ticker,
            yf_symbol=h.instrument.yf_symbol,
            name=h.instrument.name,
            currency=h.instrument.currency,
            quantity=h.quantity,
        )
        for h in holdings_service.holdings(session, scope.portfolio.id, as_of or date.today())
    ]


# -- operations --------------------------------------------------------------------


@private_router.post(
    "/refresh",
    response_model=RefreshOut,
    dependencies=[Depends(_write_guard)],
)
def refresh(
    session: RequestSessionDep,
    settings: SettingsDep,
    _authority: AuthorityDep,
) -> RefreshOut:
    """Force cache invalidation and refetch (SPEC §7, US-5.2)."""
    service = _service(session, settings)
    report = service.refresh_shared(force=True)
    return RefreshOut(
        ok=not report.errors,
        price_rows_written=report.price_rows_written,
        splits_found=report.splits_found,
        splits_applied=report.splits_applied,
        errors=report.errors,
        per_instrument={
            ticker: {
                "ok": s.ok,
                "last_close": str(s.last_close) if s.last_close is not None else None,
                "last_traded": s.last_traded.isoformat() if s.last_traded else None,
                "session": s.session,
                "stale": s.stale,
                "error": s.error,
            }
            for ticker, s in report.per_instrument.items()
        },
    )


@router.get("/health", response_model=HealthOut)
def health(session: SessionDep, settings: SettingsDep) -> HealthOut:
    """Per-provider status, last successful fetch, and cache age (SPEC §7)."""
    now = utcnow()
    prices = PriceService(session, settings)
    fx = FxService(session, settings)

    instrument_status: list[dict[str, object]] = []
    degraded = False

    for instrument in session.execute(select(Instrument)).scalars():
        latest = prices.last_cached_close(instrument.id)
        is_open = market_hours.is_open(instrument.exchange, now)
        ok = latest is not None
        degraded = degraded or not ok
        instrument_status.append(
            {
                "ticker": instrument.ticker,
                "yf_symbol": instrument.yf_symbol,
                "currency": instrument.currency,
                "exchange": instrument.exchange,
                "market_open": is_open,
                "last_close": str(latest[0]) if latest else None,
                "last_traded": latest[1].isoformat() if latest else None,
                "ok": ok,
            }
        )

    providers: list[ProviderHealth] = []
    seen: set[str] = set()
    for currency in sorted({i["currency"] for i in instrument_status}):  # type: ignore[misc]
        label = fx.provenance_for(str(currency))
        if label in seen:
            continue
        seen.add(label)

        row = session.execute(
            select(FxCache)
            .where(FxCache.provider == label)
            .order_by(FxCache.rate_date.desc())
            .limit(1)
        ).scalar_one_or_none()

        ok = row is not None
        degraded = degraded or not ok
        providers.append(
            ProviderHealth(
                name=label,
                ok=ok,
                detail={
                    "currency": currency,
                    "configured_provider": settings.fx.provider_for(str(currency)),
                    "triangulated": "*" in label,
                    "last_rate_date": row.rate_date.isoformat() if row else None,
                    "last_fetched_at": row.fetched_at.isoformat() if row else None,
                    "cache_age_seconds": (
                        int((now.replace(tzinfo=None) - row.fetched_at).total_seconds())
                        if row
                        else None
                    ),
                    "last_rate": str(row.rate) if row else None,
                },
            )
        )

    return HealthOut(
        status="degraded" if degraded else "ok",
        now=now,
        providers=providers,
        instruments=instrument_status,
        cache={
            "intraday_quote_ttl_seconds": settings.cache.intraday_quote_ttl_seconds,
            "fx_current_ttl_seconds": settings.cache.fx_current_ttl_seconds,
            "daily_close_policy": "permanent (settled closes are immutable)",
            "fx_historical_policy": "permanent",
        },
        settings={
            "base_currency": "TRY",
            "default_refresh_seconds": settings.refresh.default_interval_seconds,
            "closed_market_refresh_seconds": settings.refresh.closed_market_interval_seconds,
            "liquidation_haircut_pct": str(settings.liquidation.haircut_pct),
            "fx_max_lookback_days": settings.fx.max_lookback_days,
            "history_start": (
                settings.history.start_date.isoformat() if settings.history.start_date else None
            ),
        },
    )
