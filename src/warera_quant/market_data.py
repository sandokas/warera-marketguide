from __future__ import annotations

import re
import math
from bisect import bisect_left, bisect_right
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from collections.abc import Iterable
from contextlib import closing
from typing import Any
from pathlib import Path

from .progress import ProgressReporter
from .market_store import MarketStore
from .report_context import ReportContext
from .metrics import (
    DEFAULT_INFLATION_MINIMUM_COVERAGE_PCT,
    FORECAST_MODEL_VERSION,
    ForecastEvaluationRow,
    ForecastValidationResult,
    FairValueGuidance,
    FlipAssumptions,
    InflationContribution,
    ActionCostComponent,
    calculate_book_sweep,
    calculate_equipment_pricing,
    calculate_fair_value_guidance,
    calculate_direction_signal,
    calculate_flip_opportunity,
    calculate_liquidity_score,
    classify_future_bid_outcome,
    classify_tendency,
    summarize_forecast_evaluations,
    summarize_order_book,
    quantity_weighted_median,
    base_pp_weights,
    calculate_fixed_weight_index,
    calculate_matched_index_change,
    traded_value_weights,
    total_upstream_production_points,
    price_action_candle_start,
    calculate_fixed_action_cost,
    calculate_we24_market_index,
    calculate_short_term_guidance,
    WE24_COMPONENTS,
    WOODEN_CASE_REMOVAL_EPOCH,
    participant_utc,
)


def resolve_publication_context(store: MarketStore, metadata: dict) -> ReportContext:
    """Restore inclusion semantics; legacy as_of-only publications are historical."""
    if metadata.get("context"):
        context = ReportContext.from_dict(metadata["context"])
        if context.accounting_mode not in ("window", "full-fifo"):
            raise ValueError("Unsupported participant accounting mode")
        return context
    value = metadata.get("as_of")
    requested = datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None
    mode = metadata.get("accounting_mode", "window")
    if mode not in ("window", "full-fifo"):
        raise ValueError("Unsupported participant accounting mode")
    return replace(store.resolve_report_context(requested), accounting_mode=mode)


SUPPORTED_REPORT_WINDOWS = ("1D", "7D", "30D", "90D", "1Y")
DEFAULT_REPORT_WINDOWS = ("1D", "7D", "30D")
DISPLAY_HISTORY_DAYS = 90
# Backwards-compatible name for callers that still load highlighted chart history.
HIGHLIGHT_HISTORY_DAYS = DISPLAY_HISTORY_DAYS
FORECAST_BACKTEST_DAYS = 30
FORECAST_TRAILING_SECONDS = 7 * 24 * 60 * 60
DEFAULT_INFLATION_MIN_BASE_TRADE_COUNT = 1
DEFAULT_INFLATION_MIN_BASE_TRADED_QUANTITY = 1e-12


@dataclass(frozen=True)
class PeriodItemPrice:
    """Completed-transaction price facts for one item and half-open UTC period."""

    item_code: str
    period_start: datetime
    period_end: datetime
    representative_price: float
    trade_count: int
    traded_quantity: float
    traded_value: float
    first_trade_at: datetime
    last_trade_at: datetime
    excluded_transaction_count: int = 0


@dataclass(frozen=True)
class HistoricalPeriodPrices:
    """Coverage-ready prices at one historical UTC boundary."""

    as_of: datetime
    period_start: datetime
    period_end: datetime
    prices: tuple[PeriodItemPrice, ...]
    requested_item_codes: tuple[str, ...]

    @property
    def priced_item_codes(self) -> tuple[str, ...]:
        return tuple(price.item_code for price in self.prices)

    @property
    def missing_item_codes(self) -> tuple[str, ...]:
        priced = set(self.priced_item_codes)
        return tuple(code for code in self.requested_item_codes if code not in priced)


@dataclass(frozen=True)
class IndexDefinition:
    key: str
    name: str
    description: str
    version: str
    effective_from: datetime
    method: str
    components: tuple[str, ...]
    weight_source: str
    base_period_start: datetime
    base_period_end: datetime
    minimum_coverage_pct: float = DEFAULT_INFLATION_MINIMUM_COVERAGE_PCT
    price_window_days: int = 7
    min_base_trade_count: int = DEFAULT_INFLATION_MIN_BASE_TRADE_COUNT
    min_base_traded_quantity: float = DEFAULT_INFLATION_MIN_BASE_TRADED_QUANTITY
    enabled: bool = True
    disabled_reason: str | None = None


@dataclass(frozen=True)
class IndexObservation:
    index_key: str
    index_version: str
    as_of: datetime
    is_provisional: bool
    level: float | None
    coverage_pct: float
    eligible_component_count: int
    priced_component_count: int
    missing_item_codes: tuple[str, ...]


@dataclass(frozen=True)
class IndexChange:
    index_key: str
    index_version: str
    period_label: str
    start_at: datetime
    end_at: datetime
    change_pct: float | None
    classification: str
    matched_coverage_pct: float
    purchasing_power_change_pct: float | None
    contributors: tuple[InflationContribution, ...]
    missing_item_codes: tuple[str, ...]
    annualized_change_pct: float | None = None


@dataclass(frozen=True)
class InflationEvolutionPoint:
    """Rolling 30D matched-basket price change for one authentic UTC boundary."""

    as_of: datetime
    change_pct: float | None
    matched_coverage_pct: float


@dataclass(frozen=True)
class InflationIndexResult:
    definition: IndexDefinition
    weights: tuple[tuple[str, float], ...]
    base_prices: tuple[tuple[str, float], ...]
    observations: tuple[IndexObservation, ...]
    changes: tuple[IndexChange, ...]
    exclusions: tuple["IndexComponentExclusion", ...] = ()
    current_prices: tuple[tuple[str, float], ...] = ()
    monthly_evolution: tuple[InflationEvolutionPoint, ...] = ()


@dataclass(frozen=True)
class IndexComponentExclusion:
    item_code: str
    reason: str


@dataclass(frozen=True)
class ActionCostDefinition:
    """Sourced fixed quantities for one concrete gameplay action."""

    key: str
    name: str
    category: str
    action_description: str
    unit_description: str
    quantities: tuple[tuple[str, float], ...]
    source_url: str
    source_published_at: str
    provenance: str


@dataclass(frozen=True)
class ActionCostResult:
    """Current completed-market cost of one fixed gameplay action."""

    definition: ActionCostDefinition
    total_cost: float | None
    coverage_pct: float
    required_component_count: int
    priced_component_count: int
    missing_item_codes: tuple[str, ...]
    components: tuple[ActionCostComponent, ...]


_ACTION_COST_SOURCE_URL = "https://warera.io/en/articles/warera-complete-game-guide-so-far-6c68c4"
_ACTION_COST_SOURCE_PUBLISHED_AT = "2026-06-18"
_ACTION_COST_PROVENANCE = "WarEra-hosted community guide, checked 2026-08-28"


def default_action_cost_definitions() -> tuple[ActionCostDefinition, ...]:
    """Return only fixed action quantities stated exactly by the cited source."""
    source = dict(
        source_url=_ACTION_COST_SOURCE_URL,
        source_published_at=_ACTION_COST_SOURCE_PUBLISHED_AT,
        provenance=_ACTION_COST_PROVENANCE,
    )
    definitions = [ActionCostDefinition(
        key="company_move",
        name="Move a company",
        category="Industrial expansion",
        action_description="Move one company to another location.",
        unit_description="one company move",
        quantities=(("concrete", 5.0),),
        **source,
    )]
    definitions.extend(ActionCostDefinition(
        key=f"mu_hq_level_{level}_hourly_upkeep",
        name=f"MU HQ level {level} hourly upkeep",
        category="Infrastructure operation",
        action_description=f"Keep one level {level} military-unit headquarters operating for one hour.",
        unit_description="one hour of MU HQ operation",
        quantities=(("oil", float(oil)),),
        **source,
    ) for level, oil in enumerate((1, 2, 5, 10), start=1))
    return tuple(definitions)


def build_action_cost_results(
    inflation_results: Iterable[InflationIndexResult],
    *,
    definitions: Iterable[ActionCostDefinition] | None = None,
) -> tuple[ActionCostResult, ...]:
    """Price benchmarks from representative prices already loaded for inflation."""
    current_prices: dict[str, float] = {}
    for inflation_result in inflation_results:
        for item_code, price in inflation_result.current_prices:
            existing = current_prices.get(item_code)
            if existing is not None and not math.isclose(existing, price, rel_tol=1e-12, abs_tol=1e-12):
                raise ValueError(f"Conflicting current representative prices for {item_code}.")
            current_prices[item_code] = price

    return _action_cost_results_from_prices(current_prices, definitions=definitions)


def _action_cost_results_from_prices(
    current_prices: dict[str, float], *, definitions: Iterable[ActionCostDefinition] | None = None,
) -> tuple[ActionCostResult, ...]:
    benchmark_definitions = (
        default_action_cost_definitions() if definitions is None else tuple(definitions)
    )
    results: list[ActionCostResult] = []
    for definition in benchmark_definitions:
        calculated = calculate_fixed_action_cost(dict(definition.quantities), current_prices)
        results.append(ActionCostResult(
            definition=definition,
            total_cost=calculated.total_cost,
            coverage_pct=calculated.coverage_pct,
            required_component_count=calculated.required_component_count,
            priced_component_count=calculated.priced_component_count,
            missing_item_codes=calculated.missing_item_codes,
            components=calculated.components,
        ))
    return tuple(results)


def load_action_cost_results(
    store: MarketStore, *, as_of: datetime | None = None, context: ReportContext | None = None,
    definitions: Iterable[ActionCostDefinition] | None = None,
) -> tuple[ActionCostResult, ...]:
    """Load reusable completed-price inputs without computing inflation indexes."""
    definitions = tuple(default_action_cost_definitions() if definitions is None else definitions)
    codes = tuple(dict.fromkeys(code for definition in definitions for code, _ in definition.quantities))
    context = context or store.resolve_report_context(as_of)
    as_of = context.analysis_as_of
    if as_of is None:
        return _action_cost_results_from_prices({}, definitions=definitions)
    end = _as_utc(as_of).replace(hour=0, minute=0, second=0, microsecond=0)
    prices = load_period_item_prices(
        store, item_codes=codes, period_start=end - timedelta(days=7), period_end=end, context=context,
    )
    return _action_cost_results_from_prices(
        {price.item_code: price.representative_price for price in prices}, definitions=definitions,
    )


def build_we24_market_index(
    store: MarketStore, *, as_of: datetime | None = None, context: ReportContext | None = None, display_days: int = 30,
    inception: datetime = datetime(2026, 8, 1, tzinfo=timezone.utc), weighting_days: int = 28,
) -> dict[str, Any]:
    """Read completed transaction inputs, independently of synchronization metadata."""
    context = context or store.resolve_report_context(as_of)
    as_of = context.analysis_as_of
    if as_of is None:
        return {"coverage_status": "unavailable", "reason": "No stored market data", "observations": [], "weights": {}, "weight_history": [], "latest_level": None}
    end = _as_utc(as_of).replace(hour=0, minute=0, second=0, microsecond=0)
    start = _as_utc(inception) - timedelta(days=weighting_days + 1)
    facts = store.completed_daily_facts(WE24_COMPONENTS, int(start.timestamp()), int(end.timestamp()))
    result = calculate_we24_market_index(
        facts, as_of=end, inception=inception,
        display_days=display_days, weighting_days=weighting_days,
    )
    unexpected = sorted(set(store.item_codes(transaction_type="trading")) - set(WE24_COMPONENTS))
    if unexpected:
        reason = "Membership review required for additional item codes: " + ", ".join(unexpected)
        result.update(latest_level=None, change_1d_pct=None, change_7d_pct=None, first_calculated_at=None, coverage_status="unavailable", reason=reason,
                      first_valid_at=None, last_valid_at=None, valid_observation_count=0,
                      weights={}, weight_history=[], top_weight_pct=None, top_three_weight_pct=None)
        result["observations"] = [dict(point, level=None, reason=reason, weights={}) for point in result["observations"]]
    return result



