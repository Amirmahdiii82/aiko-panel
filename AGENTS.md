# AGENTS.md — Aiko Panel

Read `CLAUDE.md` and `ARCHITECTURE.md` before making code or UI changes. All rules in `CLAUDE.md` apply to every AI agent (Claude Code, Codex, Antigravity, Cursor, etc.).

## Environment & Secrets (`.env`)

- All credentials live in a local `.env` file in the repo root (gitignored — **NEVER** commit `.env`, print its secret values in commit messages, or copy it into tracked files).
- See `.env.example` for the full list of variables.
- Run `bash scripts/check-access.sh` first to verify that `.env`, the live panel, and Aeza SSH access are working.

## Server & Deployment Operations

| Task | Command |
|---|---|
| Verify all connections | `bash scripts/check-access.sh` |
| Run unit tests locally | `.venv/bin/python -m pytest -q` |
| Run app locally | `.venv/bin/python -m app serve` (`http://127.0.0.1:8020`) |
| Check Aeza server status & health | `bash scripts/aeza-ssh.sh status` |
| View live panel logs | `bash scripts/aeza-ssh.sh logs 150` |
| Restart panel service | `bash scripts/aeza-ssh.sh restart` |
| Trigger server DB backup | `bash scripts/aeza-ssh.sh backup` |
| Run custom command on Aeza | `bash scripts/aeza-ssh.sh cmd "<command>"` |
| Deploy via GitHub Actions (recommended) | Commit on `main` with `#deploy` in the commit message and `git push` — **only when the user explicitly asks to deploy** |
| Direct signed deploy (no SSH needed) | `bash scripts/panel-deploy.sh` (uses `DEPLOY_SECRET` from `.env`) |

## Safety Rules

1. **NEVER** commit `.env`, `data/`, `aiko-backup-*`, or `aiko-db-*.zip`.
2. **NEVER** put `#deploy` in a commit message or run `scripts/panel-deploy.sh` unless the user explicitly asks to deploy to production.
3. Always run `.venv/bin/python -m pytest -q` before pushing or deploying.
4. Migrations in `app/` are append-only — never edit an already-applied `NNNN_*` migration.
