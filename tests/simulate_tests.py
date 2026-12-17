"""End-to-end simulation tests for BahaWatch-CSF (Step 4 QA).

Six acceptance cases are exercised over real HTTP against isolated copies of
the backend (uvicorn backend.app:app --workers 1), each with its own temporary
SQLite database and free local port:

  1. Auth 401 + normal steady reading + restart contract (R1)
  2. Rapid rise -> DANGER + positive ETA
  3. Single +80 cm glitch spike suppressed and cleared by the next reading (R2)
  4. Sustained +80 cm jump confirmed (R3) + IsolationForest confirmation (R4)
  5. Low-water SENSOR_FAULT (R6), high-water SENSOR_FAULT_HIGH_WATER (R5),
     and fault after a held huge jump (R7)
  6. NODE_OFFLINE then NODE_RECOVERED using short heartbeat timeout env vars

The tests never touch real data or real Telegram: credentials are blanked so
alerts use the [DRY-RUN TELEGRAM] path.

Run from the project root with the project Python environment:
    python tests/simulate_tests.py

Exit code 0 = all checks passed; 1 = at least one failure.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from typing import Any, Callable

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SIM_API_KEY = "sim-test-api-key"

LOW_FAULT_MESSAGE = "Sensor fault detected. Check the sensor and wiring."
HIGH_FAULT_MESSAGE = "Sensor lost during high water, check the area now."

# Bypass any system HTTP proxy for localhost requests.
HTTP_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, condition: Any, detail: str = "") -> bool:
    """Record and print one PASS/FAIL check."""
    passed = bool(condition)
    CHECKS.append((name, passed, detail))
    tag = "PASS" if passed else "FAIL"
    suffix = f"  [{detail}]" if detail and not passed else ""
    print(f"  [{tag}] {name}{suffix}")
    return passed


def http_json(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 15.0,
) -> tuple[int, Any]:
    """Small stdlib HTTP helper: returns (status_code, parsed_json_or_text)."""
    data = None
    request_headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    if headers:
        request_headers.update(headers)

    request = urllib.request.Request(
        url, data=data, headers=request_headers, method=method
    )
    try:
        with HTTP_OPENER.open(request, timeout=timeout) as response:
            status = response.status
            body = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        status = exc.code
        body = exc.read().decode("utf-8", errors="replace")
    except urllib.error.URLError as exc:
        raise RuntimeError(f"{method} {url} failed: {exc}") from exc

    try:
        return status, json.loads(body)
    except json.JSONDecodeError:
        return status, body


def free_port() -> int:
    """Ask the OS for an unused localhost port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_until(
    predicate: Callable[[], Any], timeout: float, interval: float = 0.15
) -> Any:
    """Poll predicate() until it returns a truthy value or timeout expires."""
    deadline = time.time() + timeout
    result = None
    while time.time() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(interval)
    return result


