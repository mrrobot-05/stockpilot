# StockPilot — Build Plan

Status: **v1 complete** (shipped 2026-11-26)
Updated: 2026-11-26

## Product

StockPilot is our own inventory management app: track products, stock levels, categories,
suppliers and stock movements from a clean web UI and a JSON API. v1 is local-only and runs as
a single FastAPI process with no Node build step. See `README.md` for setup and usage.

## Decisions

- Scope: full v1 (rebrand + backend + UI + inventory features) — **done**
- Auth: none in v1; users/roles and CSRF tokens deferred to v1.1
- ORM: SQLAlchemy 2.x; schemas with Pydantic v2
- Migrations: Alembic (`backend/alembic/versions/`)
- Database: SQLite at `backend/stockpilot.db`; Postgres optional later via `DATABASE_URL`
- UI: Jinja2 templates + Bootstrap 5.3.3 + Bootstrap Icons + HTMX 2.x + Chart.js 4 (CDN)
- No Docker, no React, no Node/npm build
- Theme: light + dark toggle (`data-bs-theme`), persisted in `localStorage`
- Currency: USD in v1; a real settings model with configurable currency is deferred
- Serving: bind `127.0.0.1`; `DEBUG=false` by default; same-origin guard on state-changing requests
- Legacy tutorial folders were removed before publication; no legacy code remains

## Architecture

```
stockpilot/
├── .github/
│   └── workflows/ci.yml    # Python 3.12/3.13 CI matrix
├── docs/
│   └── README.md           # documentation index
├── README.md               # complete v1 documentation
├── PLAN.md                 # this plan
├── .gitignore
└── backend/
    ├── pyproject.toml, requirements.lock, .env.example
    ├── alembic.ini, alembic/
    ├── app/
    │   ├── main.py         # app, same-origin middleware, static mount
    │   ├── core/config.py
    │   ├── db/session.py, base.py
    │   ├── models/         # product, category, supplier, stock_movement
    │   ├── schemas/        # API request/response models
    │   ├── routers/        # /api + server-rendered pages
    │   ├── services/       # domain logic, stats, CSV export
    │   ├── templates/      # base, pages, partials (tables, modals)
    │   └── static/         # css/app.css, js/app.js, favicon.svg
    ├── scripts/seed.py
    └── tests/              # API, domain, migrations and UI tests
```

## v1 features

- Dashboard: totals, stock value, stock-health chart, attention list, recent movements
- Products: CRUD; SKU, name, description, category, supplier, cost/sell price, quantity,
  reorder level; search, filters, sorting and pagination
- Stock movements: IN / OUT / ADJUST with notes; atomic stock updates; immutable history
- Categories and suppliers: CRUD with product counts; references cleared on delete
- Alerts: `low_stock` (`0 < quantity <= reorder_level`) and `out_of_stock` (`quantity == 0`)
  filters on `/api/products`, merged into the dashboard attention list
- Settings: informational page with theme control, read-only USD, version and shortcuts
- CSV export: products and movements, sanitised against spreadsheet formula injection
- Seed script, Alembic migrations, case-insensitive unique expression indexes
- Responsive Bootstrap layout, dark mode, HTMX swaps, toasts, modals, empty states
- JSON API under `/api` for scripts and future AI clients
- Server-side same-origin guard on all state-changing requests

## API

- `GET /api/health`
- `GET /api/products` — `q`, `low_stock`, `out_of_stock`, `sort`, `page`, `page_size`,
  `category_id`, `supplier_id`, `is_active`
- `POST /api/products`, `GET/PATCH/DELETE /api/products/{id}`
- `GET/POST /api/products/{id}/movements`, `GET /api/movements`
- `GET/POST /api/categories`, `GET/PATCH/DELETE /api/categories/{id}`
- `GET/POST /api/suppliers`, `GET/PATCH/DELETE /api/suppliers/{id}`
- `GET /api/stats`
- `GET /api/export/products.csv`, `GET /api/export/movements.csv`

Full semantics are documented in `backend/README.md`.

## Phases

| # | Phase | Status | Outcome |
| --- | --- | --- | --- |
| 0 | Baseline & skeleton | ✅ Done | git repo, PLAN.md, pyproject, .env.example, config |
| 1 | Backend core | ✅ Done | SQLAlchemy models, schemas, Alembic, product CRUD, pytest |
| 2 | Inventory domain | ✅ Done | categories, suppliers, movements, stats, CSV, seed, tests |
| 3 | UI foundation | ✅ Done | base template, Bootstrap theme, HTMX, layout, dashboard |
| 4 | Screens | ✅ Done | products, movements, categories, suppliers, settings, alerts |
| 5 | Polish & docs | ✅ Done | responsive Bootstrap layout, a11y basics, full tests, README, no legacy branding |
| 6 | AI v1.1 | ⬜ Planned | chat assistant, forecasting, OCR, anomaly detection |

## Definition of done (v1)

- [x] `pytest -q` and `ruff check .` pass in `backend/` (177 tests, no warnings)
- [x] app runs with `uvicorn app.main:app --host 127.0.0.1 --port 8000` from `backend/`
- [x] Alembic `upgrade head` and `check` pass against a clean database
- [x] responsive Bootstrap layout with visible focus and skip link
- [x] no legacy branding string in tracked files
- [x] no secrets in tracked files; `DEBUG=false` by default
- [x] README has setup, UI/API notes and a local-only security warning

## Deferred beyond v1

- Authentication, users/roles and CSRF tokens before any network exposure
- A real settings model: configurable currency, default reorder level and theme server-side
- Self-hosted front-end assets and SRI hashes for every CDN link
- Production deployment, HTTPS, remote database configuration and a device-level a11y audit
- Manual screenshots for the README

## AI roadmap (v1.1)