_PURPOSE_INDEXES = (
    ("industrial_expansion", "Industrial Expansion Index", "Industrial building, moving, and upgrade price pressure.", ("steel", "concrete")),
    ("standard_combat", "Standard Combat Index", "Routine war-consumption price pressure.", ("steak", "lightAmmo")),
    ("premium_combat", "Premium Combat Index", "Wealthier war-consumption price pressure.", ("cookedFish", "ammo", "heavyAmmo")),
    ("governance", "Governance and Battle Administration Index", "Pact, law, and battle-order price pressure.", ("paper",)),
    ("infrastructure_operation", "Infrastructure Operation Index", "Bonus-building operating price pressure.", ("oil",)),
    ("equipment_inputs", "Crafted Equipment Input Index", "Steel and scrap material-price pressure on crafting.", ("steel", "scraps")),
)


def default_inflation_index_definitions(
    *, base_period_start: datetime, base_period_end: datetime, version: str = "1",
    price_window_days: int = 7,
    min_base_trade_count: int = DEFAULT_INFLATION_MIN_BASE_TRADE_COUNT,
    min_base_traded_quantity: float = DEFAULT_INFLATION_MIN_BASE_TRADED_QUANTITY,
) -> tuple[IndexDefinition, ...]:
    start = _require_utc_day_boundary(base_period_start, "base_period_start")
    end = _require_utc_day_boundary(base_period_end, "base_period_end")
    if price_window_days < 1:
        raise ValueError("price_window_days must be at least 1.")
    if end - start != timedelta(days=price_window_days):
        raise ValueError("Base period duration must equal price_window_days.")
    if min_base_trade_count < 1:
        raise ValueError("min_base_trade_count must be at least 1.")
    if not math.isfinite(min_base_traded_quantity) or min_base_traded_quantity <= 0:
        raise ValueError("min_base_traded_quantity must be finite and positive.")
    liquidity = dict(
        min_base_trade_count=min_base_trade_count,
        min_base_traded_quantity=float(min_base_traded_quantity),
        price_window_days=price_window_days,
    )
    definitions = [IndexDefinition(
        key="broad_market", name="Broad Market Price Index",
        description="General movement in eligible completed-trade prices.", version=version,
        effective_from=end,
        method="broad_value", components=(), weight_source="base_period_trade_value",
        base_period_start=start, base_period_end=end,
        **liquidity,
    )]
    definitions.extend(IndexDefinition(
        key=key, name=name, description=description, version=version,
        effective_from=end,
        method="broad_value", components=components,
        weight_source="base_period_trade_value", base_period_start=start, base_period_end=end,
        **liquidity,
    ) for key, name, description, components in _PURPOSE_INDEXES)
    definitions.append(IndexDefinition(
        key="base_pp", name="Total Upstream PP Inflation Index",
        description="Market value of total upstream embodied production effort before bonuses.", version=version,
        effective_from=end,
        method="base_pp_value", components=(), weight_source="base_period_traded_total_upstream_pp",
        base_period_start=start, base_period_end=end,
        **liquidity,
    ))
    definitions.append(IndexDefinition(
        key="market_equipment", name="Market Equipment Index",
        description="Completed-market movement for eligible finished equipment.", version=version,
        effective_from=end,
        method="broad_value", components=(), weight_source="base_period_trade_value",
        base_period_start=start, base_period_end=end, enabled=False,
        disabled_reason="Validated finished-equipment item mappings are not yet available.",
        **liquidity,
    ))
    return tuple(definitions)


def build_inflation_index_results(
    store: MarketStore,
    *,
    base_period_start: datetime,
    base_period_end: datetime,
    first_as_of: datetime,
    last_as_of: datetime,
    version: str = "1",
    price_window_days: int = 7,
    min_base_trade_count: int = DEFAULT_INFLATION_MIN_BASE_TRADE_COUNT,
    min_base_traded_quantity: float = DEFAULT_INFLATION_MIN_BASE_TRADED_QUANTITY,
    context: ReportContext | None = None,
) -> tuple[InflationIndexResult, ...]:
    """Build reproducible Phase 1 histories and latest 7/30/90-day changes."""
    definitions = default_inflation_index_definitions(
        base_period_start=base_period_start, base_period_end=base_period_end, version=version,
        price_window_days=price_window_days,
        min_base_trade_count=min_base_trade_count,
        min_base_traded_quantity=min_base_traded_quantity,
    )
    first = _require_utc_day_boundary(first_as_of, "first_as_of")
    last = _require_utc_day_boundary(last_as_of, "last_as_of")
    if last < first:
        raise ValueError("last_as_of cannot be before first_as_of.")
    all_codes = tuple(store.item_codes(transaction_type="trading"))
    earliest = min(
        definitions[0].base_period_start,
        first - timedelta(days=definitions[0].price_window_days),
    )
    if context is not None and context.analysis_as_of is None:
        return ()
    rows = store.transactions_for_period(all_codes, earliest.timestamp(), last.timestamp(), end=min(last, context.window_end_exclusive) if context and context.window_end_exclusive else last)
    row_index = _index_transaction_rows(rows)
    all_base_inputs = _period_item_prices_from_index(
        row_index, codes=all_codes, period_start=definitions[0].base_period_start,
        period_end=definitions[0].base_period_end,
    )
    all_base_by_code = {price.item_code: price for price in all_base_inputs}
    shared_series = _trailing_period_price_series_from_index(
        row_index, codes=all_codes, first_as_of=first, last_as_of=last,
        price_window_days=definitions[0].price_window_days,
    ) if all_codes else ()
    results: list[InflationIndexResult] = []
    for definition in definitions:
        if not definition.enabled:
            results.append(InflationIndexResult(definition, (), (), (), (), (), ()))
            continue
        candidate_codes = definition.components or all_codes
        base_inputs = tuple(
            all_base_by_code[code] for code in candidate_codes if code in all_base_by_code
        )
        base_by_code = {price.item_code: price for price in base_inputs}
        exclusions: list[IndexComponentExclusion] = []
        liquid_inputs: list[PeriodItemPrice] = []
        for code in candidate_codes:
            price = base_by_code.get(code)
            if price is None or price.trade_count < definition.min_base_trade_count:
                exclusions.append(IndexComponentExclusion(code, "insufficient_base_trade_count"))
            elif price.traded_quantity < definition.min_base_traded_quantity:
                exclusions.append(IndexComponentExclusion(code, "insufficient_base_traded_quantity"))
            else:
                liquid_inputs.append(price)
        if definition.key == "base_pp":
            embodied_pp = {
                price.item_code: total_upstream_production_points(item_code=price.item_code)
                for price in liquid_inputs
            }
            for price in liquid_inputs:
                if embodied_pp[price.item_code] is None:
                    exclusions.append(IndexComponentExclusion(price.item_code, "missing_total_upstream_pp"))
            weights = base_pp_weights(
                {price.item_code: price.traded_quantity for price in liquid_inputs}, embodied_pp
            )
        else:
            weights = traded_value_weights({price.item_code: price.traded_value for price in liquid_inputs})
        base_prices = {
            price.item_code: price.representative_price
            for price in liquid_inputs if price.item_code in weights
        }
        component_codes = tuple(weights)
        component_set = set(component_codes)
        series = tuple(HistoricalPeriodPrices(
            as_of=period.as_of, period_start=period.period_start, period_end=period.period_end,
            prices=tuple(price for price in period.prices if price.item_code in component_set),
            requested_item_codes=component_codes,
        ) for period in shared_series) if component_codes else ()
        prices_by_as_of: dict[datetime, dict[str, float]] = {}
        observations: list[IndexObservation] = []
        for period in series:
            period_prices = {price.item_code: price.representative_price for price in period.prices}
            prices_by_as_of[period.as_of] = period_prices
            level = calculate_fixed_weight_index(
                weights, base_prices, period_prices,
                minimum_coverage_pct=definition.minimum_coverage_pct,
            )
            observations.append(IndexObservation(
                index_key=definition.key, index_version=definition.version, as_of=period.as_of,
                is_provisional=False, level=level.level, coverage_pct=level.coverage_pct,
                eligible_component_count=level.eligible_component_count,
                priced_component_count=level.priced_component_count,
                missing_item_codes=level.missing_item_codes,
            ))
        end = last
        changes: list[IndexChange] = []
        for days in (7, 30, 90):
            start = end - timedelta(days=days)
            matched = calculate_matched_index_change(
                weights, prices_by_as_of.get(start, {}), prices_by_as_of.get(end, {}),
                minimum_coverage_pct=definition.minimum_coverage_pct,
            )
            changes.append(IndexChange(
                index_key=definition.key, index_version=definition.version,
                period_label=f"{days}D", start_at=start, end_at=end,
                change_pct=matched.change_pct, classification=matched.classification,
                matched_coverage_pct=matched.matched_coverage_pct,
                purchasing_power_change_pct=matched.purchasing_power_change_pct,
                contributors=matched.contributors, missing_item_codes=matched.missing_item_codes,
                annualized_change_pct=(
                    ((1.0 + matched.change_pct / 100.0) ** (365.0 / days) - 1.0) * 100.0
                    if matched.change_pct is not None else None
                ),
            ))
        display_start = last - timedelta(days=DISPLAY_HISTORY_DAYS)
        monthly_evolution = []
        for as_of in sorted(date for date in prices_by_as_of if date >= display_start):
            lookback_prices = prices_by_as_of.get(as_of - timedelta(days=30))
            if lookback_prices is None:
                # A rolling observation requires an authentic boundary exactly 30 days earlier.
                continue
            matched = calculate_matched_index_change(
                weights, lookback_prices, prices_by_as_of[as_of],
                minimum_coverage_pct=definition.minimum_coverage_pct,
            )
            monthly_evolution.append(InflationEvolutionPoint(
                as_of=as_of, change_pct=matched.change_pct,
                matched_coverage_pct=matched.matched_coverage_pct,
            ))
        results.append(InflationIndexResult(
            definition=definition, weights=tuple(weights.items()), base_prices=tuple(base_prices.items()),
            current_prices=tuple(prices_by_as_of.get(last, {}).items()),
            observations=tuple(observations), changes=tuple(changes), exclusions=tuple(exclusions),
            monthly_evolution=tuple(monthly_evolution),
        ))
    return tuple(results)


def load_period_item_prices(
    store: MarketStore,
    *,
    item_codes: Iterable[str],
    period_start: datetime,
    period_end: datetime,
    context: ReportContext | None = None,
) -> tuple[PeriodItemPrice, ...]:
    """Aggregate eligible completed transactions inside a half-open UTC period."""
    start = _as_utc(period_start)
    end = _as_utc(period_end)
    if end <= start:
        raise ValueError("period_end must be after period_start.")
    codes = _normalized_item_codes(item_codes)
    if not codes:
        return ()
    if context is not None and context.analysis_as_of is None:
        return ()
    rows = store.transactions_for_period(codes, start.timestamp(), end.timestamp(), end=min(end, context.window_end_exclusive) if context and context.window_end_exclusive else end)
    return _period_item_prices_from_rows(rows, codes=codes, period_start=start, period_end=end)


