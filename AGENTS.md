# AGENTS.md — BahaWatch-CSF Canonical Spec & Guardrails

## 1. Project Identity & Academic Context
- **Title:** `BahaWatch-CSF: An Arduino-Enabled Cloud Water-Level Monitoring and Early Warning System for a Selected Flood-Prone Establishment in the City of San Fernando, Pampanga`
- **Track:** BSIT (3rd Year) — **Cloud Infrastructure and AI Ops**
- **SDLC:** **Iterative Prototyping**
  - *Iteration 1 (Capstone 1):* Wokwi ESP32 + HC-SR04 virtual circuit -> containerized FastAPI backend.
  - *Iteration 2 (Capstone 2):* Physical ESP32 + waterproof JSN-SR04T on a free cloud VM (Azure for Students / Oracle Always Free), validated via controlled water-drum calibration.
- **UN SDGs (Exact Targets Only):**
  - **Primary:** SDG 13 (*13.1, 13.3* — hazard resilience & early warning), SDG 11 (*11.5* — reducing direct economic losses from water-related disasters).
  - **Supporting:** SDG 9 (*9.1* — affordable, resilient infrastructure).
- **4-Member Ownership:**
  - **M1 (Embedded):** `firmware/bahawatch_esp32.ino`, `firmware/wokwi_diagram.json`
  - **M2 (Cloud/API):** `backend/app.py`, `backend/db.py`, `Dockerfile`, `docker-compose.yml`
  - **M3 (AI Ops/Alerts):** `backend/anomaly.py`, `backend/alerts.py`
  - **M4 (UI/QA):** `backend/static/index.html`, `tests/simulate_tests.py`, `README.md`

---

## 2. Ground-Truth & Zero-Hallucination Rules (STRICT)
1. **No Fabricated Partners or Stats:** The partner establishment's name, street address, canal dimensions, and past peso losses are **`UNVERIFIED`** (secured via endorsement letter post-approval). Always use *"a Selected Flood-Prone Establishment in the City of San Fernando, Pampanga"*.
2. **Verified Anchors Only:**
   - Flood depth tiers (`Low: 0.1-0.5 m`, `Medium: 0.5-1.5 m`, `High: >1.5 m`) align with the *2016 DOST-UP DREAM / Phil-LiDAR 1 5-Year Flood Hazard Map* (CSFP) and CSFP CDRRMO advisories.
   - Addresses the simulation-only and non-cloud-observability gap of Geron et al. (2025), *ALARMA* (*IJSRED*, Vol. 8, Issue 3).
3. **Honest Scientific Limits:**
   - Delivers local water-level monitoring and short-term early warning (`cm/min` rate-of-rise and ETA to next threshold).
   - **Never** claim typhoon prediction, watershed forecasting, or replacement of PAGASA / CDRRMO advisories.
   - `IsolationForest` is strictly an **unsupervised sensor-glitch filter**, not a flood predictor.
4. **Defense Explainability (*"Kaya mo bang ipaliwanag ang code mo?"*):** Write clean, minimal, well-commented code. Avoid clever abstractions or unnecessary packages.

---

## 3. LD TechLab Scoping & Anti-Scope-Creep Rules
- **Narrowing Formula:** 1 Specific Problem (delayed manual flood checks) -> 1 User Group (Facility/Safety Officer & staff of one San Fernando establishment) -> 1 Specific Solution (contactless ultrasonic node + single-container cloud monitoring).
- **Quality Standard:** Focused, Measurable, Useful, Achievable. Every feature must tie to a testable metric: sensor MAE (cm), anomaly/fault accuracy, Telegram alert latency (s), ISO/IEC 25010:2023, and SUS score.
- **4-Question Gate (Check Before Adding Anything):**
  1. Who uses it?
  2. What specific problem does it solve?
  3. Is it strictly required for the 4-Feature MVP?
  4. Can a 4-student 3rd-year team finish, test, and explain every line?

  *If any answer is NO -> DO NOT BUILD IT.*
- **FORBIDDEN LIST (ZERO TOLERANCE):**
  - Prometheus, Grafana, PostgreSQL, MySQL, SQLAlchemy/ORMs
  - Redis, Celery, RabbitMQ, MQTT brokers
  - Laravel, PHP, React, Vue, Next.js, TypeScript, Tailwind/Node build pipelines
  - User login, registration, sessions, JWT, or OAuth (`X-API-Key` on `POST /api/v1/telemetry` only)
  - Leaflet, Google Maps, Mapbox, or multi-barangay GIS maps
  - SMS/GSM (`SIM800L`), SMTP/Email alerts, SD-card/LittleFS offline sync, or RTC modules

