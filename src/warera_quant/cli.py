from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
import math
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv

from .progress import ProgressReporter
from .api_client import WarEraApiClient
from .charts import (
    render_we24_chart,
    render_highlight_price_action_chart,
)
from .config import ConfigError, load_config
from .csv_loader import load_market_csv
from .json_loader import market_json_to_dataframe
from .market_data import (
    build_equipment_pricing,
    build_we24_market_index,
    is_report_market_item,
    load_action_cost_results,
    load_price_action_history,
    load_market_rows,
    load_participant_report,
    resolve_player_identity,
    resolve_mu_identity,
    resolve_country_identity,
    load_entity_activity,
    displayed_identity_keys,
    enrich_participant_display,
    iter_equipment_sale_details,
    opportunity_fields,
)
from .report_context import ReportContext, resolve_context
from .market_store import MarketStore
from .metrics import (
    FlipAssumptions,
    calculate_flip_opportunity,
    calculate_metrics,
    classify_price_dislocations,
    meaningful_dislocation_item_codes,
    prepare_price_action_item,
    price_dislocation_fields,
    price_action_chart_filename,
    select_highlighted_items,
)
from .report import combine_market_rows_with_metrics, write_outputs, export_report_assets, format_player_summary, create_report_output_directory
from .sync import sync_market_data, refresh_display_cache
from .warera_api import WarEraMarketApi


def _refresh_participant_display(store, report, *, verbose=False, progress=None):
    """Complete the displayed population before attaching data for rendering."""
    if not report:
        return
    summary = refresh_display_cache(WarEraMarketApi(WarEraApiClient()), store,
        displayed_identity_keys(report), asset_dir=store.path.resolve().parent / "display-assets",
        max_profiles=100, max_assets=100, max_age_hours=0, force_refresh=True,
        equipment=False, verbose=verbose, progress=progress)
    if summary["errors"] or summary["deferred"]:
        raise RuntimeError("Participant display refresh incomplete: " + json.dumps(summary))
    enrich_participant_display(store, report, verbose=verbose)


def _parse_param(value: str) -> tuple[str, str]:
    if "=" not in value:
        raise argparse.ArgumentTypeError("API params must use KEY=VALUE format.")
    key, param_value = value.split("=", 1)
    key = key.strip()
    if not key:
        raise argparse.ArgumentTypeError("API param key cannot be empty.")
    return key, param_value


def _current_complete_utc_midnight(now: datetime) -> datetime:
    """Return the end boundary of the latest complete UTC calendar day."""
    current = now
    if current.tzinfo is None:
        raise ValueError("now must be timezone-aware.")
    return current.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)


def _handle_entity_summary(store: MarketStore, entity_kind: str, value: str, report_as_of: datetime | None,
                           accounting_mode: str, verbose: bool, quiet: bool) -> None:
    """Shared logic for player/mu/country summary commands."""
    entity_name = {"user": "Player", "mu": "MU", "country": "Country"}[entity_kind]
    progress = ProgressReporter(None if quiet else lambda message: print(message, flush=True), verbose=verbose)

    resolve_func = {"user": resolve_player_identity, "mu": resolve_mu_identity, "country": resolve_country_identity}[entity_kind]
    search_func = {"user": lambda api, v: api.search_users(v),
                   "mu": lambda api, v: api.search_mu(v),
                   "country": lambda api, v: api.search_country(v)}[entity_kind]

    entity_id, candidates = resolve_func(store, value)
    identity = None
    if entity_id is None and len(candidates) > 1:
        choices = "\n".join(f"  {row.get('name') or '(unnamed)'} - {row['entity_id']}" for row in candidates)
        raise SystemExit(f"{entity_name} name is ambiguous; rerun with an exact ID:\n{choices}")
    if entity_id is None:
        try:
            live_matches = search_func(WarEraMarketApi(WarEraApiClient()), value.strip())
        except Exception as exc:
            raise SystemExit(f"{entity_name} was not found in the local identity cache, and live WarEra name lookup failed: {exc}") from exc
        if len(live_matches) > 1:
            choices = "\n".join(f"  {item.name} - {item.entity_id}" for item in live_matches)
            raise SystemExit(f"{entity_name} name is ambiguous; rerun with an exact ID:\n{choices}")
        if not live_matches:
            raise SystemExit(f"{entity_name} not found in the cached identities or seven-day activity: {value}")
        identity = live_matches[0]
        entity_id = identity.entity_id
    report = load_entity_activity(store, entity_kind, entity_id, as_of=report_as_of,
        accounting_mode=accounting_mode, verbose=verbose, progress=progress)
    entity = next(iter(report["entities"]), None)
    if entity is None:
        name = identity.name if identity else (candidates[0].get("name") or entity_id)
        raise SystemExit(f"No observed seven-day activity for {name} ({entity_id}).")
    if identity is not None:
        entity = {**entity, "name": identity.name,
                  "identity": {**(entity.get("identity") or {}), "display_name": identity.name}}
    print(format_player_summary(report, entity))


