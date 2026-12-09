"""Reproduce the README walk-forward table through the real historical engine.

SIMULATED / PAPER research only: not live trading results, not investment advice.

The repository's walk-forward controller replays the closed-candle breakout
reference strategy through the production PAPER worker (indicators, regime,
shared validation, sizing, deterministic risk engine, paper broker, costs,
journal and audit). It consumes one-minute candles, so the inputs are recorded
Yahoo Finance one-minute bars (the only free intraday source; Yahoo keeps about
30 days). No LLM call is made: the reference strategy declares requires_llm=False.

    python scripts/run_walk_forward_report.py download          # optional refresh
    python scripts/run_walk_forward_report.py run --symbol RELIANCE
    python scripts/run_walk_forward_report.py report

``download`` needs ``pip install yfinance`` (not a runtime dependency). ``run``
and ``report`` work offline from the checked-in data under data/backtest/.
"""

import argparse
import asyncio
import csv
import gzip
import json
import logging
import math
import os
import shutil
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

DATA = BACKEND / "data" / "backtest"
INTRADAY = DATA / "nse_1m.csv.gz"
DAILY = DATA / "nse_daily_close.csv"
SOURCE = "Yahoo Finance via yfinance (1-minute OHLCV)"
INDEX = "^NSEI"
# symbol -> (Yahoo ticker, declared sector, tick size inferred from the recorded price grid)
UNIVERSE = {
    "RELIANCE": ("RELIANCE.NS", "ENERGY", "0.10"),
    "TCS": ("TCS.NS", "INFORMATION TECHNOLOGY", "0.10"),
    "INFY": ("INFY.NS", "INFORMATION TECHNOLOGY", "0.10"),
    "HDFCBANK": ("HDFCBANK.NS", "FINANCIAL SERVICES", "0.05"),
}
# NIFTY 50 membership as published at download time (survivorship: current list).
BREADTH = (
    "ADANIENT ADANIPORTS APOLLOHOSP ASIANPAINT AXISBANK BAJAJ-AUTO BAJFINANCE BAJAJFINSV BEL "
    "BHARTIARTL CIPLA COALINDIA DRREDDY EICHERMOT ETERNAL GRASIM HCLTECH HDFCBANK HDFCLIFE "
    "HINDALCO HINDUNILVR ICICIBANK INDIGO INFY ITC JIOFIN JSWSTEEL KOTAKBANK LT M&M MARUTI "
    "MAXHEALTH NESTLEIND NTPC ONGC POWERGRID RELIANCE SBILIFE SBIN SHRIRAMFIN SUNPHARMA "
    "TATACONSUM TMPV TATASTEEL TCS TECHM TITAN TRENT ULTRACEMCO WIPRO"
).split()
START, END = date(2026, 11, 11), date(2026, 12, 8)
CAPITAL = 1000000
# Fixed before any run and never changed after looking at results.
CANDIDATES = (("risk-0.25pct", "0.0025"), ("risk-0.50pct", "0.005"))
EXECUTION = {
    "paper_cycle_seconds": 60,
    "entry_blackout_open_minutes": 30,
}


def download():
    import yfinance

    rows = []
    for ticker in [INDEX, *(item[0] for item in UNIVERSE.values())]:
        cursor = START
        while cursor <= END:
            until = min(cursor + timedelta(days=7), END + timedelta(days=1))
            frame = yfinance.download(
                ticker,
                start=cursor.isoformat(),
                end=until.isoformat(),
                interval="1m",
                progress=False,
                auto_adjust=False,
            )
            frame.columns = [column[0] for column in frame.columns]
            for stamp, bar in frame.iterrows():
                values = [bar.Open, bar.High, bar.Low, bar.Close]
                prices = (f"{value:.2f}" for value in values)
                rows.append([stamp.isoformat(), ticker, *prices, int(bar.Volume)])
            cursor = until
    rows = sorted({(row[1], row[0]): row for row in rows}.values(), key=lambda row: row[:2])
    DATA.mkdir(parents=True, exist_ok=True)
    with gzip.open(INTRADAY, "wt", newline="", encoding="utf-8") as output:
        writer = csv.writer(output)
        writer.writerow(["ts", "symbol", "open", "high", "low", "close", "volume"])
        writer.writerows(rows)
    tickers = [f"{name}.NS" for name in BREADTH] + ["^INDIAVIX"]
    closes = yfinance.download(
        tickers,
        start=(START - timedelta(days=10)).isoformat(),
        end=(END + timedelta(days=1)).isoformat(),
        progress=False,
        auto_adjust=False,
    )["Close"]
    closes.round(2).to_csv(DAILY)