---

## 4. Locked 4-Feature MVP Specification

### F1 — Edge Sensing & Offline Fail-Safe (`firmware/bahawatch_esp32.ino`)
- **Board:** ESP32 DevKit v1 (Arduino C++).
- **Pins (Identical in Wokwi & Physical):** `TRIG=5`, `ECHO=18`, `GREEN=25`, `YELLOW=26`, `RED=27`, `BUZZER=14`.
- **Constants (top of sketch):** `MOUNTING_HEIGHT_CM` (sensor face to ground/drum bottom, calibrated; e.g. `200.0` in Wokwi), stage defaults matching backend (`WATCH_CM=10.0`, `WARNING_CM=50.0`, `DANGER_CM=150.0`, `RAPID_RISE_CM_MIN=5.0`), `SENSE_INTERVAL_MS=2000`, `UPLOAD_INTERVAL_MS=30000`.
- **Sampling & Logic:**
  - Non-blocking `millis()` loop (no `delay(30000)`): sense & update local LEDs/buzzer every **2s**; upload every **30s**.
  - 5 ultrasonic pings spaced `60 ms` apart -> bubble-sort -> median (`samples[2]`) to reject rain/ripple spikes.
  - `sensor_ok = false` on timeout (`<= 0`) or air gap outside `[23.0, 450.0]` cm (respects JSN-SR04T ~23-25 cm blind zone; mount physical probe >= 30 cm above peak flood).
  - `water_depth_cm = max(0.0, MOUNTING_HEIGHT_CM - air_gap_cm)` when `sensor_ok == true`.
  - **Cold-start & post-fault rate baseline (Fix #1 — mandatory):**
    - Compute rate-of-rise **only between two consecutive valid 30s upload samples**. Track `has_rate_baseline`, `rate_baseline_depth_cm`, `rate_baseline_ms`; initialize `has_rate_baseline = false` on boot.
    - The **first valid upload after boot** sends `rate_of_rise_cm_min = 0.0` and stores its depth/timestamp as the baseline. Never assume the previous depth was `0`. Rate computation starts on the **second** valid upload.
    - Otherwise `elapsed_sec = (now_ms - rate_baseline_ms) / 1000.0`; `rate_of_rise_cm_min = (water_depth_cm - rate_baseline_depth_cm) * 60.0 / elapsed_sec` (use `0.0` if `elapsed_sec <= 0`), then update the baseline depth/timestamp. At nominal 30s spacing this equals `(current - prev) * 2.0`.
    - Any `sensor_ok == false` sample clears `has_rate_baseline` **immediately** (even if a later 2s sample recovers before the upload tick). The first valid upload after any sensor fault is again a fresh baseline with rate `0.0`; never compare across a fault.
    - Local 2s stage/LED/buzzer logic reuses current depth + last computed rate (initialized `0.0` on boot and immediately after a fault). Do not run a separate boot-time rate calculation.
    - Upload payload when `sensor_ok == false`: `water_depth_cm = last valid depth` (`0.0` if none yet), `rate_of_rise_cm_min = 0.0`, `sensor_ok = false`.
  - **Local stage & high-water fault hold (Fix #3 — mandatory):**
    - Local stage uses the same thresholds: `NORMAL < 10`, `WATCH 10-50`, `WARNING > 50-150`, `DANGER > 150 OR rate >= 5.0`.
    - Outputs: NORMAL = green steady, buzzer off; WATCH = yellow steady, buzzer off; WARNING = yellow + intermittent buzzer; DANGER = red + continuous/fast buzzer; low-water FAULT = red blinking + short fault beeps.
    - Track `last_valid_stage` (last stage from a valid reading; starts `NORMAL`). If `sensor_ok == false` while `last_valid_stage` is `WARNING` or `DANGER`, keep that stage's LED/buzzer alarm active (do **not** downgrade to the fault pattern). Show the FAULT pattern only when `last_valid_stage` is `NORMAL` or `WATCH`.
  - Offline LEDs/buzzer always run even when Wi-Fi disconnects.

### F2 — Cloud Telemetry Uplink (`firmware/bahawatch_esp32.ino`)
- Every **30s**, `HTTP POST /api/v1/telemetry` with `X-API-Key` header and exact JSON payload:
  ```json
  {
    "water_depth_cm": 34.5,
    "rate_of_rise_cm_min": 2.4,
    "sensor_ok": true,
    "uptime_sec": 3600
  }
  ```

### F3 — Cloud Backend, Dashboard & Heartbeat Watcher (`backend/`)
- **Runtime:** Single Docker container, Python 3.11, FastAPI, `uvicorn backend.app:app --workers 1` (single worker prevents duplicate watchers/alerts). Use root-relative imports (`from backend import ...`).
- **Lifecycle:** Modern FastAPI `lifespan` context manager (do not use deprecated `@app.on_event`).
- **Startup Rehydration (Fix #1/#2):** On startup, call `init_db()`, then seed the anomaly detector from SQLite: `last_trusted_depth` and `last_valid_stage` from the latest trusted reading (`sensor_ok=1 AND is_anomaly=0`), plus up to 500 recent trusted depths (oldest -> newest) for IsolationForest. If no trusted reading exists, the first telemetry is the baseline. A backend restart must never invent a fresh step/rate alarm.
- **Database (`backend/db.py`):** Python stdlib `sqlite3` with `PRAGMA journal_mode=WAL;` and `PRAGMA busy_timeout=5000;`. Strictly 2 tables (all `timestamp_utc` values are ISO-8601 UTC strings ending in `Z`):
  - `readings(id, timestamp_utc, water_depth_cm, rate_of_rise_cm_min, stage, sensor_ok, is_anomaly, uptime_sec)`
  - `incidents(id, timestamp_utc, incident_type, message, alert_sent)`
- **API Routes (`backend/app.py`):**
  - `POST /api/v1/telemetry` (`secrets.compare_digest` on `X-API-Key`; 401 on invalid/missing key)
  - `GET /api/v1/status`, `GET /api/v1/readings`, `GET /api/v1/incidents`, `GET /health`, `GET /`
- **Heartbeat Watcher:** Async loop polling every `WATCHER_POLL_SEC` (default 15s); if silence exceeds `HEARTBEAT_TIMEOUT_SEC` (default 90s), log `NODE_OFFLINE` + send Telegram once. On next valid ping, log `NODE_RECOVERED` + send Telegram once.
- **Dashboard (`backend/static/index.html`):** Single HTML/CSS/JS file with Chart.js CDN polling every 5s (live depth, stage badge, rate-of-rise + ETA, ONLINE/OFFLINE badge, trend chart, incident log table). Use safe DOM updates (`textContent`), never raw unescaped HTML injection.

### F4 — Lightweight AI Ops & Telegram Alerting (`backend/anomaly.py`, `backend/alerts.py`)
- **Flood Stages (Env-Configurable Defaults):** `NORMAL` (`< WATCH_CM`, default 10 cm), `WATCH` (`>= WATCH_CM` and `<= WARNING_CM`, default 10-50 cm), `WARNING` (`> WARNING_CM` and `<= DANGER_CM`, default >50-150 cm), `DANGER` (`> DANGER_CM` OR `rate_of_rise_cm_min >= RAPID_RISE_CM_MIN`, default >150 cm or >= 5.0 cm/min). Severity order: `NORMAL < WATCH < WARNING < DANGER`.
- **Detector State (single process; rehydrated from SQLite on startup):** `last_trusted_depth`, `last_valid_stage`, `pending_suspect` (held reading `depth` + `rate`), `trusted_depths` (accepted valid readings used for IsolationForest deltas; cap 500).
- **Evaluation Pipeline (run via `asyncio.to_thread`), in this exact order:**
  1. **Sensor fault gate (Fix #3 — mandatory):** When `sensor_ok == False`:
     - Compute `effective_high_stage` = more severe of `last_valid_stage` and, if `pending_suspect` exists, the stage the held depth/rate would have produced. Clear `pending_suspect`; never update `last_trusted_depth`.
     - If `effective_high_stage` is `WARNING` or `DANGER`: set `stage = effective_high_stage` (keep the high-water alarm; do **not** use `"FAULT"`), `is_anomaly = True`, `incident_type = "SENSOR_FAULT_HIGH_WATER"`, message **exactly** `Sensor lost during high water, check the area now.`, set `last_valid_stage = effective_high_stage`, and send alert (per-type cooldown).
     - Otherwise (`NORMAL`, `WATCH`, or no history): set `stage = "FAULT"`, `is_anomaly = True`, `incident_type = "SENSOR_FAULT"`, message `Sensor fault detected. Check the sensor and wiring.`, keep `last_valid_stage` unchanged, and send alert (per-type cooldown).
  2. **Valid reading gate:** When `sensor_ok == True`, define `is_suspect(depth)` against the unchanged `last_trusted_depth`:
     - If `last_trusted_depth is None`: not suspect (baseline).
     - `delta = abs(depth - last_trusted_depth)`.
     - **Physical guard:** `delta > MAX_STEP_JUMP_CM` (default 35.0) -> suspect.
     - **ML glitch filter (same confirmation rule):** Active once `len(trusted_depths) >= 30`. Compute `deltas = np.abs(np.diff(trusted_depths))`; only when `delta > 5.0` and `np.std(deltas) > 0.0`, fit `IsolationForest(n_estimators=50, contamination=0.05, random_state=42)` on `deltas.reshape(-1, 1)` and mark suspect if `predict([[delta]])[0] == -1`. Never train on held/suspect readings.
     - Otherwise: not suspect.
  3. **Spike confirmation state machine (Fix #2 — mandatory):**
     - **No pending, not suspect:** accept reading -> `last_trusted_depth = depth`, append `depth` to `trusted_depths`, `is_anomaly = False`, compute `stage`, `escalation = severity(stage) > severity(last_valid_stage)`, set `last_valid_stage = stage`, emit `STAGE_ALERT` only when `stage` is `WARNING` or `DANGER` (bypass cooldown when `escalation` is true). `WATCH`/`NORMAL` update status/dashboard only.
     - **No pending, suspect:** hold as unconfirmed glitch -> `pending_suspect = True` (store held depth/rate), `is_anomaly = True`, keep `stage = last_valid_stage` (or `"NORMAL"` if none), log `incidents` row `incident_type = "ANOMALY_SPIKE"` with `alert_sent = 0`; **do not** send Telegram and **do not** update `last_trusted_depth`, `last_valid_stage`, or `trusted_depths`.
     - **Pending exists:** re-run `is_suspect(depth)` against the same unchanged `last_trusted_depth`.
       - Still suspect (next reading is still high/abnormal): **confirm as real** -> clear `pending_suspect`; accept the current reading exactly like the accepted branch above (`last_trusted_depth = depth`, append to `trusted_depths`, `is_anomaly = False`, compute stage, emit `STAGE_ALERT` with escalation bypass). IsolationForest must not re-block this confirmed reading.
       - Not suspect (back to normal): the held reading was a transient glitch -> clear `pending_suspect` and accept the current reading normally (same as "No pending, not suspect").
     - A real flood jump is held for at most one 30s cycle, then confirmed on the next reading and alerted (no infinite suppression). A single-reading glitch is suppressed silently.
  4. **Short-term ETA:** `(next_threshold - depth) / rate_of_rise_cm_min` when `rate_of_rise_cm_min > 0.1` (next threshold = next higher stage boundary; `null` if none higher); never divide by zero.
- **Telegram Alerts (`backend/alerts.py`):** Async `httpx` POST with `ALERT_COOLDOWN_SEC` (default 120s) per incident type; bypass cooldown on stage escalation, `NODE_OFFLINE`, or `NODE_RECOVERED`. Alerting incident types: `STAGE_ALERT`, `SENSOR_FAULT`, `SENSOR_FAULT_HIGH_WATER`, `NODE_OFFLINE`, `NODE_RECOVERED`. `ANOMALY_SPIKE` is log-only (`alert_sent=0`, no Telegram). If token/chat ID is blank, print `[DRY-RUN TELEGRAM]` without crashing and record `alert_sent=1` (dispatched); throttled/suppressed/failed = `0`.

---

## 5. Exact Repository Structure (No Extra Folders)

```plaintext
bahawatch-csf/
├── AGENTS.md
├── .env.example              # API_KEY, DB_PATH, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, WATCH_CM, WARNING_CM, DANGER_CM, RAPID_RISE_CM_MIN, MAX_STEP_JUMP_CM, HEARTBEAT_TIMEOUT_SEC, WATCHER_POLL_SEC, ALERT_COOLDOWN_SEC
├── .gitignore                # .env, data/, *.db*, __pycache__/
├── Dockerfile                # python:3.11-slim, non-root user, uvicorn backend.app:app --workers 1
├── docker-compose.yml        # Single service, volume ./data:/app/data
├── README.md                 # Docker setup, free Wokwi public-URL/cloudflared note, Stage 2 JSN-SR04T blind zone + 1k/2k divider
├── backend/
│   ├── requirements.txt      # fastapi, uvicorn, httpx, scikit-learn, numpy, python-dotenv
│   ├── db.py
│   ├── anomaly.py
│   ├── alerts.py
│   ├── app.py
│   └── static/
│       └── index.html
├── firmware/
│   ├── bahawatch_esp32.ino
│   └── wokwi_diagram.json
└── tests/
    └── simulate_tests.py
```

---

## 6. Phased Execution Protocol & Pass Gates
Execute ONE step per turn, run its verification gate, report pass/fail concisely, and WAIT for explicit "Proceed" before continuing.

**Current Progress:** Step 0 ✅ and Step 1 ✅ are complete. `backend/db.py` exists and its gate passed; it exposes `init_db`, `utc_now_iso`, `insert_reading`, `insert_incident`, `get_recent_readings`, `get_recent_incidents`, `get_latest_reading`, `get_latest_trusted_reading`, `get_recent_trusted_depths` (all accept an optional `db_path`). **NEXT ACTION: execute Step 2 ONLY** (create `backend/anomaly.py` and `backend/alerts.py`), run its gate, report, then WAIT for explicit "Proceed".

**Step 0 — Scaffold:** Create `.gitignore`, `.env.example`, `backend/requirements.txt`.
Gate: All 3 files + `AGENTS.md` exist; zero forbidden dependencies. ✅ DONE

**Step 1 — Database:** Create `backend/db.py`.
Gate: Python check initializes a temp DB, verifies `journal_mode == "wal"`, writes/reads 1 row in `readings` and `incidents`, then deletes the temp DB. ✅ DONE

**Step 2 — AI Ops & Alerts:** Create `backend/anomaly.py` and `backend/alerts.py` per F4 and Section 7.
Gate: Python check verifies ALL of: cold-start 20 cm with rate 0 -> `WATCH` (not DANGER, no alert); low-water `sensor_ok=False` -> `SENSOR_FAULT` (`stage="FAULT"`); `DANGER` then `sensor_ok=False` -> stage stays `DANGER`, incident `SENSOR_FAULT_HIGH_WATER`, exact message `Sensor lost during high water, check the area now.`, alert dispatched; transient +80 cm spike (30 -> 110 -> 30) -> held `ANOMALY_SPIKE` (`alert_sent=0`, no Telegram, stage `WATCH` unchanged) then cleared; sustained jump (30 -> 90 -> 92) -> first held, second confirmed with `STAGE_ALERT` `alert_sent=1`; IsolationForest sustained-jump case (R4) also confirmed and alerted (not re-blocked); positive ETA on steady rise; clean `[DRY-RUN TELEGRAM]` log with blank Telegram env vars; `ANOMALY_SPIKE` never prints/sends Telegram.

**Step 3 — API & UI:** Create `backend/app.py` and `backend/static/index.html`.
Gate: `uvicorn backend.app:app --workers 1` boots cleanly; `GET /health` -> 200; bad/missing `X-API-Key` -> 401; valid `POST /api/v1/telemetry` -> 200 and reflects in `GET /api/v1/status`; startup rehydrates detector state from SQLite (`db.get_latest_trusted_reading`, `db.get_recent_trusted_depths`).

**Step 4 — Docker & QA:** Create `Dockerfile`, `docker-compose.yml`, and `tests/simulate_tests.py` testing 6 cases: (1) auth 401 + normal steady reading + restart contract (first reading 20 cm with rate 0 -> `WATCH`, no DANGER); (2) rapid rise DANGER + positive ETA; (3) single +80 cm glitch spike suppressed (`ANOMALY_SPIKE`, no `STAGE_ALERT`) and cleared by next normal reading; (4) sustained +80 cm jump confirmed on next reading with `STAGE_ALERT` dispatched (not stuck); (5) low-water `SENSOR_FAULT` -> stage `FAULT`, AND high-water fault after DANGER -> stage stays `DANGER` + `SENSOR_FAULT_HIGH_WATER` exact message; (6) `NODE_OFFLINE` + `NODE_RECOVERED` (using short timeout env vars).
Gate: `docker compose up --build -d` succeeds and `python tests/simulate_tests.py` exits 0.

**Step 5 — Firmware & Runbook:** Create `firmware/bahawatch_esp32.ino`, `firmware/wokwi_diagram.json`, and `README.md` (explicitly noting free Wokwi cannot reach `localhost` and requires a cloud VM or `cloudflared` tunnel, plus Stage 2 JSN-SR04T 25 cm blind zone and 1 kΩ / 2 kΩ voltage divider).
Gate: `wokwi_diagram.json` is valid JSON and all GPIO pins match `bahawatch_esp32.ino` 1-to-1; code inspection confirms Fix #1 (rate `0.0` on first valid upload after boot and after any sensor fault; baseline cleared on fault; elapsed-ms formula) and Fix #3 local hold (WARNING/DANGER LED+buzzer stays active when `sensor_ok=false`; fault pattern only when last valid stage was NORMAL/WATCH).

---

## 7. Reliability Acceptance Scenarios (MUST Pass)

Use these exact scenarios in Step 2 unit checks and Step 4 `tests/simulate_tests.py` (30s cadence; payloads follow F2):

| # | Scenario | Input sequence | Expected behavior |
|---|---|---|---|
| R1 | Restart / cold start (Fix #1) | Boot at 20 cm: first upload `water_depth_cm=20, rate_of_rise_cm_min=0.0, sensor_ok=true, uptime_sec=30`; next upload 20.5 at uptime 60 | First upload -> `WATCH`, `is_anomaly=false`, **no DANGER and no Telegram alert**. Firmware sends `rate=0.0` on first valid upload and only computes `(20.5-20)*2.0=1.0` on the second. After any `sensor_ok=false`, the next valid upload again has `rate=0.0`. |
| R2 | Transient spike (Fix #2) | Trusted 30 cm (`WATCH`, rate 0) -> 110 cm (rate 0) -> 30 cm (rate 0) | Reading 2: held as `ANOMALY_SPIKE` (`is_anomaly=true`, `alert_sent=0`, no Telegram), stage stays `WATCH` (not WARNING), trusted depth stays 30. Reading 3: pending cleared, `is_anomaly=false`, stage `WATCH`, no `STAGE_ALERT`. |
| R3 | Sustained jump / real flood (Fix #2) | Trusted 30 cm (`WATCH`) -> 90 cm -> 92 cm (rates may be 0 or actual; if rate >= 5.0, final stage is DANGER) | Reading 2: held as `ANOMALY_SPIKE`, stage stays `WATCH`, no alert. Reading 3 (still > 35 cm from 30): confirmed -> `is_anomaly=false`, stage escalates to `WARNING` (or `DANGER` if rate >= 5.0), `STAGE_ALERT` incident with `alert_sent=1` and `[DRY-RUN TELEGRAM]` printed; `last_trusted_depth` becomes 92. |
| R4 | IsolationForest must not block a flood (Fix #2) | Seed >= 30 trusted WATCH readings with small varied deltas (e.g., depths 35.0, 35.5, 35.3, 36.0, 36.2, 36.0, ... staying <= 49 cm so `np.std(deltas) > 0`), then 58.5 cm -> 59.0 cm | First jump (delta ~21 > 5, <= 35 so physical guard alone would NOT catch it) is flagged by IsolationForest -> held as `ANOMALY_SPIKE`, stage stays `WATCH`, no alert. Next reading 59.0 is still anomalous vs last trusted (~38) -> confirmed, `is_anomaly=false`, stage escalates to `WARNING`, `STAGE_ALERT` dispatched (`alert_sent=1`); IsolationForest must not re-block the confirmed reading. |
| R5 | Blind-zone fault during high water (Fix #3) | 160 cm (`DANGER`) -> 175 cm (`DANGER`) -> `sensor_ok=false` (air gap 20 cm < 23 cm) | Fault reading: `stage=DANGER` (NOT `FAULT`), `is_anomaly=true`, incident `SENSOR_FAULT_HIGH_WATER`, exact message `Sensor lost during high water, check the area now.`, `alert_sent=1`; firmware keeps DANGER LED/buzzer active. |
| R6 | Sensor fault during low water (Fix #3) | 20 cm (`WATCH`) -> `sensor_ok=false` | Fault reading: `stage=FAULT`, `is_anomaly=true`, incident `SENSOR_FAULT`, message `Sensor fault detected. Check the sensor and wiring.`, `alert_sent=1`; firmware shows the low-water fault pattern. |
| R7 | Fault after a held huge jump (Fix #2 + #3 interaction) | Trusted 30 cm (`WATCH`) -> 180 cm (held suspect) -> `sensor_ok=false` | Held 180 cm implies `DANGER`; the fault must keep `stage=DANGER` and send `SENSOR_FAULT_HIGH_WATER` (effective high stage), not a low-water `SENSOR_FAULT`. |