class Server:
    """One isolated uvicorn backend process with its own temp SQLite DB."""

    def __init__(
        self,
        db_path: str,
        log_path: str,
        extra_env: dict[str, str] | None = None,
    ) -> None:
        self.db_path = db_path
        self.log_path = log_path
        self.port = free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.proc = None

        self.env = os.environ.copy()
        self.env.update(
            {
                # Pinned defaults keep tests deterministic even if the host
                # shell has overrides or a local .env file exists.
                "API_KEY": SIM_API_KEY,
                "DB_PATH": db_path,
                "TELEGRAM_BOT_TOKEN": "",
                "TELEGRAM_CHAT_ID": "",
                "WATCH_CM": "10",
                "WARNING_CM": "50",
                "DANGER_CM": "150",
                "RAPID_RISE_CM_MIN": "5.0",
                "MAX_STEP_JUMP_CM": "35.0",
                "HEARTBEAT_TIMEOUT_SEC": "3600",
                "WATCHER_POLL_SEC": "60",
                "ALERT_COOLDOWN_SEC": "120",
                "PYTHONUNBUFFERED": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )
        if extra_env:
            self.env.update(extra_env)

    def start(self) -> None:
        with open(self.log_path, "wb") as log_handle:
            self.proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "backend.app:app",
                    "--workers",
                    "1",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(self.port),
                ],
                cwd=PROJECT_ROOT,
                env=self.env,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
            )

        deadline = time.time() + 30.0
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(
                    f"uvicorn exited early (code {self.proc.returncode}):\n"
                    f"{self.logs()}"
                )
            try:
                status, body = http_json(
                    "GET", self.base_url + "/health", timeout=2.0
                )
                if status == 200 and isinstance(body, dict) and body.get("status") == "ok":
                    return
            except RuntimeError:
                pass
            time.sleep(0.15)
        raise RuntimeError(f"uvicorn did not become healthy in time:\n{self.logs()}")

    def logs(self) -> str:
        """Return everything the backend printed so far."""
        try:
            with open(self.log_path, "r", encoding="utf-8", errors="replace") as fh:
                return fh.read()
        except OSError:
            return ""

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)

    def get(self, path: str, timeout: float = 10.0) -> tuple[int, Any]:
        return http_json("GET", self.base_url + path, timeout=timeout)

    def post_telemetry(
        self,
        depth: float,
        rate: float,
        sensor_ok: bool = True,
        uptime: int = 30,
        key: str | None = SIM_API_KEY,
        timeout: float = 10.0,
    ) -> tuple[int, Any]:
        headers = {} if key is None else {"X-API-Key": key}
        payload = {
            "water_depth_cm": depth,
            "rate_of_rise_cm_min": rate,
            "sensor_ok": sensor_ok,
            "uptime_sec": uptime,
        }
        return http_json(
            "POST",
            self.base_url + "/api/v1/telemetry",
            payload=payload,
            headers=headers,
            timeout=timeout,
        )


def dry_run_lines(server: Server) -> list[str]:
    """Lines printed by AlertManager's blank-credentials dry-run path."""
    return [
        line for line in server.logs().splitlines() if "[DRY-RUN TELEGRAM]" in line
    ]


def case_1_auth_steady_and_restart(tmp_root: str) -> None:
    print("\n[Case 1] Auth 401 + cold start 20 cm (rate 0) + restart contract (R1)")
    db_path = os.path.join(tmp_root, "case1.db")
    server = Server(db_path, os.path.join(tmp_root, "case1_a.log"))
    try:
        server.start()
        check("uvicorn boots cleanly", "Application startup complete" in server.logs())

        status, body = server.get("/health")
        check("GET /health -> 200", status == 200 and body == {"status": "ok"}, f"{status} {body}")

        # Auth failures must be rejected and must not store any reading.
        status, _ = server.post_telemetry(20.0, 0.0, uptime=30, key=None)
        check("missing X-API-Key -> 401", status == 401, str(status))
        status, _ = server.post_telemetry(20.0, 0.0, uptime=30, key="wrong-key")
        check("wrong X-API-Key -> 401", status == 401, str(status))
        _, readings = server.get("/api/v1/readings")
        check("rejected telemetry stored nothing", readings == {"readings": []}, str(readings))

        # First reading after boot: 20 cm at rate 0.0 -> WATCH, never DANGER.
        status, first = server.post_telemetry(20.0, 0.0, sensor_ok=True, uptime=30)
        check(
            "first telemetry 20 cm / rate 0 -> 200 WATCH, not anomaly",
            status == 200 and first.get("stage") == "WATCH" and first.get("is_anomaly") is False,
            str(first),
        )
        check(
            "first telemetry has no incident and sends no alert",
            first.get("incident_type") is None and first.get("alert_sent") is False,
            str(first),
        )
        _, status_body = server.get("/api/v1/status")
        check(
            "status reflects WATCH / 20.0 / rate 0.0 (no DANGER)",
            status_body.get("stage") == "WATCH"
            and status_body.get("water_depth_cm") == 20.0
            and status_body.get("rate_of_rise_cm_min") == 0.0
            and status_body.get("eta_minutes") is None,
            str(status_body),
        )
        check(
            "status starts ONLINE and sensor OK",
            status_body.get("online") is True
            and status_body.get("node_status") == "ONLINE"
            and status_body.get("sensor_ok") is True,
            str(status_body),
        )
        _, incidents = server.get("/api/v1/incidents")
        check("no incidents after first WATCH reading", incidents == {"incidents": []}, str(incidents))
        check("no dry-run Telegram line printed", "[DRY-RUN TELEGRAM]" not in server.logs())

        # Second reading: 20.5 at rate 1.0 (firmware (20.5-20)*2.0) -> ETA 29.5 min.
        status, second = server.post_telemetry(20.5, 1.0, sensor_ok=True, uptime=60)
        check(
            "second telemetry 20.5 cm / rate 1.0 -> WATCH, no incident",
            status == 200 and second.get("stage") == "WATCH" and second.get("incident_type") is None,
            str(second),
        )
        _, status_body = server.get("/api/v1/status")
        eta = status_body.get("eta_minutes")
        check(
            "status shows positive ETA 29.5 min to 50 cm",
            isinstance(eta, (int, float)) and abs(eta - 29.5) < 1e-6,
            str(eta),
        )
    finally:
        server.stop()

    # Restart against the same SQLite DB: state is rehydrated, and a rate-0
    # reading after boot still gives WATCH (never invents a step/rate alarm).
    restarted = Server(db_path, os.path.join(tmp_root, "case1_b.log"))
    try:
        restarted.start()
        logs = restarted.logs()
        check("restart rehydrates last_trusted_depth=20.5", "last_trusted_depth=20.5" in logs)
        check("restart rehydrates last_valid_stage=WATCH", "last_valid_stage=WATCH" in logs)
        check("restart rehydrates trusted_history=2", "trusted_history=2" in logs)
        status, after_restart = restarted.post_telemetry(20.0, 0.0, sensor_ok=True, uptime=90)
        check(
            "first reading after restart 20 cm / rate 0 -> WATCH, no DANGER/alert",
            status == 200
            and after_restart.get("stage") == "WATCH"
            and after_restart.get("is_anomaly") is False
            and after_restart.get("incident_type") is None
            and after_restart.get("alert_sent") is False,
            str(after_restart),
        )
        _, incidents = restarted.get("/api/v1/incidents")
        check("restart contract: no STAGE_ALERT in incidents", incidents == {"incidents": []}, str(incidents))
        _, readings = restarted.get("/api/v1/readings")
        rows = readings.get("readings", [])
        check("readings persisted across restart (3 rows total)", len(rows) == 3, str(len(rows)))
        check("restart printed no dry-run Telegram line", "[DRY-RUN TELEGRAM]" not in restarted.logs())
    finally:
        restarted.stop()


