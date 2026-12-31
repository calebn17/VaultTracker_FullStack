# Automatic asset value sync: plan

## 1. Approach

**Findings that shape the design**

- `Asset` is one row per user and symbol, not per account. "The account matches the statement" therefore has to be computed from transactions grouped by (account, asset).
- `update_asset_from_transaction` revalues the whole position at the price of the latest write. A backdated import would misprice it.
- There is no migration tool. `create_all` adds tables but never adds columns to existing ones.
- Nothing in the backend runs on a schedule, and Render runs only the web process.
- `_resolve_account_and_asset` matches by symbol and ignores category, so VOO in a 401(k) and VOO in a brokerage account share one row and one category.

**Design**

1. **Estimates are ordinary transactions with `source = "estimate"`.** Existing totals, analytics and FIRE include them automatically.
2. **One idempotent job, `POST /api/v1/sync/run`,** creates due purchases and then refreshes prices.
   - The Grok agent calls it daily after market close. The web dashboard also calls it on load, so a missed agent run catches up.
   - Quantity is amount ÷ current price. If the quote fails, it uses the asset's last known price. If there is none, the purchase stays `pending_price` and is retried.
   - Weekend dates roll to Monday for non-crypto assets. Market holidays are not modeled.
3. **One broker-agnostic import endpoint, `POST /api/v1/imports`,** takes normalized JSON of two kinds:
   - `statement`: the complete holdings of an account on a date, plus optional transactions. This is a checkpoint.
   - `activity`: transactions over a date range. It replaces estimates only inside that range, because it cannot prove a full position.
4. **Reconciliation runs in one database transaction:**
   - Delete the account's estimates dated on or before the statement date.
   - Insert the statement's transactions, skipping duplicates.
   - Add `adjustment` transactions so each position equals the statement. Holdings missing from the statement go to zero.
   - Apply the net change to `Asset.quantity` and revalue at the newest known price.
5. **Checkpoints replay in statement-date order.** Adjustments are derived rows, rebuilt from the affected date forward. A later manual edit dated before a checkpoint also triggers a rebuild, so it cannot override a statement.
6. **Dates compare as UTC calendar dates,** matching the existing net-worth code.

**Known limits**

- Manual transactions are kept, and adjustments correct around them.
- If a statement has no transaction list, gain/loss for corrected shares starts from the statement price.
- Past net-worth points are not rewritten.
- Undoing an import is a follow-up. A corrected statement for the same date replaces the earlier one.
- Deleting an account leaves its asset totals stale today. That bug is outside this work.

## 2. Data model changes

**New tables**

| Table | Key fields |
| --- | --- |
| `recurring_buys` | `user_id`, `account_id`, `asset_name`, `symbol`, `category`, `amount`, `frequency` (weekly, biweekly, semimonthly, monthly), `start_date`, `end_date?`, `status` (active, paused, ended) |
| `recurring_buy_occurrences` | `recurring_buy_id`, `scheduled_for`, `status` (estimated, pending_price, superseded, skipped), `quantity?`, `price?`, `transaction_id?`; unique on (`recurring_buy_id`, `scheduled_for`) |
| `account_imports` | `user_id`, `account_id`, `kind`, `period_start?`, `as_of`, `source_label`, `content_hash`, `payload` (normalized JSON), `created_at`; unique on (`account_id`, `content_hash`) |
| `api_tokens` | `user_id`, `name`, `prefix`, `token_hash` (unique), `created_at`, `last_used_at`, `revoked_at` |

- The occurrence ledger stops a deleted or superseded estimate from being created again.
- `recurring_buys` stores the asset's description, not an `asset_id`, because deleting an asset's last transaction deletes the asset.

**Added columns**

- `transactions`: `source` (`manual`, `estimate`, `import`, `adjustment`; default `manual`), `import_id?`, `external_id?`. Unique index on (`account_id`, `external_id`).
- `assets`: `last_price?`, `last_price_at?`.

**Migration**

- A small idempotent startup step, `app/migrations.py`, inspects the schema and adds missing columns and indexes. It works on SQLite and Postgres and adds no dependency.
- It is additive only, so the previous release still runs against the new schema.
- `DELETE /users/me/data` and the seed script's `--clear` must delete the new tables in foreign-key order.

## 3. API surface and authentication

**Authentication**

