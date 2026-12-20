# Fog Mode

**WinterHacks 2026** · Built on AWS (Sydney `ap-southeast-2`)

Fog Mode watches Indian Railways journeys during winter fog and warns travellers when a delayed first train puts a connecting second train at risk (`SAFE` / `WATCH` / `AT RISK`), or sends plain delay updates (`INFO`) for a single-train trip.

Instead of just showing raw delay numbers, Fog Mode accounts for minimum change time, remaining distance uncertainty, data freshness, and hysteresis so travellers know **when to act** and what next scheduled service is available.

---

## Architecture

```mermaid
flowchart LR
    User["Traveller Browser"] -->|GET / POST| WebURL["Lambda Function URL (fogmode-web)"]
    WebURL -->|Reads / Writes| DDB["DynamoDB (fogmode)"]
    WebURL -->|Invokes| Check["Lambda (fogmode-check)"]
    Sched["EventBridge Scheduler (fogmode-replay-tick)"] -->|1 min tick| Check
    Check -->|Reads / Saves State & Card| DDB
    Check -->|Level-change alerts| SNS["Amazon SNS (fogmode-alerts)"]
    SNS -->|Email| Sub["Confirmed Subscriber"]
    Check -.->|Live mode| RR["RailRadar API"]
    Check -.->|Replay mode| Data["data/*.json (17 Dec 2026)"]
```

- **`fogmode-web` (`fogmode.web.lambda_handler`)**: Serves `web/index.html`, validates trip inputs, enforces trip/IP/API caps, auto-advances replay polls, and returns sanitized status cards (never exposing email or phone).
- **`fogmode-check` (`fogmode.handler.lambda_handler`)**: Evaluates train readings, applies hysteresis, saves the latest status card to DynamoDB `STATE`, and publishes to SNS when `SEND_EMAILS=true`.
- **DynamoDB (`fogmode`)**: Stores `TRIP#<id> / CONFIG`, `TRIP#<id> / STATE` (including `card`), `META / QUOTA` (daily & total live call counters), `IP#<hash> / DAY#<date>`, and `CACHE#<train>#<date> / LIVE`.

---

## How the Alert Decision Works

- **Margin**: `scheduled_gap + d2 - d1 - MCT` (default `MCT = 10` min; `d2` defaults to `7` min until train 2 starts running).
- **Distance cushion**: `5 + min(15, remaining_km / 40)` minutes.
- **Score**: `margin - cushion` → `AT RISK` (`< 0`), `WATCH` (`0` to `< 10`), `SAFE` (`>= 10`). More than 250 km out, `AT RISK` is capped to `WATCH` unless `margin < -30`.
- **Hysteresis & freshness**: Worsens on one reading, improves only after two consecutive better readings, spaces alerts by at least 20 minutes (except immediate `AT RISK` upgrades), and never improves the level when sighting data is older than 20 minutes.

---

## Data & Credits

- **Train data**: Powered by the **RailRadar API** (`https://railradar.in`).
- **Recorded replay runs**: Three runs captured on **17 Dec 2026** (inside the WinterHacks event window) live directly in `data/`:
  - `data/12205_17-12-2026.json`
  - `data/12413_17-12-2026.json`
  - `data/15013_17-12-2026.json`
  - *(Note: An early commit held three Dec 14/15 captures for reference only; those files were removed in `817c756` and are not used.)*
- **Replay honesty**: Replay steps advance a simulated clock without peeking at future stops ("reconstructed replay of observed times").
- **AI tools used**: **Claude** and **Antigravity** (used for planning, backend/frontend implementation, and testing).

---

## Local Testing & Deploy (AWS Sydney `ap-southeast-2`)

### Run unit tests locally
```cmd
python tests\test_risk.py
python tests\test_web.py
```

### Build `fogmode.zip` (Windows Command Prompt)
```cmd
rmdir /s /q build
mkdir build
xcopy src\fogmode build\fogmode /e /i /y
xcopy data build\data /e /i /y
xcopy web build\web /e /i /y
rmdir /s /q build\fogmode\__pycache__
cd build
python -m zipfile -c ..\fogmode.zip fogmode data web
cd ..
```

### Lambda Environment Variables
- **`fogmode-check`**: `TABLE_NAME=fogmode`, `TOPIC_ARN=<sns-arn>`, `DATA_MODE=replay`, `SEND_EMAILS=false` (`true` to send SNS emails), `LIVE_ENABLED=false` (kill switch for live RailRadar calls).
- **`fogmode-web`**: `TABLE_NAME=fogmode`, `CHECK_FUNCTION=fogmode-check`, `DATA_MODE=replay`, `LIVE_ENABLED=false`, `MAX_TRIPS=50`, `MAX_LIVE_CALLS=100`, `DAILY_LIVE_CALLS=20`.

---

## Limitations & Next Steps

- **IAM role**: Both Lambdas use the account's existing `PowerUserRole` for hackathon speed; production would use a least-privilege role scoped to `fogmode` DynamoDB items, `fogmode-check` invoke, and `sns:Publish`.
- **Quota protection**: Public demo runs in replay mode by default (17 Dec 2026); hybrid live mode is gated behind `LIVE_ENABLED=true` with a 10-minute cache, 20 calls/day cap, 100 total cap, and 2 live trips per hashed IP per day to protect the 500/month RailRadar free quota.
- **Email alerts**: SNS delivers to the confirmed demo subscriber; per-user emails in production would use Amazon SES or per-trip SNS subscription filter policies.
- **Next options**: Alternate trains are scanned from recorded runs in `data/`, and suggestions always note that a valid ticket is required.
- **Scope**: Up to two trains (one interchange) per trip in v1; multi-leg journeys are a planned next step.