def case_2_rapid_rise_danger_eta(tmp_root: str) -> None:
    print("\n[Case 2] Rapid rise -> DANGER + positive ETA")
    server = Server(os.path.join(tmp_root, "case2.db"), os.path.join(tmp_root, "case2.log"))
    try:
        server.start()
        status, baseline = server.post_telemetry(20.0, 0.0, uptime=30)
        check("baseline 20 cm -> WATCH", status == 200 and baseline.get("stage") == "WATCH", str(baseline))

        status, rapid = server.post_telemetry(20.5, 5.0, uptime=60)
        check("20.5 cm at 5.0 cm/min -> DANGER", status == 200 and rapid.get("stage") == "DANGER", str(rapid))
        check(
            "rapid rise raises STAGE_ALERT and dispatches alert",
            rapid.get("incident_type") == "STAGE_ALERT" and rapid.get("alert_sent") is True,
            str(rapid),
        )
        eta = rapid.get("eta_minutes")
        check(
            "positive ETA to 50 cm is 5.9 min",
            isinstance(eta, (int, float)) and abs(eta - 5.9) < 1e-6,
            str(eta),
        )

        _, status_body = server.get("/api/v1/status")
        check(
            "status reflects DANGER / 20.5 / 5.0 / ETA 5.9",
            status_body.get("stage") == "DANGER"
            and status_body.get("water_depth_cm") == 20.5
            and status_body.get("rate_of_rise_cm_min") == 5.0
            and isinstance(status_body.get("eta_minutes"), (int, float))
            and abs(status_body["eta_minutes"] - 5.9) < 1e-6,
            str(status_body),
        )
        _, incidents = server.get("/api/v1/incidents")
        rows = incidents.get("incidents", [])
        check(
            "incident log has STAGE_ALERT with alert_sent=true",
            len(rows) == 1
            and rows[0].get("incident_type") == "STAGE_ALERT"
            and rows[0].get("alert_sent") is True
            and "DANGER" in rows[0].get("message", ""),
            str(rows),
        )
        lines = dry_run_lines(server)
        check(
            "dry-run Telegram log contains STAGE_ALERT",
            len(lines) == 1 and "STAGE_ALERT" in lines[0],
            str(lines),
        )
    finally:
        server.stop()


