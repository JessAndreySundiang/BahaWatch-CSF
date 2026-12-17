# BahaWatch-CSF

**An Arduino-Enabled Cloud Water-Level Monitoring and Early Warning System for a Selected Flood-Prone Establishment in the City of San Fernando, Pampanga**

BSIT (3rd Year) — Cloud Infrastructure and AI Ops
SDLC: **Iterative Prototyping**
- **Iteration 1 (Capstone 1):** Wokwi ESP32 + HC-SR04 virtual circuit → containerized FastAPI backend.
- **Iteration 2 (Capstone 2):** Physical ESP32 + waterproof JSN-SR04T on a free cloud VM (Azure for Students / Oracle Always Free), validated through controlled water-drum calibration.

## What it does — and what it does not do

BahaWatch-CSF is a focused 4-feature MVP for one flood-prone establishment in San Fernando, Pampanga:

| Feature | What it covers |
|---|---|
| **F1 — Edge sensing & offline fail-safe** | ESP32 reads an ultrasonic sensor every 2 s (5-ping median), drives local LEDs/buzzer with `millis()`, and keeps alarming even if Wi-Fi drops. |
| **F2 — Cloud telemetry uplink** | HTTP `POST /api/v1/telemetry` every 30 s with `X-API-Key` and the exact JSON payload. |
| **F3 — Cloud backend, dashboard & heartbeat** | Single-container FastAPI + SQLite (WAL), live dashboard, `/health`, and an async watcher that logs `NODE_OFFLINE` / `NODE_RECOVERED`. |
| **F4 — AI Ops & Telegram alerts** | Unsupervised `IsolationForest` **sensor-glitch filter** (not a flood predictor), 1-cycle spike confirmation, stage/ETA computation, and Telegram alerts with per-type cooldown. |

**Honest scientific limits**
- The system provides **local water-level monitoring and short-term early warning**: rate of rise (`cm/min`) and ETA to the next threshold, assuming the current rate stays steady.
- It **does not** predict typhoons, forecast watershed flooding, or replace PAGASA or CSFP CDRRMO advisories.
- `IsolationForest` is strictly an **unsupervised sensor-glitch filter**; it is never used to forecast floods.
- The partner establishment's name, street address, canal dimensions, and past peso losses are **`UNVERIFIED`** until secured through an endorsement letter. This repository therefore refers only to *"a Selected Flood-Prone Establishment in the City of San Fernando, Pampanga"*.

## Repository structure

```plaintext
bahawatch-csf/
├── AGENTS.md
├── .env.example
├── .gitignore
├── Dockerfile
├── docker-compose.yml
├── README.md
├── backend/
│   ├── requirements.txt
│   ├── db.py
│   ├── anomaly.py
│   ├── alerts.py
│   ├── app.py
│   └── static/
│       └── index.html
├── firmware/
│   ├── sketch.ino             # active Wokwi prototype firmware (canonical)
│   ├── diagram.json           # active Wokwi circuit (1k/2k ECHO divider, 220 Ω LEDs)
│   ├── bahawatch_esp32.ino    # earlier minimal firmware baseline (reference)
│   └── wokwi_diagram.json     # earlier minimal Wokwi diagram (reference)
└── tests/
    └── simulate_tests.py
```

## Quick start — Docker

Requirements: Docker Desktop (Windows/macOS) or Docker Engine with the Compose plugin (Linux).

```powershell
# 1. Create your local settings file and set a real API key.
Copy-Item .env.example .env
# Edit .env -> API_KEY=your-secret-key
# (Leave TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID blank for DRY-RUN alerts.)

# 2. Build and start the single backend service.
docker compose up --build -d

# 3. Check liveness and open the dashboard.
curl http://localhost:8000/health
# Browser: http://localhost:8000/
```

Useful commands:

```powershell
docker compose logs -f          # view backend logs (startup, uploads, [DRY-RUN TELEGRAM])
docker compose down             # stop the service (SQLite data stays in ./data)
```

