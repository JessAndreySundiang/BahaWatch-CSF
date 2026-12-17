"""Telegram alerting for BahaWatch-CSF.

A single AlertManager is shared by the telemetry endpoint and the heartbeat
watcher. It sends one Telegram message per incident type and throttles repeats
within ALERT_COOLDOWN_SEC (default 120s). Stage escalations and the
NODE_OFFLINE / NODE_RECOVERED incidents bypass the cooldown.

If TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is blank, the message is printed as
a [DRY-RUN TELEGRAM] log line and counted as dispatched (return True) so the
whole prototype can be demonstrated without real Telegram credentials.
ANOMALY_SPIKE is log-only and never reaches this module's HTTP code path.
"""

from __future__ import annotations

import os
import time

import httpx

DEFAULT_COOLDOWN_SEC = 120.0

# Incident types allowed to send a Telegram message.
ALERTABLE_TYPES = frozenset(
    {
        "STAGE_ALERT",
        "SENSOR_FAULT",
        "SENSOR_FAULT_HIGH_WATER",
        "NODE_OFFLINE",
        "NODE_RECOVERED",
    }
)

# These always bypass the cooldown: an outage or recovery must be reported.
ALWAYS_BYPASS_TYPES = frozenset({"NODE_OFFLINE", "NODE_RECOVERED"})


def _env_float(name: str, default: float) -> float:
    """Read a float environment variable, falling back to `default` if unset."""
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def format_alert(incident_type: str, message: str) -> str:
    """Plain-text Telegram body (no parse_mode, so no escaping issues)."""
    return f"[BahaWatch-CSF] {incident_type}: {message}"


class AlertManager:
    """Dispatch Telegram alerts with a per-incident-type cooldown."""

    def __init__(
        self,
        cooldown_sec: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if cooldown_sec is None:
            cooldown_sec = _env_float("ALERT_COOLDOWN_SEC", DEFAULT_COOLDOWN_SEC)
        self.cooldown_sec = float(cooldown_sec)
        self._transport = transport
        # incident_type -> time.monotonic() of the last successful dispatch
        self._last_sent: dict[str, float] = {}

    async def send(
        self,
        incident_type: str,
        message: str,
        *,
        bypass_cooldown: bool = False,
    ) -> bool:
        """Send one alert; return True only when it was dispatched.

        Log-only types (e.g. ANOMALY_SPIKE), cooldown-throttled repeats and
        failed HTTP requests all return False and never count as sent.
        """
        if incident_type not in ALERTABLE_TYPES:
            return False  # ANOMALY_SPIKE and unknown types never alert

        bypass = bypass_cooldown or incident_type in ALWAYS_BYPASS_TYPES
        last = self._last_sent.get(incident_type)
        if not bypass and last is not None:
            if (time.monotonic() - last) < self.cooldown_sec:
                return False  # throttled

        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        text = format_alert(incident_type, message)

        if not token or not chat_id:
            # Dry run: visible in the server log, counted as dispatched.
            print(f"[DRY-RUN TELEGRAM] {text}", flush=True)
            self._last_sent[incident_type] = time.monotonic()
            return True

        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            async with httpx.AsyncClient(
                timeout=10.0, transport=self._transport
            ) as client:
                response = await client.post(
                    url, json={"chat_id": chat_id, "text": text}
                )
            if response.status_code != 200 or not response.json().get("ok", False):
                print(
                    f"[TELEGRAM FAILED] {incident_type}: "
                    f"status={response.status_code}",
                    flush=True,
                )
                return False
        except Exception as exc:  # network error, timeout, bad JSON...
            print(f"[TELEGRAM FAILED] {incident_type}: {exc}", flush=True)
            return False

        self._last_sent[incident_type] = time.monotonic()
        return True