def case_3_transient_spike(tmp_root: str) -> None:
    print("\n[Case 3] Single +80 cm glitch spike suppressed and cleared (R2)")
    server = Server(os.path.join(tmp_root, "case3.db"), os.path.join(tmp_root, "case3.log"))
    try:
        server.start()
        _, first = server.post_telemetry(30.0, 0.0, uptime=30)
        check("trusted 30 cm -> WATCH", first.get("stage") == "WATCH" and first.get("is_anomaly") is False, str(first))

        status, held = server.post_telemetry(110.0, 0.0, uptime=60)
        check(
            "110 cm spike held as ANOMALY_SPIKE, stage stays WATCH, no alert",
            status == 200
            and held.get("is_anomaly") is True
            and held.get("incident_type") == "ANOMALY_SPIKE"
            and held.get("stage") == "WATCH"
            and held.get("alert_sent") is False,
            str(held),
        )

        status, cleared = server.post_telemetry(30.0, 0.0, uptime=90)
        check(
            "next 30 cm reading clears pending -> WATCH, not anomaly, no incident",
            status == 200
            and cleared.get("is_anomaly") is False
            and cleared.get("stage") == "WATCH"
            and cleared.get("incident_type") is None,
            str(cleared),
        )

        _, incidents = server.get("/api/v1/incidents")
        rows = incidents.get("incidents", [])
        check(
            "only logged incident is ANOMALY_SPIKE with alert_sent=false",
            len(rows) == 1
            and rows[0].get("incident_type") == "ANOMALY_SPIKE"
            and rows[0].get("alert_sent") is False,
            str(rows),
        )
        check(
            "no STAGE_ALERT logged",
            all(row.get("incident_type") != "STAGE_ALERT" for row in rows),
            str(rows),
        )
        lines = dry_run_lines(server)
        check("ANOMALY_SPIKE never prints a Telegram line", len(lines) == 0, str(lines))
    finally:
        server.stop()