def load_base_period_price_inputs(
    store: MarketStore,
    *,
    item_codes: Iterable[str],
    base_period_start: datetime,
    base_period_end: datetime,
) -> tuple[PeriodItemPrice, ...]:
    """Load immutable base-period prices and trade totals for weight construction."""
    return load_period_item_prices(
        store,
        item_codes=item_codes,
        period_start=base_period_start,
        period_end=base_period_end,
    )


def load_trailing_period_price_series(
    store: MarketStore,
    *,
    item_codes: Iterable[str],
    first_as_of: datetime,
    last_as_of: datetime,
    price_window_days: int = 7,
    context: ReportContext | None = None,
) -> tuple[HistoricalPeriodPrices, ...]:
    """Build one trailing-window observation per complete UTC-day boundary.

    Both ``first_as_of`` and ``last_as_of`` must be UTC midnight boundaries and
    are included. Callers may separately construct a labelled provisional point
    for an incomplete day; this function never silently mixes one in.
    """
    if price_window_days < 1:
        raise ValueError("price_window_days must be at least 1.")
    first = _require_utc_day_boundary(first_as_of, "first_as_of")
    last = _require_utc_day_boundary(last_as_of, "last_as_of")
    if last < first:
        raise ValueError("last_as_of cannot be before first_as_of.")
    codes = _normalized_item_codes(item_codes)
    if not codes:
        return ()

    earliest = first - timedelta(days=price_window_days)
    if context is not None and context.analysis_as_of is None:
        return ()
    rows = store.transactions_for_period(codes, earliest.timestamp(), last.timestamp(), end=min(last, context.window_end_exclusive) if context and context.window_end_exclusive else last)
    return _trailing_period_price_series_from_index(
        _index_transaction_rows(rows), codes=codes, first_as_of=first,
        last_as_of=last, price_window_days=price_window_days,
    )


def _trailing_period_price_series_from_index(
    row_index: dict[str, tuple[list[int], list[dict[str, Any]]]],
    *,
    codes: tuple[str, ...],
    first_as_of: datetime,
    last_as_of: datetime,
    price_window_days: int,
) -> tuple[HistoricalPeriodPrices, ...]:
    observations: list[HistoricalPeriodPrices] = []
    as_of = first_as_of
    while as_of <= last_as_of:
        period_start = as_of - timedelta(days=price_window_days)
        observations.append(HistoricalPeriodPrices(
            as_of=as_of,
            period_start=period_start,
            period_end=as_of,
            prices=_period_item_prices_from_index(
                row_index, codes=codes, period_start=period_start, period_end=as_of
            ),
            requested_item_codes=codes,
        ))
        as_of += timedelta(days=1)
    return tuple(observations)


def _period_item_prices_from_rows(
    rows: Iterable[dict[str, Any]],
    *,
    codes: tuple[str, ...],
    period_start: datetime,
    period_end: datetime,
) -> tuple[PeriodItemPrice, ...]:
    return _period_item_prices_from_index(
        _index_transaction_rows(rows), codes=codes,
        period_start=period_start, period_end=period_end,
    )