- Caleb creates a token on the web Profile page. It looks like `vtk_<random>`, is shown once, and only its SHA-256 hash is stored.
- The agent sends `Authorization: Bearer vtk_…`. No Firebase login or service account leaves the API.
- A new dependency, `get_agent_or_user`, accepts a token or a Firebase JWT. Only the endpoints marked "Token" use it.
- All other routes keep `get_current_user`, which returns 401 for `vtk_` tokens. A leaked token cannot delete data, edit transactions or create more tokens.

| Endpoint | Access | Purpose |
| --- | --- | --- |
| `GET /api/v1/sync/accounts` | Token | Accounts with id, positions, estimated portion and `statement_through` date |
| `POST /api/v1/sync/run` | Token | Create due estimates and refresh prices |
| `POST /api/v1/imports` | Token | Import a statement or activity; `?dry_run=true` previews |
| `GET /api/v1/imports?account_id=` | Token | Import history |
| `GET/POST /api/v1/recurring-buys`, `PUT/DELETE /api/v1/recurring-buys/{id}` | Firebase | Manage schedules; delete means "ended" |
| `GET/POST /api/v1/api-tokens`, `DELETE /api/v1/api-tokens/{id}` | Firebase | Manage tokens |

**Import request**

```json
{
  "account_id": "…", "kind": "statement", "as_of": "2027-01-31",
  "source_label": "schwab-2027-01.pdf", "total_value": 2095.96,
  "positions": [
    {"symbol": "VOO", "name": "Vanguard S&P 500 ETF", "category": "stocks", "quantity": 3.912, "price": 505.00},
    {"symbol": null, "name": "Cash", "category": "cash", "quantity": 120.40, "price": 1.0}
  ],
  "transactions": []
}
```

**Responses**

- `201`: `import_id`, `estimates_removed`, `transactions_added`, `transaction_ids`, `adjustments`, `positions`, `warnings`.
- `200` with `"duplicate": true`: the same content was already imported.
- `401`: bad or revoked token.
- `404`: unknown account. Imports never create accounts, so a typo cannot make a duplicate.
- `422`: future `as_of`, empty statement, negative quantity, or a control-total mismatch.

**Control total:** `total_value` is required for statements. The sum of quantity × price must match it within the larger of $1 or 0.1%. This catches misread PDFs before they change data.

**Agent responsibilities**

- Keep one Drive subfolder per account, mapped to its `account_id`.
- Convert each new file to this JSON, post it, and report any 422 to Caleb.
- Send Robinhood connector positions as a `statement` dated that day.
- Retry freely, since repeats are safe.

## 4. How it fits the existing scanner

- The scanner becomes the local, deterministic client of the same import endpoint and the manual fallback if the agent is down.
- Coinbase and Binance transaction CSVs move from row-by-row `/transactions/smart` calls to one `activity` import per account. Re-running a file stops duplicating rows.
- A new positions mode takes `--statement --account NAME --as-of DATE --total AMOUNT`. It maps common column names (symbol, description, quantity, price, market value) with no broker-specific code.
- `--vision-json` keeps working and can supply positions extracted from a PDF.
- Discovery, preview, archive and `VT_SCANNER_TOKEN` stay.
- Accounts must already exist. An unknown name exits 1 and lists the valid ones.
- `/transactions/smart` stays for web and iOS.

## 5. Files likely touched

- **API, new:**
  - `app/migrations.py`, `app/clock.py`
  - models, schemas and services for tokens, recurring buys, imports, positions, reconciliation and sync
  - `app/routers/automation/`
- **API, changed:**
  - `app/models/{transaction,asset,account,user,__init__}.py`, `app/main.py`, `app/config.py`, `app/dependencies.py`, `app/rate_limit.py`
  - `app/routers/{transactions,users}.py`, `app/schemas/{transaction,dashboard}.py`
  - `app/services/{asset_sync,transaction_service,price_service,dashboard_aggregate}.py`
  - `scripts/seed_demo_portfolio.py`, `tests/conftest.py`
- **Web:** dashboard, accounts, transactions, analytics, FIRE and profile pages; new `components/recurring/`; query hooks; `types/api.ts`.
- **iOS:** dashboard and transaction API models, mappers, `Home/`, unit tests.
- **Scanner:** `cli.py`, `import_payloads.py`, `models.py`, new `positions_parser.py`, tests, README.
- **Docs:** `Documentation/VaultTracker System Design.md`, new `Documentation/Agent_Import_Contract.md`.