- The container runs as non-root user `appuser` (uid `10001`) with one uvicorn worker (`--workers 1`) so there is exactly one detector state and one heartbeat watcher.
- SQLite data is bind-mounted at `./data:/app/data`; the database defaults to `./data/bahawatch.db`.
- **Linux hosts only:** make the bind-mounted folder writable by uid `10001` before the first start:

  ```bash
  mkdir -p data && sudo chown -R 10001:10001 data
  ```

- **Telegram alerts:** leave both Telegram variables blank to print `[DRY-RUN TELEGRAM]` lines instead of sending real messages (the incident is still recorded with `alert_sent=1`). Add a bot token from `@BotFather` and your chat ID to send real messages. Alerting types: `STAGE_ALERT`, `SENSOR_FAULT`, `SENSOR_FAULT_HIGH_WATER`, `NODE_OFFLINE`, `NODE_RECOVERED`; `ANOMALY_SPIKE` is log-only.

### Non-Docker local run (also needed for a `cloudflared` tunnel)

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r backend/requirements.txt
uvicorn backend.app:app --workers 1 --port 8000
```

Run from the repository root so `load_dotenv()` finds `.env` and imports resolve as `backend.*`.

## Environment variables

Copy `.env.example` to `.env`; Compose and `load_dotenv()` read the same names.

| Variable | Default | Purpose |
|---|---|---|
| `API_KEY` | `change-me` | Shared secret required in the `X-API-Key` header on `POST /api/v1/telemetry`. Change it. |
| `DB_PATH` | `data/bahawatch.db` | SQLite database path (relative to the app working directory). |
| `TELEGRAM_BOT_TOKEN` | *(blank)* | Telegram bot token; blank = `[DRY-RUN TELEGRAM]`. |
| `TELEGRAM_CHAT_ID` | *(blank)* | Telegram chat ID; blank = `[DRY-RUN TELEGRAM]`. |
| `WATCH_CM` | `10` | `WATCH` begins at this depth (cm). |
| `WARNING_CM` | `50` | `WARNING` begins above this depth (cm). |
| `DANGER_CM` | `150` | `DANGER` begins above this depth (cm). |
| `RAPID_RISE_CM_MIN` | `5.0` | Rate of rise (cm/min) that also triggers `DANGER`. |
| `MAX_STEP_JUMP_CM` | `35.0` | Jumps larger than this between trusted readings are held as `ANOMALY_SPIKE` for one cycle. |
| `HEARTBEAT_TIMEOUT_SEC` | `90` | Telemetry silence before `NODE_OFFLINE` is logged and alerted. |
| `WATCHER_POLL_SEC` | `15` | How often the async heartbeat watcher checks for silence. |
| `ALERT_COOLDOWN_SEC` | `120` | Per-incident-type Telegram cooldown (stage escalations bypass it). |

Stages: `NORMAL < WATCH_CM`; `WATCH` is `>= WATCH_CM` and `<= WARNING_CM`; `WARNING` is `> WARNING_CM` and `<= DANGER_CM`; `DANGER` is `> DANGER_CM` or rate `>= RAPID_RISE_CM_MIN`.
These 10 / 50 / 150 cm boundaries correspond to the 0.1 / 0.5 / 1.5 m flood-depth tiers of the 2016 DOST-UP DREAM / Phil-LiDAR 1 flood hazard map for CSFP.

## API overview

All GET endpoints are public; only telemetry ingestion requires `X-API-Key`.

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `POST` | `/api/v1/telemetry` | `X-API-Key` | Receive one reading, evaluate it, persist reading/incident, dispatch alerts. Returns `401` on a missing/invalid key. |
| `GET` | `/api/v1/status` | Public | Latest reading, node status (`WAITING` / `ONLINE` / `OFFLINE`), stage, rate, ETA, thresholds. `online` is `true` only while `ONLINE`. |
| `GET` | `/api/v1/readings?limit=100` | Public | Recent readings oldest → newest (`limit` 1–500). |
| `GET` | `/api/v1/incidents?limit=50` | Public | Recent incidents newest first (`limit` 1–500). |
| `GET` | `/health` | Public | Liveness probe: `{"status":"ok"}`. |
| `GET` | `/` | Public | Single-file dashboard (polls every 5 s; shows `WAITING` until the first authorised telemetry arrives). |

Telemetry payload (exactly these fields):

```json
{
  "water_depth_cm": 34.5,
  "rate_of_rise_cm_min": 2.4,
  "sensor_ok": true,
  "uptime_sec": 3600
}
```

Quick manual test with the default key from `.env.example`:

```powershell
curl -X POST http://localhost:8000/api/v1/telemetry `
  -H "Content-Type: application/json" `
  -H "X-API-Key: change-me" `
  -d '{"water_depth_cm":20.0,"rate_of_rise_cm_min":0.0,"sensor_ok":true,"uptime_sec":30}'
