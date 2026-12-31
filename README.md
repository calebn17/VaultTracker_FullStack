# VaultTracker

VaultTracker is a personal net-worth tracker. You sign in, record buy and sell transactions across crypto, stocks, cash, real estate, and retirement, then view dashboard totals, analytics, price refresh, net-worth history, a FIRE calculator, and optional two-person household views.

Identity is Firebase Auth (Google). Clients send the Firebase JWT as a Bearer token. The API verifies it and scopes every read and write to that user.

## Components

| Directory | Role |
| --- | --- |
| [`VaultTrackerAPI/`](VaultTrackerAPI/) | FastAPI backend (`/api/v1`). SQLite locally, PostgreSQL in production. Deployed on Render. Commands and setup: [`VaultTrackerAPI/CLAUDE.md`](VaultTrackerAPI/CLAUDE.md). Architecture: [`VaultTrackerAPI/Documentation/system_design.md`](VaultTrackerAPI/Documentation/system_design.md). |
| [`VaultTrackerWeb/`](VaultTrackerWeb/) | Next.js browser client. Talks to the same API. Commands: [`VaultTrackerWeb/CLAUDE.md`](VaultTrackerWeb/CLAUDE.md). Architecture: [`VaultTrackerWeb/Documentation/system_design.md`](VaultTrackerWeb/Documentation/system_design.md). |
| [`VaultTrackerIOS/`](VaultTrackerIOS/) | SwiftUI iOS client. Needs **macOS and Xcode**. Commands: [`VaultTrackerIOS/VaultTracker/CLAUDE.md`](VaultTrackerIOS/VaultTracker/CLAUDE.md). Architecture: [`VaultTrackerIOS/VaultTracker/Documentation/system_design.md`](VaultTrackerIOS/VaultTracker/Documentation/system_design.md). |
| [`VaultTrackerScanner/`](VaultTrackerScanner/) | Maintainer-only local CLI. Reads broker CSVs from `inbox/`, previews smart-transaction payloads, and can POST them to the API. Details: [`VaultTrackerScanner/README.md`](VaultTrackerScanner/README.md). |

Cross-cutting design lives in [`Documentation/VaultTracker System Design.md`](Documentation/VaultTracker%20System%20Design.md) and [`Documentation/system_design.md`](Documentation/system_design.md). Agent and command notes: [`CLAUDE.md`](CLAUDE.md).

## Local quick start (debug auth)

Debug auth lets the API, web app, and scanner run without Google sign-in. The API maps Bearer `vaulttracker-debug-user` to a fixed local user when `DEBUG_AUTH_ENABLED=true`.

Real Google sign-in needs the **untracked** Firebase and env files (API `.env` with Firebase Admin credentials, web `.env.local` with Firebase web keys, iOS `GoogleService-Info.plist`). Copy the example templates; do not commit secrets.

The local API listens on **port 8001**. The web app stays on **port 3000**.

### 1. API

```bash
cd VaultTrackerAPI
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
cp .env.example .env
# .env.example already sets DEBUG_AUTH_ENABLED=true
./venv/bin/uvicorn app.main:app --reload --port 8001
# or: ./start.sh
```

Docs: [http://localhost:8001/docs](http://localhost:8001/docs). Default database is SQLite. Postgres via Docker is optional; see [`VaultTrackerAPI/CLAUDE.md`](VaultTrackerAPI/CLAUDE.md).

### 2. Web app

In a second terminal, with the API running:

```bash
cd VaultTrackerWeb
cp .env.local.example .env.local
# NEXT_PUBLIC_API_URL should be http://localhost:8001
npm install
npm run dev
```

Open [http://localhost:3000](http://localhost:3000) and use the debug sign-in on `/login` (development builds only). Placeholder Firebase keys in the example file are enough for debug auth.

### 3. Scanner

With the API running and debug auth enabled:

```bash
cd VaultTrackerScanner
python3 -m venv .venv
./.venv/bin/pip install -e ".[dev]"
# drop CSV exports in inbox/
./.venv/bin/python -m vaulttracker_scanner --root .
./.venv/bin/python -m vaulttracker_scanner --root . --apply
```

Preview first. `--apply` POSTs to `http://localhost:8001`. Confirm before a live import. Agent steps: [`VaultTrackerScanner/Documentation/Scan_Agent_Workflow.md`](VaultTrackerScanner/Documentation/Scan_Agent_Workflow.md).

### iOS

Open `VaultTrackerIOS/VaultTracker.xcodeproj` in Xcode on a Mac. DEBUG builds call `localhost:8001` (override with the `API_HOST` scheme env var on a real device). See [`VaultTrackerIOS/VaultTracker/CLAUDE.md`](VaultTrackerIOS/VaultTracker/CLAUDE.md).
