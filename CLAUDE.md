# CLAUDE.md

## UI skills

- All UI work: `interface-design`. Design decisions live in `.interface-design/system.md`. Read it before any UI
  work and keep it updated.
- Styling lives in `app/core/web/css/ui.css`. Every color, font, radius and spacing value goes through a CSS custom
  property declared in `:root`. No new hex values or magic numbers in rules. If tokens don't exist yet, propose a
  token block before using new values.
- Module stylesheets (`app/modules/<id>/web/<id>.css`) only add module-specific components; they never restyle shared
  ones and use the same tokens.
- Review skills are manual-only (`disable-model-invocation: true`): `better-typography`, `better-accessibility`,
  `better-layout`, `better-writing`, `interface-review`, `review-animations`, `remove-animations`, `break-ui`,
  `web-design-guidelines`. `npx skills update` may drop that flag; re-apply it after updates.

## Conflict rules (these override any individual skill)

- Persian text: no `letter-spacing`, no `text-transform`. Labels, table headers and tags use normal weight/tracking.
- Hierarchy: weight + color before size. One accent (Aiko pink) for the one primary action and the main figure of a
  screen. One depth strategy: hairline borders (`--line`); shadows only on floating layers.
- Motion: transform/opacity only, under 250ms, `--ease-*`/`--dur-*` tokens, none on keyboard shortcuts or repeated
  actions. Respect `prefers-reduced-motion`.
- RTL only (`dir="rtl"`, Persian). Logical properties (`margin-inline-start`, `inset-inline-end`,
  `text-align: start`), never left/right except for physical geometry such as safe-area insets. Vazirmatn only.
- No hover-only actions: everything reachable by tap and keyboard.

## Review workflow (before merging UI)

1. `/interface-review` on the branch
2. `/break-ui` on any new data-heavy component (long names, empty lists, huge counts)
3. `/better-accessibility` on forms and dialogs
4. `/web-design-guidelines` as the last pass

## Code rules

- Layers: router → `deps` / `queries` / `ledger`. No SQL in routers; the ledger is the only writer of stock and
  average cost. Map of the code: `ARCHITECTURE.md`.
- Input: Pydantic models for simple id/number bodies, `Annotated[dict, Body()]` otherwise. Malformed input is 422
  through the shared validation handler in `app/main.py`.
- Tests first for bug fixes; characterisation tests must stay green for refactors.
- Migrations are append-only: never edit an existing `NNNN_*` file (they have run in production).
- Deploy: a push to `main` whose commit message contains `#deploy` deploys straight to production
  (`.github/workflows/deploy.yml` → `deploy/webhook.py` → `deploy/deploy.sh`). Never put `#deploy` in a commit
  message unless the owner explicitly asks.
- Commits are in the owner's name only, no `Co-Authored-By` trailer. `docs/audit/` is never committed.
- Never touch `data/` or `aiko-backup-*`.

## Operations & Server Access

- **Team Git Sync (Mandatory):** Multiple people work on this repo — always `git pull --rebase origin main` before starting any task, and commit + `git push origin main` when done.
- All server credentials live in the gitignored `.env` file (see `.env.example` and `AGENTS.md`).
- Check connections: `bash scripts/check-access.sh`
- Aeza VPS operations: `bash scripts/aeza-ssh.sh {status|logs|restart|backup|cmd}`
- Direct signed deploy (alternative to `#deploy` commit): `bash scripts/panel-deploy.sh` (only when explicitly asked to deploy).