```

## Running the Wokwi prototype

1. Create a new ESP32 project on [Wokwi](https://wokwi.com) (Arduino C++).
2. Paste the contents of `firmware/sketch.ino` as the sketch.
3. Replace the project's `diagram.json` with the contents of `firmware/diagram.json`.
4. Point the sketch to a **publicly reachable** backend (see below), then start the simulation.

The active Wokwi pair is **`firmware/sketch.ino` + `firmware/diagram.json`** (verified end-to-end with `[UPLOAD] HTTP 200` against the EC2 backend). The earlier minimal pair (`firmware/bahawatch_esp32.ino` + `firmware/wokwi_diagram.json`) is kept only for reference; it lacks the ECHO divider, LED resistors, flash-restored high-water state, and stand-down hold.

> **Important — free Wokwi cannot reach `localhost`.** The virtual ESP32 runs in Wokwi's cloud, so `http://localhost:8000` or `http://127.0.0.1:8000` is unreachable. Expose the backend with either:
> - a free cloud VM (Azure for Students / Oracle Always Free) running the same Docker container, or
> - a `cloudflared` quick tunnel from the machine running the backend:
>
>   ```powershell
>   cloudflared tunnel --url http://localhost:8000
>   ```
>
>   Copy the generated `https://<random>.trycloudflare.com` URL into the sketch. A quick tunnel URL changes every time it is restarted, so update `BACKEND_BASE_URL` whenever you restart the tunnel.

Set these two constants at the top of `firmware/sketch.ino`:

```cpp
const char *BACKEND_BASE_URL = "https://YOUR-PUBLIC-BACKEND-URL";  // base only: no trailing slash, no /api/v1/telemetry
const char *API_KEY = "change-me";                                 // must match API_KEY in backend .env
```

> **Keep the placeholders in Git.** Put the actual `BACKEND_BASE_URL` (for example `http://<EC2-public-IP>:8000`) and the matching `API_KEY` only in your Wokwi project. Never commit the real API key to this public repository.

