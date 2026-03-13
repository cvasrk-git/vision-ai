"""
Anomaly detection orchestrator.
Evaluates frame analysis results against rules and shift expectations to produce events.

Checks performed per frame:
  1. Restricted zone violations
  2. Unknown / unauthorized persons
  3. Idle workers at equipment
  4. Staffing level deviation
  5. Supervisor walkthrough compliance          (new)
  6. Per-zone absence during active shift       (new)

Night shift mode (new):
  - Severity of all anomalies escalated to 'critical'
  - Restricted zone cooldown bypassed
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from typing import Optional

from loguru import logger

from config.settings import settings
from src.services.person_detector import Detection
from src.services.activity_analyzer import ActivityAnalyzer, TrackedPerson
from src.services.zone_manager import ZoneManager, ZoneDefinition
from src.core.scheduler import ShiftScheduler


@dataclass
class AnomalyEvent:
    event_type: str
    severity: str
    description: str
    camera_id: int
    zone_id: Optional[int] = None
    frame_path: Optional[str] = None
    metadata: dict = field(default_factory=dict)
    timestamp: datetime.datetime = field(default_factory=datetime.datetime.utcnow)


class AnomalyDetector:

    def __init__(
        self,
        activity_analyzer: ActivityAnalyzer,
        zone_manager: ZoneManager,
        shift_scheduler: ShiftScheduler,
    ):
        self._activity = activity_analyzer
        self._zones = zone_manager
        self._shifts = shift_scheduler
        self._cooldowns: dict[str, float] = {}

        # Per-camera: last timestamp a person was seen in each zone (camera_id, zone_id) -> ts
        self._zone_last_seen: dict[tuple[int, int], float] = {}
        # Per-camera: last timestamp a supervisor walkthrough was detected
        self._last_walkthrough: dict[int, float] = {}
        # Per-camera: timestamp when the current shift started (approximated from first frame)
        self._shift_start: dict[int, float] = {}

    # ------------------------------------------------------------------
    # Cooldown helpers
    # ------------------------------------------------------------------

    def _is_cooled_down(self, key: str, timestamp: float) -> bool:
        last = self._cooldowns.get(key, 0.0)
        if timestamp - last < settings.alert_cooldown_seconds:
            return False
        self._cooldowns[key] = timestamp
        return True

    def _force_cooled_down(self, key: str, timestamp: float) -> bool:
        """Always fires the event but still records the timestamp (for night-shift bypass)."""
        self._cooldowns[key] = timestamp
        return True

    # ------------------------------------------------------------------
    # Main entry point
    # ------------------------------------------------------------------

    def analyze(
        self,
        camera_id: int,
        detections: list[Detection],
        tracked: list[TrackedPerson],
        frame_w: int,
        frame_h: int,
        timestamp: float,
        frame_path: Optional[str] = None,
        identifications: Optional[list[tuple[int, Optional[int], float]]] = None,
        prev_frame_path: Optional[str] = None,
    ) -> list[AnomalyEvent]:
        events: list[AnomalyEvent] = []
        dt = datetime.datetime.fromtimestamp(timestamp)
        is_night = self._shifts.is_night_shift(dt)

        # Track shift start time per camera (first frame of each new shift)
        current_shift = self._shifts.get_current_shift(dt)
        if current_shift and camera_id not in self._shift_start:
            self._shift_start[camera_id] = timestamp

        events.extend(self._check_restricted_zones(
            camera_id, detections, frame_w, frame_h, timestamp, frame_path, prev_frame_path, is_night=is_night,
        ))
        events.extend(self._check_unauthorized_person(
            camera_id, detections, tracked, identifications, timestamp, frame_path, prev_frame_path,
        ))
        events.extend(self._check_idle_workers(
            camera_id, tracked, timestamp, frame_path, prev_frame_path,
        ))
        events.extend(self._check_staffing_levels(
            camera_id, detections, dt, timestamp, frame_path, prev_frame_path,
        ))
        events.extend(self._check_supervisor_walkthroughs(
            camera_id, tracked, detections, frame_w, frame_h, dt, timestamp, frame_path,
        ))
        events.extend(self._check_zone_absence(
            camera_id, detections, frame_w, frame_h, dt, timestamp, frame_path,
        ))

        # Night shift: escalate all event severities to critical
        if is_night and settings.night_shift_always_critical:
            for event in events:
                event.severity = "critical"

        return events

    # ------------------------------------------------------------------
    # Check 1: Restricted zone violations
    # ------------------------------------------------------------------

    def _check_restricted_zones(
        self, camera_id: int, detections: list[Detection],
        frame_w: int, frame_h: int, timestamp: float, frame_path: Optional[str],
        prev_frame_path: Optional[str], is_night: bool = False,
    ) -> list[AnomalyEvent]:
        if not settings.unauthorized_zone_alert:
            return []

        violations = self._zones.check_restricted_zones(camera_id, detections, frame_w, frame_h)
        events = []
        for det, zone in violations:
            key = f"restricted_{camera_id}_{zone.zone_id}"
            # Night shift: bypass cooldown — any intrusion is immediately critical
            if is_night and settings.night_shift_no_cooldown_restricted:
                self._force_cooled_down(key, timestamp)
            elif not self._is_cooled_down(key, timestamp):
                continue
            meta = {"detection": det.to_dict(), "zone": zone.name, "night_shift": is_night}
            if prev_frame_path:
                meta["pre_frame_path"] = prev_frame_path
            events.append(AnomalyEvent(
                event_type="unauthorized_presence",
                severity="critical" if is_night else "high",
                description=f"Person detected in restricted zone '{zone.name}'"
                            + (" [NIGHT SHIFT]" if is_night else ""),
                camera_id=camera_id,
                zone_id=zone.zone_id,
                frame_path=frame_path,
                metadata=meta,
            ))
        return events

    # ------------------------------------------------------------------
    # Check 2: Unauthorized / unknown persons
    # ------------------------------------------------------------------

    def _check_unauthorized_person(
        self,
        camera_id: int,
        detections: list[Detection],
        tracked: list[TrackedPerson],
        identifications: Optional[list[tuple[int, Optional[int], float]]],
        timestamp: float,
        frame_path: Optional[str],
        prev_frame_path: Optional[str],
    ) -> list[AnomalyEvent]:
        events: list[AnomalyEvent] = []
        if not getattr(settings, "alert_unauthorized_person", True):
            return events
        for person in tracked:
            if getattr(person, "employee_id", None) is not None:
                continue
            key = f"unknown_sighting_{camera_id}_{person.person_id}"
            if not self._is_cooled_down(key, timestamp):
                continue
            first_seen_dt = datetime.datetime.fromtimestamp(person.first_seen)
            time_str = first_seen_dt.strftime("%Y-%m-%d %H:%M:%S")
            meta = {
                "track_id": person.person_id,
                "first_seen": time_str,
                "first_seen_ts": person.first_seen,
            }
            if prev_frame_path:
                meta["pre_frame_path"] = prev_frame_path
            events.append(AnomalyEvent(
                event_type="unknown_person_sighting",
                severity="high",
                description=f"Unknown person detected at {time_str} (track #{person.person_id})",
                camera_id=camera_id,
                frame_path=frame_path,
                metadata=meta,
                timestamp=first_seen_dt,
            ))
        if not identifications:
            return events
        unknown_indices = [i for i, (_, emp_id, _) in enumerate(identifications) if emp_id is None]
        if not unknown_indices:
            return events
        key = f"unauthorized_person_{camera_id}"
        if not self._is_cooled_down(key, timestamp):
            return events
        events.append(AnomalyEvent(
            event_type="unauthorized_person",
            severity="high",
            description=f"Unregistered/unknown person(s) detected ({len(unknown_indices)} in frame)",
            camera_id=camera_id,
            frame_path=frame_path,
            metadata={"unknown_count": len(unknown_indices), "detection_indices": unknown_indices},
        ))
        return events

    # ------------------------------------------------------------------
    # Check 3: Idle workers
    # ------------------------------------------------------------------

    def _check_idle_workers(
        self, camera_id: int, tracked: list[TrackedPerson],
        timestamp: float, frame_path: Optional[str],
        prev_frame_path: Optional[str],
    ) -> list[AnomalyEvent]:
        events = []
        for person in tracked:
            if not person.is_idle:
                continue
            key = f"idle_{camera_id}_{person.person_id}"
            if not self._is_cooled_down(key, timestamp):
                continue
            meta = {
                "idle_seconds": person.idle_seconds,
                "person_id": person.person_id,
                "position": list(person.last_detection.center),
            }
            if getattr(person, "employee_id", None) is not None:
                meta["employee_id"] = person.employee_id
            if prev_frame_path:
                meta["pre_frame_path"] = prev_frame_path
            events.append(AnomalyEvent(
                event_type="idle_time",
                severity="medium",
                description=f"Worker idle for {person.idle_seconds:.0f}s at camera {camera_id}",
                camera_id=camera_id,
                frame_path=frame_path,
                metadata=meta,
            ))
        return events

    # ------------------------------------------------------------------
    # Check 4: Staffing level deviation
    # ------------------------------------------------------------------

    def _check_staffing_levels(
        self, camera_id: int, detections: list[Detection],
        dt: datetime.datetime, timestamp: float, frame_path: Optional[str],
        prev_frame_path: Optional[str],
    ) -> list[AnomalyEvent]:
        expected = self._shifts.expected_workers(dt)
        if expected <= 0:
            return []

        actual = len(detections)
        events = []

        if actual < expected:
            key = f"understaffed_{camera_id}"
            if self._is_cooled_down(key, timestamp):
                meta = {"expected": expected, "actual": actual}
                if prev_frame_path:
                    meta["pre_frame_path"] = prev_frame_path
                events.append(AnomalyEvent(
                    event_type="unauthorized_absence",
                    severity="high" if actual == 0 else "medium",
                    description=f"Staffing below minimum: {actual}/{expected} workers detected",
                    camera_id=camera_id,
                    frame_path=frame_path,
                    metadata=meta,
                ))

        return events

    # ------------------------------------------------------------------
    # Check 5: Supervisor walkthrough compliance (NEW)
    # ------------------------------------------------------------------

    def _check_supervisor_walkthroughs(
        self,
        camera_id: int,
        tracked: list[TrackedPerson],
        detections: list[Detection],
        frame_w: int,
        frame_h: int,
        dt: datetime.datetime,
        timestamp: float,
        frame_path: Optional[str],
    ) -> list[AnomalyEvent]:
        """
        Detect supervisor walkthroughs: a moving person in a walkway zone.
        Alert when the expected walkthrough interval has elapsed without one.
        """
        current_shift = self._shifts.get_current_shift(dt)
        if not current_shift or current_shift.expected_supervisor_walkthroughs <= 0:
            return []

        walkway_zones = [
            z for z in self._zones.get_zones(camera_id) if z.zone_type == "walkway"
        ]
        if not walkway_zones:
            return []

        # Detect a walkthrough: a non-idle tracked person in a walkway zone
        walkthrough_detected = False
        for person in tracked:
            if person.is_idle:
                continue
            cx, cy = person.last_detection.center
            x_norm, y_norm = cx / frame_w, cy / frame_h
            for zone in walkway_zones:
                if zone.contains_point(x_norm, y_norm):
                    walkthrough_detected = True
                    break
            if walkthrough_detected:
                break

        if walkthrough_detected:
            self._last_walkthrough[camera_id] = timestamp
            logger.debug(f"Camera {camera_id}: supervisor walkthrough detected at {dt.isoformat()}")
            return []

        # Check if overdue
        shift_start = self._shift_start.get(camera_id, timestamp)
        last_walk = self._last_walkthrough.get(camera_id, shift_start)
        overdue_seconds = timestamp - last_walk

        if overdue_seconds < settings.walkthrough_interval_seconds:
            return []

        key = f"walkthrough_missed_{camera_id}"
        if not self._is_cooled_down(key, timestamp):
            return []

        overdue_minutes = int(overdue_seconds / 60)
        return [AnomalyEvent(
            event_type="supervisor_walkthrough_missed",
            severity="high",
            description=(
                f"No supervisor walkthrough detected for {overdue_minutes} min "
                f"(expected every {settings.walkthrough_interval_seconds // 60} min)"
            ),
            camera_id=camera_id,
            frame_path=frame_path,
            metadata={
                "overdue_minutes": overdue_minutes,
                "expected_interval_minutes": settings.walkthrough_interval_seconds // 60,
                "last_walkthrough_ts": last_walk,
                "shift": current_shift.name,
            },
        )]

    # ------------------------------------------------------------------
    # Check 6: Per-zone absence during active shift (NEW)
    # ------------------------------------------------------------------

    def _check_zone_absence(
        self,
        camera_id: int,
        detections: list[Detection],
        frame_w: int,
        frame_h: int,
        dt: datetime.datetime,
        timestamp: float,
        frame_path: Optional[str],
    ) -> list[AnomalyEvent]:
        """
        For each work_area zone: track last time a person was seen there.
        If a zone has been unmanned for longer than zone_absence_threshold_seconds
        during an active shift, raise an absence alert.
        """
        current_shift = self._shifts.get_current_shift(dt)
        if not current_shift:
            return []

        work_zones = [
            z for z in self._zones.get_zones(camera_id) if z.zone_type == "work_area"
        ]
        if not work_zones:
            return []

        # Update last-seen timestamps for zones that currently have people
        for det in detections:
            cx, cy = det.center
            x_norm, y_norm = cx / frame_w, cy / frame_h
            for zone in work_zones:
                if zone.contains_point(x_norm, y_norm):
                    self._zone_last_seen[(camera_id, zone.zone_id)] = timestamp

        events = []
        threshold = settings.zone_absence_threshold_seconds
        shift_start = self._shift_start.get(camera_id, timestamp)

        for zone in work_zones:
            zone_key = (camera_id, zone.zone_id)
            # Use shift start as baseline if zone has never been seen this session
            last_seen = self._zone_last_seen.get(zone_key, shift_start)
            absent_seconds = timestamp - last_seen

            if absent_seconds < threshold:
                continue

            cooldown_key = f"zone_absence_{camera_id}_{zone.zone_id}"
            if not self._is_cooled_down(cooldown_key, timestamp):
                continue

            absent_minutes = int(absent_seconds / 60)
            events.append(AnomalyEvent(
                event_type="zone_absence",
                severity="high",
                description=(
                    f"Work zone '{zone.name}' has been unmanned for {absent_minutes} min "
                    f"during shift '{current_shift.name}'"
                ),
                camera_id=camera_id,
                zone_id=zone.zone_id,
                frame_path=frame_path,
                metadata={
                    "zone_name": zone.name,
                    "absent_minutes": absent_minutes,
                    "threshold_minutes": threshold // 60,
                    "shift": current_shift.name,
                    "last_seen_ts": last_seen,
                },
            ))

        return events

    # ------------------------------------------------------------------
    # Shift reset: call when a new shift begins to clear per-shift state
    # ------------------------------------------------------------------

    def reset_shift_state(self, camera_id: int) -> None:
        """Reset walkthrough and zone tracking when a new shift starts."""
        self._last_walkthrough.pop(camera_id, None)
        self._shift_start.pop(camera_id, None)
        # Clear zone_last_seen for this camera so new shift starts fresh
        keys_to_clear = [k for k in self._zone_last_seen if k[0] == camera_id]
        for k in keys_to_clear:
            del self._zone_last_seen[k]
        logger.info(f"Camera {camera_id}: shift state reset")