`app/clock.py` supplies "today". A `VT_FAKE_TODAY` override works only when `DEBUG_AUTH_ENABLED=true`, so tests and videos can move through weeks.

## 6. Acceptance criteria

### AC1. A recurring buy creates estimated holdings on schedule at current prices

**(a) Tests first**
- Weekly $500 VOO starting Mon 2027-01-04 at $500: running on Jan 4 creates one estimate of 1.0 share.
- Running twice on one day creates one estimate. Running next on Jan 25 creates exactly the three missing ones.
- Monthly on the 31st lands on Feb 28. A Saturday stock buy rolls to Monday; a Saturday crypto buy does not.
- A paused schedule creates nothing. A deleted estimate does not return.
- A quote failure uses `last_price`. With no price at all, the occurrence is `pending_price` and fills on a later run.
- A price move from $500 to $505 revalues the full position.
- Amount ≤ 0, a past start date, or another user's account is rejected.

**(b) Proof**
- API: request and response pairs for create, run, repeated run, and a 422 for amount 0.
- UI: video of creating the schedule and the account growing across four simulated weeks.

**(c) Scenario:** Caleb opens Accounts, adds "$500 of VOO weekly in Schwab", and does nothing else. Each week the account shows another estimated purchase, and its value follows the current price.

### AC2. A statement makes the account match exactly, and estimating resumes afterward

**(a) Tests first**
- Four January estimates plus one on Feb 1, then the section 3 statement as of Jan 31. The account's Jan 31 position is 3.912 VOO and $120.40 cash, within 1e-6.
- No estimates remain on or before Jan 31, and the Feb 1 estimate survives.
- A holding absent from the statement goes to zero for that account.
- A manual buy dated Jan 10, added after the import, leaves the Jan 31 position unchanged.
- An `activity` import for Jan 10–20 removes only estimates in that range.
- An old statement price does not overwrite a newer `last_price`.
- `Asset.quantity` changes by exactly the account's net change.

**(b) Proof**
- API: import request and response, positions before and after, and a 404 for an unknown account.
- Data: transaction counts by `source` before and after, plus five sample rows.
- UI: video of the account before and after the import.

**(c) Scenario:** With Feb 1's $500 estimate priced at $505, Caleb's January Schwab statement is imported on Feb 2. The account shows 4.902099 VOO, of which 0.990099 is estimated, plus $120.40 cash, for a total of $2,595.96.

### AC3. Imports are safe to repeat and never half-apply

**(a) Tests first**
- Posting the same file twice returns 201, then 200 with `duplicate: true`, with identical row counts.
- Overlapping activity files add shared transactions once. Two genuinely identical buys on one day in one file are both kept.
- A control-total mismatch returns 422 and changes no rows.
- An exception injected mid-reconcile rolls everything back.
- `dry_run` returns the same summary as a real import and writes nothing.
- A corrected statement for the same date replaces the first.

**(b) Proof**
- API: pairs for first import, repeat, and control-total 422.
- Data: row counts for all affected tables before and after each.

**(c) Scenario:** The agent times out and resubmits a statement, then submits a badly read PDF. The first retry changes nothing. The second is rejected with the expected and computed totals, and the account is untouched.

### AC4. The external agent can authenticate, with limited access

**(a) Tests first**
- A valid token reaches the four token endpoints and sees only its owner's data.
- Revoked, unknown and malformed tokens return 401.
- A valid token gets 401 on `DELETE /users/me/data`, `/transactions` and `/api-tokens`.
- The plaintext is returned once and is absent from list responses and the database.
- Firebase and debug sign-in behave as before.

**(b) Proof**
- API: pairs for create, use, forbidden route, and use after revoke.
- UI: video of creating and revoking a token, with the token value masked.

**(c) Scenario:** Caleb creates "Grok agent", pastes the token into the agent, and the next run imports a file. After Caleb revokes it, the next run gets 401.

### AC5. Estimates are always visibly labeled

**(a) Tests first**
- Transactions return `source`. Holdings return `estimated_quantity` and `estimated_value`. The dashboard returns `estimatedValue`, including in household view.
- Web: holdings, transactions, accounts and net worth show an "Est." label when the estimated value is above 0, and none otherwise. Analytics and FIRE show an "includes estimates" note.
- iOS: models decode responses with and without the new fields, so old offline caches still load. Labels appear on Home holdings and net worth.
- Existing contract keys and values are unchanged.

