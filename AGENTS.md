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
| Restart panel container | `bash scripts/aeza-ssh.sh restart` |
| Trigger server DB backup | `bash scripts/aeza-ssh.sh backup` |
| Deploy panel directly to Aeza (Docker rebuild) | `bash scripts/aeza-ssh.sh deploy` — **only when the user explicitly asks to deploy** |
| Run custom command on Aeza | `bash scripts/aeza-ssh.sh cmd "<command>"` |
| Deploy via GitHub Actions (legacy webhook, if configured) | Commit on `main` with `#deploy` in the commit message and `git push` |

## Team Git Sync Workflow (Mandatory — Multiple Contributors)

Multiple people/agents work on this repository concurrently:
1. **Before starting any task or edit:** always run `git pull --rebase origin main` (check `git status` first) so you never overwrite a teammate's changes.
2. **After finishing and verifying your work:** commit cleanly and run `git push origin main` (never leave completed work unpushed; if push is rejected, run `git pull --rebase origin main` and push again).
3. **Never** include `#deploy` in a commit message unless the user explicitly asks to deploy.

## Safety Rules

1. **NEVER** commit `.env`, `data/`, `aiko-backup-*`, or `aiko-db-*.zip`.
2. **NEVER** put `#deploy` in a commit message or run `scripts/panel-deploy.sh` unless the user explicitly asks to deploy to production.
3. Always run `.venv/bin/python -m pytest -q` before pushing or deploying.
4. Migrations in `app/` are append-only — never edit an already-applied `NNNN_*` migration.