def _index_transaction_rows(
    rows: Iterable[dict[str, Any]],
) -> dict[str, tuple[list[int], list[dict[str, Any]]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        code = str(row.get("item_code", "")).strip()
        grouped.setdefault(code, []).append(row)
    result = {}
    for code, code_rows in grouped.items():
        ordered = sorted(code_rows, key=lambda row: (_source_epoch(row, "created_at", "created_at_epoch"), str(row.get("id", ""))))
        result[code] = ([_source_epoch(row, "created_at", "created_at_epoch") for row in ordered], ordered)
    return result


def _period_item_prices_from_index(
    row_index: dict[str, tuple[list[int], list[dict[str, Any]]]],
    *,
    codes: tuple[str, ...],
    period_start: datetime,
    period_end: datetime,
) -> tuple[PeriodItemPrice, ...]:
    folded_index = {code.casefold(): value for code, value in row_index.items()}

    results: list[PeriodItemPrice] = []
    for code in codes:
        epochs, all_rows = folded_index.get(code.casefold(), ([], []))
        start = bisect_left(epochs, period_start.timestamp())
        end = bisect_left(epochs, period_end.timestamp())
        code_rows = all_rows[start:end]
        eligible: list[dict[str, Any]] = []
        excluded = 0
        for row in code_rows:
            price = _positive_float(row.get("unit_price"))
            quantity = _positive_float(row.get("quantity"))
            if price is None or quantity is None:
                excluded += 1
                continue
            eligible.append({**row, "unit_price": price, "quantity": quantity})
        representative_price = quantity_weighted_median(eligible)
        if representative_price is None:
            continue
        quantities = [float(row["quantity"]) for row in eligible]
        values = [float(row["unit_price"]) * float(row["quantity"]) for row in eligible]
        first_at = datetime.fromtimestamp(_source_epoch(eligible[0], "created_at", "created_at_epoch"), timezone.utc)
        last_at = datetime.fromtimestamp(_source_epoch(eligible[-1], "created_at", "created_at_epoch"), timezone.utc)
        results.append(PeriodItemPrice(
            item_code=code,
            period_start=period_start,
            period_end=period_end,
            representative_price=representative_price,
            trade_count=len(eligible),
            traded_quantity=sum(quantities),
            traded_value=sum(values),
            first_trade_at=first_at,
            last_trade_at=last_at,
            excluded_transaction_count=excluded,
        ))
    return tuple(results)


def _normalized_item_codes(item_codes: Iterable[str]) -> tuple[str, ...]:
    result: list[str] = []
    seen: set[str] = set()
    for value in item_codes:
        code = str(value).strip()
        folded = code.casefold()
        if code and folded not in seen:
            seen.add(folded)
            result.append(code)
    return tuple(result)


def _require_utc_day_boundary(value: datetime, field_name: str) -> datetime:
    result = _as_utc(value)
    if result.time() != datetime.min.time():
        raise ValueError(f"{field_name} must be a UTC midnight boundary.")
    return result


def evaluate_item_forecast(
    store: MarketStore,
    *,
    item_code: str,
    context: ReportContext | None = None,
    horizon_hours: float = 24.0,
    target_max_lag_hours: float = 6.0,
    min_samples: int = 30,
    quantity: float = 1.0,
    min_tick: float = 0.001,
    progress: ProgressReporter | None = None,
) -> ForecastValidationResult:
    return _evaluate_item_forecast(
        store, item_code=item_code, context=context, horizon_hours=horizon_hours,
        target_max_lag_hours=target_max_lag_hours, min_samples=min_samples,
        quantity=quantity, min_tick=min_tick, progress=progress,
    )


def forecast_backtest_start(cutoff: datetime, requested: datetime | None = None) -> datetime:
    if requested is not None and requested > cutoff:
        raise ValueError("--forecast-backtest-start must be on or before the report cutoff.")
    rolling_start = cutoff - timedelta(days=FORECAST_BACKTEST_DAYS)
    return max(rolling_start, requested) if requested is not None else rolling_start


def _evaluate_item_forecast(
    store: MarketStore,
    *,
    item_code: str,
    context: ReportContext | None = None,
    horizon_hours: float = 24.0,
    target_max_lag_hours: float = 6.0,
    min_samples: int = 30,
    quantity: float = 1.0,
    min_tick: float = 0.001,
    progress: ProgressReporter | None = None,
    report_history: tuple[float, list[dict[str, Any]]] | None = None,
    backtest_start: datetime | None = None,
) -> ForecastValidationResult:
    if not math.isfinite(horizon_hours) or horizon_hours <= 0:
        raise ValueError("horizon_hours must be positive.")
    if not math.isfinite(target_max_lag_hours) or target_max_lag_hours < 0:
        raise ValueError("target_max_lag_hours cannot be negative.")
    if min_samples < 1:
        raise ValueError("min_samples must be at least 1.")
    # Validate quantity before a sparse history can bypass sweep calculation.
    calculate_book_sweep([], side="buy", quantity=quantity)

    progress = progress or ProgressReporter()
    context = context or store.resolve_report_context()
    cutoff = context.analysis_as_of
    observations = []
    trade_end = context.window_end_exclusive
    if cutoff is not None:
        start = backtest_start or forecast_backtest_start(cutoff)
        observations = progress.call(
            f"{item_code}: forecast order history", store.order_book_history_with_levels,
            item_code, start.timestamp(), end=context.window_end_exclusive,
        )
        if not observations:
            latest = store.latest_order_book_with_levels(item_code, end=context.window_end_exclusive)
            if latest is not None:
                observations = [latest]
                observed_at = _as_utc(datetime.fromisoformat(latest["observed_at"].replace("Z", "+00:00")))
                trade_end = observed_at + timedelta(microseconds=1)
                report_history = None
    if not observations:
        return summarize_forecast_evaluations(
            item_code=item_code,
            horizon_hours=horizon_hours,
            rows=(),
            current_signal="Unavailable",
            min_samples=min_samples,
        )
    earliest_epoch = int(observations[0]["observed_at_epoch"]) - FORECAST_TRAILING_SECONDS
    if report_history is None:
        transactions = progress.call(f"{item_code}: forecast transaction history", store.transactions_for_window, item_code, earliest_epoch, end=trade_end)
    else:
        report_start, transactions = report_history
        if earliest_epoch < report_start:
            older = progress.call(
                f"{item_code}: forecast transaction history", store.transactions_for_window,
                item_code, earliest_epoch, end=datetime.fromtimestamp(report_start, timezone.utc),
            )
            transactions = older + transactions
        elif earliest_epoch > report_start:
            # The forecast starts at a whole second and the report trades are chronological.
            first = bisect_left(transactions, earliest_epoch, key=lambda trade: trade["created_at_epoch"])
            transactions = transactions[first:]
    features = progress.call(f"{item_code}: forecast features", build_forecast_features, observations, transactions, progress=progress)
    progress.detail(f"{item_code}: evaluating {len(features):,} forecast features")

    newest_observation = observations[-1]
    current_feature = next(
        (feature for feature in reversed(features) if feature["observation_id"] == newest_observation["observation_id"]),
        None,
    )
    current_signal = (
        calculate_direction_signal(
            momentum_pct=current_feature["momentum_pct"],
            fair_gap_pct=current_feature["fair_gap_pct"],
        )
        if current_feature is not None
        else None
    )

    horizon_seconds = horizon_hours * 60 * 60
    max_lag_seconds = target_max_lag_hours * 60 * 60
    observation_epochs = [_source_epoch(observation, "observed_at", "observed_at_epoch") for observation in observations]
    evaluated: list[ForecastEvaluationRow] = []
    for feature in features:
        target_epoch = _source_epoch(feature, "observed_at", "observed_at_epoch") + horizon_seconds
        target_index = bisect_left(observation_epochs, target_epoch)
        if target_index >= len(observations):
            continue
        target = observations[target_index]
        if _source_epoch(target, "observed_at", "observed_at_epoch") > target_epoch + max_lag_seconds:
            continue
        future_bid = _positive_float(target.get("best_bid"))
        if future_bid is None:
            continue
        direction = calculate_direction_signal(
            momentum_pct=feature["momentum_pct"], fair_gap_pct=feature["fair_gap_pct"]
        )
        outcome, future_return = classify_future_bid_outcome(
            current_bid=feature["best_bid"], future_bid=future_bid, min_tick=min_tick
        )
        gross_flip_return = _realized_gross_flip_return(
            feature=feature,
            target=target,
            quantity=quantity,
        )
        correct = direction.signal == outcome if direction.signal in {"Up", "Down"} and outcome in {"Up", "Down"} else None
        evaluated.append(ForecastEvaluationRow(
            model_version=FORECAST_MODEL_VERSION,
            feature_timestamp=str(feature["observed_at"]),
            feature_timestamp_epoch=int(feature["observed_at_epoch"]),
            target_timestamp=str(target["observed_at"]),
            target_timestamp_epoch=int(target["observed_at_epoch"]),
            prediction=direction.signal,
            outcome=outcome,
            correct=correct,
            future_bid_return_pct=future_return,
            gross_flip_return_pct=gross_flip_return,
        ))

    progress.detail(f"{item_code}: {len(evaluated):,} evaluable forecast samples")
    return summarize_forecast_evaluations(
        item_code=item_code,
        horizon_hours=horizon_hours,
        rows=evaluated,
        current_signal=current_signal.signal if current_signal is not None else "Unavailable",
        current_reason_codes=current_signal.reason_codes if current_signal is not None else (),
        min_samples=min_samples,
        current_observed_at=str(newest_observation["observed_at"]),
    )


def build_forecast_features(
    observations: list[dict[str, Any]], transactions: list[dict[str, Any]], *, progress: ProgressReporter | None = None
) -> list[dict[str, Any]]:
    """Build chronological seven-day features without reading beyond each feature time."""
    ordered_observations = sorted(
        observations, key=lambda row: (_source_epoch(row, "observed_at", "observed_at_epoch"), int(row["observation_id"]))
    )
    ordered_transactions = _normalized_forecast_trades(transactions)
    transaction_epochs = [trade[0] for trade in ordered_transactions]
    features: list[dict[str, Any]] = []
    for observation_number, observation in enumerate(ordered_observations, 1):
        if progress and (observation_number == 1 or observation_number % 100 == 0):
            progress.detail(f"Forecast observations: {observation_number:,}/{len(ordered_observations):,}", periodic=True)
        best_bid = _positive_float(observation.get("best_bid"))
        best_ask = _positive_float(observation.get("best_ask"))
        if best_bid is None or best_ask is None:
            continue
        feature_epoch = _source_epoch(observation, "observed_at", "observed_at_epoch")
        start = bisect_left(transaction_epochs, feature_epoch - FORECAST_TRAILING_SECONDS)
        end = bisect_right(transaction_epochs, feature_epoch)
        trailing = ordered_transactions[start:end]
        prices, vwap, median, p10, p25, p90, fair = _forecast_trade_stats(trailing)
        midpoint = (best_bid + best_ask) / 2
        momentum = (prices[-1] - prices[0]) / prices[0] * 100 if len(prices) >= 2 and prices[0] > 0 else None
        fair_gap = (midpoint - fair) / fair * 100 if fair is not None and fair > 0 else None
        bid_depth = _number_or_none(observation.get("bid_depth")) or 0.0
        ask_depth = _number_or_none(observation.get("ask_depth")) or 0.0
        total_depth = bid_depth + ask_depth
        features.append({
            **observation,
            "best_bid": best_bid,
            "best_ask": best_ask,
            "midpoint": midpoint,
            "spread_pct": (best_ask - best_bid) / midpoint * 100 if midpoint > 0 else None,
            "depth_imbalance_pct": (bid_depth - ask_depth) / total_depth * 100 if total_depth > 0 else None,
            "trailing_open": prices[0] if prices else None,
            "trailing_close": prices[-1] if prices else None,
            "trailing_vwap": vwap,
            "trailing_median": median,
            "trailing_p10": p10,
            "trailing_p25": p25,
            "trailing_p90": p90,
            "trailing_volume": sum(quantity or 0.0 for _, _, _, quantity in trailing),
            "trailing_count": len(trailing),
            "momentum_pct": momentum,
            "stable_fair_price": fair,
            "fair_gap_pct": fair_gap,
        })
    return features


def _normalized_forecast_trades(transactions):
    return sorted(
        (
            (_source_epoch(row, "created_at", "created_at_epoch"), str(row.get("id", "")),
             _positive_float(row.get("unit_price")), _positive_float(row.get("quantity")))
            for row in transactions
        ),
        key=lambda trade: trade[:2],
    )


def _forecast_trade_stats(trailing):
    priced = [(price, quantity) for _, _, price, quantity in trailing if price is not None]
    prices = [price for price, _ in priced]
    vwap_quantity = sum(quantity for _, quantity in priced if quantity is not None)
    vwap_value = sum(price * quantity for price, quantity in priced if quantity is not None)
    vwap = vwap_value / vwap_quantity if vwap_quantity > 0 else None
    median, p10, p25, p90 = _price_percentiles(prices)
    rolling_average = sum(prices[-5:]) / len(prices[-5:]) if prices else None
    fair_inputs = [
        (value, weight) for value, weight in ((vwap, 0.5), (median, 0.3), (rolling_average, 0.2))
        if value is not None
    ]
    fair = _weighted_average(fair_inputs, fallback=None)
    return prices, vwap, median, p10, p25, p90, fair


def _trade_price_backtest(trades, start, cutoff, horizon_hours, min_tick):
    day = start.replace(hour=0, minute=0, second=0, microsecond=0)
    if day < start:
        day += timedelta(days=1)
    rows = _normalized_forecast_trades(
        trade for trade in trades
        if trade["created_at_epoch"] >= math.floor(start.timestamp()) - FORECAST_TRAILING_SECONDS
    )
    epochs = [row[0] for row in rows]
    counts = dict.fromkeys(("scheduled", "incomplete", "sparse", "flat", "neutral", "scored", "correct"), 0)
    while day <= cutoff:
        origin = day.timestamp()
        target = origin + horizon_hours * 3600
        day += timedelta(days=1)
        counts["scheduled"] += 1
        if target + 3600 > cutoff.timestamp():
            counts["incomplete"] += 1
            continue
        origin_end = bisect_left(epochs, origin)
        before = rows[bisect_left(epochs, origin - 3600):origin_end]
        after = rows[bisect_left(epochs, target):bisect_left(epochs, target + 3600)]
        before_prices = sorted(row[2] for row in before if row[2] is not None)
        after_prices = sorted(row[2] for row in after if row[2] is not None)
        if min(len(before_prices), len(after_prices)) < 3:
            counts["sparse"] += 1
            continue
        current = _percentile_from_sorted(before_prices, 50)
        future = _percentile_from_sorted(after_prices, 50)
        trailing = rows[bisect_left(epochs, origin - FORECAST_TRAILING_SECONDS):origin_end]
        prices, _, _, _, _, _, fair = _forecast_trade_stats(trailing)
        momentum = (prices[-1] - prices[0]) / prices[0] * 100 if len(prices) >= 2 else None
        direction = calculate_direction_signal(
            momentum_pct=momentum, fair_gap_pct=(current - fair) / fair * 100 if fair else None,
        ).signal
        outcome, _ = classify_future_bid_outcome(current_bid=current, future_bid=future, min_tick=min_tick)
        if outcome == "Flat":
            counts["flat"] += 1
        if direction not in ("Up", "Down"):
            counts["neutral"] += 1
        elif outcome != "Flat":
            counts["scored"] += 1
            counts["correct"] += direction == outcome
    return {
        **{f"trade_forecast_{key}_samples": value for key, value in counts.items()},
        "trade_forecast_accuracy_pct": 100 * counts["correct"] / counts["scored"] if counts["scored"] else None,
    }


def _realized_gross_flip_return(
    *, feature: dict[str, Any], target: dict[str, Any], quantity: float
) -> float | None:
    if not feature.get("levels_available") or not target.get("levels_available"):
        return None
    entry = calculate_book_sweep(feature.get("asks", ()), side="buy", quantity=quantity)
    exit_sweep = calculate_book_sweep(target.get("bids", ()), side="sell", quantity=quantity)
    if not entry.fully_filled or not exit_sweep.fully_filled or entry.gross_value <= 0:
        return None
    return (exit_sweep.gross_value - entry.gross_value) / entry.gross_value * 100


def estimate_latest_execution(
    store: MarketStore,
    *,
    item_code: str,
    side: str,
    quantity: float,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    snapshot = store.latest_order_book_with_levels(item_code)
    if snapshot is None:
        return None
    observed_at = datetime.fromtimestamp(snapshot["observed_at_epoch"], tz=timezone.utc)
    reference_time = store.resolve_report_context(now).analysis_as_of
    if reference_time is None:
        return None
    result = dict(snapshot)
    result["snapshot_age_seconds"] = max(0.0, (reference_time - observed_at).total_seconds())
    result["execution"] = None
    if snapshot["levels_available"]:
        levels = snapshot["asks"] if side == "buy" else snapshot["bids"]
        result["execution"] = calculate_book_sweep(levels, side=side, quantity=quantity)
    else:
        # Validate caller inputs consistently even when a legacy snapshot has no levels.
        calculate_book_sweep([], side=side, quantity=quantity)
    return result


@dataclass(frozen=True)
class ReportWindow:
    label: str
    days: float

    @property
    def key(self) -> str:
        return self.label.lower()


@dataclass(frozen=True)
class HistoryCoverage:
    """Authentic observation coverage inside a requested display window."""

    first_observation_at: datetime | None
    last_observation_at: datetime | None
    observation_count: int


@dataclass(frozen=True)
class PriceActionHistory:
    """Completed trades and raw coverage facts for a static price chart."""

    item_code: str
    window_days: int
    window_start: datetime | None
    window_end: datetime | None
    trades: tuple[dict[str, Any], ...]
    coverage: HistoryCoverage


def parse_report_window(value: str) -> ReportWindow:
    normalized = value.strip().upper()
    if normalized not in SUPPORTED_REPORT_WINDOWS:
        allowed = ", ".join(SUPPORTED_REPORT_WINDOWS)
        raise ValueError(f"Unsupported report window {value!r}. Expected one of: {allowed}.")

    if normalized.endswith("D"):
        return ReportWindow(label=normalized, days=int(normalized[:-1]))
    return ReportWindow(label=normalized, days=365)


def is_report_market_item(item: object, as_of: datetime) -> bool:
    """Keep Wooden Case in historical reports up to its removal."""
    return (
        str(item).strip().casefold() not in {"woodencase", "wooden case"}
        or _as_utc(as_of).timestamp() < WOODEN_CASE_REMOVAL_EPOCH
    )


def load_market_rows(
    store: MarketStore,
    *,
    windows: list[str] | tuple[str, ...] | None = None,
    lookback_days: float | None = None,
    now: datetime | None = None,
    context: ReportContext | None = None,
    forecast_horizon_hours: float = 24.0,
    forecast_target_max_lag_hours: float = 6.0,
    forecast_min_samples: int = 30,
    requested_backtest_start: datetime | None = None,
    forecast_quantity: float = 1.0,
    min_tick: float = 0.001,
    flip_assumptions: FlipAssumptions | None = None,
    progress: ProgressReporter | None = None,
) -> list[dict[str, Any]]:
    if lookback_days is not None and lookback_days < 0:
        raise ValueError("lookback_days cannot be negative.")

    progress = progress or ProgressReporter()
    report_windows = _resolve_windows(windows, lookback_days)
    context = context or store.resolve_report_context(now)
    now = context.analysis_as_of
    if now is None:
        return []
    backtest_start = forecast_backtest_start(now, requested_backtest_start)
    assumptions = flip_assumptions or FlipAssumptions(
        quantity=forecast_quantity,
        forecast_horizon_hours=forecast_horizon_hours,
    )
    since_epochs = {
        window.label: (now - timedelta(days=window.days)).timestamp()
        for window in report_windows
    }
    display_since_epoch = (now - timedelta(days=DISPLAY_HISTORY_DAYS)).timestamp()
    earliest_since_epoch = min(*since_epochs.values(), display_since_epoch)

    progress.detail("Loading latest prices, order books, and production points")
    latest_prices = store.latest_price_observations()
    latest_books = store.latest_order_book_observations()
    production_points = store.item_production_points()

    rows: list[dict[str, Any]] = []
    codes = [
        code for code in store.item_codes(transaction_type="trading")
        if is_report_market_item(code, now)
    ]
    for item_number, item_code in enumerate(codes, 1):
        progress.detail(f"{_display_name(item_code)}: item {item_number}/{len(codes)}; history since epoch {earliest_since_epoch}")
        trades = progress.call(f"{item_code}: transaction history", store.transactions_for_window, item_code, earliest_since_epoch, end=context.window_end_exclusive)
        price_observations = progress.call(f"{item_code}: price history", store.price_observations_for_window, item_code, earliest_since_epoch, end=context.window_end_exclusive)
        order_observations = progress.call(f"{item_code}: order history", store.order_book_observations_for_window, item_code, earliest_since_epoch, end=context.window_end_exclusive)
        latest_price = latest_prices.get(item_code, {})
        latest_book = latest_books.get(item_code, {})

        last_trade_price = _latest_trade_price(trades)
        quote_price = _latest_quote_price(price_observations, latest_price)
        mid_price = _mid_price(latest_book)
        current_price = last_trade_price
        quote_gap_pct = _quote_gap_pct(last_trade_price, quote_price)
        depth_imbalance_pct = _depth_imbalance_pct(latest_book)

        row: dict[str, Any] = {
            "item_name": _display_name(item_code),
            "item_code": item_code,
            "production_points": production_points.get(item_code),
            "latest_price": current_price,
            "latest_price_observed_at": latest_price.get("observed_at"),
            "latest_bid": latest_book.get("best_bid"),
            "latest_ask": latest_book.get("best_ask"),
            "latest_spread": latest_book.get("spread_abs"),
            "latest_spread_pct": latest_book.get("spread_pct"),
            "bid": latest_book.get("best_bid"),
            "ask": latest_book.get("best_ask"),
            "last_trade_price": last_trade_price,
            "quote_price": quote_price,
            "mid_price": mid_price,
            "current_price": current_price,
            "quote_gap_pct": quote_gap_pct,
            "latest_depth_imbalance_pct": depth_imbalance_pct,
            "depth_imbalance_pct": depth_imbalance_pct,
        }

        progress.detail(f"{item_code}: calculating window statistics and trends")
        window_stats: dict[str, dict[str, Any]] = {}
        for window in report_windows:
            stats = _window_stats(
                trades=_rows_since(trades, since_epochs[window.label], "created_at_epoch"),
                prices=_rows_since(price_observations, since_epochs[window.label], "observed_at_epoch"),
                orders=_rows_since(order_observations, since_epochs[window.label], "observed_at_epoch"),
                latest_price=quote_price,
                latest_book=latest_book,
                last_trade_price=last_trade_price,
                quote_price=quote_price,
                mid_price=mid_price,
                quote_gap_pct=quote_gap_pct,
                depth_imbalance_pct=depth_imbalance_pct,
            )
            window_stats[window.label] = stats
            _add_flattened_window_stats(row, window, stats)

        row["windows"] = window_stats
        trend_history = _rows_since(trades, display_since_epoch, "created_at_epoch")
        trend_path_90d = _daily_last_trade_prices(trend_history)
        trend_coverage = _history_coverage(trend_path_90d)
        row["trend_path_90d"] = trend_path_90d
        row["trend_path_90d_start_epoch"] = display_since_epoch
        row["trend_path_90d_end_epoch"] = now.timestamp()
        row["trend_path_90d_first_observation_epoch"] = _epoch_or_none(
            trend_coverage.first_observation_at
        )
        row["trend_path_90d_last_observation_epoch"] = _epoch_or_none(
            trend_coverage.last_observation_at
        )
        row["trend_path_90d_observation_count"] = trend_coverage.observation_count
        row["trend_path_30d"] = (
            _daily_last_trade_prices(_rows_since(trades, since_epochs["30D"], "created_at_epoch"))
            if "30D" in since_epochs
            else []
        )
        row["trend_path_30d_start_epoch"] = since_epochs.get("30D")
        row["trend_path_30d_end_epoch"] = now.timestamp() if "30D" in since_epochs else None
        _add_legacy_metric_fields(row, report_windows, window_stats)
        progress.detail(f"{item_code}: window statistics and trends completed")
        forecast = progress.call(f"{item_code}: forecast", _evaluate_item_forecast,
            store,
            progress=progress,
            context=context,
            item_code=item_code,
            report_history=(earliest_since_epoch, trades),
            backtest_start=backtest_start,
            horizon_hours=assumptions.forecast_horizon_hours,
            target_max_lag_hours=forecast_target_max_lag_hours,
            min_samples=forecast_min_samples,
            quantity=assumptions.quantity,
            min_tick=min_tick,
        )
        row.update({
            **progress.call(
                f"{item_code}: trade-price backtest", _trade_price_backtest,
                trades, backtest_start, now, assumptions.forecast_horizon_hours, min_tick,
            ),
            "forecast_backtest_start": backtest_start.isoformat(),
            "forecast_backtest_end": now.isoformat(),
            "forecast_model_version": forecast.model_version,
            "forecast_horizon_hours": forecast.horizon_hours,
            "forecast_candidate_samples": forecast.candidate_samples,
            "forecast_evaluable_samples": forecast.evaluable_samples,
            "forecast_execution_evaluable_samples": forecast.execution_evaluable_samples,
            "forecast_up_predictions": forecast.up_predictions,
            "forecast_down_predictions": forecast.down_predictions,
            "forecast_correct_predictions": forecast.correct_predictions,
            "forecast_accuracy_pct": forecast.accuracy_pct,
            "forecast_baseline_accuracy_pct": forecast.baseline_accuracy_pct,
            "forecast_median_future_bid_return_pct": forecast.median_future_bid_return_pct,
            "forecast_p10_future_bid_return_pct": forecast.p10_future_bid_return_pct,
            "forecast_p90_future_bid_return_pct": forecast.p90_future_bid_return_pct,
            "forecast_gross_flip_return_p10_pct": forecast.gross_flip_return_p10_pct,
            "forecast_gross_flip_return_median_pct": forecast.gross_flip_return_median_pct,
            "forecast_gross_flip_return_p90_pct": forecast.gross_flip_return_p90_pct,
            "forecast_current_signal": forecast.current_signal,
            "forecast_current_reason_codes": ", ".join(forecast.current_reason_codes),
            "forecast_evidence": forecast.evidence_label,
            "forecast_current_observed_at": forecast.current_observed_at,
        })
        snapshot = store.latest_order_book_with_levels(item_code)
        snapshot_at = str(snapshot["observed_at"]) if snapshot is not None else None
        quote_age_minutes = None
        entry_sweep = None
        exit_sweep = None
        asks = None
        best_bid = None
        best_ask = None
        row["order_book"] = None
        if snapshot is not None:
            best_bid = snapshot.get("best_bid")
            best_ask = snapshot.get("best_ask")
            observed = datetime.fromtimestamp(int(snapshot["observed_at_epoch"]), tz=timezone.utc)
            quote_age_minutes = (now - observed).total_seconds() / 60
            if snapshot.get("levels_available"):
                bids = snapshot.get("bids", ())
                asks = snapshot.get("asks", ())
                entry_sweep = calculate_book_sweep(asks, side="buy", quantity=assumptions.quantity)
                exit_sweep = calculate_book_sweep(bids, side="sell", quantity=assumptions.quantity)
                book_summary = summarize_order_book(bids=bids, asks=asks)
                row["order_book"] = asdict(book_summary)
        opportunity = calculate_flip_opportunity({
            "item_code": item_code,
            "item_name": row["item_name"],
            "snapshot_at": snapshot_at,
            "quote_age_minutes": quote_age_minutes,
            "best_bid": best_bid,
            "best_ask": best_ask,
            "asks": asks,
            "entry_sweep": entry_sweep,
            "min_tick": min_tick,
            "forecast_signal": forecast.current_signal,
            "forecast_evidence": forecast.evidence_label,
            "forecast_samples": forecast.evaluable_samples,
            "gross_flip_return_p10_pct": forecast.gross_flip_return_p10_pct,
            "gross_flip_return_median_pct": forecast.gross_flip_return_median_pct,
            "gross_flip_return_p90_pct": forecast.gross_flip_return_p90_pct,
        }, assumptions)
        row.update(opportunity_fields(opportunity))
        guidance_window = next(
            (window for window in report_windows if window.label == "7D"),
            report_windows[0],
        )
        guidance_stats = window_stats[guidance_window.label]
        guidance = calculate_fair_value_guidance(
            fair_price=guidance_stats.get("vwap"),
            rich_exit_price=guidance_stats.get("price_p90"),
            price_p10=guidance_stats.get("price_p10"),
            price_p25=guidance_stats.get("price_p25"),
            market_state=guidance_stats.get("tendency_labels"),
            executable_ask_vwap=entry_sweep.average_price if entry_sweep is not None else None,
            executable_bid_vwap=exit_sweep.average_price if exit_sweep is not None else None,
            entry_fully_filled=bool(entry_sweep and entry_sweep.fully_filled),
            exit_fully_filled=bool(exit_sweep and exit_sweep.fully_filled),
            assumptions=assumptions,
        )
        row.update(guidance_fields(guidance))
        row.update({
            "guide_entry_slippage_pct": entry_sweep.slippage_pct if entry_sweep and entry_sweep.fully_filled else None,
            "guide_exit_slippage_pct": exit_sweep.slippage_pct if exit_sweep and exit_sweep.fully_filled else None,
            "guide_entry_filled_quantity": entry_sweep.filled_quantity if entry_sweep else None,
            "guide_exit_filled_quantity": exit_sweep.filled_quantity if exit_sweep else None,
        })
        row.update(calculate_short_term_guidance(
            guidance, quote_age_minutes=quote_age_minutes, assumptions=assumptions,
        ))
        rows.append(row)
        progress.detail(f"{item_code}: guidance completed; {item_number}/{len(codes)} goods prepared")

    return rows


def opportunity_fields(opportunity: object) -> dict[str, Any]:
    values = asdict(opportunity)  # type: ignore[arg-type]
    return {
        "flip_reason_codes": ",".join(values.pop("reason_codes")),
        **{f"flip_{key}": value for key, value in values.items() if key not in {"item_code", "item_name"}},
    }


def guidance_fields(guidance: FairValueGuidance) -> dict[str, Any]:
    return {f"guide_{key}": value for key, value in asdict(guidance).items()}


def load_chart_trades(
    store: MarketStore,
    *,
    item_code: str,
    window: str,
    now: datetime | None = None,
    context: ReportContext | None = None,
) -> list[dict[str, Any]]:
    report_window = parse_report_window(window)
    context = context or store.resolve_report_context(now)
    now = context.analysis_as_of
    if now is None:
        return []
    since_epoch = (now - timedelta(days=report_window.days)).timestamp()
    return _chart_trades_from_rows(store.transactions_for_window(item_code, since_epoch, end=context.window_end_exclusive))


def load_chart_data(
    store: MarketStore,
    *,
    item_code: str,
    window: str,
    now: datetime | None = None,
    context: ReportContext | None = None,
) -> dict[str, Any]:
    report_window = parse_report_window(window)
    context = context or store.resolve_report_context(now)
    now = context.analysis_as_of
    if now is None:
        return {"item_code": item_code, "window": report_window.label, "trades": [], "spread_observations": []}
    since_epoch = (now - timedelta(days=report_window.days)).timestamp()
    trades = _chart_trades_from_rows(store.transactions_for_window(item_code, since_epoch, end=context.window_end_exclusive))
    spread_observations = [
        {
            "item_code": row["item_code"],
            "observed_at": row["observed_at"],
            "observed_at_epoch": row["observed_at_epoch"],
            "bid": row["best_bid"],
            "ask": row["best_ask"],
            "spread": row["spread_abs"],
            "spread_pct": row["spread_pct"],
        }
        for row in store.order_book_observations_for_window(item_code, since_epoch, end=context.window_end_exclusive)
        if row.get("spread_abs") is not None
    ]
    return {
        "item_code": item_code,
        "window": report_window.label,
        "trades": trades,
        "spread_observations": spread_observations,
    }


def load_highlight_trade_history(
    store: MarketStore,
    *,
    item_codes: Iterable[str],
    now: datetime | None = None,
    context: ReportContext | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Load at most the trailing display window of completed trades for highlights."""
    context = context or store.resolve_report_context(now)
    now = context.analysis_as_of
    if now is None:
        return {}
    since_epoch = (now - timedelta(days=HIGHLIGHT_HISTORY_DAYS)).timestamp()
    histories: dict[str, list[dict[str, Any]]] = {}
    for item_code in dict.fromkeys(item_codes):
        storage_code = str(item_code).strip()
        if not storage_code:
            continue
        rows = store.transactions_for_window(storage_code, since_epoch, end=context.window_end_exclusive)
        if not rows and storage_code != storage_code.lower():
            rows = store.transactions_for_window(storage_code.lower(), since_epoch, end=context.window_end_exclusive)
        histories[storage_code.lower()] = _chart_trades_from_rows(rows)
    return histories


def load_price_action_history(
    store: MarketStore,
    *,
    item_code: str,
    now: datetime | None = None,
    context: ReportContext | None = None,
    window_days: int = 30,
    interval: str = "4h",
) -> PriceActionHistory:
    """Load available trades from the first candle's opening through now."""
    if window_days <= 0:
        raise ValueError("Item chart window_days must be positive.")
    context = context or store.resolve_report_context(now)
    window_end = context.analysis_as_of
    if window_end is None:
        return PriceActionHistory(item_code.lower(), window_days, None, None, (), _history_coverage([]))
    window_start = price_action_candle_start(
        window_end - timedelta(days=window_days), interval=interval,
    ).to_pydatetime()
    rows = store.transactions_for_window(item_code, window_start.timestamp(), end=context.window_end_exclusive)
    if not rows and item_code != item_code.lower():
        rows = store.transactions_for_window(item_code.lower(), window_start.timestamp(), end=context.window_end_exclusive)
    trades = _chart_trades_from_rows(rows)
    return PriceActionHistory(
        item_code=item_code.lower(),
        window_days=window_days,
        window_start=window_start,
        window_end=window_end,
        trades=tuple(trades),
        coverage=_history_coverage(trades),
    )


def _resolve_windows(
    windows: list[str] | tuple[str, ...] | None,
    lookback_days: float | None,
) -> list[ReportWindow]:
    if windows is not None:
        if not windows:
            raise ValueError("At least one report window is required.")
        return [parse_report_window(window) for window in windows]

    if lookback_days is not None:
        return [_window_from_days(lookback_days)]

    return [parse_report_window(window) for window in DEFAULT_REPORT_WINDOWS]


def _chart_trades_from_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "item_code": row["item_code"],
            "created_at": row["created_at"],
            "created_at_epoch": row["created_at_epoch"],
            "price": row["unit_price"],
            "quantity": row["quantity"],
            "value": row["money"],
            "transaction_type": row["transaction_type"],
        }
        for row in rows
        if row.get("unit_price") is not None
    ]


def _history_coverage(observations: Iterable[dict[str, Any]]) -> HistoryCoverage:
    timestamps = sorted(
        _source_epoch(observation, "created_at", "created_at_epoch") if observation.get("created_at") else float(timestamp)
        for observation in observations
        if (timestamp := observation.get("created_at_epoch", observation.get("timestamp"))) is not None
    )
    if not timestamps:
        return HistoryCoverage(None, None, 0)
    return HistoryCoverage(
        datetime.fromtimestamp(timestamps[0], tz=timezone.utc),
        datetime.fromtimestamp(timestamps[-1], tz=timezone.utc),
        len(timestamps),
    )


def _epoch_or_none(value: datetime | None) -> float | None:
    return value.timestamp() if value is not None else None


def _window_from_days(days: float) -> ReportWindow:
    if days <= 0:
        return ReportWindow(label="0D", days=0)
    day_count = float(days)
    if day_count.is_integer():
        label = f"{int(day_count)}D"
    else:
        label = f"{day_count:g}D"
    return ReportWindow(label=label, days=day_count)


def _window_stats(
    *,
    trades: list[dict[str, Any]],
    prices: list[dict[str, Any]],
    orders: list[dict[str, Any]],
    latest_price: float | None,
    latest_book: dict[str, Any],
    last_trade_price: float | None = None,
    quote_price: float | None = None,
    mid_price: float | None = None,
    quote_gap_pct: float | None = None,
    depth_imbalance_pct: float | None = None,
) -> dict[str, Any]:
    priced_trades = [trade for trade in trades if trade.get("unit_price") is not None]
    trade_prices = [float(trade["unit_price"]) for trade in priced_trades]
    distinct_trade_timestamps = {
        trade.get("created_at_epoch", trade.get("created_at"))
        for trade in priced_trades
        if trade.get("created_at_epoch", trade.get("created_at")) is not None
    }
    volume = _sum_numeric(trade.get("quantity") for trade in trades)
    traded_value = _sum_numeric(trade.get("money") for trade in trades)
    vwap_quantity = _sum_numeric(
        trade.get("quantity")
        for trade in priced_trades
        if _positive_number(trade.get("quantity"))
    )
    vwap_value = _sum_numeric(
        (float(trade["unit_price"]) * float(trade["quantity"]))
        for trade in priced_trades
        if _positive_number(trade.get("quantity"))
    )

    open_price = float(priced_trades[0]["unit_price"]) if priced_trades else None
    close_price = float(priced_trades[-1]["unit_price"]) if priced_trades else None
    percent_change = (
        (close_price - open_price) / open_price * 100
        if (
            len(priced_trades) >= 2
            and len(distinct_trade_timestamps) >= 2
            and open_price is not None
            and close_price is not None
            and open_price > 0
        )
        else None
    )
    spread_pct = _number_or_none(latest_book.get("spread_pct"))
    average_price = (sum(trade_prices) / len(trade_prices)) if trade_prices else None
    current_price = last_trade_price
    rolling_average = _rolling_average(trade_prices, fallback=average_price)
    median_price, price_p10, price_p25, price_p90 = _price_percentiles(trade_prices)
    stable_range_pct = (
        (price_p90 - price_p10) / median_price * 100
        if price_p10 is not None and price_p90 is not None and median_price is not None and median_price > 0
        else None
    )
    stable_fair_price = _weighted_average(
        [
            (stats_price, weight)
            for stats_price, weight in [
                ((vwap_value / vwap_quantity) if vwap_quantity > 0 else None, 0.50),
                (median_price, 0.30),
                (rolling_average, 0.20),
            ]
            if stats_price is not None
        ],
        fallback=None,
    )
    bid_depth = _number_or_none(latest_book.get("bid_depth")) or 0.0
    ask_depth = _number_or_none(latest_book.get("ask_depth")) or 0.0
    total_depth = bid_depth + ask_depth
    depth_imbalance_pct = ((bid_depth - ask_depth) / total_depth * 100) if total_depth > 0 else None
    distance_from_rolling_average = (
        close_price - rolling_average
        if close_price is not None and rolling_average is not None
        else None
    )
    distance_from_rolling_average_pct = (
        distance_from_rolling_average / rolling_average * 100
        if distance_from_rolling_average is not None and rolling_average is not None and rolling_average > 0
        else None
    )

    stats = {
        "trade_count": len(trades),
        "priced_trade_count": len(priced_trades),
        "distinct_trade_timestamp_count": len(distinct_trade_timestamps),
        "volume": volume,
        "traded_quantity": volume,
        "traded_value": traded_value,
        "min": min(trade_prices) if trade_prices else None,
        "max": max(trade_prices) if trade_prices else None,
        "average": average_price,
        "vwap": (vwap_value / vwap_quantity) if vwap_quantity > 0 else None,
        "median": median_price,
        "price_p10": price_p10,
        "price_p25": price_p25,
        "price_p90": price_p90,
        "stable_fair_price": stable_fair_price,
        "stable_range_pct": stable_range_pct,
        "open": open_price,
        "close": close_price,
        "change_abs": (
            close_price - open_price
            if open_price is not None and close_price is not None
            else None
        ),
        "percent_change": percent_change,
        "latest_price": current_price,
        "last_trade_price": last_trade_price,
        "quote_price": quote_price,
        "mid_price": mid_price,
        "current_price": current_price,
        "quote_gap_pct": quote_gap_pct,
        "latest_bid": latest_book.get("best_bid"),
        "latest_ask": latest_book.get("best_ask"),
        "latest_bid_depth": latest_book.get("bid_depth"),
        "latest_ask_depth": latest_book.get("ask_depth"),
        "latest_depth_imbalance_pct": depth_imbalance_pct,
        "depth_imbalance_pct": depth_imbalance_pct,
        "latest_spread": latest_book.get("spread_abs"),
        "latest_spread_pct": spread_pct,
        "average_spread": _average_numeric(order.get("spread_abs") for order in orders),
        "average_spread_pct": _average_numeric(order.get("spread_pct") for order in orders),
        "rolling_average": rolling_average,
        "distance_from_rolling_average": distance_from_rolling_average,
        "distance_from_rolling_average_pct": distance_from_rolling_average_pct,
    }
    stats["liquidity"] = calculate_liquidity_score(
        bid_depth=stats["latest_bid_depth"],
        ask_depth=stats["latest_ask_depth"],
        spread_pct=spread_pct,
    )
    tendency_labels = classify_tendency(
        open_price=stats["open"],
        close_price=stats["close"],
        min_price=stats["min"],
        max_price=stats["max"],
        average_price=stats["average"],
        rolling_average=stats["rolling_average"],
        trade_count=stats["trade_count"],
        volume=stats["volume"],
        spread_pct=stats["latest_spread_pct"],
        stable_range_pct=stats["stable_range_pct"],
    )
    stats["tendency"] = tendency_labels[0]
    stats["tendency_labels"] = ", ".join(tendency_labels)
    return stats


def _add_flattened_window_stats(row: dict[str, Any], window: ReportWindow, stats: dict[str, Any]) -> None:
    for key, value in stats.items():
        row[f"{key}_{window.key}"] = value


def _add_legacy_metric_fields(
    row: dict[str, Any],
    report_windows: list[ReportWindow],
    window_stats: dict[str, dict[str, Any]],
) -> None:
    metric_window = next((window for window in report_windows if window.label == "7D"), report_windows[0])
    stats = window_stats[metric_window.label]
    row["trades_7d"] = stats["trade_count"]
    row["high_7d"] = stats["max"]
    row["low_7d"] = stats["min"]
    row["open_7d"] = stats["open"]
    row["close_7d"] = stats["close"]


def _source_epoch(row, text_field, epoch_field):
    value = row.get(text_field)
    return (_as_utc(datetime.fromisoformat(value.replace("Z", "+00:00"))).timestamp()
            if value else float(row[epoch_field]))


def _rows_since(rows: list[dict[str, Any]], since_epoch: int, field: str) -> list[dict[str, Any]]:
    return [row for row in rows if _as_utc(datetime.fromisoformat(row["created_at" if field == "created_at_epoch" else "observed_at"].replace("Z", "+00:00"))).timestamp() >= since_epoch]


def _daily_last_trade_prices(trades: list[dict[str, Any]]) -> list[dict[str, float | int]]:
    """Return the last valid completed-trade price for each UTC day."""
    daily: dict[str, dict[str, float | int]] = {}
    for trade in trades:
        epoch = trade.get("created_at_epoch")
        price = _number_or_none(trade.get("unit_price"))
        if epoch is None or price is None or price <= 0:
            continue
        timestamp = _source_epoch(trade, "created_at", "created_at_epoch")
        day = datetime.fromtimestamp(timestamp, tz=timezone.utc).date().isoformat()
        previous = daily.get(day)
        if previous is None or timestamp >= previous["timestamp"]:
            daily[day] = {"timestamp": timestamp, "price": price}
    return sorted(daily.values(), key=lambda point: int(point["timestamp"]))


def _display_name(item_code: str) -> str:
    if item_code not in WE24_COMPONENTS:
        return item_code
    spaced = re.sub(r"(?<!^)(?=[A-Z])", " ", item_code).replace("_", " ").replace("-", " ")
    return spaced.title()


def _latest_trade_price(trades: list[dict[str, Any]]) -> float | None:
    for trade in reversed(trades):
        price = _number_or_none(trade.get("unit_price"))
        if price is not None:
            return price
    return None


def _latest_quote_price(price_observations: list[dict[str, Any]], latest_price: dict[str, Any]) -> float | None:
    if price_observations:
        for observation in reversed(price_observations):
            price = _number_or_none(observation.get("current_price"))
            if price is not None:
                return price
    return _number_or_none(latest_price.get("current_price"))


def _mid_price(latest_book: dict[str, Any]) -> float | None:
    bid = _number_or_none(latest_book.get("best_bid"))
    ask = _number_or_none(latest_book.get("best_ask"))
    if bid is None or ask is None:
        return None
    return (bid + ask) / 2


def _quote_gap_pct(last_trade_price: float | None, quote_price: float | None) -> float | None:
    if last_trade_price is None or quote_price is None or last_trade_price == 0:
        return None
    return (quote_price - last_trade_price) / last_trade_price * 100


def _depth_imbalance_pct(latest_book: dict[str, Any]) -> float | None:
    bid_depth = _number_or_none(latest_book.get("bid_depth")) or 0.0
    ask_depth = _number_or_none(latest_book.get("ask_depth")) or 0.0
    total_depth = bid_depth + ask_depth
    if total_depth <= 0:
        return None
    return (bid_depth - ask_depth) / total_depth * 100


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _sum_numeric(values: Iterable[object]) -> float:
    total = 0.0
    for value in values:
        number = _number_or_none(value)
        if number is not None:
            total += number
    return total


def _average_numeric(values: Iterable[object]) -> float | None:
    numbers = [number for value in values if (number := _number_or_none(value)) is not None]
    return sum(numbers) / len(numbers) if numbers else None


def _rolling_average(values: list[float], *, fallback: float | None) -> float | None:
    if not values:
        return fallback
    window = values[-min(len(values), 5):]
    return sum(window) / len(window)


def _price_percentiles(values: list[float]) -> tuple[float | None, ...]:
    if not values:
        return None, None, None, None
    ordered = sorted(values)
    return tuple(_percentile_from_sorted(ordered, percentile) for percentile in (50, 10, 25, 90))


def _percentile_from_sorted(ordered: list[float], percentile: float) -> float:
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * percentile / 100
    lower_index = int(rank)
    upper_index = min(lower_index + 1, len(ordered) - 1)
    fraction = rank - lower_index
    return ordered[lower_index] + (ordered[upper_index] - ordered[lower_index]) * fraction


def _weighted_average(values: list[tuple[float, float]], *, fallback: float | None) -> float | None:
    total_weight = sum(weight for _, weight in values if weight > 0)
    if total_weight <= 0:
        return fallback
    return sum(value * weight for value, weight in values if weight > 0) / total_weight


def _number_or_none(value: object) -> float | None:
    if value is None:
        return None
    if not isinstance(value, (str, int, float)):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _positive_number(value: object) -> bool:
    number = _number_or_none(value)
    return number is not None and number > 0


def _positive_float(value: object) -> float | None:
    number = _number_or_none(value)
    if number is None or not math.isfinite(number) or number <= 0:
        return None
    return number


def _participant_trade_input(source: dict) -> dict:
    """Shape normalized facts only; current contracts verify no money or lineage.

    Legacy REAL projections are intentionally not promoted to exact source money.
    Field presence is kept on exports, including structural equipment nulls.
    """
    presence = {field["field_path"]: bool(field["is_null"]) for field in source["presence"]}
    equipment = dict(source["equipment"][0]) if source["equipment"] else None
    if equipment is not None:
        equipment.pop("transaction_id", None)
        equipment["stats"] = ({stat["skill_code"]: stat["value_decimal"] for stat in source["stats"]}
            if source["stats"] or presence.get("equipment.skills") is False else None)
    return {"id": source["id"], "created_at": source["created_at"],
        "transaction_type": source["transaction_type"], "item_code": source["item_code"],
        "money": source["money_decimal"], "quantity": source["quantity_decimal"],
        "money_precision": source["money_precision"], "quantity_precision": source["quantity_precision"],
        "normalization_status": source["normalization_status"],
        "participants": {p["side"]: {kind + "_id": p[kind + "_id"]
            for kind in ("user", "mu", "country", "party")} for p in source["participants"]},
        "equipment": equipment, "presence": presence}


def _empty_participant_report(context: ReportContext, mode: str) -> dict:
    return {"as_of": None, "window_start": None, "entities": [], "rankings": {}, "coverage": {}, "sources": {}, "source_coverage": {}, "limitations": ["No stored market data"], "method": "unavailable", "accounting_mode": mode, "accounting_status": "not_calculated", "turnover_basis": "source-money", "context": context.to_dict()}


def load_participant_report(store: MarketStore, *, as_of: datetime | None = None, context: ReportContext | None = None, batch_size: int = 500, verbose: bool = False, progress: ProgressReporter | None = None, accounting_mode: str | None = None) -> dict:
    """Offline activity read model; mode overrides context, otherwise inherits it."""
    from .metrics import calculate_participant_rankings, participant_utc
    context = context or store.resolve_report_context(as_of)
    mode = context.accounting_mode if accounting_mode is None else accounting_mode
    if mode not in ("window", "full-fifo"):
        raise ValueError("Unsupported participant accounting mode")
    context = replace(context, accounting_mode=mode)
    as_of = context.analysis_as_of
    if as_of is None:
        return _empty_participant_report(context, mode)
    as_of = participant_utc(as_of)
    start = as_of - timedelta(days=7)
    progress = progress or ProgressReporter()
    progress.detail("Reading participant coverage and normalization status")
    sources = store.market_sync_status()
    progress.detail(f"Reading participant {mode} activity and calculating rankings")
    iterator = store.iter_participant_history if mode == "full-fifo" else store.iter_participant_window
    with closing(iterator(start, context.window_end_exclusive, batch_size=batch_size)) as history:
        def counted_trades():
            count = 0
            for count, row in enumerate(history, 1):
                if count == 1 or count % 5000 == 0:
                    progress.detail(f"Participant history: {count:,} rows processed", periodic=True)
                yield _participant_trade_input(row)
            progress.detail(f"Participant history: {count:,} rows read; finalizing rankings")
        trades = counted_trades()
        result = calculate_participant_rankings(trades, as_of=as_of, window_end_exclusive=context.window_end_exclusive, sources=sources, accounting_mode=mode)
        result["context"] = context.to_dict()
    progress.detail(f"Participant rankings: {len(result['entities']):,} entities; attaching cached display data")
    enrich_participant_display(store, result, verbose=verbose)
    return result


def resolve_player_identity(store: MarketStore, value: str) -> tuple[str | None, list[dict]]:
    """Exact cached/referenced ID precedes exact NOCASE cached names; no analysis."""
    value = value.strip()
    exact = store.entity_name("user", value)
    if exact is not None or store.has_entity_reference("user", value):
        return value, [exact or {"entity_id": value, "name": None}]
    candidates = store.find_users(value)
    return (candidates[0]["entity_id"] if len(candidates) == 1 else None), candidates


def resolve_mu_identity(store: MarketStore, value: str) -> tuple[str | None, list[dict]]:
    """Exact cached/referenced ID precedes exact NOCASE cached names; no analysis."""
    value = value.strip()
    exact = store.entity_name("mu", value)
    if exact is not None or store.has_entity_reference("mu", value):
        return value, [exact or {"entity_id": value, "name": None}]
    candidates = store.find_mu(value)
    return (candidates[0]["entity_id"] if len(candidates) == 1 else None), candidates


def resolve_country_identity(store: MarketStore, value: str) -> tuple[str | None, list[dict]]:
    """Exact cached/referenced ID precedes exact NOCASE cached names; no analysis."""
    value = value.strip()
    exact = store.entity_name("country", value)
    if exact is not None or store.has_entity_reference("country", value):
        return value, [exact or {"entity_id": value, "name": None}]
    candidates = store.find_country(value)
    return (candidates[0]["entity_id"] if len(candidates) == 1 else None), candidates


def load_entity_activity(store: MarketStore, entity_kind: str, entity_id: str, *,
                         as_of: datetime | None = None, context: ReportContext | None = None,
                         accounting_mode: str | None = None, batch_size: int = 500,
                         verbose: bool = False, progress: ProgressReporter | None = None) -> dict:
    """Same participant/display contracts, one economic account, no leaderboards.

    Coverage describes reference candidates, not the entire market population.
    Cached identities and actors never override historical economic ownership.
    """
    from .metrics import calculate_entity_activity
    if entity_kind not in ("user", "mu", "country") or not entity_id.strip():
        raise ValueError("Expected user, mu or country and a nonempty entity ID")
    if not 1 <= batch_size <= 500:
        raise ValueError("batch_size must be between 1 and 500")
    context = context or store.resolve_report_context(as_of)
    mode = context.accounting_mode if accounting_mode is None else accounting_mode
    if mode not in ("window", "full-fifo"):
        raise ValueError("Unsupported participant accounting mode")
    context = replace(context, accounting_mode=mode)
    if context.analysis_as_of is None:
        result = _empty_participant_report(context, mode)
        result["rankings"] = {}
    else:
        with closing(store.iter_entity_activity(entity_kind, entity_id, context.window_start(),
                context.window_end_exclusive, accounting_mode=mode, batch_size=batch_size)) as rows:
            result = calculate_entity_activity((_participant_trade_input(row) for row in rows),
                as_of=context.analysis_as_of, window_end_exclusive=context.window_end_exclusive,
                sources=store.market_sync_status(), accounting_mode=mode,
                entity_kind=entity_kind, entity_id=entity_id)
        result["context"] = context.to_dict()
        enrich_participant_display(store, result, verbose=verbose)
    result.update(entity_kind=entity_kind, entity_id=entity_id, coverage_scope="entity-reference-candidates")
    return result


def select_player_summary(store: MarketStore, report: dict, value: str) -> tuple[dict | None, list[dict]]:
    """Compatibility selector for an already prepared report; CLI resolves first."""
    entity_id, candidates = resolve_player_identity(store, value)
    # Domain-only prepared reports can still address uncached IDs directly.
    entity_id = entity_id or (value.strip() if not candidates else None)
    summary = next((row for row in report["entities"]
                    if row["entity_kind"] == "user" and row["entity_id"] == entity_id), None)
    return summary, candidates


def displayed_identity_keys(report: dict) -> list[tuple[str, str]]:
    """Both published tables draw exclusively from these volume populations."""
    return list(dict.fromkeys((row["entity_kind"], row["entity_id"])
        for boards in report["rankings"].values() for row in boards["volume"]))


def enrich_participant_display(store: MarketStore, result: dict, *, verbose: bool = False) -> None:
    from .display_assets import asset_data_uri, bundled_item_display
    names = store.participant_names((row["entity_kind"], row["entity_id"]) for row in result["entities"])
    
    if verbose:
        citizenship_ids = set(c["citizenship_id"] for c in names.values() if c.get("citizenship_id"))
        print(f"[VERBOSE] enrich_participant_display: Found {len(citizenship_ids)} unique citizenship IDs: {citizenship_ids}")
        for kind_entity_id, cached in names.items():
            if cached.get("citizenship_id"):
                print(f"[VERBOSE] enrich_participant_display: {kind_entity_id[0]} {kind_entity_id[1]} has citizenship_id={cached['citizenship_id']}")
    
    countries = store.participant_names(("country", c["citizenship_id"])
        for c in names.values() if c.get("citizenship_id"))
    
    if verbose:
        print(f"[VERBOSE] enrich_participant_display: Loaded {len(countries)} country records")
        for country_key, country_data in countries.items():
            print(f"[VERBOSE] enrich_participant_display: Country {country_key[1]}: name={country_data.get('name')}, image_url={country_data.get('image_url', 'None')[:50] if country_data.get('image_url') else 'None'}...")
    
    equipment = bundled_item_display()
    assets = {}

    def image(url, verbose: bool = False):
        if url not in assets:
            cached = store.cached_asset(url) if url else None
            if verbose:
                print(f"[VERBOSE] image lookup: url={url[:50] if url else None}... cached={cached is not None}, status={cached.get('status') if cached else None}")
            assets[url] = (asset_data_uri(cached), cached or {})
        return assets[url]

    if verbose:
        print(f"[VERBOSE] enrich_participant_display: Processing equipment display")
    for code, metadata in store.equipment_display().items():
        src, cached = image(metadata["image_url"], verbose=verbose)
        equipment[code] = {**metadata, "image_src": src or equipment.get(code, {}).get("image_src")}
    # Decimal output projection copies ranking rows; attach the same dated cache
    # metadata to both aggregates and rankings, with no profile/network lookup.
    rows = list(result["entities"])
    rows.extend(row for boards in result["rankings"].values() for board in boards.values() for row in board)
    if verbose:
        print(f"[VERBOSE] enrich_participant_display: Processing {len(rows)} participant rows")
    for row in rows:
        cached = names.get((row["entity_kind"], row["entity_id"]), {})
        row["name"] = cached.get("name") or row["entity_id"]
        row["name_observed_at"] = cached.get("name_observed_at")
        src, asset = image(cached.get("image_url"), verbose=verbose)
        if not src and cached.get("image_cache_url"):
            src, asset = image(cached["image_cache_url"], verbose=verbose)
        label = {"user": "User", "mu": "Military unit", "country": "Country", "party": "Party"}.get(row["entity_kind"], "Entity")
        
        # Only process citizenship for users and MUs, not countries themselves
        if row["entity_kind"] in {"user", "mu"}:
            citizenship_id = cached.get("citizenship_id")
            citizenship = countries.get(("country", citizenship_id), {})
            
            if verbose:
                print(f"[VERBOSE] enrich_participant_display: {label} {row['entity_id']}: citizenship_id={citizenship_id}, citizenship_found={bool(citizenship)}")
                if citizenship:
                    print(f"[VERBOSE] enrich_participant_display: {label} {row['entity_id']}: citizenship data keys={list(citizenship.keys())}")
                else:
                    print(f"[VERBOSE] enrich_participant_display: {label} {row['entity_id']}: NO CITIZENSHIP DATA FOUND for citizenship_id={citizenship_id}")
            
            if citizenship:
                if verbose:
                    print(f"[VERBOSE] enrich_participant_display: Processing citizenship {citizenship.get('name')} for {label} {row['entity_id']}")
                flag, _ = image(citizenship.get("image_url"), verbose=verbose)
                if not flag:
                    flag, _ = image(citizenship.get("image_cache_url"), verbose=verbose)
                if verbose:
                    print(f"[VERBOSE] enrich_participant_display: Citizenship flag result: {bool(flag)} for {citizenship.get('name')}")
            else:
                flag = None
                if verbose:
                    print(f"[VERBOSE] enrich_participant_display: No citizenship data, flag will be None for {label} {row['entity_id']}")
        else:
            # Countries and parties don't have citizenships
            flag = None
            citizenship = {}
            if verbose and row["entity_kind"] == "country":
                print(f"[VERBOSE] enrich_participant_display: {label} {row['entity_id']} - skipping citizenship (countries don't have citizenships)")
        row["identity"] = {"level": cached.get("level"),
            "citizenship_id": cached.get("citizenship_id"),
            "citizenship_name": citizenship.get("name"), "citizenship_image_src": flag,"entity_kind": row["entity_kind"], "entity_id": row["entity_id"],
            "display_name": cached.get("name") or f"{label} {row['entity_id']}",
            "name_observed_at": cached.get("name_observed_at"),
            "lookup_status": cached.get("lookup_status", "not_cached"),
            "profile_attempted_at": cached.get("lookup_attempted_at"),
            "prestige": bool(cached.get("prestige", 0)),
            "image_src": src, "image_status": ("stale" if src and (
                asset.get("source_url") != cached.get("image_url") or asset.get("status") != "ok")
                else asset.get("status", "not_available")),
            "image_source_url": asset.get("source_url"), "image_sha256": asset.get("sha256"),
            "image_width": asset.get("width"), "image_height": asset.get("height"),
            "image_observed_at": asset.get("observed_at"), "country_code": cached.get("country_code")}
        for categories in [*row["categories"].values(), row["top_buy"], row["top_sell"]]:
            for category in categories:
                category["display"] = equipment.get(category["item_code"], {})
        # Also enrich the new item_categories and top_items
        for item in row.get("item_categories", []):
            item["display"] = equipment.get(item["item_code"], {})
        for item in row.get("top_items", []):
            item["display"] = equipment.get(item["item_code"], {})


def iter_equipment_sale_details(store: MarketStore, *, as_of: datetime | None = None, context: ReportContext | None = None, batch_size: int = 500, progress: ProgressReporter | None = None):
    """Separate streamed sale-detail export input, with no commodity signals.

    Each row includes its own condition/full stats and actor/source references.
    Flatten stats into a companion normalized export in the rendering layer.
    No identity, fee or acquisition evidence is invented by this adapter.
    """
    context = context or store.resolve_report_context(as_of)
    as_of = context.analysis_as_of
    if as_of is None:
        return
    as_of = participant_utc(as_of)
    for count, source in enumerate(store.iter_equipment_sales(context.window_start(), context.window_end_exclusive, batch_size=batch_size), 1):
        if progress and (count == 1 or count % 5000 == 0):
            progress.detail(f"Equipment sales: {count:,} rows processed", periodic=True)
        result = _participant_trade_input(source)
        result.update(as_of=as_of, window_end_exclusive=context.window_end_exclusive, boundary_mode=context.boundary_mode, window_start=as_of - timedelta(days=7),
                      net_realized_pnl=None, basis_status="unverified_equipment_lineage",
                      fee_status="unverified", money_basis="source-money")
        yield result


# Dismantle yield, Craft Random scrap input, Craft Random steel input.
# Source: https://warera-toolkit.vercel.app/dismantle_calculator
_EQUIPMENT_PRICING_RECIPES = {
    "common": (6, 6, 1),
    "uncommon": (18, 18, 2),
    "rare": (54, 54, 4),
    "epic": (162, 162, 8),
    "legendary": (486, 486, 16),
    "mythic": (1460, 1460, 32),
}


def _equipment_decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _equipment_material_quote(book: dict | None, side: str, as_of: datetime | None) -> dict:
    if book is None or as_of is None:
        return {"price": None, "quantity": None, "observed_at": None, "age_seconds": None}
    price = _equipment_decimal(book[f"best_{side}"])
    if price is not None and price <= 0:
        price = None
    observed_at = book["observed_at"]
    levels = book[f"{side}s"]
    quantity = sum(
        (Decimal(str(level["quantity"])) for level in levels if Decimal(str(level["price"])) == price),
        start=Decimal(0),
    )
    return {
        "price": price,
        "quantity": quantity or None,
        "observed_at": observed_at,
        "age_seconds": (as_of - participant_utc(observed_at)).total_seconds(),
    }


def build_equipment_pricing(
    store: MarketStore,
    context: ReportContext,
    *,
    equipment_details: Iterable[dict] | None = None,
) -> dict:
    """Prepare equipment prices and the completed sales behind them."""
    from .display_assets import bundled_equipment_display, bundled_item_display

    catalog = bundled_equipment_display(include_images=False)
    weapons = {
        code: item for code, item in bundled_item_display(include_images=False).items()
        if item.get("item_type") == "weapon"
    }
    catalog.update(weapons)
    slots = {
        "helmet": "Helmets", "chest": "Chest armor", "gloves": "Gloves",
        "pants": "Trousers", "boots": "Boots", "weapon": "Weapons",
    }
    rarities = []
    for item_code, metadata in catalog.items():
        slot = "weapon" if item_code in weapons else item_code.rstrip("0123456789")
        rarity = metadata["rarity"]
        recovered, craft_scraps, craft_steel = _EQUIPMENT_PRICING_RECIPES[rarity]
        rarities.append({
            "item_code": item_code, "rarity": rarity, "tier": metadata["tier"],
            "slot": slots[slot],
            "scraps_recovered": recovered,
            "random_craft_scraps": craft_scraps,
            "random_craft_steel": craft_steel,
        })
    slot_order = {label: index for index, label in enumerate(slots.values())}
    rarities.sort(key=lambda item: (slot_order[item["slot"]], item["tier"], item["item_code"]))
    rarity_by_code = {item["item_code"]: item["rarity"] for item in rarities}
    window_end = context.window_end_exclusive
    as_of = context.analysis_as_of
    scraps = store.latest_order_book_with_levels("scraps", end=window_end) if window_end is not None else None
    steel = store.latest_order_book_with_levels("steel", end=window_end) if window_end is not None else None
    quotes = {
        "scraps_bid": _equipment_material_quote(scraps, "bid", as_of),
        "scraps_ask": _equipment_material_quote(scraps, "ask", as_of),
        "steel_ask": _equipment_material_quote(steel, "ask", as_of),
    }

    if equipment_details is None:
        equipment_details = iter_equipment_sale_details(store, context=context)
    sales = []
    for sale in equipment_details:
        equipment = sale["equipment"] or {}
        item_code = equipment.get("equipment_code") or sale["item_code"]
        if item_code not in rarity_by_code:
            continue
        state = _equipment_decimal(equipment.get("state"))
        max_state = _equipment_decimal(equipment.get("max_state"))
        if state is None or state <= 0 or state != max_state:
            continue
        stats = {code: _equipment_decimal(value) for code, value in (equipment.get("stats") or {}).items()}
        price = _equipment_decimal(sale["money"])
        if not stats or None in stats.values() or price is None or price <= 0:
            continue
        sales.append({
            "id": sale["id"], "created_at": sale["created_at"], "item_code": item_code,
            "rarity": rarity_by_code[item_code], "stats": stats, "state": state,
            "max_state": max_state, "price": price,
        })
    return {
        "window_start": context.window_start(),
        "window_end": as_of,
        "window_end_exclusive": window_end,
        "rarities": rarities,
        "quotes": quotes,
        "rows": calculate_equipment_pricing(sales, rarities, quotes),
        "sales": sales,
    }