def case_4_sustained_and_isolation_forest(tmp_root: str) -> None:
    print("\n[Case 4] Sustained +80 cm jump confirmed (R3) + IsolationForest confirmation (R4)")

    # --- R3: sustained jump caught by the physical step guard.
    server = Server(os.path.join(tmp_root, "case4a.db"), os.path.join(tmp_root, "case4a.log"))
    try:
        server.start()
        _, first = server.post_telemetry(30.0, 0.0, uptime=30)
        check("R3 trusted 30 cm -> WATCH", first.get("stage") == "WATCH", str(first))

        status, held = server.post_telemetry(90.0, 0.0, uptime=60)
        check(
            "R3 first 90 cm jump held as ANOMALY_SPIKE, stage stays WATCH, no alert",
            status == 200
            and held.get("is_anomaly") is True
            and held.get("incident_type") == "ANOMALY_SPIKE"
            and held.get("stage") == "WATCH"
            and held.get("alert_sent") is False,
            str(held),
        )

        status, confirmed = server.post_telemetry(92.0, 0.0, uptime=90)
        check(
            "R3 next 92 cm still >35 cm from 30 -> confirmed WARNING, not anomaly",
            status == 200 and confirmed.get("is_anomaly") is False and confirmed.get("stage") == "WARNING",
            str(confirmed),
        )
        check(
            "R3 STAGE_ALERT dispatched (alert_sent=true)",
            confirmed.get("incident_type") == "STAGE_ALERT" and confirmed.get("alert_sent") is True,
            str(confirmed),
        )

        _, incidents = server.get("/api/v1/incidents")
        rows = incidents.get("incidents", [])
        types = {row.get("incident_type"): row.get("alert_sent") for row in rows}
        check(
            "R3 incidents: ANOMALY_SPIKE unsent, STAGE_ALERT sent",
            types.get("ANOMALY_SPIKE") is False and types.get("STAGE_ALERT") is True,
            str(rows),
        )
        lines = dry_run_lines(server)
        check(
            "R3 exactly one dry-run line, for STAGE_ALERT only",
            len(lines) == 1 and "STAGE_ALERT" in lines[0],
            str(lines),
        )
    finally:
        server.stop()

    # --- R4: IsolationForest must not block a real flood.
    server = Server(os.path.join(tmp_root, "case4b.db"), os.path.join(tmp_root, "case4b.log"))
    try:
        server.start()
        seed = [
            35.0, 35.5, 35.3, 36.0, 36.2, 36.0, 36.4, 36.2, 36.8, 37.0,
            37.5, 37.2, 37.8, 38.0, 37.7, 38.2, 38.4, 38.0, 38.6, 38.3,
            38.8, 39.0, 38.7, 39.2, 39.4, 39.0, 39.6, 39.3, 39.8, 40.0, 39.7,
        ]
        seed_ok = True
        for index, depth in enumerate(seed):
            status, body = server.post_telemetry(depth, 0.0, uptime=(index + 1) * 30)
            if not (status == 200 and body.get("stage") == "WATCH" and body.get("is_anomaly") is False):
                seed_ok = False
                check(f"R4 seed reading #{index + 1} accepted as WATCH", False, str(body))
                break
        check("R4 seeded 31 trusted WATCH readings with small varied deltas", seed_ok)

        if seed_ok:
            status, held = server.post_telemetry(58.5, 0.0, uptime=990)
            check(
                "R4 58.5 cm (delta 18.8 <= 35) flagged by IsolationForest -> held ANOMALY_SPIKE, stage WATCH",
                status == 200
                and held.get("is_anomaly") is True
                and held.get("incident_type") == "ANOMALY_SPIKE"
                and held.get("stage") == "WATCH"
                and held.get("alert_sent") is False,
                str(held),
            )

            status, confirmed = server.post_telemetry(59.0, 0.0, uptime=1020)
            check(
                "R4 next 59.0 cm confirmed (IsolationForest must not re-block) -> WARNING",
                status == 200 and confirmed.get("is_anomaly") is False and confirmed.get("stage") == "WARNING",
                str(confirmed),
            )
            check(
                "R4 confirmed STAGE_ALERT dispatched (alert_sent=true)",
                confirmed.get("incident_type") == "STAGE_ALERT" and confirmed.get("alert_sent") is True,
                str(confirmed),
            )

            _, incidents = server.get("/api/v1/incidents")
            rows = incidents.get("incidents", [])
            types = {row.get("incident_type"): row.get("alert_sent") for row in rows}
            check(
                "R4 incidents: ANOMALY_SPIKE unsent, STAGE_ALERT sent",
                types.get("ANOMALY_SPIKE") is False and types.get("STAGE_ALERT") is True,
                str(rows),
            )
            lines = dry_run_lines(server)
            check(
                "R4 exactly one dry-run line, for STAGE_ALERT only",
                len(lines) == 1 and "STAGE_ALERT" in lines[0],
                str(lines),
            )
    finally:
        server.stop()


