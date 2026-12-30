# Social Commerce Reliability Reporter

Tells a shopper whether the store behind a TikTok/Instagram product promo looks trustworthy, and **why**. Paste the video's caption (or the store link). The system works out the product, brand and store, then (from Phase 2) collects public trust signals about that store and returns an explainable score.

> **Status: Phase 4 (background-job checks): live at https://reliability-reporter.duckdns.org**, deployed automatically from `main` by CI/CD. Caption or store link → store → five public trust checks → a score out of 100 with the reasons behind every point. See [`PLAN.md`](PLAN.md) for the plan and status.

## How it fits together

```
Browser ──POST /api/checks──▶ api ──▶ rate limits ──▶ insert job into Postgres ──▶ 202 + check ID   (≈20 ms)
   │                                                        │
   └──GET /api/checks/{id} every 1 s──▶ api ◀──reads────────┤  status, extraction, signals so far, score
                                                            │
                         worker ──claims job (SKIP LOCKED, lease)──┘
                           caption ──▶ Claude Sonnet 5.5 ──▶ apply_rules()     (the store; the caption is then erased)
                           store   ──▶ 5 trust signals at once, each saved as it lands:
                                        domain age (RDAP) · Google Safe Browsing · store pages
                                        (SSRF-safe fetcher, robots.txt) · Shopify · popularity (Tranco)
                                   ──▶ score_signals()                         (start at 50, reasons, cap, confidence)
                                   ──▶ score snapshot saved, job done
```

Postgres holds `stores`, `checks` (also the job queue), `signal_results` and `score_snapshots`; see `backend/app/db/models.py`. The queue is written by hand on Postgres (`backend/app/jobs/queue.py`): `FOR UPDATE SKIP LOCKED` claims, leases for crashed workers, retries with backoff, idempotent writes.

Why the caption has to be pasted: TikTok's and Instagram's official oEmbed endpoints no longer return captions or creators, and Meta's terms forbid extracting them from the embed HTML (checked 2026-11-23; see `docs/DECISIONS.md`).

| Path | What's there |
|---|---|
| `backend/app/routes/checks.py` | `POST /api/checks` (202 + ID) and `GET /api/checks/{id}` |
| `backend/app/checks/pipeline.py` | The steps of one check: find the store, run the signals, score |
| `backend/app/jobs/` | The job queue (`queue.py`) and what a worker does with a job (`processor.py`) |
| `backend/app/worker.py` | The worker process (`python -m app.worker`) |
| `backend/app/db/`, `backend/migrations/` | Tables (SQLAlchemy) and their Alembic migrations |
| `backend/app/extraction/` | `base.py` (Extractor interface), `claude.py` + `prompt.py` (the LLM call), `postprocess.py` (rules), `video_url.py`, `store_url.py`, `domain_check.py`, `fake.py` (test doubles) |
| `backend/app/signals/` | The trust checks: `base.py` (interface), `runner.py` (concurrency, timeouts), `fetcher.py` (SSRF-safe page fetching), `domain_age.py`, `safe_browsing.py`, `store_pages.py`, `popularity.py` |
| `backend/app/scoring.py` | Turns check results into a score with reasons |
| `backend/app/ratelimit.py` | In-house rate limiter (token bucket + daily caps) |
| `backend/scripts/eval_extraction.py` | Extraction accuracy on `data/extraction_eval.csv` |
| `backend/scripts/fetch_tranco.py` | Downloads the popularity list (run at build time) |
| `Dockerfile` | One image: builds the page, serves page + API |
| `compose.yaml`, `compose.prod.yaml` | The app + Postgres together (local), plus Caddy/HTTPS and the CI-built image (server) |
| `.github/workflows/ci.yml` | CI/CD: lint, tests, web build; on `main`, build the image and deploy |
| `deploy/` | Server setup script and Caddy config |
| `docs/DEPLOY.md` | How the server is set up, deployed to, and rolled back |
| `web/` | React + TypeScript page (Vite, Tailwind CSS) |
| `PLAN.md` | Phase-by-phase plan and status |
| `docs/DECISIONS.md` | Every design decision, the options considered, and why |
| `docs/BACKLOG.md` | Ideas parked for later phases |
| `docs/EVALUATION.md` | Measured results |