**(b) Proof**
- API: dashboard response with and without estimates, and a 401.
- UI: web video, and an iOS Simulator video recorded on a Mac.

**(c) Scenario:** Caleb sees "includes $1,500 estimated" under net worth. After a statement covers those dates, the label disappears on web and iOS.

### AC6. Existing data survives the upgrade

**(a) Tests first**
- A database built with the old schema upgrades with row counts and values unchanged, and every transaction gets `source = manual`.
- Running the migration twice is a no-op. A fresh database gets the full schema.
- User data deletion and seed `--clear` empty the new tables.
- A buy with an existing symbol but a different category creates its own asset.

**(b) Proof**
- Data: seed a database on the old commit, upgrade it, and show counts before and after. Expected: 5 accounts, 10 assets, 79 transactions, 79 snapshots. Include a five-row sample. Repeat on local Docker Postgres.

**(c) Scenario:** Caleb starts the new version against an existing database. The dashboard total is identical to the cent.

### AC7. The scanner uses the same import path

**(a) Tests first**
- A positions CSV produces the expected `statement` body. Currency symbols, thousands separators and total rows are handled.
- Coinbase and Binance fixtures produce `activity` bodies.
- An unknown account, unrecognized columns, or an API 422 exits 1 with a clear message and writes no archive.
- Preview makes no import call.

**(b) Proof**
- CLI: command and output for a preview, a successful `--apply`, and a control-total failure with its exit code.

**(c) Scenario:** The agent is down, so Caleb drops a Schwab positions CSV in `inbox/` and runs the statement command. The account matches the file. Running it again reports a duplicate.

## 7. Slices

Each slice is sized under a day, has one owner, and shares no files with another. At most two run at once.

S1 makes `routers/automation/__init__.py` include any router module found in that folder. Later slices add endpoints without editing `main.py`.

| # | Name and scope | Files | Depends on | Proof |
| --- | --- | --- | --- | --- |
| S1 | **Data foundation:** models, migration, clock, data clearing, router folder | `app/models/*`, `app/migrations.py`, `app/clock.py`, `app/config.py`, `app/main.py`, `app/routers/automation/__init__.py`, `app/routers/users.py`, `scripts/seed_demo_portfolio.py`, `tests/test_migrations.py` | None | AC6 row counts and sample on SQLite and Postgres |
| S2 | **Agent tokens:** auth dependency, token endpoints, rate-limit key per token | `app/dependencies.py`, `app/rate_limit.py`, `app/schemas/api_token.py`, `app/services/api_token_service.py`, `app/routers/automation/api_tokens.py`, `tests/conftest.py`, `tests/test_api_tokens.py` | S1 | AC4 API pairs; token-endpoint checks use a test-only route |
| S3 | **Reconcile engine:** per-account positions, checkpoint replay, date coverage, last price, category-aware matching, hooks on manual writes, `source` in responses | `app/services/{positions,reconcile,asset_sync,transaction_service,price_service}.py`, `app/routers/transactions.py`, `app/schemas/transaction.py`, `tests/test_reconcile.py` | S1 | AC2 row counts by `source`; transaction request pairs including a 404 |
| S4 | **Import endpoint:** validation, control total, deduplication, dry run, history | `app/schemas/imports.py`, `app/services/import_service.py`, `app/routers/automation/imports.py`, `tests/test_imports.py` | S2, S3 | AC2 and AC3 API pairs and row counts |
| S5 | **Recurring buys and sync:** schedule dates, generation, price refresh, account status | `app/schemas/{recurring,sync}.py`, `app/services/{schedule,recurring_service,sync_service}.py`, `app/routers/automation/{recurring_buys,sync}.py`, `tests/test_{schedule,recurring_buys,sync}.py` | S2, S3 | AC1 API pairs including a 422 |
| S6 | **Dashboard estimate fields** and full backend flow test | `app/services/dashboard_aggregate.py`, `app/schemas/dashboard.py`, `tests/test_dashboard_estimates.py`, `tests/test_auto_sync_flow.py` | S4, S5 | AC5 API pairs; passing AC2 scenario |
| S7 | **Web labels and sync on load** | `src/types/api.ts`, `src/components/estimate-badge.tsx`, `src/lib/queries/use-sync.ts`, `src/components/dashboard/holdings-grid.tsx`, `src/components/transactions/transaction-table.tsx`, dashboard, analytics and FIRE pages, their tests, `e2e/estimates.spec.ts` | S6 | AC5 web video |
| S8 | **Web recurring buys and account positions** | `src/app/(authenticated)/accounts/page.tsx`, `src/components/accounts/*`, `src/components/recurring/*`, `src/lib/queries/use-recurring-buys.ts`, tests, `e2e/recurring-buys.spec.ts` | S7 | AC1 and AC2 videos |
| S9 | **Web token management** | `src/app/(authenticated)/profile/page.tsx`, `src/components/profile/api-tokens-card.tsx`, `src/lib/queries/use-api-tokens.ts`, tests, `e2e/api-tokens.spec.ts` | S2 | AC4 video |
| S10 | **Scanner on the import path** | `VaultTrackerScanner/src/**`, `tests/**`, `README.md`, `Documentation/Scan_Agent_Workflow.md` | S4, S5 | AC7 command output, normal and failing |
| S11 | **iOS labels** (needs a Mac) | `API/Models/{APIDashboardResponse,APITransactionModels}.swift`, `API/Mappers/{DashboardMapper,HouseholdDashboardMapper,TransactionMapper}.swift`, `Models/Transaction.swift`, `Home/*`, matching unit tests | S6 | AC5 Simulator video and unit test results |
| S12 | **Docs:** agent contract with examples, and the required update to `Documentation/VaultTracker System Design.md` | `Documentation/*`, root `README.md`, `CLAUDE.md`, `VaultTrackerAPI/Documentation/system_design.md` | S1–S11 | Every documented request run against a local API, with output |