def case_5_sensor_faults(tmp_root: str) -> None:
    print("\n[Case 5] Low-water fault (R6) + high-water fault (R5) + fault after held jump (R7)")

    # --- R6: sensor fault during low water -> stage FAULT.
    server = Server(os.path.join(tmp_root, "case5_low.db"), os.path.join(tmp_root, "case5_low.log"))
    try:
        server.start()
        _, first = server.post_telemetry(20.0, 0.0, uptime=30)
        check("R6 20 cm -> WATCH", first.get("stage") == "WATCH", str(first))

        status, fault = server.post_telemetry(20.0, 0.0, sensor_ok=False, uptime=60)
        check(
            "R6 sensor_ok=false -> stage FAULT, anomaly, SENSOR_FAULT, alert_sent=true",
            status == 200
            and fault.get("stage") == "FAULT"
            and fault.get("is_anomaly") is True
            and fault.get("incident_type") == "SENSOR_FAULT"
            and fault.get("alert_sent") is True,
            str(fault),
        )

        _, status_body = server.get("/api/v1/status")
        check(
            "R6 status shows FAULT / sensor_ok false / no ETA",
            status_body.get("stage") == "FAULT"
            and status_body.get("sensor_ok") is False
            and status_body.get("is_anomaly") is True
            and status_body.get("eta_minutes") is None,
            str(status_body),
        )

        _, incidents = server.get("/api/v1/incidents")
        rows = incidents.get("incidents", [])
        check(
            "R6 incident has exact low-water fault message and alert_sent=true",
            len(rows) == 1
            and rows[0].get("incident_type") == "SENSOR_FAULT"
            and rows[0].get("message") == LOW_FAULT_MESSAGE
            and rows[0].get("alert_sent") is True,
            str(rows),
        )
    finally:
        server.stop()

    # --- R5: sensor fault during high water -> DANGER kept, high-water incident.
    server = Server(os.path.join(tmp_root, "case5_high.db"), os.path.join(tmp_root, "case5_high.log"))
    try:
        server.start()
        _, first = server.post_telemetry(160.0, 0.0, uptime=30)
        check("R5 160 cm -> DANGER", first.get("stage") == "DANGER", str(first))
        _, second = server.post_telemetry(175.0, 0.0, uptime=60)
        check(
            "R5 175 cm -> DANGER, accepted (not anomaly)",
            second.get("stage") == "DANGER" and second.get("is_anomaly") is False,
            str(second),
        )

        status, fault = server.post_telemetry(175.0, 0.0, sensor_ok=False, uptime=90)
        check(
            "R5 sensor_ok=false keeps stage DANGER (not FAULT), incident SENSOR_FAULT_HIGH_WATER",
            status == 200
            and fault.get("stage") == "DANGER"
            and fault.get("is_anomaly") is True
            and fault.get("incident_type") == "SENSOR_FAULT_HIGH_WATER"
            and fault.get("alert_sent") is True,
            str(fault),
        )

        _, status_body = server.get("/api/v1/status")
        check(
            "R5 status stage stays DANGER after fault",
            status_body.get("stage") == "DANGER"
            and status_body.get("sensor_ok") is False
            and status_body.get("is_anomaly") is True,
            str(status_body),
        )

        _, incidents = server.get("/api/v1/incidents")
        rows = incidents.get("incidents", [])
        latest = rows[0] if rows else {}
        check(
            "R5 latest incident exact high-water message with alert_sent=true",
            latest.get("incident_type") == "SENSOR_FAULT_HIGH_WATER"
            and latest.get("message") == HIGH_FAULT_MESSAGE
            and latest.get("alert_sent") is True,
            str(latest),
        )
        check(
            "R5 no low-water SENSOR_FAULT recorded",
            all(row.get("incident_type") != "SENSOR_FAULT" for row in rows),
            str(rows),
        )
    finally:
        server.stop()

    # --- R7: fault after a held huge jump keeps the implied DANGER stage.
    server = Server(os.path.join(tmp_root, "case5_r7.db"), os.path.join(tmp_root, "case5_r7.log"))
    try:
        server.start()
        _, first = server.post_telemetry(30.0, 0.0, uptime=30)
        check("R7 trusted 30 cm -> WATCH", first.get("stage") == "WATCH", str(first))

        status, held = server.post_telemetry(180.0, 0.0, uptime=60)
        check(
            "R7 180 cm held as ANOMALY_SPIKE, stage stays WATCH, no alert",
            status == 200
            and held.get("is_anomaly") is True
            and held.get("incident_type") == "ANOMALY_SPIKE"
            and held.get("stage") == "WATCH"
            and held.get("alert_sent") is False,
            str(held),
        )

        status, fault = server.post_telemetry(30.0, 0.0, sensor_ok=False, uptime=90)
        check(
            "R7 fault after held 180 cm keeps DANGER + SENSOR_FAULT_HIGH_WATER, not FAULT",
            status == 200
            and fault.get("stage") == "DANGER"
            and fault.get("is_anomaly") is True
            and fault.get("incident_type") == "SENSOR_FAULT_HIGH_WATER"
            and fault.get("alert_sent") is True,
            str(fault),
        )

        _, incidents = server.get("/api/v1/incidents")
        rows = incidents.get("incidents", [])
        latest = rows[0] if rows else {}
        check(
            "R7 latest incident exact high-water message with alert_sent=true",
            latest.get("incident_type") == "SENSOR_FAULT_HIGH_WATER"
            and latest.get("message") == HIGH_FAULT_MESSAGE
            and latest.get("alert_sent") is True,
            str(latest),
        )
        check(
            "R7 no low-water SENSOR_FAULT recorded",
            all(row.get("incident_type") != "SENSOR_FAULT" for row in rows),
            str(rows),
        )
    finally:
        server.stop()


