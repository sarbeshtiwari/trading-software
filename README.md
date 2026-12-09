# ATS — AI-Assisted Indian Equity & F&O Trading System

A single-owner, self-hosted algorithmic trading system for NSE/BSE (CASH and FNO),
executing through the **Groww TradeAPI**, with Claude-backed research agents whose
output is always subordinate to a deterministic risk engine.

> **Status: under construction.** P0/P1 are implemented; P2 analysis is in progress.
> Technical indicators, Greeks and option-chain analytics are tested. The full
> trading pipeline is not implemented yet. See [`IMPLEMENTATION_STATUS.md`](IMPLEMENTATION_STATUS.md)
> for exactly what is built, and [`PROJECT_REQUIREMENTS.md`](PROJECT_REQUIREMENTS.md)
> for the 533 requirements I specified for it.

![CI](https://github.com/sarbeshtiwari/trading-software/actions/workflows/ci.yml/badge.svg)

## Results

**Simulated / PAPER research only — not live trading results, not investment advice.**

Walk-forward run of the closed-candle breakout reference strategy
([spec](docs/strategies/CLOSED_CANDLE_BREAKOUT.md)) through the repository's own
walk-forward controller (`app/backtest/walkforward.py`). Each child run replays
recorded one-minute bars through the real PAPER worker: indicators, regime
classifier, shared validation, deterministic sizing, the risk engine, the paper
broker, costs, journal and audit chain. **No LLM is involved**: the strategy
declares `requires_llm=False` and replay origins never call Claude. The table
covers the deterministic strategy + risk engine only.

Data: Yahoo Finance one-minute bars for RELIANCE, TCS, INFY and HDFCBANK, 11 Nov – 8 Dec 2026 (Yahoo keeps
about 30 days of intraday history), plus NIFTY 50 breadth and India VIX daily closes for the regime classifier.
Starting capital ₹10,00,000; costs and slippage from the paper broker's charge model. Two candidate risk settings
(0.25% and 0.50% per trade) were fixed before any run; each test day uses whichever did better on the day before.

| Symbol | Walk-forward windows | Ran out of sample | Trades | Win rate | Net return | Max drawdown | Buy & hold, same sessions |
|---|---|---|---|---|---|---|---|
| RELIANCE | 18 | 3 | 1 | 0% | −0.16% | −0.16% | +0.05% |
| TCS | 18 | 4 | 2 | 50% | −0.15% | −0.15% | +4.88% |
| INFY | 18 | 3 | 2 | 0% | −0.28% | −0.28% | +2.74% |
| HDFCBANK | 18 | 2 | 0 | n/a | 0.00% | 0.00% | +5.96% |

**How to read this.** 60 of the 72 windows did not run out of sample *by design*: the training day produced no
trade for either candidate, and the controller refuses to pick parameters it has no evidence for
(`select_candidate` raises "no eligible in-sample candidate; OOS must not run"). The strategy is deliberately
selective and the risk engine rejects most signals, so in one month it took 5 trades and lost 0.15–0.28% while the
stocks rose. Five trades say nothing about edge; this run shows the pipeline works end to end on real data and
fails closed, not that the strategy is profitable. It is not.

Reproduce (offline, from the checked-in data): `cd backend && python scripts/run_walk_forward_report.py run --symbol TCS`
then `... report`. Tests: **1,888** backend tests (1,826 pass in CI on SQLite; 62 need PostgreSQL or Redis and skip there), 0 failing.

## Architecture

Based on the modules under `backend/app/`. Solid arrows are the order path; the
Claude step is optional (off by default) and can only continue, abstain or restate
the deterministic hypothesis. It never sizes, places orders or touches limits.

```mermaid
flowchart TD
    subgraph data["Market data (marketdata/, brokers/groww/)"]
        P1["MarketDataProvider<br/>Groww · historical · replay/recorded"]
        P2["Ingestion + validation<br/>closed candles, quote freshness"]
        P1 --> P2
    end

    subgraph quant["Deterministic analysis (analysis/, strategies/)"]
        I["Indicators<br/>SMA, ATR, ADX, volatility"]
        R["Regime classifier<br/>index ADX/MA, breadth, IV, events"]
        S["Strategy engine<br/>reference closed-candle breakout"]
        I --> S
        R --> S
    end

    subgraph llm["Optional LLM advisory (llm/, agents/proposal.py)"]
        C["Claude via Messages API<br/>strict JSON schema, cited source IDs"]
        B["Cost budget<br/>daily USD + token caps, atomic reservations"]
        B -. gates every call .-> C
    end

    V["Proposal validation<br/>agents/validation.py"]
    Z["Independent sizer<br/>sizing/risk_based.py"]
    K{"Deterministic risk engine<br/>risk/engine.py"}
    X["Paper execution + OMS<br/>execution/, brokers/paper/<br/>fills, slippage, charges"]
    J["Journal of rejected candidates<br/>journal/rejections.py"]
    A[("Hash-chained audit log + DB<br/>audit/, db/ (PostgreSQL / TimescaleDB)")]

    P2 --> I
    P2 --> R
    S -- "typed signal" --> V
    S -. "signal + evidence" .-> C
    C -. "CONTINUE / ABSTAIN / proposal JSON" .-> V
    V --> Z --> K
    K -- "APPROVE" --> X
    K -- "REJECT (binding_rule)" --> J
    X --> A
    J --> A
    K --> A
```

The `PaperWorker` (`trading/worker.py`) drives this loop on a session-aware
clock; backtests reuse it unchanged with a replay provider and an isolated
database (`backtest/`).

## What this is

* A **deterministic risk engine** that every order must pass, which no AI component
  can bypass, widen or disable.
* Three strictly separated modes — `PAPER` (default), `SUPERVISED` (human approves
  every order), `LIVE` (autonomous within limits, and only after an explicit arming
  ceremony).
* A full audit trail that answers both *"why did you take this trade?"* and
  *"why did you **not** take this trade?"*.

## What this is not

* **Not investment advice**, and not a system for managing anyone else's money.
  Single account, single owner, by design and by code (`CMP-004`).
* **Not a guarantee of profit.** The reference strategies are candidates to be
  validated, not recommendations. Backtest and paper results are reported as
  measured, never assumed.
* **Not ready to trade live.** LIVE remains blocked until credentials exist, the
  Groww/SEBI algo-registration obligations are met, reconciliation succeeds, paper
  validation thresholds are met, and the owner completes the arming ceremony.

## Safety model

The flow is drawn under [Architecture](#architecture). The LLM proposes. It never
sizes (the deterministic sizer recomputes every quantity), never places an order,
and never touches a risk limit.

## Requirements

* Python 3.11 (3.10 also runs the test suite)
* PostgreSQL 16 with TimescaleDB, and Redis 7 — both provided by Docker Compose
* A Groww trading-API subscription (for anything beyond `PAPER`)

## Quick start (PAPER)

For the authenticated React workspace, owner credential setup, and API contract,
see [CONTROL_PLANE.md](docs/CONTROL_PLANE.md). The dashboard reads persisted system
state; it does not yet make the entire PAPER trading loop operational.

```bash
cp .env.example .env          # then set STARTING_CAPITAL — it has no default
cd backend
python -m venv .venv
.venv/Scripts/pip install -e ".[dev]"     # Linux/macOS: .venv/bin/pip
.venv/Scripts/python -m pytest            # module form puts backend/ on sys.path for tests.*
```

With Docker:

```bash
cd docker
docker compose up --build
curl http://127.0.0.1:8000/api/v1/health/ready
```

The API refuses to report itself healthy until every critical component passes.
`STARTING_CAPITAL` is deliberately unset in the example configuration: position
sizing, the daily loss limit and the drawdown limit are all expressed against it,
so the system fails its `risk_config` health check rather than invent a number.

## Tech stack

Python 3.10+ · FastAPI + Uvicorn · Pydantic v2 · SQLAlchemy 2 (async) + Alembic + asyncpg · TimescaleDB (PostgreSQL 16) · Redis 7 · APScheduler · httpx · Groww Trade API SDK (optional groww extra) · Anthropic SDK for the Claude advisory layer (optional llm extra) · Docker Compose · pytest, Hypothesis, ruff, mypy, pip-audit

How a decision flows from analysis through the advisory layer and the risk engine is documented in docs/DECISION_PIPELINE.md; the Claude advisory boundary is in docs/CLAUDE_ADVISORY.md.

## Layout

```
backend/app/core/        clock, money, ids, logging, errors, events, locks
backend/app/db/          models + Alembic migrations
backend/app/brokers/     Groww adapter and paper broker (live Groww unverified)
backend/app/fno/         Greeks and option-chain analytics
backend/app/analysis/    technical indicators and snapshots
backend/app/marketdata/  MarketDataProvider interface, factory
backend/app/monitoring/  health checks, trading gate
backend/tests/           unit / integration / e2e / safety
docker/                  Compose stack, Dockerfile, entrypoint
```

## Documentation

| Document | Contents |
|---|---|
| `PROJECT_REQUIREMENTS.md` | All 533 requirements with acceptance criteria and tests |
| `REQUIREMENTS_AUDIT.md` | Ambiguities, conflicts, Groww API limits, SEBI constraints, blocked dependencies |
| `IMPLEMENTATION_STATUS.md` | The real state of the build, updated at every phase |

## Licence and responsibility

Private project. Trading carries risk of loss. The account holder is responsible
for all regulatory obligations, including any algo registration their broker
requires before automated order flow is permitted.
