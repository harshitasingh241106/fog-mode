# Fog Mode

**WinterHacks 2026** · Built on AWS (`ap-southeast-2`)

> *Sleep through the fog, not your connection.*

**Live Web App:** https://lifb33gxzgkhrheev5nb75hegi0drhdd.lambda-url.ap-southeast-2.on.aws/

Fog Mode monitors Indian Railways journeys during winter fog and warns travellers when a delayed first train puts a connecting second train at risk (`SAFE` / `WATCH` / `AT RISK`), or sends plain delay updates (`INFO`) for single-train trips.

---

## The Problem

During North Indian winter fog, overnight trains regularly lose or make up 30–90 minutes. Existing status apps only show raw delay numbers — they don't tell a sleeping passenger **whether their connection still holds**, account for platform-change time or patchy GPS sightings, or surface the next scheduled service if the connection is missed.

---

## How to Use

Open the live web app: https://lifb33gxzgkhrheev5nb75hegi0drhdd.lambda-url.ap-southeast-2.on.aws/

### Option A — Quick Demo (`Play demo night`)
1. Click **Play demo night** (no form input needed).
2. Watch the reconstructed replay of **12205 → 15013** changing at **Ajmer Jn (`AII`)** on **17 Dec 2026** progress through **`WATCH` → `AT RISK` → `SAFE`**, including the next scheduled option and IRCTC refund tip.

### Option B — Check Your Own Trip (`Watch my trip`)
1. **First train number** *(required)*: Enter a 4–6 digit train number (e.g. `12205` or `12413`).
2. **Second train** *(optional)*: Enter your connecting train (e.g. `15013`) for connection risk alerts, or leave blank for single-train delay updates (`INFO`).
3. **Boarding station / Destination** *(optional)*: Enter an IRCTC station code (e.g. `JP`, `DLI`) or city name.
4. **Boarding date** *(required)*: Use **`2026-12-17`** for recorded replay runs (`12205`, `12413`, `15013`).
5. **Email** *(required)* / **Phone** *(optional)* and click **Watch my trip**.

---

## Screenshots

| Demo Replay (`12205 → 15013` at Ajmer Jn) | Demo Replay (`AT RISK` + Next Option) | Live RailRadar Check (`12205 → 14801` at Marwar Jn) |
|---|---|---|
| ![Fog Mode demo replay](docs/demo_replay_ss/Screenshot%202026-12-20%20102303.png) | ![Fog Mode AT RISK alert](docs/demo_replay_ss/Screenshot%20(610).png) | ![Fog Mode live RailRadar check](docs/live_tests/Screenshot%202026-12-20%20101612.png) |

---

## AWS Architecture

```mermaid
flowchart LR
    User["Traveller Browser"] -->|GET / POST| WebURL["Lambda Function URL (fogmode-web)"]
    WebURL -->|Reads / Writes| DDB["Amazon DynamoDB (fogmode)"]
    WebURL -->|Invokes| Check["AWS Lambda (fogmode-check)"]
    Sched["EventBridge Scheduler (fogmode-replay-tick)"] -->|Scheduled tick| Check
    Check -->|Saves State & Card| DDB
    Check -->|Level-change alerts| SNS["Amazon SNS (fogmode-alerts)"]
    SNS -->|Email| Sub["Confirmed Subscriber"]
    Check -.->|Live mode| RR["RailRadar API"]
    Check -.->|Replay mode| Data["Recorded Runs (17 Dec 2026)"]

    classDef client fill:#1e293b,stroke:#64748b,color:#f8fafc
    classDef compute fill:#7c2d12,stroke:#f97316,color:#fff7ed
    classDef storage fill:#1e3a8a,stroke:#3b82f6,color:#eff6ff
    classDef events fill:#581c87,stroke:#a855f7,color:#faf5ff
    classDef external fill:#064e3b,stroke:#10b981,color:#ecfdf5

    class User,Sub client
    class WebURL,Check compute
    class DDB storage
    class Sched,SNS events
    class RR,Data external
```

- **AWS Lambda (`fogmode-web`) + Function URL**: Serves the single-file UI, validates inputs, enforces trip/IP/API caps, auto-advances replay polls, and strips private fields (`email`, `phone`) from status responses.
- **AWS Lambda (`fogmode-check`)**: Runs the risk engine (`risk.py`), saves `Decimal`-safe status cards to DynamoDB `STATE`, and publishes level-change alerts to SNS when `SEND_EMAILS=true`.
- **Amazon DynamoDB (`fogmode`)**: Stores trip configs (`TRIP#<id>/CONFIG`), state & status cards (`TRIP#<id>/STATE`), 10-minute live API cache (`CACHE#<train>#<date>/LIVE`), daily/total quota (`META/QUOTA`), and hashed per-IP daily limits (`IP#<hash>/DAY#<date>`).
- **Amazon EventBridge Scheduler & Amazon SNS**: Drives scheduled checks (`fogmode-replay-tick`) and delivers alert emails (`fogmode-alerts`).

---

## How the Alert Decision Works

- **Margin**: `scheduled_gap + d2 - d1 - MCT` (default `MCT = 10` min; `d2` defaults to `7` min until train 2 starts running).
- **Distance Cushion**: `5 + min(15, remaining_km / 40)` minutes.
- **Score**: `margin - cushion` → `AT RISK` (`< 0`), `WATCH` (`0` to `< 10`), `SAFE` (`>= 10`). More than 250 km from the interchange, `AT RISK` is capped to `WATCH` unless `margin < -30`.
- **Hysteresis & Freshness**: Escalates immediately on worsening readings, requires two consecutive improvements before downgrading risk, spaces email alerts by 20 minutes, and never improves risk on sightings older than 20 minutes.

---

## Repository Structure

```text
├── data/                # Recorded 17 Dec 2026 runs + 5,208-train static timetable (timetable.json.gz)
├── docs/                # Demo and live-test screenshots
├── scripts/dry_run.py   # Offline CLI replay helper
├── src/fogmode/         # risk.py, replay.py, live.py, messages.py, handler.py, web.py
├── tests/               # Unit tests (risk engine, validation, caps, API)
└── web/index.html       # Self-contained responsive frontend (also supports ?demo / file://)
```

---

## Data, Credits & Limitations

- **Train Data**: Live/recorded status powered by the **[RailRadar API](https://railradar.in)**; all-India static schedule index (`data/timetable.json.gz`, 5,208 trains) built from the open **[DataMeet Indian Railways](https://github.com/datameet/railways)** dataset.
- **Recorded Replay Data**: Three runs captured on **17 Dec 2026** (within the WinterHacks event window) in `data/`. Replay is a *reconstructed replay of observed times* — it never peeks at future stops. *(An early commit held three Dec 14/15 captures for reference only; those were removed in `817c756` and are not used.)*
- **AI Tools Used**: **Claude** and **Antigravity** (architecture, implementation, UI design, and testing).
- **Limitations**:
  - Both Lambdas use the account's existing `PowerUserRole` for hackathon speed; production would use a least-privilege IAM role.
  - Public demo runs in replay mode by default (`LIVE_ENABLED=false` when not testing) to protect the 500/month RailRadar free quota.
  - SNS delivers emails to the confirmed demo subscriber; multi-user alerts in production would use Amazon SES or per-trip SNS filter policies.
  - Alternate train suggestions combine a static timetable index (`data/timetable.json.gz`, 5,208 trains) with top-2 live verification (when live mode is on) and do not imply ticket availability.
  - Supports up to two trains (one interchange) in v1.