def case_6_heartbeat(tmp_root: str) -> None:
    print("\n[Case 6] NODE_OFFLINE + NODE_RECOVERED with short timeout env vars")
    server = Server(
        os.path.join(tmp_root, "case6.db"),
        os.path.join(tmp_root, "case6.log"),
        extra_env={"HEARTBEAT_TIMEOUT_SEC": "1.5", "WATCHER_POLL_SEC": "0.2"},
    )
    try:
        server.start()

        _, initial_status = server.get("/api/v1/status")
        check(
            "fresh backend is WAITING (not ONLINE) before first ping",
            initial_status.get("online") is False
            and initial_status.get("node_status") == "WAITING",
            str(initial_status),
        )

        def offline_payload() -> dict[str, Any] | None:
            _, status_body = server.get("/api/v1/status")
            return status_body if status_body.get("node_status") == "OFFLINE" else None

        offline_status = wait_until(offline_payload, timeout=8.0)
        check(
            "status flips OFFLINE after silence exceeds timeout",
            bool(offline_status)
            and offline_status.get("online") is False
            and offline_status.get("node_status") == "OFFLINE",
            str(offline_status),
        )

        def incidents_of(kind: str) -> list[dict[str, Any]]:
            _, body = server.get("/api/v1/incidents?limit=100")
            return [row for row in body.get("incidents", []) if row.get("incident_type") == kind]

        offline_rows = wait_until(lambda: incidents_of("NODE_OFFLINE"), timeout=5.0) or []
        check(
            "NODE_OFFLINE logged once with alert_sent=true",
            len(offline_rows) == 1 and offline_rows[0].get("alert_sent") is True,
            str(offline_rows),
        )

        time.sleep(0.8)  # several more watcher polls: must stay a single incident
        check("NODE_OFFLINE still logged exactly once after more polls", len(incidents_of("NODE_OFFLINE")) == 1)

        status, back = server.post_telemetry(20.0, 0.0, uptime=30)
        check("valid telemetry after outage accepted -> WATCH", status == 200 and back.get("stage") == "WATCH", str(back))

        _, status_back = server.get("/api/v1/status")
        check(
            "status returns ONLINE",
            status_back.get("online") is True and status_back.get("node_status") == "ONLINE",
            str(status_back),
        )

        recovered_rows = incidents_of("NODE_RECOVERED")
        check(
            "NODE_RECOVERED logged once with alert_sent=true",
            len(recovered_rows) == 1 and recovered_rows[0].get("alert_sent") is True,
            str(recovered_rows),
        )

        server.post_telemetry(20.5, 1.0, uptime=60)
        check("second ping does not duplicate NODE_RECOVERED", len(incidents_of("NODE_RECOVERED")) == 1)

        logs = server.logs()
        lines = dry_run_lines(server)
        check(
            "dry-run log contains NODE_OFFLINE and NODE_RECOVERED",
            any("NODE_OFFLINE" in line for line in lines) and any("NODE_RECOVERED" in line for line in lines),
            str(lines),
        )
        check("no traceback in heartbeat run log", "Traceback" not in logs)
    finally:
        server.stop()


CASES: list[tuple[str, Callable[[str], None]]] = [
    ("1", case_1_auth_steady_and_restart),
    ("2", case_2_rapid_rise_danger_eta),
    ("3", case_3_transient_spike),
    ("4", case_4_sustained_and_isolation_forest),
    ("5", case_5_sensor_faults),
    ("6", case_6_heartbeat),
]


def main() -> int:
    print("BahaWatch-CSF simulation tests")
    print(f"Project root: {PROJECT_ROOT}")
    print(f"Python: {sys.executable}")

    tmp_root = tempfile.mkdtemp(prefix="bahawatch_sim_")
    print(f"Temp data dir: {tmp_root}")

    try:
        for label, case_func in CASES:
            try:
                case_func(tmp_root)
            except Exception as exc:  # keep running the remaining cases
                check(
                    f"Case {label} raised an unexpected error",
                    False,
                    f"{type(exc).__name__}: {exc}",
                )

        failed = [item for item in CHECKS if not item[1]]
        total = len(CHECKS)
        print(f"\n{total - len(failed)}/{total} checks passed.")
        if failed:
            print("FAILED CHECKS:")
            for name, _, detail in failed:
                print(f"  - {name}  [{detail}]")
            return 1
        print("ALL SIMULATION TESTS PASSED")
        return 0
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
