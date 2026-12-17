"""FastAPI backend for BahaWatch-CSF.

One single-worker process (uvicorn --workers 1) that:
  - receives ESP32 telemetry on POST /api/v1/telemetry (X-API-Key protected),
  - runs the anomaly/stage pipeline and stores readings + incidents in SQLite,
  - dispatches Telegram alerts through AlertManager,
  - watches for telemetry silence (NODE_OFFLINE / NODE_RECOVERED),
  - serves the dashboard and the JSON endpoints it polls.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from backend import db
from backend.alerts import AlertManager
from backend.anomaly import FloodDetector, Thresholds, compute_eta

load_dotenv()  # read .env when present; real environment variables take priority

INDEX_HTML = Path(__file__).resolve().parent / "static" / "index.html"
DEFAULT_API_KEY = "change-me"
DEFAULT_HEARTBEAT_TIMEOUT_SEC = 90.0
DEFAULT_WATCHER_POLL_SEC = 15.0


def _env_float(name: str, default: float) -> float:
    """Read a float environment variable, falling back to `default` if unset."""
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _expected_api_key() -> str:
    """API key the ESP32 must send in X-API-Key."""
    return os.getenv("API_KEY", "").strip() or DEFAULT_API_KEY


def _api_key_ok(provided: str | None) -> bool:
    """Constant-time comparison of X-API-Key (missing/empty is always invalid)."""
    if not provided:
        return False
    return secrets.compare_digest(
        provided.encode("utf-8"), _expected_api_key().encode("utf-8")
    )


class TelemetryPayload(BaseModel):
    """Exact JSON body the ESP32 sends every 30 seconds."""

    water_depth_cm: float
    rate_of_rise_cm_min: float
    sensor_ok: bool
    uptime_sec: int = Field(ge=0)


class HeartbeatMonitor:
    """Detect telemetry silence and log NODE_OFFLINE / NODE_RECOVERED once.

    Silence is measured from process start or the last authorised telemetry
    POST. Before the first authorised POST the node is WAITING (not ONLINE);
    if silence exceeds the timeout it becomes OFFLINE and logs NODE_OFFLINE.
    An asyncio.Lock makes the offline/recovered transitions atomic, so a ping
    arriving at the same moment as a watcher check cannot double-log.
    """

    def __init__(
        self, timeout_sec: float, poll_sec: float, alerts: AlertManager
    ) -> None:
        self.timeout_sec = max(0.1, float(timeout_sec))
        self.poll_sec = max(0.05, float(poll_sec))
        self.alerts = alerts
        self.offline = False
        self.has_seen = False
        self.last_seen_monotonic = time.monotonic()
        self.last_seen_utc: str | None = None
        self._lock = asyncio.Lock()

    @property
    def node_status(self) -> str:
        if self.offline:
            return "OFFLINE"
        if not self.has_seen:
            return "WAITING"
        return "ONLINE"

    async def record_ping(self) -> None:
        """Called on every authorised telemetry POST; logs NODE_RECOVERED once."""
        async with self._lock:
            self.has_seen = True
            self.last_seen_monotonic = time.monotonic()
            self.last_seen_utc = db.utc_now_iso()
            if not self.offline:
                return
            self.offline = False
            message = "Node telemetry is back online."
            alert_sent = await self.alerts.send("NODE_RECOVERED", message)
            await asyncio.to_thread(
                db.insert_incident, "NODE_RECOVERED", message, alert_sent
            )

    async def check_once(self) -> None:
        """Log NODE_OFFLINE once when silence exceeds the timeout."""
        async with self._lock:
            if self.offline:
                return
            silence = time.monotonic() - self.last_seen_monotonic
            if silence <= self.timeout_sec:
                return
            self.offline = True
            message = (
                f"No telemetry received for {silence:.0f} s "
                f"(timeout {self.timeout_sec:g} s)."
            )
            alert_sent = await self.alerts.send("NODE_OFFLINE", message)
            await asyncio.to_thread(
                db.insert_incident, "NODE_OFFLINE", message, alert_sent
            )

    async def run(self) -> None:
        """Background polling loop, started and cancelled by the lifespan."""
        while True:
            await asyncio.sleep(self.poll_sec)
            try:
                await self.check_once()
            except Exception as exc:  # keep the watcher alive on transient errors
                print(f"[WATCHER ERROR] {exc}", flush=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup: init SQLite, rehydrate the detector, start the watcher."""
    await asyncio.to_thread(db.init_db)

    # Rehydration: restarting the backend must not invent a fresh jump alarm.
    latest_trusted = await asyncio.to_thread(db.get_latest_trusted_reading)
    trusted_depths = await asyncio.to_thread(db.get_recent_trusted_depths, 500)

    detector = FloodDetector(
        thresholds=Thresholds.from_env(),
        last_trusted_depth=(
            float(latest_trusted["water_depth_cm"]) if latest_trusted else None
        ),
        last_valid_stage=(
            str(latest_trusted["stage"]) if latest_trusted else None
        ),
        trusted_depths=trusted_depths,
    )
    app.state.detector = detector
    app.state.alerts = AlertManager()
    app.state.heartbeat = HeartbeatMonitor(
        timeout_sec=_env_float(
            "HEARTBEAT_TIMEOUT_SEC", DEFAULT_HEARTBEAT_TIMEOUT_SEC
        ),
        poll_sec=_env_float("WATCHER_POLL_SEC", DEFAULT_WATCHER_POLL_SEC),
        alerts=app.state.alerts,
    )

    watcher_task = asyncio.create_task(app.state.heartbeat.run())
    print(
        "[STARTUP] BahaWatch-CSF ready | "
        f"last_trusted_depth={detector.last_trusted_depth} | "
        f"last_valid_stage={detector.last_valid_stage} | "
        f"trusted_history={len(detector.trusted_depths)}",
        flush=True,
    )
    try:
        yield
    finally:
        watcher_task.cancel()
        with suppress(asyncio.CancelledError):
            await watcher_task


