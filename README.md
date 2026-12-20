# Fog Mode

[![WinterHacks 2026](https://img.shields.io/badge/WinterHacks_2026-Bharat_Builds_Tour-0ea5e9?style=flat-square)](https://www.wemakedevs.org/aws/winter)
[![Built on AWS](https://img.shields.io/badge/AWS-Lambda_%7C_DynamoDB_%7C_EventBridge_%7C_SNS-f97316?style=flat-square)](https://aws.amazon.com/)
[![Python 3.13](https://img.shields.io/badge/Python-3.13-3b82f6?style=flat-square)](https://www.python.org/)
[![Live App](https://img.shields.io/badge/Live_Demo-Open_Fog_Mode-22c55e?style=flat-square)](https://lifb33gxzgkhrheev5nb75hegi0drhdd.lambda-url.ap-southeast-2.on.aws/)

> **Sleep through the fog, not your connection.**

**Live Web App:** https://lifb33gxzgkhrheev5nb75hegi0drhdd.lambda-url.ap-southeast-2.on.aws/

Fog Mode is an AWS-powered winter travel assistant for Indian Railways passengers. When your first overnight train runs late in fog, Fog Mode watches your journey, tells you clearly whether your connecting train is **SAFE**, **WATCH**, or **AT RISK**, explains how much transfer buffer you actually have, and finds the next scheduled train to your destination if you are likely to miss the connection.

---

## Why Fog Mode Exists

Every winter across North India, dense fog turns overnight rail travel into guesswork. A train can leave on time at 9 PM, lose 75 minutes in fog past midnight, and leave a sleeping passenger stranded on a freezing platform at 5 AM after their connecting train has already pulled out.

Standard rail apps only show raw delay numbers. They leave passengers doing mental math half-asleep while GPS updates flicker in and out. Fog Mode answers the questions that actually matter:

1. **Will I still make my connection** after accounting for platform-change time and distance still left to travel?
2. **Is this a real risk or just a noisy reading** (hysteresis + data-freshness guard)?
3. **If I miss it, what is the next train** that actually reaches my destination, and what should I do about my ticket?

---

## Key Features

* **Connection Risk Levels (`SAFE` / `WATCH` / `AT RISK`):** Live railway-signal indicator, extra transfer buffer in minutes, and plain-English guidance.
* **Noise-Resistant Hysteresis & Staleness Guard:** Escalates immediately when delays worsen, waits for two consecutive improved readings before lowering an alert, spaces emails by at least 20 minutes, and never lowers risk when data from either train is older than 20 minutes.
* **All-India Next Service Lookup (`5,208` Trains):** On `AT RISK`, searches a bundled compressed timetable (`data/timetable.json.gz`) for the earliest-arriving alternate train to your destination, and verifies the top 1 to 2 candidates live when live mode is active.
* **Single-Train Mode (`INFO`):** Leave the second train blank to track delay and expected arrival at your destination.
* **City or Station Code Input:** Enter IRCTC station codes (like `JP`, `DLI`, `AII`) or city names (like `Jaipur`, `Delhi`).
* **Quota-Safe Hybrid Architecture:** Replays recorded 17 Dec 2026 runs with zero API calls; live RailRadar tracking is gated behind a kill switch (`LIVE_ENABLED`), a 10-minute DynamoDB cache, daily/total quota counters, and hashed per-IP limits.

---

## Quick Start (Live Web App)

Open https://lifb33gxzgkhrheev5nb75hegi0drhdd.lambda-url.ap-southeast-2.on.aws/

### 1. Instant Walkthrough (`Play demo night`)
Click **Play demo night** on the live site (or watch the **[Demo Video](https://youtu.be/4btvONbqLgE)**) to see a reconstructed replay of **12205 -> 15013** changing at **Ajmer Jn (`AII`)** on **17 Dec 2026** move through **`WATCH` -> `AT RISK` -> `SAFE`**, showing the next scheduled train and IRCTC linked-PNR tip.

### 2. Check Your Own Journey (`Watch my trip`)
1. **First train number** *(required)*: 4 to 6 digit train number (e.g. `12205` or `12413`).
2. **Second train** *(optional)*: Connecting train number (e.g. `15013`), or leave blank for single-train updates (`INFO`).
3. **Boarding station / Destination** *(optional)*: IRCTC code (`JP`, `DLI`) or city name.
4. **Boarding date** *(required)*: Use **`2026-12-17`** for recorded replay runs (`12205`, `12413`, `15013`).
5. **Email** *(required)* / **Phone** *(optional)* and click **Watch my trip**.

---

## Screenshots

| Live RailRadar Check (`14814 -> 12466` at Jaipur Jn) | Demo Replay (`WATCH`: `12205 -> 15013` at Ajmer Jn) |
|---|---|
| ![Fog Mode live RailRadar check](docs/screenshots/live-demo.jpg) | ![Fog Mode demo replay WATCH](docs/screenshots/replay-watch.jpg) |

| Demo Replay (`AT RISK` + Next Option + IRCTC Tip) | Demo Replay (`SAFE`: `12205 -> 15013` at Ajmer Jn) |
|---|---|
| ![Fog Mode demo replay AT RISK](docs/screenshots/replay-at-risk.jpg) | ![Fog Mode demo replay SAFE](docs/screenshots/replay-safe.jpg) |

---

## AWS Architecture (`ap-southeast-2`)

```mermaid
flowchart LR
    User["Traveller Browser"] -->|GET / POST| WebURL["Lambda Function URL (fogmode-web)"]
    WebURL -->|Reads / Writes| DDB["Amazon DynamoDB (fogmode)"]
    WebURL -->|Invokes| Check["AWS Lambda (fogmode-check)"]
    Sched["EventBridge Scheduler (fogmode-replay-tick)"] -->|Scheduled tick| Check
    Check -->|Saves State & Card| DDB
    Check -->|Level-change alerts| SNS["Amazon SNS (fogmode-alerts)"]
    SNS -->|Email| Sub["Confirmed Subscriber"]
    Check -.->|Live mode & Top-2 Verify| RR["RailRadar API"]
    Check -.->|Replay mode| Data["17 Dec 2026 Runs"]
    Check -->|AT RISK alternate lookup| TT["5,208-Train Timetable (timetable.json.gz)"]

    classDef client fill:#1e293b,stroke:#64748b,color:#f8fafc
    classDef compute fill:#7c2d12,stroke:#f97316,color:#fff7ed
    classDef storage fill:#1e3a8a,stroke:#3b82f6,color:#eff6ff
    classDef events fill:#581c87,stroke:#a855f7,color:#faf5ff
    classDef external fill:#064e3b,stroke:#10b981,color:#ecfdf5

    class User,Sub client
    class WebURL,Check compute
    class DDB storage
    class Sched,SNS events
    class RR,Data,TT external
```

| AWS Service | Role in Fog Mode |
|---|---|
| **AWS Lambda (`fogmode-web`) + Function URL** | Serves the frontend, validates inputs, enforces trip/IP/quota caps, auto-advances replay polls, and strips PII (`email`, `phone`) from status responses. |
| **AWS Lambda (`fogmode-check`)** | Runs the risk engine (`risk.py`), resolves alternate trains, saves `Decimal`-safe cards to DynamoDB, and publishes alerts to SNS when `SEND_EMAILS=true`. |
| **Amazon DynamoDB (`fogmode`)** | Stores trip configs (`CONFIG`), state and latest status cards (`STATE`), 10-minute live API cache (`CACHE`), quota counters (`META/QUOTA`), and hashed per-IP daily limits (`IP#<hash>`). |
| **Amazon EventBridge Scheduler** | Runs `fogmode-replay-tick` for automated periodic checks. |
| **Amazon SNS (`fogmode-alerts`)** | Delivers formatted level-change alert emails with transfer buffer, platform, next option, and IRCTC tip. |

---

## Decision Engine & Calculations

Fog Mode separates **human buffer** (what the user sees) from **uncertainty-adjusted score** (what triggers alerts):

```text
margin = scheduled_gap + d2 - d1 - MCT
cushion = 5 + min(15, remaining_km / 40)
score = margin - cushion
```

| Parameter | Meaning | Default / Rule |
|---|---|---|
| `scheduled_gap` | Scheduled Train 2 departure minus scheduled Train 1 arrival | From route schedule (minutes) |
| `d1` | Train 1 arrival delay at the interchange station | Observed, predicted, or latest known delay |
| `d2` | Train 2 departure delay at the interchange station | Assumed `7` min until Train 2 starts running |
| `MCT` | Minimum Change Time needed to switch platforms | `10` min (configurable) |
| `cushion` | Distance-based uncertainty allowance | `5` min base + up to `15` min (`remaining_km / 40`) |

### Alert Thresholds & Rules

* **`AT RISK`**: `score < 0`
* **`WATCH`**: `0 <= score < 10`
* **`SAFE`**: `score >= 10`
* **Long-distance cap**: When Train 1 is more than `250 km` from the interchange, `AT RISK` is capped to `WATCH` unless `margin < -30` (very severe delay).
* **Hysteresis**: Risk worsens immediately on 1 bad reading, but improves only after **2 consecutive better readings** (moving to the worse of the two).
* **Alert spacing & staleness**: Minimum `20` min between emails (immediate `AT RISK` upgrades bypass this). If the older sighting between Train 1 and Train 2 is over `20` min old, the alert level is never improved.

---

## Project Layout

| Path | Purpose |
|---|---|
| `src/fogmode/` | Core backend (`risk.py`, `replay.py`, `live.py`, `messages.py`, `handler.py`, `web.py`) |
| `web/index.html` | Self-contained responsive frontend (also supports `?demo` and `file://` preview) |
| `data/` | Recorded 17 Dec 2026 RailRadar runs (`12205`, `12413`, `15013`) and 5,208-train `timetable.json.gz` |
| `tests/` | Unit tests for risk engine, validation, caps, overnight routing, independent Train 2 freshness, and API |
| `scripts/dry_run.py` | Offline CLI replay helper |
| `docs/` | Demo replay and live-test screenshots |

---

## Data, Credits & Limitations

* **Train Data:** Live and recorded status powered by **[RailRadar](https://railradar.in)**; all-India static schedule index (`data/timetable.json.gz`, 5,208 trains) built from **[DataMeet Indian Railways](https://github.com/datameet/railways)**.
* **Recorded Replay Data:** Three runs captured on **17 Dec 2026** (within the WinterHacks event window) in `data/`. Replay is a *reconstructed replay of observed times* and never peeks at future stops. *(An early commit held three Dec 14/15 reference captures that were removed in `817c756` and are not used.)*
* **AI Tools Used:** **Claude** and **Antigravity** (architecture, implementation, UI design, testing, and documentation).
* **Limitations & Next Steps:**
  * Both Lambdas use the account's existing `PowerUserRole` for hackathon speed; production would use a least-privilege IAM role.
  * Public demo runs in replay mode by default (`LIVE_ENABLED=false` when not testing) to protect the 500/month RailRadar free quota.
  * SNS delivers emails to the confirmed demo subscriber; multi-user alerts in production would use Amazon SES or per-trip SNS filter policies.
  * Alternate train suggestions combine the static timetable index with top-2 live verification (when live mode is on) and do not imply ticket availability.
  * Current scope handles one interchange (two trains) per trip; multi-leg journeys with two or more transfers are planned next.
