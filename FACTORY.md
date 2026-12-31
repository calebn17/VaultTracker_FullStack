# FACTORY.md — VaultTracker mission charter (DRAFT)

Status: draft for Caleb's review. Not yet committed to the repo.

## Repo and owner

- Repo: `calebn17/VaultTracker_FullStack` (base branch `main`).
- Caleb Ngai is the only merge authority. Agents open draft PRs; no agent merges, pushes to `main`, or force-pushes.

## Eligible work and exclusions

Eligible:
- Features, bug fixes, tests, and docs across `VaultTrackerAPI` (FastAPI), `VaultTrackerWeb` (Next.js), `VaultTrackerIOS` (SwiftUI), and `VaultTrackerScanner` (local CSV CLI).
- Broker-agnostic import and sync work (recurring-buy estimates, statement/CSV imports, reconciliation), price refresh, dashboards, analytics, FIRE, households.

Exclusions (escalate to Caleb instead):
- Production deploys or production data (Render API, Neon Postgres), and any change to real user data.
- Secrets and credentials: `.env*`, Firebase service accounts, `GoogleService-Info.plist`, API keys.
- Changing the API–iOS contract values (dashboard category keys `crypto`, `stocks`, `cash`, `realEstate`, `retirement`; `account_type` values; `transaction_type` `buy`/`sell`) without Caleb's approval.
- Money movement or placing trades at any broker. The factory only reads and records holdings.
- External agent code that lives outside this repo (e.g. the Grok Bot Drive/Robinhood ingest agent), except for the API contract it calls.

## Intake

- GitHub issues labeled `factory-ready`, or a direct request from Caleb, which the orchestrator turns into an issue.
- Before planning, the orchestrator posts the restated goal and a "Done when" line on the issue and gets Caleb's confirmation.
- An admitted issue gets the `factory-claimed` label; skip issues that already have an open PR or that label.

## Limits

- At most 2 tasks or slices in flight at once; queue the rest.
- At most 2 review-to-revise cycles per task.
- When either budget is used up, stop and escalate to Caleb with the state and the blocking findings.

## Required verification commands

Taken from `.github/workflows/ci.yml` and the `CLAUDE.md` files. CI only runs a component's jobs when files under that component changed.

**API** (from `VaultTrackerAPI/`, Python 3.11):
```bash
ruff format --check .
ruff check --select E,F,I .          # blocking; W,C90,N are warnings only
python -m pytest tests/ -v          # SQLite, no secrets
```
Optional falsification check: `VT_BREAK_TESTS=1 ./venv/bin/python -m pytest tests/ -q` should produce failures.

**Web** (from `VaultTrackerWeb/`, Node 20):
```bash
npm ci
npx prettier --check .
npx eslint .
npm test                            # vitest run
npm run build                       # production build (not in CI, run locally)
npm run test:e2e                    # playwright test (not in CI; needs API + web running)
```

**iOS** (macOS + Xcode only; cannot run on Linux):
```bash
cd VaultTrackerIOS/VaultTracker && swiftlint lint
cd VaultTrackerIOS
cp VaultTracker/GoogleService-Info.plist.example VaultTracker/GoogleService-Info.plist   # CI does this
xcodebuild test -project VaultTracker.xcodeproj -testPlan VaultTrackerUnitTests -scheme VaultTracker \
  -destination 'platform=iOS Simulator,name=iPhone 17,OS=latest' -resultBundlePath TestResults.xcresult
```

**Scanner** (from `VaultTrackerScanner/`, Python 3.11+; not covered by CI path filters, so run it by hand):
```bash
ruff format --check .
ruff check --select E,F,I .
python -m pytest tests/ -v
```

Root-only edits (e.g. `CLAUDE.md`, `.github/workflows/ci.yml`) match no CI path filter, so all CI jobs are skipped for them.

## How to run end to end

Ports: API **8001**, web **3000**.

**API**
```bash
cd VaultTrackerAPI
python3 -m venv venv && ./venv/bin/pip install -r requirements.txt
cp .env.example .env          # already sets DEBUG_AUTH_ENABLED=true
./venv/bin/uvicorn app.main:app --reload --port 8001    # or ./start.sh
```
Docs at http://localhost:8001/docs. Default DB is SQLite (`./vaulttracker.db`); tables are created on startup with SQLAlchemy `create_all` (no migration tool). Postgres via `docker compose -f docker-compose.postgres.yml up -d` is optional. Stock prices need `ALPHA_VANTAGE_API_KEY` in `.env`; crypto prices use CoinGecko without a key.

**Web**
```bash
cd VaultTrackerWeb
cp .env.local.example .env.local   # NEXT_PUBLIC_API_URL=http://localhost:8001
npm install
npm run dev                        # http://localhost:3000
```

**Debug-auth test account:** with `DEBUG_AUTH_ENABLED=true`, the API maps `Authorization: Bearer vaulttracker-debug-user` to the fixed user `firebase_id = debug-user`. The web app offers a debug sign-in on `/login` (development builds only); placeholder Firebase keys in the example file are enough for it. The scanner sends the same debug token.

**Seed data** (debug user by default):
```bash
cd VaultTrackerAPI
./venv/bin/python scripts/seed_demo_portfolio.py            # add --clear to reset first
```
It creates demo accounts Chase (bank), Wells Fargo (other), Coinbase (cryptoExchange), Fidelity Brokerage (brokerage), and Fidelity 401(k) (retirement) with transaction history.

**Scanner**
```bash
cd VaultTrackerScanner
python3 -m venv .venv && ./.venv/bin/pip install -e ".[dev]"
# drop CSV exports in inbox/
./.venv/bin/python -m vaulttracker_scanner --root .           # preview
./.venv/bin/python -m vaulttracker_scanner --root . --apply   # POST to localhost:8001
```

**iOS:** open `VaultTrackerIOS/VaultTracker.xcodeproj` in Xcode on a Mac; DEBUG builds call `localhost:8001`.

## Design principles

1. Imported statements always win: they override estimates and never the other way around.
2. No manual entry wherever a source exists.
3. Nothing is tied to one broker. Robinhood, Schwab, and future accounts all use the same import path.
4. Estimated values are always visibly labeled as estimates.
5. Fewer steps beat more options.

## Project goals

- A recurring buy produces estimated holdings on schedule, valued at current prices.
- Importing a statement makes that account match the statement exactly up to its date, with zero leftover conflicting estimates.
- A statement saved to the Drive folder shows up in VaultTracker without Caleb doing anything else.
- Robinhood holdings in VaultTracker match what the connection reports.

## Empirical research rule

When the right approach is genuinely unclear, try two versions, pick by measured result, and write down why. Use sparingly (it doubles cost), and only when the design principles and project goals don't settle it.

## Reviewer calibration log

| date | reviewer model | bug planted | caught yes/no |
| --- | --- | --- | --- |