def load_intraday():
    from app.core.clock import IST
    from app.marketdata.models import Bar

    series = {}
    with gzip.open(INTRADAY, "rt", encoding="utf-8") as source:
        for row in csv.DictReader(source):
            opened = datetime.fromisoformat(row["ts"]).astimezone(IST)
            prices = [Decimal(row[key]) for key in ("open", "high", "low", "close")]
            # Yahoo rounds to the paise; keep the exchange's 0.05 grid used by every tick band here.
            prices = [(price * 20).to_integral_value() / 20 for price in prices]
            low, high = min(prices), max(prices)
            series.setdefault(row["symbol"], {}).setdefault(opened.date(), []).append(
                Bar(opened, prices[0], high, low, prices[3], int(row["volume"]))
            )
    return series


def load_daily():
    with DAILY.open(encoding="utf-8") as source:
        rows = list(csv.DictReader(source))
    return [(date.fromisoformat(row["Date"][:10]), row) for row in rows]


def prior_observations(day, daily):
    """Previous-session NIFTY 50 advance ratio and India VIX close, known before the open."""
    from app.analysis.regime.inputs import Observation
    from app.core.clock import IST

    earlier = [item for item in daily if item[0] < day]
    (_, before), (last, row) = earlier[-2], earlier[-1]
    advances = sum(Decimal(row[f"{name}.NS"]) > Decimal(before[f"{name}.NS"]) for name in BREADTH)
    known = datetime(last.year, last.month, last.day, 16, tzinfo=IST)
    source = "Yahoo Finance daily close (previous session)"
    return (
        Observation(
            value=Decimal(row["^INDIAVIX"]), observed_at=known, available_at=known, source=source
        ),
        Observation(
            value=(Decimal(advances) / len(BREADTH)).quantize(Decimal("0.0001")),
            observed_at=known,
            available_at=known,
            source=source,
        ),
    )


def session_bounds(day):
    from app.core.clock import IST

    opened = datetime(day.year, day.month, day.day, 9, 15, tzinfo=IST)
    # Yahoo omits 15:15-15:28 stock bars, so each window stops before the gap.
    return opened, opened.replace(hour=15, minute=15)


def recording(symbol, day, intraday):
    from app.core.data_origin import DataOrigin
    from app.core.enums import Exchange, Segment
    from app.marketdata.models import DepthLevel, InstrumentRef, Quote
    from app.marketdata.recorded import RecordedSnapshot
    from app.marketdata.recordings import CandleRecording, RecordingBundle, snapshot_record

    ticker, _, tick = UNIVERSE[symbol]
    tick = Decimal(tick)
    _, closed = session_bounds(day)
    equity = InstrumentRef(symbol, Exchange.NSE, Segment.CASH)
    index = InstrumentRef("NIFTY", Exchange.NSE, Segment.CASH)
    bars = intraday[ticker][day]
    snapshots = []
    for bar in bars:
        moment = bar.ts + timedelta(minutes=1)
        if moment > closed:
            break
        # Yahoo has no order book: a one-tick book around the close only satisfies input
        # validation; fills use LTP plus FillConfig slippage (use_depth=False).
        quote = Quote(
            equity,
            bar.close,
            moment,
            DataOrigin.REPLAY,
            bids=(DepthLevel(bar.close - tick, 100000),),
            asks=(DepthLevel(bar.close + tick, 100000),),
        )
        snapshots.append(snapshot_record(RecordedSnapshot(SOURCE, moment, quote)))
    return RecordingBundle(
        format_version=1,
        source=SOURCE,
        candles=[
            CandleRecording(
                source=SOURCE,
                original_data_origin=DataOrigin.HISTORICAL,
                availability_model="NOMINAL_BAR_CLOSE",
                instrument=reference,
                interval_minutes=1,
                bars=series,
            )
            for reference, series in ((equity, bars), (index, intraday[INDEX][day]))
        ],
        snapshots=snapshots,
    )