> Superseded by the v2 plan below: one workflow, measured, not five features.

- Natural-language chat assistant that calls the API
- Demand forecasting and reorder suggestions
- Receipt/invoice OCR to create stock movements
- Stock anomaly detection
- Auto-categorisation and semantic search

## v2 — Reorder Copilot

StockPilot v2 is a decision layer, not a chatbot. It has one workflow: *Given the catalogue,
movement history, supplier terms and constraints, propose this week's purchase recommendations
(product, quantity, supplier, order-by date, reason) for human approval.* Forecasting and
reorder maths are deterministic code with unit tests; the LLM only plans tool calls and
explains results. Every number it shows comes back from a tool, never from the model.

### Metrics

| Metric                       | Definition                                                                             | Baseline today | Target                   | How measured            |
| ---------------------------- | -------------------------------------------------------------------------------------- | -------------- | ------------------------ | ----------------------- |
| Reorder coverage             | % of products that stock out in the holdout window which were flagged                  | 66.7%          | >= 90%                   | eval harness simulation |
| Over-order rate              | % of flagged lines that did not need replenishment                                     | 10.3%          | <= 10%                   | eval harness simulation |
| Quantity accuracy            | share of lines within +/-20% of the simulated optimal quantity                         | 0.0%           | >= 80%                   | eval harness            |
| Constraint compliance        | runs with zero violations of budget cap, MOQ, lead time, duplicate open PO             | 33.3%          | 100%                     | eval harness            |
| Agent task success           | recommended line set matches needed reorders and every line satisfies hard constraints; agent adds tool checks | 42.0%          | >= 85%                   | golden set              |
| Hallucinated figures         | N/A for deterministic recommenders (excluded from the score); must be 0 once an agent exists | N/A            | 0, enforced structurally | trace audit             |
| p95 latency                  | 95th percentile end-to-end recommendation time                                         | 0.04 ms        | < 3s                     | benchmark               |
| Cost per 100 recommendations | model + infra spend                                                                    | N/A            | measured, target < $0.50 | token accounting        |
| Determinism                  | identical inputs produce an identical recommendation                                   | 100%           | required                 | eval harness            |

### Architecture

- **ForecastService** (pure): history to demand rate and interval. No I/O, no LLM.
- **ReorderPolicy** (pure): context plus forecast to ranked recommendations with reasons.
  Enforces the budget cap, MOQ, pack size, lead time and duplicate open POs.
- **CopilotAgent**: LLM tool-calling over ~6 read tools. It plans the call sequence and never
  computes figures itself.
- **Approval gate** before any ledger write: recommendations are proposals until a human
  approves a line.
- **Idempotency key** on apply, so a retried approval cannot double-post a movement.
- **MCP server** exposing the same read tools to other clients.

Invariant: every number in an explanation must originate from a tool result, never from the
model.

### Phases

| Phase                | Duration  | Deliverable                                                                                                                             | Exit criteria                                                                                                     |
| -------------------- | --------- | --------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------- |
| 1 Frame              | 2 days    | this section                                                                                                                            | metric baselines recorded, scope fixed                                                                            |
| 2 Instrument         | 1 week    | eval harness with 50 scenarios and a naive baseline                                                                                     | baseline numbers printed for every metric                                                                         |
| 3 Deterministic core | 1.5 weeks | forecast service, reorder policy, schema migration adding supplier.lead_time_days, product.moq, product.pack_size, and a budget setting | 12-month backtest on real demand, decision cost at least 10% below seasonal-naive across the sensitivity grid, all existing tests pass |
| 4 Copilot layer      | 2 weeks   | LLM planner over 6 tools, approval gate, idempotency                                                                                    | agent task success >= 85% on the golden set, zero hallucinated figures, determinism holds                         |
| 5 Harden and ship    | 1 week    | auth on mutating routes, rate limits, hard spend cap, Docker, public deploy                                                             | p95 < 3s, cost per 100 measured and under target, spend cap verified                                              |
| 6 Package            | 1 week    | demo video, README with measured numbers, two write-ups, MCP server                                                                     | all numbers in the README reproducible from a single command                                                      |

### Out of scope

- Model fine-tuning.
- A vector database or semantic search over the catalogue; SQL is correct at this scale.
- A general-purpose chat assistant.
- Multi-tenant auth.
- Mobile clients.
- Real supplier API integrations.
- Forecasting beyond one baseline plus one model.

### Decision log

- 2026-12-07: LLM at the edges; the deterministic core is testable without it.
- 2026-12-07: No model-generated numbers.
- 2026-12-07: No vector DB for a catalogue of this size.
- 2026-12-07: No fine-tuning.
- 2026-12-07: No agent framework in phase 4; write the tool loop by hand and adopt a framework
  only where it earns its place.
- 2026-12-07: Recommendations are proposals, never direct ledger writes.
- 2026-12-07: The eval set is fixed before the agent exists, to avoid grading our own homework.
- 2026-12-08: Backtest demand comes from UCI Online Retail II (CC BY 4.0); supplier terms are simulated because the source contains none.
- 2026-12-08: WAPE rejected as the primary metric; a zero forecast has perfect WAPE and empties the shelves, so decision cost (stockouts plus holding) is the objective and WAPE is a diagnostic.
- 2026-12-08: The forecast claim is a family effect, not a single winner; the top-two ranking flips across the sensitivity grid.

### Risks

- **Scope creep back to five features** — cut scope, never reorder phases.
- **Eval overfitting** — keep a held-out scenario set unseen by the agent phase.
- **LLM non-determinism** — temperature 0, recorded traces, a determinism check in CI.
- **Cost blow-up on a public endpoint** — spend cap and a per-IP rate limit.
- **Missing supplier data** — sane defaults plus the phase 3 migration.