def _parse_as_of(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("timezone required")
        return parsed.astimezone(timezone.utc)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("--as-of requires an ISO timestamp with UTC offset") from exc


def _parse_backtest_start(value: str) -> datetime:
    try:
        parsed = datetime.strptime(value, "%Y-%m-%d")
        if parsed.date().isoformat() != value:
            raise ValueError
        return parsed.replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("--forecast-backtest-start requires YYYY-MM-DD") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Generate a WarEra Market Guide report.")
    parser.add_argument("--csv", default="data/sample_market.csv", help="Input CSV with market fields.")
    parser.add_argument(
        "--config",
        default="marketguide.toml",
        help="TOML configuration path (default: marketguide.toml).",
    )
    parser.add_argument("--live", action="store_true", help="Fetch live WarEra market data from the API.")
    parser.add_argument("--migrate-db", action="store_true", help="Back up and migrate an existing database offline, then exit.")
    parser.add_argument("--market-sync-status", action="store_true", help="Show offline market ingestion progress and coverage, then exit.")
    parser.add_argument("--participant-accounting", choices=("window", "full-fifo"), default="window", help="Window activity (default) or explicit historical FIFO accounting.")
    summaries = parser.add_mutually_exclusive_group()
    summaries.add_argument("--player-summary", metavar="NAME_OR_ID", help="Print one player's seven-day market summary from SQLite, then exit.")
    summaries.add_argument("--mu-summary", metavar="NAME_OR_ID", help="Print one MU's seven-day market summary from SQLite, then exit.")
    summaries.add_argument("--country-summary", metavar="NAME_OR_ID", help="Print one country's seven-day market summary from SQLite, then exit.")
    parser.add_argument("--resume-market", action="store_true", help="Persist page-atomic cursors and resume an all-history resync; cursor validity is upstream-dependent.")
    parser.add_argument("--resync-market", action="store_true", help="Enrich both global market streams; requires --sync --history-scope 7d or all.")
    parser.add_argument("--history-scope", choices=("7d", "all"), help="Download scope for recent enrichment, independent of report windows.")
    parser.add_argument("--sync", action="store_true", help="Sync live WarEra market data into SQLite, then exit.")
    parser.add_argument(
        "--housekeeping",
        action="store_true",
        help="Prune and optionally compact the market database, then exit without syncing.",
    )
    parser.add_argument(
        "--market-db",
        default="data/warera_market.sqlite3",
        help="SQLite market database path used by live sync.",
    )
    parser.add_argument(
        "--transaction-backfill",
        action="store_true",
        help="With --live, ignore transaction high-water marks and backfill history while deduping.",
    )
    parser.add_argument(
        "--from-db",
        action="store_true",
        help="Load market rows from the local SQLite market DB instead of the sample CSV, without syncing live data.",
    )
    parser.add_argument("--api-endpoint", help="Fetch custom JSON records from this API endpoint instead of reading --csv.")
    parser.add_argument(
        "--api-param",
        action="append",
        default=[],
        type=_parse_param,
        metavar="KEY=VALUE",
        help="Query parameter for --api-endpoint. May be provided multiple times.",
    )
    parser.add_argument(
        "--api-records-path",
        help="Dot path to the list of records inside the custom API JSON, such as data.items.",
    )
    parser.add_argument(
        "--order-limit",
        type=int,
        default=100,
        help=(
            "Current order-book depth per item: fetch this many best bids and best asks "
            "(default and API maximum: 100). Does not limit transaction history."
        ),
    )
    parser.add_argument(
        "--history-pages",
        type=int,
        default=0,
        help="Maximum transaction pages per global stream. 0 means no page cap; normal sync stops at verified overlap or exhaustion.",
    )
    parser.add_argument("--lookback-days", type=float, default=7.0, help="Legacy --transaction-backfill download window (default: 7 days), independent of report windows and --history-scope.")
    parser.add_argument(
        "--min-tick",
        type=float,
        default=0.001,
        help="Positive minimum tradable price increment used by scoring and dislocation classification.",
    )
    parser.add_argument(
        "--forecast-horizon-hours",
        type=float,
        default=24.0,
        help="Forecast horizon in hours (default: 24).",
    )
    parser.add_argument(
        "--forecast-target-max-lag-hours",
        type=float,
        default=6.0,
        help="Maximum lateness for the first target observation in hours (default: 6).",
    )
    parser.add_argument(
        "--forecast-min-samples",
        type=int,
        default=30,
        help="Minimum directional samples required for evidence grading (default: 30).",
    )
    parser.add_argument(
        "--trade-quantity", type=float, default=1.0,
        help="Requested quantity for executable flip estimates.",
    )
    parser.add_argument(
        "--trade-fee-pct", type=float, default=0.0,
        help="Equipment-market fee percent per side. Commodity markets have no fee and must use 0.",
    )
    parser.add_argument(
        "--min-net-margin-pct", type=float, default=1.0,
        help="Minimum median net margin for a Potential flip.",
    )
    parser.add_argument(
        "--max-quote-age-minutes", type=float, default=30.0,
        help="Maximum quote age eligible for a trade verdict.",
    )
    parser.add_argument(
        "--exclude-item-code",
        action="append",
        default=[],
        help="Item code to exclude from --live mode. May be provided multiple times.",
    )
    parser.add_argument(
        "--min-interval",
        type=float,
        default=1.0,
        help="Minimum seconds between API requests.",
    )
    parser.add_argument("--output", default="output", help="Report output root (default: output).")
    parser.add_argument("--output-layout", choices=("runs", "direct"), default="runs",
                        help="Use a fresh timestamped subfolder per report (runs, default), or write directly to --output (direct).")
    parser.add_argument("--top", type=int, default=0, help="Legacy option; published reports retain every item regardless of this value.")
    parser.add_argument(
        "--table-pngs",
        action="store_true",
        help="Compatibility flag; all report PNG exports are now automatic.",
    )
    parser.add_argument(
        "--charts",
        action="store_true",
        help="Compatibility flag; DB-backed highlight charts are now automatic.",
    )
    parser.add_argument(
        "--all-price-action-charts",
        action="store_true",
        help="Export every chart-capable item under OUTPUT/charts/all/ without embedding them.",
    )
    parser.add_argument("--item-chart-days", type=int, default=30, help="Primary item display days, independent of download and retention.")
    parser.add_argument("--we24-days", "--we23-days", dest="we24_days", type=int, default=30, help="WE24 overview display days.")
    parser.add_argument("--research-days", type=int, help="Optional standalone longer-history item and WE24 exports, e.g. 90.")
    parser.add_argument("--chart-interval", default="4h", choices=("1h", "2h", "4h", "1D"), help="Primary candle interval (UTC); no automatic coarsening.")
    parser.add_argument(
        "--chart-ma-window",
        type=int,
        default=4,
        help="Moving-average window in chart candles. Used only when --lookback-days is greater than 1.",
    )
    parser.add_argument(
        "--chart-min-range-pct",
        type=float,
        default=5.0,
        help="Minimum visible price range as a percent of mid price, to avoid over-zooming tiny moves.",
    )
    parser.add_argument("--featured-item-code", help="Item code to force as the featured chart, such as bread.")
    parser.add_argument("--quiet", action="store_true", help="Suppress progress output.")
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Print detailed importer progress for each global stream and transaction page.",
    )
    parser.add_argument("--forecast-backtest-start", type=_parse_backtest_start,
                        help="Earliest prediction date within the rolling 30-day backtest (UTC)")
    parser.add_argument("--as-of", type=_parse_as_of, help="Reproducible report boundary (ISO timestamp with timezone)")
    parser.add_argument("--equipment-pricing", action="store_true",
                        help="Add equipment sale prices and material benchmarks to a database-backed report")
    parser.add_argument("--refresh-identities", action="store_true", help="Refresh displayed profiles/assets; with --from-db, also generate the report")
    parser.add_argument("--identity-limit", type=int, default=100, help="Maximum profile attempts (0-100)")
    parser.add_argument("--asset-limit", type=int, default=100, help="Maximum image attempts (0-100)")
    parser.add_argument("--identity-max-age-hours", type=float, default=24, help="Display-cache refresh age")
    return parser


