"""SQLite persistence for BahaWatch-CSF.

Strictly two tables: readings and incidents. Each operation opens a short-lived
connection (safe to call from asyncio.to_thread) using WAL mode and a 5s busy
timeout. All timestamps are ISO-8601 UTC strings ending in "Z".
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

DEFAULT_DB_PATH = "data/bahawatch.db"


def utc_now_iso() -> str:
    """Return the current UTC time as an ISO-8601 string ending in 'Z'."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _resolve_db_path(db_path: str | None = None) -> str:
    """Use the explicit path if given, else DB_PATH env var, else the default."""
    return db_path or os.getenv("DB_PATH", DEFAULT_DB_PATH)


@contextmanager
def _connect(db_path: str | None = None) -> Iterator[sqlite3.Connection]:
    """Open a short-lived connection, commit on success, rollback on error."""
    path = _resolve_db_path(db_path)
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)

    conn = sqlite3.connect(path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=5000;")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: str | None = None) -> None:
    """Create the DB file if needed, enable WAL, and create both tables."""
    with _connect(db_path) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS readings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp_utc TEXT NOT NULL,
                water_depth_cm REAL NOT NULL,
                rate_of_rise_cm_min REAL NOT NULL,
                stage TEXT NOT NULL,
                sensor_ok INTEGER NOT NULL,
                is_anomaly INTEGER NOT NULL,
                uptime_sec INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS incidents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp_utc TEXT NOT NULL,
                incident_type TEXT NOT NULL,
                message TEXT NOT NULL,
                alert_sent INTEGER NOT NULL DEFAULT 0
            )
            """
        )


def insert_reading(
    water_depth_cm: float,
    rate_of_rise_cm_min: float,
    stage: str,
    sensor_ok: bool,
    is_anomaly: bool,
    uptime_sec: int,
    timestamp_utc: str | None = None,
    db_path: str | None = None,
) -> int:
    """Insert one reading row and return its new id."""
    ts = timestamp_utc or utc_now_iso()
    with _connect(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO readings (
                timestamp_utc, water_depth_cm, rate_of_rise_cm_min,
                stage, sensor_ok, is_anomaly, uptime_sec
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ts,
                float(water_depth_cm),
                float(rate_of_rise_cm_min),
                str(stage),
                int(bool(sensor_ok)),
                int(bool(is_anomaly)),
                int(uptime_sec),
            ),
        )
        return int(cur.lastrowid)


def insert_incident(
    incident_type: str,
    message: str,
    alert_sent: bool = False,
    timestamp_utc: str | None = None,
    db_path: str | None = None,
) -> int:
    """Insert one incident row and return its new id."""
    ts = timestamp_utc or utc_now_iso()
    with _connect(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO incidents (timestamp_utc, incident_type, message, alert_sent)
            VALUES (?, ?, ?, ?)
            """,
            (ts, str(incident_type), str(message), int(bool(alert_sent))),
        )
        return int(cur.lastrowid)


def get_recent_readings(
    limit: int = 100, db_path: str | None = None
) -> list[dict[str, Any]]:
    """Return the last `limit` readings, oldest -> newest (chart friendly)."""
    limit = max(1, int(limit))
    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM (
                SELECT id, timestamp_utc, water_depth_cm, rate_of_rise_cm_min,
                       stage, sensor_ok, is_anomaly, uptime_sec
                FROM readings
                ORDER BY id DESC
                LIMIT ?
            )
            ORDER BY id ASC
            """,
            (limit,),
        ).fetchall()
    return [dict(row) for row in rows]


def get_recent_incidents(
    limit: int = 50, db_path: str | None = None
) -> list[dict[str, Any]]:
    """Return the last `limit` incidents, newest first."""
    limit = max(1, int(limit))
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM incidents ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(row) for row in rows]


def get_latest_reading(db_path: str | None = None) -> dict[str, Any] | None:
    """Return the most recent reading (any kind), or None if the table is empty."""
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM readings ORDER BY id DESC LIMIT 1"
        ).fetchone()
    return dict(row) if row else None


def get_latest_trusted_reading(db_path: str | None = None) -> dict[str, Any] | None:
    """Return the latest accepted valid reading (used to rehydrate the detector)."""
    with _connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT * FROM readings
            WHERE sensor_ok = 1 AND is_anomaly = 0
            ORDER BY id DESC
            LIMIT 1
            """
        ).fetchone()
    return dict(row) if row else None


def get_recent_trusted_depths(
    limit: int = 500, db_path: str | None = None
) -> list[float]:
    """Return up to `limit` recent trusted depths, oldest -> newest.

    Used to seed the IsolationForest delta history after a backend restart.
    """
    limit = max(1, int(limit))
    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT water_depth_cm FROM (
                SELECT id, water_depth_cm FROM readings
                WHERE sensor_ok = 1 AND is_anomaly = 0
                ORDER BY id DESC
                LIMIT ?
            )
            ORDER BY id ASC
            """,
            (limit,),
        ).fetchall()
    return [float(row["water_depth_cm"]) for row in rows]
