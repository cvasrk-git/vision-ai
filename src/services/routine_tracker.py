"""
Shift Routine Deviation Tracker.

Tracks expected vs actual worker activity patterns within a shift and raises
deviation anomalies when routines are not followed.

Checks:
  - No worker activity detected N minutes after shift start (grace period)
  - Continuous absence during an active shift (no one seen for extended period)
  - Shift end: summary of missed expectations (walkthroughs, staffing gaps)
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from typing import Optional

from loguru import logger

from config.settings import settings
from src.core.scheduler import ShiftScheduler, Shift
from src.services.anomaly_detector import AnomalyEvent


@dataclass
class ShiftRecord:
    """Tracks what happened during a single shift for a specific camera."""
    shift_id: int
    shift_name: str
    camera_id: int
    started_at: float          # unix timestamp when first frame was seen in this shift
    total_frames: int = 0
    frames_with_persons: int = 0
    max_persons_seen: int = 0
    walkthrough_count: int = 0
    staffing_gap_seconds: float = 0.0
    last_activity_ts: float = 0.0

    @property
    def presence_ratio(self) -> float:
        if self.total_frames == 0:
            return 0.0
        return self.frames_with_persons / self.total_frames

    @property
    def elapsed_seconds(self) -> float:
        if self.last_activity_ts == 0:
            return 0.0
        return self.last_activity_ts - self.started_at


class RoutineTracker:
    """
    Tracks expected shift routines per camera and raises AnomalyEvent when
    actual patterns deviate from what is expected.
    """

    def __init__(self, shift_scheduler: ShiftScheduler):
        self._scheduler = shift_scheduler
        # (camera_id, shift_id) -> ShiftRecord
        self._records: dict[tuple[int, int], ShiftRecord] = {}
        # camera_id -> last active shift_id (to detect shift transitions)
        self._last_shift_id: dict[int, Optional[int]] = {}
        # Cooldown for deviation alerts
        self._cooldowns: dict[str, float] = {}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def record_frame(
        self,
        camera_id: int,
        timestamp: float,
        person_count: int,
        walkthrough_detected: bool = False,
    ) -> list[AnomalyEvent]:
        """
        Called once per processed frame. Updates the current shift record and
        returns any deviation anomalies detected.
        """
        if not settings.routine_deviation_enabled:
            return []

        dt = datetime.datetime.fromtimestamp(timestamp)
        shift = self._scheduler.get_current_shift(dt)

        # Handle shift transition: reset on new shift
        last_sid = self._last_shift_id.get(camera_id)
        current_sid = shift.shift_id if shift else None

        if current_sid != last_sid:
            if last_sid is not None:
                self._finalise_shift(camera_id, last_sid, timestamp)
            self._last_shift_id[camera_id] = current_sid

        if shift is None:
            return []

        # Get or create shift record
        record = self._get_or_create_record(camera_id, shift, timestamp)
        record.total_frames += 1
        record.last_activity_ts = timestamp
        if person_count > 0:
            record.frames_with_persons += 1
            record.max_persons_seen = max(record.max_persons_seen, person_count)
        if walkthrough_detected:
            record.walkthrough_count += 1

        return self._check_deviations(camera_id, record, shift, timestamp, dt)

    def get_shift_summary(self, camera_id: int, shift_id: int) -> Optional[dict]:
        """Return summary data for a completed or in-progress shift."""
        record = self._records.get((camera_id, shift_id))
        if not record:
            return None
        return {
            "shift_name": record.shift_name,
            "camera_id": camera_id,
            "elapsed_minutes": round(record.elapsed_seconds / 60, 1),
            "presence_ratio": round(record.presence_ratio * 100, 1),
            "max_persons_seen": record.max_persons_seen,
            "walkthrough_count": record.walkthrough_count,
            "staffing_gap_seconds": round(record.staffing_gap_seconds, 1),
        }

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _get_or_create_record(
        self, camera_id: int, shift: Shift, timestamp: float
    ) -> ShiftRecord:
        key = (camera_id, shift.shift_id)
        if key not in self._records:
            self._records[key] = ShiftRecord(
                shift_id=shift.shift_id,
                shift_name=shift.name,
                camera_id=camera_id,
                started_at=timestamp,
                last_activity_ts=timestamp,
            )
            logger.info(
                f"RoutineTracker: new shift record — camera {camera_id}, shift '{shift.name}'"
            )
        return self._records[key]

    def _check_deviations(
        self,
        camera_id: int,
        record: ShiftRecord,
        shift: Shift,
        timestamp: float,
        dt: datetime.datetime,
    ) -> list[AnomalyEvent]:
        events: list[AnomalyEvent] = []

        elapsed_minutes = (timestamp - record.started_at) / 60.0
        grace = settings.routine_shift_start_grace_minutes

        # --- Deviation 1: No activity after grace period ---
        if elapsed_minutes >= grace and record.frames_with_persons == 0:
            key = f"no_activity_{camera_id}_{record.shift_id}"
            if self._is_cooled_down(key, timestamp):
                events.append(AnomalyEvent(
                    event_type="shift_deviation",
                    severity="high",
                    description=(
                        f"No worker activity detected {int(elapsed_minutes)} min into "
                        f"shift '{record.shift_name}' (grace period: {grace} min)"
                    ),
                    camera_id=camera_id,
                    metadata={
                        "shift": record.shift_name,
                        "elapsed_minutes": round(elapsed_minutes, 1),
                        "grace_minutes": grace,
                        "deviation_type": "no_activity_after_shift_start",
                    },
                ))

        # --- Deviation 2: Prolonged absence mid-shift (person seen before, now gone) ---
        if record.frames_with_persons > 0 and record.last_activity_ts > 0:
            # continuous_absence is measured from last frame-with-persons
            frames_since_person = record.total_frames - record.frames_with_persons
            # Use time-based absence: if last 5+ minutes had no persons, raise alert
            absence_threshold_frames = max(1, int(300 / settings.frame_sample_interval))
            if frames_since_person >= absence_threshold_frames:
                absent_seconds = (record.total_frames - record.frames_with_persons) * settings.frame_sample_interval
                key = f"prolonged_absence_{camera_id}_{record.shift_id}"
                if self._is_cooled_down(key, timestamp):
                    events.append(AnomalyEvent(
                        event_type="shift_deviation",
                        severity="medium",
                        description=(
                            f"Prolonged worker absence during shift '{record.shift_name}': "
                            f"~{int(absent_seconds / 60)} min with no persons in frame"
                        ),
                        camera_id=camera_id,
                        metadata={
                            "shift": record.shift_name,
                            "absent_frames": frames_since_person,
                            "deviation_type": "prolonged_absence_mid_shift",
                        },
                    ))

        # --- Deviation 3: Staffing consistently below minimum ---
        expected = shift.expected_min_workers
        if expected > 0 and record.max_persons_seen < expected and elapsed_minutes >= grace:
            key = f"below_min_staffing_{camera_id}_{record.shift_id}"
            if self._is_cooled_down(key, timestamp):
                events.append(AnomalyEvent(
                    event_type="shift_deviation",
                    severity="high",
                    description=(
                        f"Shift '{record.shift_name}' has never reached minimum staffing: "
                        f"max seen {record.max_persons_seen}, expected {expected}"
                    ),
                    camera_id=camera_id,
                    metadata={
                        "shift": record.shift_name,
                        "expected_min_workers": expected,
                        "max_persons_seen": record.max_persons_seen,
                        "deviation_type": "never_reached_minimum_staffing",
                    },
                ))

        return events

    def _finalise_shift(self, camera_id: int, shift_id: int, timestamp: float) -> None:
        """Log a summary when a shift ends."""
        record = self._records.get((camera_id, shift_id))
        if not record:
            return
        summary = self.get_shift_summary(camera_id, shift_id)
        logger.info(
            f"RoutineTracker: shift '{record.shift_name}' ended for camera {camera_id} — "
            f"presence {summary['presence_ratio']}%, "
            f"walkthroughs {summary['walkthrough_count']}, "
            f"max staff {summary['max_persons_seen']}"
        )

    def _is_cooled_down(self, key: str, timestamp: float) -> bool:
        last = self._cooldowns.get(key, 0.0)
        if timestamp - last < settings.alert_cooldown_seconds:
            return False
        self._cooldowns[key] = timestamp
        return True
