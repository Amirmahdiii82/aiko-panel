# Architecture

FastAPI + SQLite panel (Python 3.12), vanilla-JS RTL Persian frontend. One process; modules are plugged into it.

## app/main.py
- `create_app()`: `modules.load(config.MODULES)`, `init_storage()` (migrate `core.db`, register and migrate every module database), then routers: core at `/api`, each module at `/api/<id>`, module web files at `/m/<id>`, shell and `/static`.
- Lifespan: `events.attach_loop` → `jobs.reset` → `auth.bootstrap` (owner accounts) → each module's `startup()` → jobs: `core.backup` (daily, `BACKUP_TIME`), `core.backup.channel` (every 300 s), supervised `core.bot` and `core.drive`. On exit: `jobs.stop()` first, then module `shutdown()` hooks.
- Shared handlers: `sqlite3.IntegrityError` → 400; `RequestValidationError` → 422 (Persian message). Security-headers middleware sets the CSP (no inline scripts).

## app/core
- `db.py`: one SQLite file per module plus `core.db` (users, settings, activity), which every module connection ATTACHes read-only as `core`. Core writes go through `app.core` only. WAL is atomic per file, so cross-module effects run after commit (`Conn` after-commit callbacks).
- Migrations: `<module>/migrations/NNNN_name.sql` or `.py` (`def up(con)`), tracked by `PRAGMA user_version`.
- `events.py`: in-process pub/sub and SSE to browsers (`publish`, `publish_after`, `on`/`emit`). `jobs.py`: `daily`, `every`, `supervise`, `spawn`.
- `activity.py`: activity feed rows plus bot notifications (per-kind settings). `bot.py`/`botkit.py`: the owners' Bale/Telegram bot; modules add `Report`s and `Flow`s via `Module.bot`. `drive.py`: receipts to Google Drive.
- `auth.py`: scrypt passwords, session cookie (token hash stored), CSRF header `X-Aiko: 1`; owners (`is_admin`) open everything, others get a role per module; routes use `auth.require(module, min_role)`.
- `backup.py`: daily snapshot in `data/backups/` (SQLite online backup + uploads tar); off-site, an hourly zip of all databases goes to a bot channel with keys, tokens, password hashes and sessions blanked (`_strip_secrets`, on a copy), through the outbound proxy. deploy.sh also snapshots before each release.
- `integrations.py`: shared connections (WooCommerce keys, outbound proxy, OpenRouter key). `modules.py`: `Module` descriptor. Also `config.py`, `jalali.py`, `text.py` (Persian digits and folding).

## app/modules/erp
- `router.py`: thin handlers (parse input, call, return). `deps.py`: role rules and staff profile. `queries.py`: read SQL for screens and small record edits.
- `ledger.py`: all business writes. Stock is a ledger (`stock_moves`; `products.stock` is the running total); cost is the weighted average landed cost; manual costs and counts are `revalue` moves (qty 0). It is the only writer of stock and `avg_cost`.
- `reports.py` (dashboard, reports), `statements.py` (balance sheet, income statement), `books.py` (old sheet import, `counts/*.json`), `receipts.py`, `exporter.py`, `notify.py` (ERP view of activity/events), `botflows.py`/`botreports.py` (bot sale/expense flows, reports).
- `site/` (WooCommerce): `client.py` (settings, HTTP client, webhooks, sync log), `stock.py` (worker, push to site, compare/reconcile, counts, `touch`), `orders.py` (pull and webhooks; one order is one sale), `history.py` (full history import), `matching.py` (panel product ↔ site product).
- Startup (`__init__.py`): seeds settings, registers events, supervised `erp.woo` worker, daily `erp.site_sync` 04:30.

## app/modules/pricing
`crawler.py` + `sources/` (digikala, torob, woocommerce, others) read competitor prices; `runner.py` starts crawls and reports progress over SSE; `schedule.py` daily crawl times; `matching.py`, `insights.py` (answers from offers), `research.py` (new products), `branding.py`, `textnorm.py`. Startup recovers a crawl cut by a restart.

## app/modules/media
`openrouter.py` client, `service.py` generation lifecycle (image, video) run server-side with live events, `validation.py`, `router.py`.

## Frontend
- `app/core/web/js/kit.js` re-exports `core.js`, `widgets.js`, `charts.js`, `periods.js` and jalali helpers; modules import only from it.
- `app.js`: shell and hash router; `freshView()` ends the previous page (cleanup, sheets) and gives the next one a new `#view`. `palette.js`: Ctrl/⌘K page jump.
- Pages: `core/web/js/pages/` and `modules/<id>/web/pages/`; each module has `web/index.js` and its own `<id>.css`.
- `app/core/web/css/ui.css`: all tokens in `:root`; design notes in `.interface-design/system.md`.

## Threading rule
Handlers that only touch the DB are plain `def` (run in the threadpool). Anything that calls `stock.touch()` (it wakes an asyncio event) runs on the loop thread: `async def`, or a caller already on the loop.

## Deploy
Push to `main` with `#deploy` in a commit message → `.github/workflows/deploy.yml` runs tests, POSTs a signed tarball to `/__deploy` (`deploy/webhook.py`) → `deploy/deploy.sh` (snapshot, install, migrate, restart, health check, rollback on failure). CI (`ci.yml`) runs tests on every push.