def main(*, report_context: ReportContext | None = None) -> None:
    load_dotenv()
    parser = build_parser()
    args = parser.parse_args()
    if args.forecast_backtest_start is not None and not (args.from_db or args.live):
        parser.error("--forecast-backtest-start requires --from-db or --live")
    if args.equipment_pricing and (
        not (args.from_db or args.live)
        or any((args.sync, args.housekeeping, args.api_endpoint, args.migrate_db,
                args.market_sync_status, args.player_summary, args.mu_summary, args.country_summary))
    ):
        parser.error("--equipment-pricing requires a report generated with --from-db or --live")
    report_as_of = args.as_of

    summary_args = [(args.player_summary, "user"), (args.mu_summary, "mu"), (args.country_summary, "country")]
    summary_arg = next((v for v in summary_args if v[0]), None)

    if summary_arg:
        value, entity_kind = summary_arg
        if any((args.live, args.sync, args.housekeeping, args.api_endpoint, args.migrate_db,
                args.market_sync_status, args.transaction_backfill, args.resync_market,
                args.history_scope, args.resume_market, args.refresh_identities)):
            raise SystemExit(f"--{entity_kind}-summary is a standalone offline action.")
        if not value.strip():
            raise SystemExit(f"--{entity_kind}-summary requires a {entity_kind} name or ID.")
        if not Path(args.market_db).is_file():
            raise SystemExit("Market database does not exist.")
        with MarketStore(args.market_db) as store:
            _handle_entity_summary(store, entity_kind, value, report_as_of,
                                   args.participant_accounting, args.verbose, args.quiet)
        return
    if args.refresh_identities and not args.from_db:
        if any((args.from_db, args.live, args.sync, args.housekeeping, args.api_endpoint,
                args.migrate_db, args.market_sync_status, args.transaction_backfill, args.resync_market,
                args.history_scope, args.resume_market)):
            raise SystemExit("--refresh-identities is a standalone action; --from-db stays offline.")
        if not Path(args.market_db).is_file():
            raise SystemExit("Market database does not exist.")
        from .market_data import displayed_identity_keys
        from .sync import refresh_display_cache
        with MarketStore(args.market_db) as store:
            population = displayed_identity_keys(load_participant_report(store, as_of=report_as_of, accounting_mode=args.participant_accounting, verbose=args.verbose))
            summary = refresh_display_cache(WarEraMarketApi(WarEraApiClient()), store, population,
                asset_dir=Path(args.market_db).resolve().parent / "display-assets",
                max_profiles=args.identity_limit, max_assets=args.asset_limit,
                max_age_hours=args.identity_max_age_hours, verbose=args.verbose)
        print(json.dumps(summary, indent=2))
        return
    if args.market_sync_status:
        if any((args.live, args.sync, args.housekeeping, args.api_endpoint, args.from_db, args.transaction_backfill, args.resync_market, args.history_scope, args.migrate_db, args.history_pages, args.exclude_item_code, args.resume_market)):
            raise SystemExit("--market-sync-status cannot be combined with another action or scope.")
        if not Path(args.market_db).exists():
            raise SystemExit("Market database does not exist.")
        with MarketStore(args.market_db) as store:
            print(json.dumps(store.market_sync_status(), indent=2))
        return
    if args.migrate_db:
        if any((args.live, args.sync, args.housekeeping, args.api_endpoint, args.from_db, args.transaction_backfill, args.resync_market, args.history_scope, args.resume_market)):
            raise SystemExit("--migrate-db cannot be combined with another database/input action.")
        store = MarketStore(args.market_db)
        try:
            backup = store.migrate_with_backup()
            print(f"Backup: {backup}", flush=True)
            print(f"Migrated {args.market_db} to schema v{store.schema_version()}.", flush=True)
        finally:
            store.close()
        return
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        raise SystemExit(str(exc)) from exc

    selected_sources = sum(
        bool(value) for value in (args.live, args.sync, args.housekeeping, args.api_endpoint)
    )
    if selected_sources > 1:
        raise SystemExit("Use only one of --live, --sync, --housekeeping, or --api-endpoint.")
    if args.resume_market and not (args.sync and args.resync_market and args.history_scope == "all"):
        raise SystemExit("--resume-market requires --sync --resync-market --history-scope all.")
    if args.resync_market or args.history_scope:
        if not (args.sync and args.resync_market and args.history_scope in ("7d", "all")):
            raise SystemExit("Market enrichment requires --sync --resync-market --history-scope 7d or all.")
        if args.history_pages or args.transaction_backfill or args.exclude_item_code or args.from_db or args.migrate_db:
            raise SystemExit("Recent enrichment cannot be combined with caps, backfill, exclusions or offline modes.")
    if args.history_pages < 0 or not 1 <= args.order_limit <= 100 or not math.isfinite(args.lookback_days) or args.lookback_days < 0 or not math.isfinite(args.min_interval) or args.min_interval < 0:
        raise SystemExit("Invalid pagination, lookback or pacing option.")
    if args.transaction_backfill and not (args.live or args.sync):
        raise SystemExit("--transaction-backfill requires --live or --sync.")
    if args.item_chart_days < 1 or args.we24_days < 1 or (args.research_days is not None and args.research_days < 1):
        raise SystemExit("Display periods must be positive days.")
    if args.chart_ma_window < 1:
        raise SystemExit("--chart-ma-window must be at least 1.")
    if args.chart_min_range_pct < 0:
        raise SystemExit("--chart-min-range-pct cannot be negative.")
    if not math.isfinite(args.min_tick) or args.min_tick <= 0:
        raise SystemExit("--min-tick must be positive.")
    if not math.isfinite(args.forecast_horizon_hours) or args.forecast_horizon_hours <= 0:
        raise SystemExit("--forecast-horizon-hours must be positive.")
    if not math.isfinite(args.forecast_target_max_lag_hours) or args.forecast_target_max_lag_hours < 0:
        raise SystemExit("--forecast-target-max-lag-hours cannot be negative.")
    if args.forecast_min_samples < 1:
        raise SystemExit("--forecast-min-samples must be at least 1.")
    try:
        assumptions = FlipAssumptions(
            quantity=args.trade_quantity,
            fee_pct_per_side=args.trade_fee_pct,
            minimum_net_margin_pct=args.min_net_margin_pct,
            forecast_horizon_hours=args.forecast_horizon_hours,
            max_quote_age_minutes=args.max_quote_age_minutes,
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if args.quiet and args.verbose:
        raise SystemExit("Use only one of --quiet or --verbose.")

    if args.housekeeping:
        if not config.housekeeping.enabled:
            if not args.quiet:
                print("Database housekeeping is disabled in the configuration.", flush=True)
            return
        with MarketStore(args.market_db) as store:
            housekeeping_result = store.run_housekeeping(
                retention_days=config.housekeeping.retention_days,
                transaction_retention_days=config.housekeeping.transaction_retention_days,
                vacuum_interval_days=config.housekeeping.vacuum_interval_days,
            )
        if not args.quiet:
            compaction = "; compacted database" if housekeeping_result.vacuumed else ""
            print(
                f"Housekeeping retained {config.housekeeping.retention_days} day(s) and removed "
                f"{housekeeping_result.rows_deleted} expired row(s){compaction} from {args.market_db}.",
                flush=True,
            )
        return

    if not args.live and not args.sync and not args.api_endpoint and not args.from_db:
        if args.csv == "data/sample_market.csv" and Path(args.market_db).exists():
            args.from_db = True
            if not args.quiet:
                print(f"Using local market DB at {args.market_db} because no explicit input was provided.", flush=True)

    if args.live or args.sync:
        client = WarEraApiClient(min_interval_seconds=args.min_interval)
        market_api = WarEraMarketApi(client)
        if not args.quiet:
            print(
                f"Starting live {'sync' if args.sync else 'report'}: lookback={args.lookback_days:g} day(s), "
                f"history_pages={args.history_pages}, order_book_depth={args.order_limit}",
                flush=True,
            )
        with MarketStore(args.market_db) as store:
            sync_result = sync_market_data(
                market_api,
                store,
                order_limit=args.order_limit,
                history_pages=args.history_pages,
                transaction_backfill=args.transaction_backfill,
                lookback_days=args.lookback_days,
                exclude_item_codes=set(args.exclude_item_code),
                progress=None if args.quiet else lambda message: print(message, flush=True),
                verbose=args.verbose,
                **({"resync_market": True, "history_scope": args.history_scope} if args.resync_market else {}),
                **({"resume_market": True} if args.resume_market else {}),
            )
            if not args.quiet:
                print(
                    f"Synced {sync_result.prices_observed} price(s), "
                    f"{sync_result.order_books_observed} order book(s), "
                    f"{sync_result.pages_fetched} transaction page(s), "
                    f"{sync_result.transactions_inserted} new transaction(s), "
                    f"{sync_result.transactions_enriched} enriched, "
                    f"{sync_result.transactions_unchanged} unchanged, "
                    f"{sync_result.transactions_rejected} rejected, "
                    f"{sync_result.error_count} error(s) "
                    f"to {args.market_db}.",
                    flush=True,
                )
            if args.sync:
                return
        run_db_report_workflow(args, assumptions, as_of=report_as_of, context=report_context)
        return
    elif args.from_db:
        run_db_report_workflow(args, assumptions, as_of=report_as_of, context=report_context)
        return
    elif args.api_endpoint:
        client = WarEraApiClient(min_interval_seconds=args.min_interval)
        data = client.get_json(args.api_endpoint, params=dict(args.api_param))
        df_in = market_json_to_dataframe(data, records_path=args.api_records_path)
    else:
        df_in = load_market_csv(args.csv)

    generate_report(args, assumptions, ReportPreparation(df_in, report_as_of or datetime.now(timezone.utc)))


@dataclass
class ReportPreparation:
    """Prepared inputs shared by DB-backed and compatibility report generation."""

    market_frame: pd.DataFrame
    as_of: datetime | None
    data_sync_metadata: object = None
    we24: object = None
    action_cost_results: object = None
    participant_report: object = None
    equipment_details: object = None
    context: ReportContext | None = None
    output_dir: Path | None = None
    equipment_pricing: dict | None = None


def prepare_db_report(store, args, assumptions, *, as_of: datetime | None = None, context: ReportContext | None = None) -> ReportPreparation:
    """Read report inputs at the supplied cutoff; enrich only when requested."""
    preparation = ProgressReporter(None if args.quiet else lambda message: print(message, flush=True), verbose=args.verbose)
    if args.live or args.refresh_identities:
        # Selection is only for the enrichment population, before report inputs.
        # Identity writes do not advance the market clock. Freeze the report
        # context after enrichment, rather than reusing this selection preview.
        preview = context or replace(resolve_context(store.data_as_of(), as_of), accounting_mode=getattr(args, "participant_accounting", "window"))
        population = load_participant_report(store, context=preview, verbose=args.verbose, progress=preparation)
        preparation.call("Identity and image refresh", _refresh_participant_display,
            store, population, verbose=args.verbose, progress=preparation)
    context = context or replace(store.resolve_report_context(as_of), accounting_mode=getattr(args, "participant_accounting", "window"))
    as_of = context.analysis_as_of
    requested_start = getattr(args, "forecast_backtest_start", None)
    if requested_start is not None and (as_of is None or requested_start > as_of):
        raise SystemExit("--forecast-backtest-start must be on or before the report cutoff.")
    rows = preparation.call("Market rows", load_market_rows,
        store, progress=preparation, windows=("1D", "7D", "30D"), context=context,
        forecast_horizon_hours=args.forecast_horizon_hours,
        forecast_target_max_lag_hours=args.forecast_target_max_lag_hours,
        forecast_min_samples=args.forecast_min_samples, min_tick=args.min_tick,
        requested_backtest_start=requested_start,
        flip_assumptions=assumptions)
    metadata = preparation.call("Sync metadata", store.market_sync_metadata)
    we24 = preparation.call("WE24 index", build_we24_market_index, store, context=context,
        display_days=max(args.we24_days, args.research_days or 0))
    costs = preparation.call("Action costs", load_action_cost_results, store, context=context)
    participants = preparation.call("Participant rankings", load_participant_report, store,
        context=context, verbose=args.verbose, progress=preparation)
    equipment = preparation.call("Equipment sale details",
        lambda: list(iter_equipment_sale_details(store, context=context, progress=preparation)))
    equipment_pricing = None
    if getattr(args, "equipment_pricing", False):
        equipment_pricing = preparation.call("Equipment pricing", build_equipment_pricing,
            store, context, equipment_details=equipment)
    preparation.summary()
    return ReportPreparation(pd.DataFrame(rows), as_of, metadata, we24, costs, participants,
        equipment, context, equipment_pricing=equipment_pricing)


def run_db_report_workflow(args, assumptions, *, as_of: datetime | None = None, context: ReportContext | None = None) -> ReportPreparation:
    """Prepare and generate a DB report without collecting market data."""
    with MarketStore(args.market_db) as store:
        prepared = prepare_db_report(store, args, assumptions, as_of=as_of, context=context)
    generate_report(args, assumptions, prepared)
    return prepared


def generate_report(args, assumptions, prepared: ReportPreparation) -> None:
    """Calculate and publish prepared inputs using the existing report layers."""
    df_in = prepared.market_frame
    generated_at = prepared.context.generated_at if prepared.context else datetime.now(timezone.utc)
    output_dir = create_report_output_directory(args.output, generated_at,
        layout=getattr(args, "output_layout", "runs"))
    prepared.output_dir = output_dir
    print(f"Report directory: {output_dir}")
    if prepared.context is not None and prepared.context.analysis_as_of is None:
        (output_dir / "report_context.json").write_text(json.dumps(prepared.context.to_dict(), indent=2), encoding="utf-8")
        print("Report unavailable: no stored market data.")
        return
    report_as_of = prepared.as_of
    data_sync_metadata = prepared.data_sync_metadata
    we24 = prepared.we24
    action_cost_results = prepared.action_cost_results
    participant_report = prepared.participant_report
    equipment_details = prepared.equipment_details
    if prepared.context is not None:
        (output_dir / "report_context.json").write_text(json.dumps(prepared.context.to_dict(), indent=2), encoding="utf-8")
    if not (args.live or args.from_db):
        cutoff = report_as_of or generated_at
        included_rows = [
            is_report_market_item(row.get("item_code"), cutoff)
            and is_report_market_item(row.get("item_name"), cutoff)
            for row in df_in.to_dict("records")
        ]
        df_in = df_in.loc[included_rows].reset_index(drop=True)
        compatibility_defaults = {
            "forecast_model_version": "direction-v1",
            "forecast_horizon_hours": args.forecast_horizon_hours,
            "forecast_candidate_samples": 0,
            "forecast_evaluable_samples": 0,
            "forecast_execution_evaluable_samples": 0,
            "forecast_accuracy_pct": None,
            "forecast_baseline_accuracy_pct": None,
            "forecast_current_signal": "Unavailable",
            "forecast_current_reason_codes": "",
            "forecast_evidence": "Insufficient",
        }
        for column, value in compatibility_defaults.items():
            if column not in df_in.columns:
                df_in[column] = value
        compatibility_opportunities = []
        for _, row in df_in.iterrows():
            opportunity = calculate_flip_opportunity({
                "item_code": row.get("item_code"),
                "item_name": row.get("item_name"),
                "best_bid": row.get("bid"),
                "best_ask": row.get("ask"),
                "forecast_signal": row.get("forecast_current_signal"),
                "forecast_evidence": row.get("forecast_evidence"),
                "forecast_samples": row.get("forecast_evaluable_samples"),
                "min_tick": args.min_tick,
            }, assumptions)
            compatibility_opportunities.append(opportunity_fields(opportunity))
        for index, fields in enumerate(compatibility_opportunities):
            for column, value in fields.items():
                df_in.loc[index, column] = value

    metrics = []
    for _, row in df_in.iterrows():
        metric_input = row.to_dict()
        metric_input["min_tick"] = args.min_tick
        metrics.append(calculate_metrics(metric_input))
    if args.live and not args.quiet:
        print(f"Calculated metrics for {len(metrics)} goods.", flush=True)
    df_out = combine_market_rows_with_metrics(df_in, metrics)
    dislocations = classify_price_dislocations(
        df_out.to_dict("records"),
        min_tick=args.min_tick,
    )
    for index, item in zip(df_out.index, dislocations):
        for column, value in price_dislocation_fields(item).items():
            df_out.at[index, column] = value
    chart_path = None
    chart_label = None
    rendered_highlights: list[dict[str, object]] = []
    chart_capable_highlights = []
    if args.live or args.from_db:
        rows_for_selection = df_out.to_dict("records")
        codes_by_normalized = {
            str(row.get("item_code")).strip().lower(): str(row.get("item_code")).strip()
            for row in rows_for_selection if row.get("item_code")
        }
        item_codes = [
            codes_by_normalized[code]
            for code in meaningful_dislocation_item_codes(dislocations)
            if code in codes_by_normalized
        ]
        with MarketStore(args.market_db) as store:
            histories = {
                item_code.lower(): load_price_action_history(
                    store, item_code=item_code, window_days=args.item_chart_days,
                    interval=args.chart_interval,
                    context=prepared.context,
                )
                for item_code in item_codes
            }
        chart_capable_highlights = select_highlighted_items(
            dislocations,
            histories,
            min_tick=args.min_tick,
            require_chart_history=True,
            interval=args.chart_interval,
        )
        rendered_highlights = [
            {"item": item, "chart_path": None}
            for item in chart_capable_highlights
        ]
    if args.charts or args.live or args.from_db:
        if not (args.live or args.from_db):
            print("Skipped charts: charts require DB-backed market data.")
        else:
            rendered_highlights = []
            for highlight in chart_capable_highlights:
                output_path = output_dir / "charts" / highlight.filename
                rendered = None
                try:
                    if highlight.interval is not None:
                        rendered = render_highlight_price_action_chart(
                            highlight, output_path, min_range_pct=args.chart_min_range_pct,
                        )
                except Exception as exc:
                    if not args.quiet:
                        print(f"Skipped {highlight.item_name} chart: {exc}")
                    continue
                rendered_highlights.append({"item": highlight, "chart_path": rendered})
                if rendered is not None:
                    print(f"Wrote highlighted chart to {rendered}")
            if not any(entry["chart_path"] for entry in rendered_highlights):
                print("Skipped highlighted charts: no item had enough completed-transaction history.")
    optional_chart_paths = []
    if args.all_price_action_charts or args.research_days:
        if not (args.live or args.from_db):
            print("Skipped all-item charts: charts require DB-backed market data.")
        else:
            rows_by_code = {
                str(row.get("item_code")).strip(): row
                for row in df_out.to_dict("records") if row.get("item_code")
            }
            rendered_count = 0
            with MarketStore(args.market_db) as store:
                for storage_code, row in rows_by_code.items():
                    history = load_price_action_history(
                        store, item_code=storage_code,
                        window_days=args.research_days or args.item_chart_days,
                        interval=args.chart_interval,
                        context=prepared.context,
                    )
                    chart_item = prepare_price_action_item(
                        row,
                        history,
                        min_tick=args.min_tick,
                        interval=args.chart_interval,
                    )
                    if chart_item is None:
                        continue
                    output_path = (
                        output_dir / "charts" / "all"
                        / price_action_chart_filename(storage_code)
                    )
                    try:
                        rendered = render_highlight_price_action_chart(
                            chart_item, output_path, min_range_pct=args.chart_min_range_pct,
                        )
                    except Exception as exc:
                        if not args.quiet:
                            print(f"Skipped {chart_item.item_name} all-item chart: {exc}")
                        continue
                    if rendered is not None:
                        optional_chart_paths.append(rendered)
                        rendered_count += 1
                        if not args.quiet:
                            print(f"Wrote all-item chart to {rendered}")
            if not args.quiet:
                print(f"Wrote {rendered_count} all-item price-action chart(s).")
    we24_chart_path = render_we24_chart(we24 or {}, output_dir / "charts" / "we24.png", display_days=args.we24_days)
    if args.research_days:
        optional_chart_paths.append(render_we24_chart(we24 or {}, output_dir / "charts" / "research-we24.png", display_days=args.research_days))
    csv_path, report_path = write_outputs(
        df_out,
        output_dir,
        top=args.top,
        chart_path=chart_path,
        chart_label=chart_label,
        highlights=rendered_highlights,
        assumptions=assumptions,
        data_synced_at=data_sync_metadata.synced_at if data_sync_metadata else None,
        data_sync_status=data_sync_metadata.status if data_sync_metadata else None,
        we24=we24,
        we24_chart_path=we24_chart_path,
        action_cost_results=action_cost_results,
        participant_report=participant_report,
        equipment_details=equipment_details,
        equipment_pricing=prepared.equipment_pricing,
        as_of=report_as_of,
        context=prepared.context,
        verbose=args.verbose,
    )
    print(f"Wrote {csv_path}")
    if action_cost_results:
        print(f"Wrote {output_dir / 'market_action_costs.csv'}")
    print(f"Wrote {report_path}")
    data_paths = [output_dir / name for name in ("market_scores.csv", "market_trends.csv", "we24_series.csv", "we24_weights.csv")]
    if prepared.context is not None:
        data_paths.append(output_dir / "report_context.json")
    if action_cost_results:
        data_paths.append(output_dir / "market_action_costs.csv")
    inventory = export_report_assets(report_path, output_dir, extra_paths=optional_chart_paths, data_paths=data_paths, verbose=args.verbose)
    print(f"Wrote {len(inventory)} current publication assets and asset_inventory.json")

if __name__ == "__main__":
    main()