app = FastAPI(
    title="BahaWatch-CSF",
    description="Cloud water-level monitoring and early warning backend prototype.",
    version="1.0.0",
    lifespan=lifespan,
)


def _serialize_reading(row: dict[str, Any]) -> dict[str, Any]:
    return {
        **row,
        "sensor_ok": bool(row["sensor_ok"]),
        "is_anomaly": bool(row["is_anomaly"]),
    }


def _serialize_incident(row: dict[str, Any]) -> dict[str, Any]:
    return {**row, "alert_sent": bool(row["alert_sent"])}


def _thresholds_dict(thresholds: Thresholds) -> dict[str, float]:
    return {
        "watch_cm": thresholds.watch_cm,
        "warning_cm": thresholds.warning_cm,
        "danger_cm": thresholds.danger_cm,
        "rapid_rise_cm_min": thresholds.rapid_rise_cm_min,
    }


@app.get("/health")
async def health() -> dict[str, str]:
    """Liveness probe used by Docker and the test scripts."""
    return {"status": "ok"}


@app.get("/")
async def dashboard() -> FileResponse:
    """Serve the single-file dashboard."""
    return FileResponse(INDEX_HTML)


@app.post("/api/v1/telemetry")
async def post_telemetry(
    payload: TelemetryPayload,
    request: Request,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> dict[str, Any]:
    """Receive one ESP32 reading; protected by the X-API-Key header."""
    if not _api_key_ok(x_api_key):
        raise HTTPException(status_code=401, detail="Invalid or missing API key")

    detector: FloodDetector = request.app.state.detector
    alerts: AlertManager = request.app.state.alerts
    heartbeat: HeartbeatMonitor = request.app.state.heartbeat

    # An authorised POST proves the node is alive (even when sensor_ok=false).
    await heartbeat.record_ping()

    # IsolationForest work runs in a worker thread, off the event loop.
    result = await asyncio.to_thread(
        detector.evaluate,
        payload.water_depth_cm,
        payload.rate_of_rise_cm_min,
        payload.sensor_ok,
    )

    reading_id = await asyncio.to_thread(
        db.insert_reading,
        payload.water_depth_cm,
        payload.rate_of_rise_cm_min,
        result.stage,
        payload.sensor_ok,
        result.is_anomaly,
        payload.uptime_sec,
    )

    alert_sent = False
    if result.incident_type:
        if result.alert_required:
            alert_sent = await alerts.send(
                result.incident_type,
                result.message or "",
                bypass_cooldown=result.bypass_cooldown,
            )
        await asyncio.to_thread(
            db.insert_incident,
            result.incident_type,
            result.message or "",
            alert_sent,
        )

    return {
        "status": "ok",
        "reading_id": reading_id,
        "stage": result.stage,
        "is_anomaly": result.is_anomaly,
        "eta_minutes": result.eta_minutes,
        "incident_type": result.incident_type,
        "alert_sent": alert_sent,
    }


@app.get("/api/v1/status")
async def get_status(request: Request) -> dict[str, Any]:
    """Latest reading plus online state, stage, rate of rise and ETA."""
    latest = await asyncio.to_thread(db.get_latest_reading)
    detector: FloodDetector = request.app.state.detector
    heartbeat: HeartbeatMonitor = request.app.state.heartbeat

    base: dict[str, Any] = {
        "online": heartbeat.node_status == "ONLINE",
        "node_status": heartbeat.node_status,
        "last_seen_utc": heartbeat.last_seen_utc,
        "thresholds": _thresholds_dict(detector.thresholds),
        "server_time_utc": db.utc_now_iso(),
    }

    if latest is None:
        return {
            **base,
            "stage": None,
            "water_depth_cm": None,
            "rate_of_rise_cm_min": None,
            "eta_minutes": None,
            "is_anomaly": False,
            "sensor_ok": None,
            "last_reading_utc": None,
            "uptime_sec": None,
        }

    sensor_ok = bool(latest["sensor_ok"])
    is_anomaly = bool(latest["is_anomaly"])
    eta_minutes = None
    if sensor_ok and not is_anomaly:
        eta_minutes = compute_eta(
            float(latest["water_depth_cm"]),
            float(latest["rate_of_rise_cm_min"]),
            detector.thresholds,
        )

    return {
        **base,
        "stage": latest["stage"],
        "water_depth_cm": latest["water_depth_cm"],
        "rate_of_rise_cm_min": latest["rate_of_rise_cm_min"],
        "eta_minutes": eta_minutes,
        "is_anomaly": is_anomaly,
        "sensor_ok": sensor_ok,
        "last_reading_utc": latest["timestamp_utc"],
        "uptime_sec": latest["uptime_sec"],
    }


@app.get("/api/v1/readings")
async def get_readings(
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    """Recent readings, oldest -> newest (chart friendly)."""
    rows = await asyncio.to_thread(db.get_recent_readings, limit)
    return {"readings": [_serialize_reading(row) for row in rows]}


@app.get("/api/v1/incidents")
async def get_incidents(
    limit: int = Query(default=50, ge=1, le=500),
) -> dict[str, Any]:
    """Recent incidents, newest first."""
    rows = await asyncio.to_thread(db.get_recent_incidents, limit)
    return {"incidents": [_serialize_incident(row) for row in rows]}