- The prototype uses `WiFiClientSecure::setInsecure()` for HTTPS so a quick-tunnel or VM certificate works in Wokwi. For Stage 2, pin a trusted CA/certificate instead.
- `WIFI_SSID = "Wokwi-GUEST"` with an empty password is Wokwi's built-in Wi-Fi network.
- The Serial Monitor prints `[SENSE]` lines every 2 s and `[UPLOAD]` payloads every 30 s, followed by `[UPLOAD] HTTP 200` on a successful upload. The **first valid upload after boot sends `rate_of_rise_cm_min: 0.0`** (Fix #1), so the dashboard shows `WATCH` without a false rate alarm.
- If Wi-Fi or the backend is unreachable, the local LEDs/buzzer keep working; the upload is skipped and retried on the next 30 s tick. The synchronous `HTTPClient` POST can pause the 2 s sense/output updates for up to `HTTP_TIMEOUT_MS` (5 s) while a request fails; acceptable for the prototype, but lower the timeout or move HTTP off the main loop for the physical build.
- `sketch.ino` adds two defense-ready reliability features on top of the locked minimum: the **WARNING/DANGER stage is saved to flash (`Preferences`)** so a reboot restores the high-water alarm, and a **stand-down rule** refuses to trust a sudden drop (`≥ 35 cm`) during high water until the reading recovers or stays low for `STAND_DOWN_MS` (30 s demo value; `300000UL` = 5 min for the real build). Type `r` in the Wokwi Serial Monitor to trigger a simulated reboot (`ESP.restart()`).

### Pin map (identical in Wokwi and on the physical Stage 2 build)

| Signal | ESP32 DevKit v1 pin | `diagram.json` connection |
|---|---|---|
| Ultrasonic `TRIG` | GPIO 5 | `esp:D5` → `ultrasonic1:TRIG` |
| Ultrasonic `ECHO` | GPIO 18 | `ultrasonic1:ECHO` → 1 kΩ → `esp:D18`, with 2 kΩ from the D18 node to `GND` |
| Green LED | GPIO 25 | `esp:D25` → 220 Ω → `led-green:A` (cathode → `GND`) |
| Yellow LED | GPIO 26 | `esp:D26` → 220 Ω → `led-yellow:A` (cathode → `GND`) |
| Red LED | GPIO 27 | `esp:D27` → 220 Ω → `led-red:A` (cathode → `GND`) |
| Buzzer | GPIO 14 | `esp:D14` → `buzzer1:2` (`buzzer1:1` → `GND`) |
| Sensor power | `VIN` (5 V) / `GND` | `ultrasonic1:VCC` → `esp:VIN`, `ultrasonic1:GND` → common `GND` |

## Simulating water levels in Wokwi

Click the HC-SR04 in the diagram and drag its **distance** slider. The sketch uses `MOUNTING_HEIGHT_CM = 200.0`, so `water_depth_cm = 200.0 - distance_cm` (clamped at 0). The diagram starts at `195 cm` → `5.0 cm` depth → `NORMAL`.

| Slider distance | Water depth | Local LED / buzzer | Backend stage |
|---|---|---|---|
| 195 cm | 5.0 cm | Green steady, buzzer off | `NORMAL` |
| 185 cm | 15.0 cm | Yellow steady, buzzer off | `WATCH` |
| 140 cm | 60.0 cm | Yellow steady + intermittent beep | `WARNING` |
| 40 cm | 160.0 cm | Red steady + continuous tone | `DANGER` |
| 20 cm (< 23 cm blind zone) | Sensor invalid | Red blinking + short fault beeps **only if** the last valid stage was `NORMAL`/`WATCH`; otherwise the `WARNING`/`DANGER` alarm stays active | `FAULT` / `SENSOR_FAULT`, or `SENSOR_FAULT_HIGH_WATER` if last valid stage was high water |

- Local sense / LEDs update every **2 s**; the cloud only receives a reading every **30 s**.
- **Smooth rise demo:** move the slider once per 30 s upload in steps smaller than ~35 cm (for example `195 → 165 → 135 → 105`). A rapid rise of `>= 5.0 cm/min` between two valid uploads triggers `DANGER` even below 150 cm.
- **Spike-filter demo:** a single jump larger than `MAX_STEP_JUMP_CM` (35 cm) between trusted readings is held for one cycle as `ANOMALY_SPIKE` (log-only, no Telegram alert, stage unchanged). If the water level stays there on the next 30 s upload, the backend confirms it and sends the `STAGE_ALERT`. The local buzzer/LED still reacts immediately from the sensor.
- **High-water fault demo:** reach `WARNING` or `DANGER` first (e.g. `140 cm` → 60 cm depth), let the upload be accepted, then move the slider to `20 cm` (inside the blind zone) and leave it until the next upload. The local alarm keeps its `WARNING`/`DANGER` pattern; the backend records `SENSOR_FAULT_HIGH_WATER` with the message `Sensor lost during high water, check the area now.`
- **Low-water fault demo:** start at `195 cm` (`NORMAL`) or `185 cm` (`WATCH`), move the slider to `20 cm`, and wait for the next upload. The local alarm shows the blinking fault pattern; the backend records `SENSOR_FAULT` with `Sensor fault detected. Check the sensor and wiring.`
- **High-water hold / stand-down demo:** while `WARNING`/`DANGER` is active, drop the slider straight to a low reading (a drop of `35 cm` or more, e.g. `140 cm → 195 cm`). The node prints `HOLD`, keeps the high-water LED/buzzer pattern, sends `sensor_ok = false`, and the backend keeps the high stage with `SENSOR_FAULT_HIGH_WATER`. If the slider stays low for `STAND_DOWN_MS` (30 s demo value), the hold releases and the next upload reports the lower reading (which the backend then confirms through the normal one-cycle spike check).
- **Flash restore demo:** while `WARNING`/`DANGER` is active, type `r` in the Wokwi Serial Monitor. The ESP32 restarts, prints `[BOOT] Restored high-water alarm: ...`, and keeps the high-water alarm active until the reading agrees again or the stand-down expires.
- The Wokwi HC-SR04 slider ranges from 2 to 400 cm; the HC-SR04 is only a virtual stand-in for the waterproof JSN-SR04T used in Stage 2.

## Firmware & reliability behavior (quick reference)

| Rule | Firmware (`sketch.ino`) | Backend (`backend/anomaly.py`) |
|---|---|---|
| **Fix #1 — cold start / post-fault rate** | Rate is computed only between two consecutive valid 30 s upload samples. The first valid upload after boot or after any sensor fault sends `rate_of_rise_cm_min = 0.0` and becomes the baseline. Any `sensor_ok = false` sample clears the baseline immediately. | First reading after boot is treated as baseline; startup rehydrates detector state from SQLite so a restart never invents a rate alarm. |
| **Fix #2 — spike confirmation** | Sends the exact 4-field JSON payload every 30 s. | A jump `> MAX_STEP_JUMP_CM` (or flagged by the IsolationForest glitch filter) is held as `ANOMALY_SPIKE` for one cycle; a second abnormal reading confirms it as real and raises the stage alert. |
| **Fix #3 — high-water fault hold** | When `sensor_ok = false`, `WARNING`/`DANGER` keeps its LED/buzzer alarm; the low-water `FAULT` pattern is shown only if the last valid stage was `NORMAL`/`WATCH`. | A fault during high water keeps the high stage and records `SENSOR_FAULT_HIGH_WATER`; a low-water fault records `SENSOR_FAULT` with stage `FAULT`. |
| **Extra — flash restore & stand-down** | WARNING/DANGER is stored in `Preferences` and restored on boot; during high water a sudden drop (`≥ 35 cm`) or fault holds that alarm and reports `sensor_ok = false` until the reading agrees again or stays low for `STAND_DOWN_MS`. | While the hold is active, a fault payload keeps the high stage via `SENSOR_FAULT_HIGH_WATER`; after the node releases the hold, normal spike-confirmation rules apply to the lower reading. |

Firmware constants at the top of `firmware/sketch.ino`: `MOUNTING_HEIGHT_CM`, `WATCH_CM`, `WARNING_CM`, `DANGER_CM`, `RAPID_RISE_CM_MIN`, `SENSE_INTERVAL_MS` (2000), `UPLOAD_INTERVAL_MS` (30000), `SUDDEN_DROP_CM` (35), `STAND_DOWN_MS`, `SAVE_STEP_CM` (10), and `HTTP_TIMEOUT_MS` (5000), matching the backend defaults.

## Stage 2 — physical build notes (ESP32 + JSN-SR04T)

The Wokwi HC-SR04 is not waterproof. The physical build replaces it with a **waterproof JSN-SR04T** ultrasonic sensor while keeping the same GPIO pins and wiring logic:

- **Blind zone:** the JSN-SR04T has a **~25 cm blind zone** (minimum range roughly 23–25 cm). The firmware validates the air gap against `[23.0, 450.0]` cm (`MIN_AIR_GAP_CM`, `MAX_AIR_GAP_CM`); anything outside is treated as `sensor_ok = false`, never as a depth reading. Mount the probe face **at least 30 cm above the highest expected flood level** so floodwater never enters the blind zone.
- **1 kΩ / 2 kΩ voltage divider on ECHO:** the JSN-SR04T `ECHO` output is 5 V, but ESP32 GPIO 18 is 3.3 V only. Wire `ECHO` → **1 kΩ** → divider node → **2 kΩ** → `GND`, and connect the divider node to **GPIO 18**. This scales 5 V to about 3.3 V (`5 × 2k / (1k + 2k)`). Power the sensor from 5 V / `VIN` with a common ground; `TRIG` connects directly to GPIO 5 (the sketch emits a 10 µs trigger pulse).
- **Calibration:** measure the vertical distance from the sensor face to the ground (or drum bottom) in centimetres and set `MOUNTING_HEIGHT_CM` to that value. Depth is computed as `max(0.0, MOUNTING_HEIGHT_CM - air_gap_cm)`. Validate it with controlled water-drum tests (compare a tape-measured depth against the dashboard reading and report MAE in cm). `PULSE_US_PER_CM = 58.0` is the standard ultrasonic conversion for both HC-SR04 and JSN-SR04T.
- **Local outputs:** use 220–330 Ω series resistors with the three LEDs. The code drives the buzzer with `tone()` at 2 kHz, which suits a passive piezo (like Wokwi's `wokwi-buzzer`); if using an active buzzer module, drive it as on/off instead.
- **Wi-Fi / TLS:** update `WIFI_SSID` / `WIFI_PASSWORD` for the site network. The prototype's `setInsecure()` call should be replaced with a pinned CA/certificate (or a trusted HTTPS endpoint) for deployment.

## Running the QA suite

`tests/simulate_tests.py` is a standard-library HTTP client that boots its own isolated `uvicorn backend.app:app --workers 1` processes on free ports with temporary SQLite databases. It does not touch a running server or `./data`, and it pins test environment defaults (blank Telegram credentials → dry-run).

```powershell
# From the repository root, in a Python environment with backend dependencies:
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r backend/requirements.txt

python tests/simulate_tests.py
```

It exits `0` and prints `ALL SIMULATION TESTS PASSED` when all six cases pass. The suite covers the reliability scenarios R1–R7 from `AGENTS.md`: auth 401 + cold start/restart, rapid-rise `DANGER` + ETA, transient spike suppression, sustained jump and IsolationForest confirmation, low-water and high-water sensor faults with exact messages, and `NODE_OFFLINE` / `NODE_RECOVERED` using short timeout env vars. The test suite runs against the Python code in `backend/`, so it needs the dependencies installed locally even if you use Docker for the server; on a machine with Docker, start the stack first and then run the suite:

```powershell
docker compose up --build -d
python tests\simulate_tests.py
```

## Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| Dashboard badge shows `WAITING` | The backend is up but has not received any authorised telemetry since it started. Start Wokwi, check `BACKEND_BASE_URL` / `API_KEY` / Wi-Fi, and confirm the EC2 security group allows inbound TCP `8000` (or the tunnel is alive). After `HEARTBEAT_TIMEOUT_SEC` (90 s) the state becomes `OFFLINE` and logs `NODE_OFFLINE`. |
| Serial Monitor shows `HTTP request failed` every 30 s | Backend URL is still the `YOUR-PUBLIC-BACKEND-URL` placeholder, the tunnel/VM is down, port `8000` is not open in the EC2 security group, or Wokwi cannot reach `localhost` (use a public URL or `cloudflared`). |
| Serial Monitor shows `[UPLOAD] HTTP 401` | `API_KEY` in the Wokwi sketch does not match `API_KEY` in `.env` on the server. |
| Serial Monitor shows `[UPLOAD] HTTP 404` | `BACKEND_BASE_URL` includes `/api/v1/telemetry` or another path; set it to the base URL only, e.g. `http://<EC2-public-IP>:8000` (a trailing slash is stripped). |
| Dashboard badge flips to `OFFLINE` | No valid telemetry for `HEARTBEAT_TIMEOUT_SEC` (90 s). Check Wi-Fi, URL, and API key; the next valid POST logs `NODE_RECOVERED` once. |
| First reading after a restart shows `WATCH` with rate `0.0` | Expected Fix #1 behavior: the first valid upload is a baseline, not a rise. |
| Dashboard shows `FAULT` while water is high | The backend keeps `WARNING`/`DANGER` and records `SENSOR_FAULT_HIGH_WATER` instead of downgrading to `FAULT`. If the node is in the low-water `FAULT` pattern, the probe is inside the ~23–25 cm blind zone or wiring/power failed; check the probe mounting height. |
| Reading appears once and disappears / no alert | A single jump over 35 cm is deliberately held as `ANOMALY_SPIKE` for one cycle. If it persists on the next upload, it is confirmed and alerted. |
| No Telegram message | Telegram token/chat ID are blank → `[DRY-RUN TELEGRAM]` is printed in the backend logs instead. Fill both variables in `.env` for real messages. |

