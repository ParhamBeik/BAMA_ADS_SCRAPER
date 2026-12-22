# BAMA Ads Scraper contribution guide

## Project shape

- `bama-saas/` is the application root.
- `apps/common/` contains framework-light leaves.
- `apps/core/` owns domain models and analytics.
- `apps/jobs/` fetches and processes Bama listings.
- `apps/ml/` trains and scores optional learned models.
- `apps/accounts/` owns users, favorites, watchlists, and alerts.
- `ui/web/` is the React frontend.

Dependencies flow `common → core → {jobs, ml, accounts} → config`.

## Architecture

Read `bama-saas/ARCHITECTURE.md` at session start and before changing structure, data flow or app boundaries. (Claude Code also imports it through `CLAUDE.md`.)

## Required checks

The pre-push hook in `.githooks/` runs the lint check on every push. Turn it on once per
clone with `git config core.hooksPath .githooks`. Run the tests below yourself; the hook
cannot, because they need PostgreSQL.

From `bama-saas/`:

```bash
.venv/bin/ruff check .
.venv/bin/pytest -q
.venv/bin/python manage.py makemigrations --check --dry-run
```

From `bama-saas/ui/web/`:

```bash
npm run typecheck
npm test
npm run check:contrast
npm run build
```

PostgreSQL is required. Do not use SQLite. Local Compose publishes PostgreSQL on
host port `5433`.

## Safe changes

- Before changing anything that stores data (photos, payloads, tables, volumes,
  caches), read and follow `bama-saas/docs/STORAGE-POLICY.md`. The VPS has no
  backups and a 100 GB disk shared by four apps.
- Preserve unrelated dirty files, especially `work/` audit material.
- Do not print secrets, tokens, cookies, or database URLs.
- Keep `apps/ml.urls` before `apps.core.urls` in `config/urls.py`.
- Keep `ml_train` immediately before `ml_score` in `apps/jobs/pipeline.py`.
- Run `bash -n` or `sh -n` on changed deployment scripts.
- Do not deploy, push, or mutate production without explicit authorization.

## Before/after proof in PRs

Every PR that changes what users see, or what the API returns, carries proof in its
description, so a reviewer (a person, the Codex review or a cloud agent) can judge it
without running it:

- Screens: a Before / After table of screenshots. "Before" is the live site
  (https://bama.parhambm.ir) or `main`; "after" is the fixed branch running locally. Use the same page,
  data and window size on both sides, and add phone width (393 px) when the layout changes.
- Backend: the same request before and after, with one line on why the "after" value is right.
- Upload the images through GitHub's web page; never commit screenshots to the repo.
  A change whose proof is not ready yet says "not shown" and why.