def manifest(run_id, symbol, day, fraction, bundle, daily):
    from app.agents.validation import ValidationPolicy
    from app.analysis.regime.classifier import RegimePolicy
    from app.analysis.regime.events import EventCalendar
    from app.analysis.regime.inputs import IndicatorPolicy
    from app.backtest.bootstrap import HistoricalInstrument, HistoricalManifest
    from app.brokers.paper.engine import FillConfig
    from app.core.calendar import Holiday
    from app.core.data_origin import DataOrigin
    from app.core.enums import Exchange, InstrumentType, Product, Segment
    from app.portfolio.costs import FeeSchedule
    from app.risk.config import RiskLimits
    from app.trading.contracts import CashContractSource
    from app.trading.inputs import ReferenceInputs
    from app.trading.regime import RegimeSource

    _, sector, tick = UNIVERSE[symbol]
    opened, closed = session_bounds(day)
    known = opened - timedelta(days=30)
    volatility, breadth = prior_observations(day, daily)
    calendar = json.loads((BACKEND / "data" / "holidays.json").read_text(encoding="utf-8"))

    def instrument(identifier, name, kind, size, group):
        return HistoricalInstrument(
            id=identifier,
            trading_symbol=name,
            exchange=Exchange.NSE,
            segment=Segment.CASH,
            instrument_type=kind,
            lot_size=1,
            tick_size=size,
            sector=group,
            underlying=None,
            is_active=True,
            is_restricted=False,
            source="declared NSE symbol",
            known_at=known,
        )

    return HistoricalManifest(
        version=1,
        run_id=run_id,
        source=SOURCE,
        recording_sha256=bundle.content_hash(),
        start_at=opened,
        end_at=closed - timedelta(microseconds=1),
        instruments=(
            instrument("equity", symbol, InstrumentType.EQUITY, tick, sector),
            instrument("nifty", "NIFTY", InstrumentType.INDEX, "0.05", None),
        ),
        strategy_instrument_id="equity",
        strategy_risk_fraction=fraction,
        # Limits and policies below are the repository's test-suite values, unchanged.
        risk=RiskLimits(
            version=1,
            capital=CAPITAL,
            per_trade_risk_pct="0.5",
            daily_loss_limit_pct=2,
            max_drawdown_pct=10,
            max_gross_exposure_multiple=3,
            max_instrument_exposure_pct=50,
            max_sector_exposure_pct=60,
            max_underlying_exposure_pct=50,
            max_concurrent_positions=5,
            max_positions_per_strategy=2,
            min_stop_distance_pct="0.1",
            max_stop_distance_pct=10,
            min_reward_risk_ratio="1.5",
            margin_buffer_pct=20,
            max_slippage_risk_pct=10,
            max_market_age_seconds=60,
            max_portfolio_age_seconds=30,
            max_greeks_age_seconds=60,
        ),
        fees=(
            FeeSchedule(
                version="equity-intraday-2026",
                source="declared Groww-style MIS tariff (0.1% brokerage, min 5, max 20 INR)",
                known_at=known,
                effective_from=known,
                effective_to=closed + timedelta(days=1),
                exchange=Exchange.NSE,
                segment=Segment.CASH,
                product=Product.MIS,
                brokerage_rate=".001",
                brokerage_minimum=5,
                brokerage_maximum=20,
                small_trade_brokerage_cap_rate=".025",
                stt_buy_rate=0,
                stt_sell_rate=".00025",
                exchange_rate=".0000297",
                sebi_rate=".000001",
                ipft_rate=".000001",
                stamp_buy_rate=".00003",
                stamp_sell_rate=0,
                gst_rate=".18",
                money_quantum=".01",
                stt_quantum=".01",
            ),
        ),
        reference_inputs=ReferenceInputs(
            contract_source=CashContractSource(
                instrument_id="equity",
                data_origin=DataOrigin.REPLAY,
                source="declared MIS cash policy",
                known_at=opened,
                valid_from=opened,
                valid_until=closed,
                risk_cost_reserve_per_unit="0.5",
            ),
            validation=ValidationPolicy(
                confidence_floor="0.6",
                max_entry_deviation_pct=5,
                min_stop_atr_multiple="0.5",
                max_stop_atr_multiple=3,
                max_market_age_seconds=60,
                max_evidence_age_seconds=3600,
            ),
            ban_listed=False,
            news_halt=False,
            manually_blocked=False,
            regime_source=RegimeSource(
                index_instrument_id="nifty",
                indicators=IndicatorPolicy(
                    adx_period=14,
                    fast_period=5,
                    slow_period=20,
                    volatility_period=14,
                    periods_per_year=252 * 375,
                    bar_seconds=60,
                ),
                policy=RegimePolicy(
                    adx_trending=25,
                    high_volatility=30,
                    low_volatility=10,
                    bullish_breadth="0.55",
                    bearish_breadth="0.45",
                    confirmations=2,
                    max_changes_per_session=2,
                    # Daily breadth/VIX evidence stays usable across a weekend or holiday.
                    max_age_seconds=4 * 86400,
                ),
                implied_volatility=volatility,
                breadth=breadth,
                calendar=EventCalendar(
                    source="no event feed in this research run; declared empty",
                    known_at=opened,
                    coverage_start=opened,
                    coverage_end=closed,
                    events=(),
                ),
            ),
        ),
        calendar_source="backend/data/holidays.json (NSE CASH 2026)",
        calendar_known_at=known,
        calendar_complete_years=(2026,),
        holidays=tuple(
            Holiday(date.fromisoformat(item["date"]), item["name"])
            for item in calendar["years"]["2026"]["holidays"]
        ),
        special_sessions=(),
        fill_config=FillConfig(use_depth=False),
    )


