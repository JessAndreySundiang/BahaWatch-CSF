"""AI Ops anomaly filter and flood-stage pipeline for BahaWatch-CSF.

IsolationForest is ONLY an unsupervised sensor-glitch filter. It compares each
jump with the recent jumps between trusted readings and flags unusual ones as
suspects. It never forecasts floods.

Every suspect jump is held for ONE 30-second cycle:
  - first abnormal reading  -> held as ANOMALY_SPIKE (logged, no Telegram)
  - next reading still abnormal -> confirmed as real water movement -> stage alert
  - next reading back to normal -> the held reading was a glitch, ignore it

A sensor fault (sensor_ok=False) never downgrades a high-water alarm: if the
last valid stage (or a held suspect) was WARNING/DANGER, that stage is kept and
the incident is SENSOR_FAULT_HIGH_WATER.

One FloodDetector lives in the backend process and is rehydrated from SQLite
on startup so a restart never invents a fresh jump/rate alarm.
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass

import numpy as np
from sklearn.ensemble import IsolationForest

# Severity order used for escalations and for keeping the highest alarm on fault.
STAGE_SEVERITY: dict[str, int] = {
    "NORMAL": 0,
    "WATCH": 1,
    "WARNING": 2,
    "DANGER": 3,
}

# Default thresholds (overridable through environment variables / .env).
DEFAULT_WATCH_CM = 10.0
DEFAULT_WARNING_CM = 50.0
DEFAULT_DANGER_CM = 150.0
DEFAULT_RAPID_RISE_CM_MIN = 5.0
DEFAULT_MAX_STEP_JUMP_CM = 35.0

TRUSTED_HISTORY_CAP = 500  # newest trusted depths kept for IsolationForest
ML_MIN_TRUSTED_DEPTHS = 30  # IsolationForest activates after 30 trusted readings
ML_MIN_DELTA_CM = 5.0  # smaller jumps are always normal water movement

FAULT_MESSAGE = "Sensor fault detected. Check the sensor and wiring."
HIGH_WATER_FAULT_MESSAGE = "Sensor lost during high water, check the area now."


def _env_float(name: str, default: float) -> float:
    """Read a float environment variable, falling back to `default` if unset."""
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


@dataclass(frozen=True)
class Thresholds:
    """Stage thresholds in cm and cm/min; loaded once from the environment."""

    watch_cm: float = DEFAULT_WATCH_CM
    warning_cm: float = DEFAULT_WARNING_CM
    danger_cm: float = DEFAULT_DANGER_CM
    rapid_rise_cm_min: float = DEFAULT_RAPID_RISE_CM_MIN
    max_step_jump_cm: float = DEFAULT_MAX_STEP_JUMP_CM

    @classmethod
    def from_env(cls) -> "Thresholds":
        return cls(
            watch_cm=_env_float("WATCH_CM", cls.watch_cm),
            warning_cm=_env_float("WARNING_CM", cls.warning_cm),
            danger_cm=_env_float("DANGER_CM", cls.danger_cm),
            rapid_rise_cm_min=_env_float(
                "RAPID_RISE_CM_MIN", cls.rapid_rise_cm_min
            ),
            max_step_jump_cm=_env_float("MAX_STEP_JUMP_CM", cls.max_step_jump_cm),
        )


def severity(stage: str | None) -> int:
    """Return the numeric severity of a stage (unknown/None counts as NORMAL)."""
    return STAGE_SEVERITY.get(stage or "NORMAL", 0)


def compute_stage(
    water_depth_cm: float,
    rate_of_rise_cm_min: float,
    thresholds: Thresholds | None = None,
) -> str:
    """Map depth and rate of rise to NORMAL / WATCH / WARNING / DANGER."""
    th = thresholds or Thresholds.from_env()
    if water_depth_cm > th.danger_cm or rate_of_rise_cm_min >= th.rapid_rise_cm_min:
        return "DANGER"
    if water_depth_cm > th.warning_cm:
        return "WARNING"
    if water_depth_cm >= th.watch_cm:
        return "WATCH"
    return "NORMAL"


def compute_eta(
    water_depth_cm: float,
    rate_of_rise_cm_min: float,
    thresholds: Thresholds | None = None,
) -> float | None:
    """Minutes until the next higher stage boundary (None when not rising).

    Boundaries are the three stage limits (10 / 50 / 150 cm by default). The
    next boundary is the first one strictly above the current depth. Only a
    positive rise rate above 0.1 cm/min gives an ETA, so this never divides by 0.
    """
    if rate_of_rise_cm_min <= 0.1:
        return None
    th = thresholds or Thresholds.from_env()
    for boundary in sorted((th.watch_cm, th.warning_cm, th.danger_cm)):
        if boundary > water_depth_cm:
            return (boundary - water_depth_cm) / rate_of_rise_cm_min
    return None  # already above the highest boundary


@dataclass
class EvaluationResult:
    """What the backend should persist and whether to alert for one reading."""

    stage: str
    is_anomaly: bool
    incident_type: str | None = None
    message: str | None = None
    alert_required: bool = False
    bypass_cooldown: bool = False
    eta_minutes: float | None = None


class FloodDetector:
    """Stateful evaluation pipeline: fault gate -> suspect gate -> stage -> ETA."""

    def __init__(
        self,
        thresholds: Thresholds | None = None,
        *,
        last_trusted_depth: float | None = None,
        last_valid_stage: str | None = None,
        trusted_depths: list[float] | None = None,
    ) -> None:
        self.thresholds = thresholds or Thresholds.from_env()
        self.last_trusted_depth = last_trusted_depth
        self.last_valid_stage = last_valid_stage
        # Held suspect: {"water_depth_cm": ..., "rate_of_rise_cm_min": ...}
        self.pending_suspect: dict[str, float] | None = None
        self.trusted_depths: list[float] = [
            float(depth) for depth in (trusted_depths or [])
        ][-TRUSTED_HISTORY_CAP:]
        # Serializes evaluations if two telemetry requests arrive at once.
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ public

    def evaluate(
        self,
        water_depth_cm: float,
        rate_of_rise_cm_min: float,
        sensor_ok: bool,
    ) -> EvaluationResult:
        """Evaluate one telemetry reading and update the detector state."""
        depth = float(water_depth_cm)
        rate = float(rate_of_rise_cm_min)

        with self._lock:
            # 1) Sensor fault gate: never let a dead sensor hide a high alarm.
            if not sensor_ok:
                return self._handle_fault()

            # 2) Valid reading gate: is this jump suspicious?
            suspect = self._is_suspect(depth)

            # 3) Spike confirmation state machine.
            if suspect:
                if self.pending_suspect is not None:
                    # Second abnormal reading in a row: confirm as real water.
                    self.pending_suspect = None
                    return self._accept(depth, rate)

                # First abnormal reading: hold for one 30s cycle, log only.
                self.pending_suspect = {
                    "water_depth_cm": depth,
                    "rate_of_rise_cm_min": rate,
                }
                return EvaluationResult(
                    stage=self.last_valid_stage or "NORMAL",
                    is_anomaly=True,
                    incident_type="ANOMALY_SPIKE",
                    message=(
                        f"Suspected sensor spike held for one cycle: "
                        f"{depth:.1f} cm at {rate:.1f} cm/min."
                    ),
                    alert_required=False,
                    bypass_cooldown=False,
                    eta_minutes=None,
                )

            # Not suspect: accept the reading. This also clears a pending
            # suspect that turned out to be a one-off glitch.
            self.pending_suspect = None
            return self._accept(depth, rate)

    # ---------------------------------------------------------------- internal

    def _is_suspect(self, depth_cm: float) -> bool:
        """Return True when this reading looks like a sensor glitch.

        The comparison is always against the unchanged last trusted depth.
        1) Physical guard: a jump above MAX_STEP_JUMP_CM is always suspect.
        2) ML filter: after 30 trusted readings, IsolationForest trained on the
           recent absolute step sizes flags a jump above 5 cm as unusual.
        """
        if self.last_trusted_depth is None:
            return False  # the first reading is the baseline

        delta = abs(depth_cm - self.last_trusted_depth)

        if delta > self.thresholds.max_step_jump_cm:
            return True  # physically impossible for normal water movement

        if (
            len(self.trusted_depths) >= ML_MIN_TRUSTED_DEPTHS
            and delta > ML_MIN_DELTA_CM
        ):
            # Train only on trusted readings; never on held/suspect readings.
            deltas = np.abs(np.diff(np.asarray(self.trusted_depths, dtype=float)))
            if deltas.size > 0 and float(np.std(deltas)) > 0.0:
                model = IsolationForest(
                    n_estimators=50,
                    contamination=0.05,
                    random_state=42,
                )
                model.fit(deltas.reshape(-1, 1))
                if int(model.predict(np.array([[delta]], dtype=float))[0]) == -1:
                    return True
        return False

    def _accept(self, depth: float, rate: float) -> EvaluationResult:
        """Accept a valid reading as trusted, then compute stage and ETA."""
        stage = compute_stage(depth, rate, self.thresholds)
        escalation = severity(stage) > severity(self.last_valid_stage)

        # Update trusted state.
        self.last_trusted_depth = depth
        self.last_valid_stage = stage
        self.trusted_depths.append(depth)
        if len(self.trusted_depths) > TRUSTED_HISTORY_CAP:
            self.trusted_depths = self.trusted_depths[-TRUSTED_HISTORY_CAP:]

        eta = compute_eta(depth, rate, self.thresholds)
        incident_type: str | None = None
        message: str | None = None
        alert_required = False
        bypass_cooldown = False

        # NORMAL and WATCH only update the dashboard; WARNING/DANGER log an alert.
        if stage in ("WARNING", "DANGER"):
            incident_type = "STAGE_ALERT"
            eta_text = f" Next stage in ~{eta:.1f} min." if eta is not None else ""
            message = (
                f"Water level {depth:.1f} cm at {rate:.1f} cm/min. "
                f"Stage: {stage}.{eta_text}"
            )
            alert_required = True
            bypass_cooldown = escalation  # an escalating stage ignores the cooldown

        return EvaluationResult(
            stage=stage,
            is_anomaly=False,
            incident_type=incident_type,
            message=message,
            alert_required=alert_required,
            bypass_cooldown=bypass_cooldown,
            eta_minutes=eta,
        )

    def _handle_fault(self) -> EvaluationResult:
        """Handle sensor_ok=False while preserving any high-water alarm."""
        # A held suspect still counts as evidence of high water.
        held_stage: str | None = None
        if self.pending_suspect is not None:
            held_stage = compute_stage(
                self.pending_suspect["water_depth_cm"],
                self.pending_suspect["rate_of_rise_cm_min"],
                self.thresholds,
            )
        self.pending_suspect = None  # never carry a held spike across a fault

        # Most severe of last valid stage and the held reading's stage.
        effective = self.last_valid_stage
        if held_stage is not None and severity(held_stage) > severity(effective):
            effective = held_stage
        effective = effective or "NORMAL"

        if effective in ("WARNING", "DANGER"):
            # Keep the high-water alarm active instead of showing FAULT.
            self.last_valid_stage = effective
            return EvaluationResult(
                stage=effective,
                is_anomaly=True,
                incident_type="SENSOR_FAULT_HIGH_WATER",
                message=HIGH_WATER_FAULT_MESSAGE,
                alert_required=True,
                bypass_cooldown=False,
                eta_minutes=None,
            )

        # Low-water fault: show FAULT and keep last_valid_stage unchanged.
        return EvaluationResult(
            stage="FAULT",
            is_anomaly=True,
            incident_type="SENSOR_FAULT",
            message=FAULT_MESSAGE,
            alert_required=True,
            bypass_cooldown=False,
            eta_minutes=None,
        )