## Prerequisites

- [uv](https://docs.astral.sh/uv/) (Python package manager). It installs Python 3.14 automatically if needed.
- [Node.js](https://nodejs.org/) 20+ with npm.
- An Anthropic API key, only for scans that include a caption and for the eval script.

## Setup (once)

```bash
cd backend && uv sync      # creates backend/.venv and installs Python dependencies
cp .env.example .env       # then put your API keys in backend/.env (git-ignored)
uv run python -m scripts.fetch_tranco   # download the popularity list (once)
cd ../web && npm install   # installs web dependencies into web/node_modules
```

Without keys, everything still runs: caption scans return a clear 503 message, and the Safe Browsing check reports "not configured".

## Run in development (auto-reload on save)

```bash
docker compose up -d postgres            # the database, reachable from your Mac on 127.0.0.1:5433
cd backend
uv run alembic upgrade head              # create/update the tables (needs DATABASE_URL, see below)
uv run fastapi dev app/main.py           # terminal 1: the API on http://localhost:8000
uv run python -m app.worker              # terminal 2: the worker that runs the checks
cd web && npm run dev                    # terminal 3: the page on http://localhost:5173
```

For this, add one line to `backend/.env` (git-ignored), using the password from the root `.env`:
`DATABASE_URL=postgresql+asyncpg://reporter:<POSTGRES_PASSWORD>@127.0.0.1:5433/reporter`

Open **http://localhost:5173**. The Vite dev server forwards every `/api/...` request to the API on port 8000 (configured in `web/vite.config.ts`), so the browser sees a single origin and no CORS setup is needed. Interactive API docs: **http://localhost:8000/docs**

## Run with Docker (the app + Postgres, as on the server)

```bash
docker compose up --build    # then open http://localhost:8000; Ctrl+C to stop
```

Starts Postgres, runs the migrations, then the API and the worker. Needs Docker Desktop, `backend/.env` (API keys) and a root `.env` with `POSTGRES_PASSWORD=...` (both git-ignored).

## Deploy

Automatic: every push to `main` that passes CI is built into an image, published to GitHub Container Registry, and deployed to the Google Cloud e2-micro server over SSH, then smoke-tested over HTTPS. Server setup, secrets and rollback are in [`docs/DEPLOY.md`](docs/DEPLOY.md).

## Tests, checks and eval

```bash
cd backend && uv run pytest -v   # offline: fake extractor, DNS and websites; database tests use the
                                 # compose Postgres (start it first, or they're skipped with a message)
cd web && npm run lint           # lint the web code
cd web && npm run build          # also type-checks all TypeScript

cd backend
uv run python -m scripts.eval_extraction --dry-run --split all   # check the eval CSV, no API calls
uv run python -m scripts.eval_extraction --split test            # live: the reported accuracy (needs the key)
```

## Example requests

```bash
curl -i -X POST http://localhost:8000/api/checks \
  -H "Content-Type: application/json" \
  -d '{"store_url": "kotn.com"}'
# HTTP/1.1 202 Accepted
# location: /api/checks/01a2336d-d888-7c08-8e0c-205de903267b
# {"id": "01a2336d-d888-7c08-8e0c-205de903267b", "status": "queued"}

curl http://localhost:8000/api/checks/01a2336d-d888-7c08-8e0c-205de903267b
```

Poll the second until `status` is `done` (or `failed`, with an `error` that says why). While it runs, `signals` fills in one by one; once done, `trust` holds the score, label, confidence and the reasons behind every point. The interactive API docs are at `/docs`.