async def write_plans(root, symbol, intraday, daily):
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.backtest.windows import WalkForwardPlan
    from app.db.base import Base
    from app.marketdata.recordings import write_recording

    sessions = sorted(intraday[UNIVERSE[symbol][0]])
    registries = []
    for train_day, test_day in pairwise(sessions):
        plans, pairs = [], []
        tag = symbol[:3].lower()
        for suffix, (name, fraction) in zip("ab", CANDIDATES, strict=True):
            pair = {
                "name": name,
                "train_plan": f"tr{tag}{train_day:%Y%m%d}{suffix}",
                "test_plan": f"te{tag}{test_day:%Y%m%d}{suffix}",
            }
            pairs.append(pair)
            for role, day in (("train", train_day), ("test", test_day)):
                identifier = pair[f"{role}_plan"]
                directory = root / identifier
                directory.mkdir(parents=True)
                bundle = recording(symbol, day, intraday)
                write_recording(directory / "recording.json", bundle)
                (directory / "manifest.json").write_text(
                    manifest(identifier, symbol, day, fraction, bundle, daily).model_dump_json(),
                    encoding="utf-8",
                )
                database = directory / f"ats_history_{identifier}.db"
                engine = create_async_engine(f"sqlite+aiosqlite:///{database}")
                async with engine.begin() as connection:
                    await connection.run_sync(Base.metadata.create_all)
                await engine.dispose()
                settings = {
                    "database_url": f"sqlite+aiosqlite:///{database}",
                    "starting_capital": str(CAPITAL),
                } | EXECUTION
                (directory / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
                plans.append(
                    {
                        "id": identifier,
                        "label": f"{symbol} {role} {day}",
                        "manifest": f"{identifier}/manifest.json",
                        "recording": f"{identifier}/recording.json",
                        "settings": f"{identifier}/settings.json",
                        "timeout_seconds": 1800,
                    }
                )
        train_start, train_end = session_bounds(train_day)
        test_start, test_end = session_bounds(test_day)
        experiment = WalkForwardPlan(
            id=f"wf{tag}{test_day:%Y%m%d}",
            label=f"{symbol} train {train_day} / test {test_day}",
            start_at=train_start,
            end_at=test_end,
            train_seconds=int((train_end - train_start).total_seconds()),
            test_seconds=int((test_end - test_start).total_seconds()),
            step_seconds=int((test_end - test_start).total_seconds()),
            embargo_seconds=int((test_start - train_end).total_seconds()),
            minimum_training_trades=1,
            candidates=[pairs],
        )
        registry = root / f"plans_{experiment.id}.json"
        registry.write_text(
            json.dumps({"plans": plans, "experiments": [experiment.model_dump(mode="json")]}),
            encoding="utf-8",
        )
        registries.append((registry, experiment, test_day))
    return registries


async def run_symbol(symbol, work):
    import sqlalchemy as sa

    from app.backtest.jobs import HistoricalJobs
    from app.backtest.walkforward import WalkForwardJobs
    from app.config import reload_settings
    from app.db import session as db_session
    from app.db.base import Base
    from app.db.models.backtest import BacktestResult, BacktestTrade
    from app.db.models.historical_jobs import HistoricalJob
    from app.db.models.walkforward import WalkForwardJob

    root = work / symbol
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{root / 'catalog.db'}"
    os.environ["REDIS_URL"] = "memory://report"
    os.environ["LOG_DIR"] = str(root / "logs")
    settings = reload_settings()
    db_session.init_engine(settings)
    async with db_session.get_engine().begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    registries = await write_plans(root, symbol, load_intraday(), load_daily())
    windows = []
    try:
        for registry, experiment, test_day in registries:
            configured = settings.model_copy(update={"historical_plans_file": registry})
            controller = WalkForwardJobs(HistoricalJobs(configured))
            await controller.enqueue(experiment.id, actor="report-script", reason="README report")
            await controller.tasks[experiment.id]
            async with db_session.session_scope() as session:
                job = await session.get(WalkForwardJob, experiment.id)
                result = await session.scalar(
                    sa.select(BacktestResult).where(
                        BacktestResult.run_id == experiment.id,
                        BacktestResult.window_kind == "OUT_OF_SAMPLE",
                    )
                )
                trades = list(
                    (
                        await session.scalars(
                            sa.select(BacktestTrade).where(BacktestTrade.run_id == experiment.id)
                        )
                    ).all()
                )
                children = {
                    row.id: row.status
                    for row in await session.scalars(
                        sa.select(HistoricalJob).where(
                            HistoricalJob.id.like(f"te%{test_day:%Y%m%d}_")
                        )
                    )
                }
                training = {
                    row.run_id: row.trade_count
                    for row in await session.scalars(
                        sa.select(BacktestResult).where(BacktestResult.run_id.like("tr%"))
                    )
                }
            windows.append(
                {
                    "experiment": experiment.id,
                    "test_day": test_day.isoformat(),
                    "status": job.status,
                    "error": job.error_code,
                    "selected": result.window_parameters["diagnostics"]["selected_candidate"]
                    if result is not None
                    else None,
                    "net_return": str(result.total_return)
                    if result is not None and result.total_return is not None
                    else None,
                    "max_drawdown": str(result.max_drawdown)
                    if result is not None and result.max_drawdown is not None
                    else None,
                    "trades": [str(trade.net_pnl) for trade in trades],
                    "training_trades": {
                        pair.name: training.get(pair.train_plan)
                        for pair in experiment.candidates[0]
                    },
                    "test_children": children,
                }
            )
            print(json.dumps(windows[-1]), flush=True)
    finally:
        await db_session.dispose_engine()
    (DATA / "results").mkdir(exist_ok=True)
    (DATA / "results" / f"{symbol}.json").write_text(
        json.dumps({"symbol": symbol, "windows": windows, "gates": gate_counts(root)}, indent=2)
        + "\n",
        encoding="utf-8",
    )


def gate_counts(root):
    """Why each one-minute reference evaluation did or did not become an order, all children."""
    import sqlite3

    counts = {}
    for database in sorted(root.glob("*/ats_history_*.db")):
        with sqlite3.connect(database) as connection:
            rows = connection.execute(
                "SELECT json_extract(result, '$.strategy_reason'),"
                " json_extract(result, '$.pipeline_code'), count(*) FROM audit_events"
                " WHERE event_type = 'REFERENCE_EVALUATION' GROUP BY 1, 2"
            ).fetchall()
        for strategy, pipeline, count in rows:
            key = strategy if strategy == pipeline or pipeline is None else f"{strategy}/{pipeline}"
            counts[key] = counts.get(key, 0) + count
    return dict(sorted(counts.items()))


def buy_and_hold(symbol, days, intraday):
    """Gross intraday buy-and-hold: open of 09:15 bar to close of 15:14 bar, per session."""
    returns = []
    for day in days:
        bars = intraday[UNIVERSE[symbol][0]][date.fromisoformat(day)]
        last = [bar for bar in bars if bar.ts.hour * 60 + bar.ts.minute <= 15 * 60 + 14][-1]
        returns.append(float(last.close / bars[0].open - 1))
    return returns


def summarise(returns):
    equity, peak, drawdown = 1.0, 1.0, 0.0
    for value in returns:
        equity *= 1 + value
        peak = max(peak, equity)
        drawdown = max(drawdown, 1 - equity / peak)
    count = len(returns)
    mean = sum(returns) / count
    spread = math.sqrt(sum((value - mean) ** 2 for value in returns) / (count - 1))
    return {
        "total": equity - 1,
        "annualised": equity ** (252 / count) - 1,
        "sharpe": mean / spread * math.sqrt(252) if spread else None,
        "drawdown": drawdown,
    }


def percent(value):
    return "n/a" if value is None else f"{value * 100:+.2f}%"


def report():
    intraday = load_intraday()
    lines = [
        "| Symbol | OOS sessions (traded windows) | Trades | Win rate | Total return | "
        "Annualised* | Sharpe* | Max DD | Buy & hold (same sessions) | B&H Sharpe* |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for symbol in UNIVERSE:
        path = DATA / "results" / f"{symbol}.json"
        if not path.exists():
            continue
        windows = json.loads(path.read_text(encoding="utf-8"))["windows"]
        # A window whose training produced no eligible candidate is not traded: flat (0%).
        strategy = [float(item["net_return"] or 0) for item in windows]
        trades = [Decimal(pnl) for item in windows for pnl in item["trades"]]
        benchmark = buy_and_hold(symbol, [item["test_day"] for item in windows], intraday)
        mine, theirs = summarise(strategy), summarise(benchmark)
        traded = sum(item["net_return"] is not None for item in windows)
        wins = f"{sum(pnl > 0 for pnl in trades) / len(trades) * 100:.0f}%" if trades else "n/a"
        sharpe = "n/a" if mine["sharpe"] is None else f"{mine['sharpe']:.2f}"
        lines.append(
            f"| {symbol} | {len(windows)} ({traded}) | {len(trades)} | {wins} | "
            f"{percent(mine['total'])} | {percent(mine['annualised'])} | {sharpe} | "
            f"{percent(-mine['drawdown'])} | {percent(theirs['total'])} | "
            f"{theirs['sharpe']:.2f} |"
        )
    print("\n".join(lines))


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("download")
    runner = commands.add_parser("run")
    runner.add_argument("--symbol", choices=sorted(UNIVERSE), action="append")
    runner.add_argument("--work-dir", type=Path, default=Path.cwd() / "walk-forward-work")
    commands.add_parser("report")
    arguments = parser.parse_args()
    if arguments.command == "download":
        download()
    elif arguments.command == "run":
        logging.disable(logging.CRITICAL)
        for symbol in arguments.symbol or sorted(UNIVERSE):
            asyncio.run(run_symbol(symbol, arguments.work_dir.resolve()))
    else:
        report()


if __name__ == "__main__":
    main()