**Order:** S1 → S2 + S3 → S4 + S5 → S6 + S9 → S7 + S10 → S8 + S11 → S12.

**Checks:** each slice runs its component's required commands from `FACTORY.md`. S10 runs by hand because CI does not cover the scanner.

## 8. Open product questions

1. **Where does recurring-buy money come from?** If it leaves a bank account tracked in VaultTracker, net worth is overstated by each purchase until that bank's statement arrives. The plan assumes outside money, such as payroll. The alternative is an optional "paid from" account on the schedule, which changes S1 and S5.
2. **Can you provide one redacted sample of each file you will save?** That means a Schwab statement PDF, a Schwab positions CSV, and any other account. S10's column mapping and the agent's PDF conversion can only be proven against real layouts.
3. **How many different stock and fund tickers do you hold?** Alpha Vantage's free tier has a small daily request cap (25 as I recall; confirm for your key). Sync updates the stalest prices first, but going over the cap means some prices lag or you need a paid plan.
4. **Is iOS label-only acceptable for the first version?** The plan puts schedule setup on web only and adds estimate labels to iOS. iOS setup screens would be a separate task.

Separately, you would need to approve and run the production steps: a Neon backup, the deploy that adds columns, and creating the agent's token.

## Caleb's decisions (Dec 31, 2026)
1. Recurring-buy funding comes from outside money (payroll). Don't deduct from any tracked account, and add no "paid from" field in v1.
2. Caleb holds roughly 10-25 distinct stock and fund tickers. Stay on the Alpha Vantage free tier for v1: at most one quote per ticker per day, cache aggressively, and fall back to the last known price (already in the plan). Make the price provider swappable.
3. iOS v1 shows estimate labels only. Recurring-buy setup is web-only.
4. Sample Schwab files (statement PDF and positions CSV) are still pending from Caleb. Slices depending on real file layouts (the Drive ingestion mapping) wait for them. S1-S9 do not.
5. (Revises decision 1, 5:27 PM ET) Caleb funds his brokerages with scheduled bank transfers into the brokerage cash balance (Robinhood today, and Schwab likely the same), and buys spend that cash. The source bank is NOT tracked in VaultTracker. Model:
   - Two schedule kinds on a brokerage account: recurring TRANSFER (outside money in, which adds estimated cash to the account) and recurring BUY (converts the account's cash into shares at the current price, so the account net change is about zero apart from price moves).
   - Estimated buys must reduce the account's estimated cash. They must never add net new money. If estimated cash would go negative, still record the buy and flag the account (statement reconciliation will fix it).
   - Statements reconcile cash as a position, exactly like holdings.
