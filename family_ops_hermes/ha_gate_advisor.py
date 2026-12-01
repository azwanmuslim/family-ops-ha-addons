#!/usr/bin/env python3
"""Suggestion-only Hermes autogate POC. No actuator/service calls, no image/GPS export.

Reference features are tiny grayscale, gate-area-only thumbnails from the
two owner-supplied 2026-11-17 daylight screenshots, not full camera images.
One closed + one open example is NOT sufficient for production safety: unknown
is the default. Night/rain/obscuration/changed camera pose must be revalidated.
"""
import asyncio
import contextlib
import base64
import datetime as dt
import io
import json
import math
import os
from pathlib import Path
import time
import zlib
from ha_gate_dataset import GateDataset
from ha_porch_vision import PorchVision, ENTITY as PORCH_ENTITY

API = "http://supervisor/core/api"
HEADERS = {"Authorization": "Bearer " + os.environ.get("SUPERVISOR_TOKEN", "")}
STATUS = Path("/tmp/hermes_gate_advisor_status.json")
CAMERA = "camera.nvr_car_porch_cam_sub"
INTERVAL_SECONDS = 120  # existing advisor/GPS cadence, unchanged
VISUAL_INTERVAL_SECONDS = 10
OPEN_INTERVAL_SECONDS = 5
BURST_INTERVAL_SECONDS = 2
BURST_SECONDS = 30
BACKOFF_SECONDS = 30
# Read-only observation of momentary switch timestamps, never physical state.
GATE_PULSE_ENTITIES = ("switch.bothgate", "switch.rightgate")
VISUAL_ENTITY = "sensor.hermes_gate_visual"

def visual_poll_interval(state, burst, pressure):
    if pressure:
        return BACKOFF_SECONDS
    if burst:
        return BURST_INTERVAL_SECONDS
    return OPEN_INTERVAL_SECONDS if state == "OPEN" else VISUAL_INTERVAL_SECONDS

def resource_pressure():
    try:
        mem = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, value = line.split(":", 1)
            if key in ("MemTotal", "MemAvailable"):
                mem[key] = int(value.split()[0])
        if mem["MemAvailable"] / mem["MemTotal"] < .20:
            return True
        return os.getloadavg()[0] / max(1, os.cpu_count() or 1) > .85
    except (OSError, ValueError, KeyError, ZeroDivisionError):
        return True
# ROIs are normalized to the 1536x864 CCTV composition; they exclude public street.
ROIS = {
    "middle": (.39, .66, .42, .68),
}
# Binary feature data only (16x16 grayscale each), not source photos.
TEMPLATES = {
    "middle": {
        "closed": "eNoFwd1OglAAAOCXc8514ZbDQU1nCkZHkf8fTweGRxGDwAOIBzTX5txaF9XWhW/SA/V9f1c8RjkFuReFuigHlhHWNSl4bNrACRboWNEqX+O+rUDkQeSUhKQYPIOvDELkWkoWOZK9+FbPuYcsBUiyNI+z8Ef7zEJdlUTgBuu4plflLanns8n00d/sDu/pr+7IFMvylN/S/HApP2TzNXKtmdBPaHU+JRcTk40x4R/YXVaejvFeD4qlyg8EkBTJyveWvEaQZnnoKY4wVId9TlAMktqD7rYwx0OOaXcR9tQe0/Gle7bTajVuNXHEjiC86zEMe9NoNrk2Z77Eq390PXqH",
        "open": "eNoFwYlOggAAANCvbOXaai5Gil1LRhJ5ICUb0kRdDlCjQLkjOYSKxFaUuvLgj3pvuVnGYeC71rDb6/Otxuzdt13H0fqSzHXZJvU6erJ0TTYCj2cYmqEMVVEUzf9dT9uNBkXWVVlUDHuRrL5ZuoaXi+JAUs1gnSSxVC0VCezh/lEfz5PNXzxhMBhBhaHlRLPlavEZti8vzrKm679FXz+zeWTeluDMvuePph9hOInGEo5A4LZt+i+u57iBK17lC/DpsyHxPYG9E3SJb9WJE1nmaDx/VOYEccBVDlKKRsLHh7kC0eEpLJvZ65A5IA2kt6BrDEHRWhXMITCU2tkFgXP0psmJ/yatmhI=",
    },
}

def _decode(encoded):
    raw = zlib.decompress(base64.b64decode(encoded, validate=True))
    if len(raw) != 256:
        raise ValueError("invalid_reference")
    return raw

def _corr(a, b):
    if len(a) != len(b):
        return 0.0
    ma = sum(a) / len(a)
    mb = sum(b) / len(b)
    aa = [v - ma for v in a]
    bb = [v - mb for v in b]
    den = math.sqrt(sum(x*x for x in aa) * sum(y*y for y in bb))
    return sum(x*y for x,y in zip(aa,bb))/den if den > 1 else 0.0

def classify_jpeg(jpeg):
    """Conservative template POC; unknown on camera changes or weak evidence."""
    if not jpeg.startswith(b"\xff\xd8") or len(jpeg) > 6000000:
        return "UNKNOWN", 0.0
    from PIL import Image, ImageOps
    with Image.open(io.BytesIO(jpeg)) as image:
        width, height = image.size
        if not (640 <= width <= 5000 and 360 <= height <= 3000 and 1.72 < width/height < 1.84):
            return "UNKNOWN", 0.0
        image = ImageOps.exif_transpose(image).convert("L")
        x1,x2,y1,y2 = ROIS["middle"]
        crop = image.crop((round(x1*width),round(y1*height),round(x2*width),round(y2*height)))
        sample = crop.resize((16,16), Image.Resampling.BILINEAR).tobytes()
    score = {k: _corr(sample,_decode(v)) for k,v in TEMPLATES["middle"].items()}
    best = max(score, key=score.get)
    gap = score[best] - score["open" if best=="closed" else "closed"]
    if score[best] < .90 or gap < .12:
        return "UNKNOWN", round(max(0.0,gap),3)
    return best.upper(), round(min(1.0,max(0.0,gap)),3)

def _distance_m(lat, lon, home_lat, home_lon):
    r = 6371000.0
    a = math.sin(math.radians((lat-home_lat)/2))**2
    a += math.cos(math.radians(lat))*math.cos(math.radians(home_lat))*math.sin(math.radians((lon-home_lon)/2))**2
    return 2*r*math.asin(min(1,math.sqrt(a)))

def _number(v):
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError,ValueError):
        return None

class GateAdvisor:
    def __init__(self, owner_send):
        self.owner_send = owner_send
        self.visual_history = []
        self.gps_history = {}  # Per-person, last three accurate GPS observations (no coordinates)
        self.gps_trend = "UNKNOWN"
        self.last_alert = {}
        self.day = ""
        self.sent_today = 0
        self.latest = "UNKNOWN"
        self.vision_diagnostic = {"reason": "NOT_YET_CHECKED", "model": "none", "similarity": 0.0}
        self.shadow_live = {"prediction": "UNKNOWN", "reason": "NOT_YET_CHECKED", "model_id": "none"}
        self.enabled = os.environ.get("HA_GATE_ADVISOR", "false").lower() == "true"
        self.dataset = GateDataset()
        self.dashboard_signature = None
        self.dashboard_publish_at = 0.0
        self.last_visual_check = None
        self.pulse_markers = {}
        self.burst_until = 0.0
        self.porch = None
        if os.environ.get('HA_PORCH_VISION','false').lower() == 'true':
            try:
                self.porch = PorchVision()
            except Exception:
                print('HERMES_PORCH: dataset_init_failed', flush=True)
        self.porch_frame_seen = False

    def _save(self, **fields):
        safe = {
            "mode":"suggestion_only","enabled":self.enabled,
            "visual_state":self.latest,"actuator_calls":0,
            "raw_images_exported":False,"raw_gps_exported":False,
            "last_check_utc":dt.datetime.now(dt.timezone.utc).isoformat(),
        }
        safe.update(fields)
        tmp=STATUS.with_suffix(".tmp")
        tmp.write_text(json.dumps(safe, separators=(",",":"))+"\n",encoding="utf-8")
        tmp.chmod(0o600)
        tmp.replace(STATUS)

    def dashboard_states(self, confidence=0.0):
        """Whitelist safe numeric learning stats and visual state only."""
        s = self.dataset.stats()
        shape = self.dataset.shape_benchmark()
        shadow = self.dataset.shadow_stats()  # optional quality telemetry only
        diagnostic = self.vision_diagnostic
        active = diagnostic.get("model_id", "none") != "none"
        provisional = bool(diagnostic.get("provisional"))
        lighting = diagnostic.get("lighting", "unknown")
        capture_policy = self.dataset.capture_policy(lighting, shape if lighting == "above_horizon" else None)
        evaluation = {
            "status": ("PROVISIONAL_VISION" if provisional else "ACTIVE_VISION") if active else ("COLLECTING" if min(s["open"], s["closed"]) < 6 else "MODEL_UNAVAILABLE"),
            "reason": diagnostic.get("reason", "NOT_YET_CHECKED"),
            "model": diagnostic.get("model", "none"),
            # Historical benchmark is not a field-accuracy certificate.
            "accuracy_pct": shape.get("accuracy_pct"),
            "evaluated": shape.get("tested", 0),
        }
        ready = min(s["open"], 6) + min(s["closed"], 6)
        progress = round(100 * ready / 12)
        last_capture = s.get("last_sample_utc") or "unknown"
        return {
            "sensor.hermes_gate_learning": {
                "state": evaluation["status"],
                "attributes": {
                    "friendly_name": "Hermes Gate Learning",
                    "icon": "mdi:brain",
                    "capture_interval_minutes": 30 if capture_policy == "COLLECTING" else 0,
                    "periodic_capture_enabled": capture_policy == "COLLECTING",
                    "capture_policy": capture_policy,
                    "capture_lighting": lighting,
                    "target_recall_pct": 90,
                    "adaptive_capture": True,
                    "retention_days": 14,
                    "mode": "suggestion_only",
                    "model_accuracy_verified": False,  # Holdout POC != field safety validation.
                    "evaluation_reason": evaluation["reason"],
                    "display_only": provisional,
                    "advisor_suggestions_allowed": active and not provisional,
                },
            },
            "sensor.hermes_gate_samples": {
                "state": str(s["samples"]),
                "attributes": {"friendly_name": "Gate Samples", "icon": "mdi:image-multiple"},
            },
            "sensor.hermes_gate_open_verified": {
                "state": str(s["open"]),
                "attributes": {"friendly_name": "OPEN Disahkan", "icon": "mdi:gate-open"},
            },
            "sensor.hermes_gate_closed_verified": {
                "state": str(s["closed"]),
                "attributes": {"friendly_name": "CLOSED Disahkan", "icon": "mdi:gate"},
            },
            "sensor.hermes_gate_unverified": {
                "state": str(s["unverified"]),
                "attributes": {"friendly_name": "Belum Disahkan", "icon": "mdi:help-circle-outline"},
            },
            "sensor.hermes_gate_training_progress": {
                "state": str(progress),
                "attributes": {"friendly_name": "Cukup Sampel Disahkan",
                               "icon": "mdi:progress-check", "unit_of_measurement": "%"},
            },
            "sensor.hermes_gate_last_capture": {
                "state": last_capture,
                "attributes": {"friendly_name": "Capture Terakhir", "icon": "mdi:camera-clock"},
            },
            "sensor.hermes_gate_evaluation": {
                "state": (str(evaluation["accuracy_pct"])
                          if evaluation["accuracy_pct"] is not None else "unknown"),
                "attributes": {
                    "friendly_name": "Gate Historical Structure Benchmark",
                    "icon": "mdi:chart-bell-curve",
                    "unit_of_measurement": "%",
                    "model": shape.get("model", "none"),
                    "active_model": evaluation["model"],
                    "reason": evaluation["reason"],
                    "evaluated": evaluation["evaluated"],
                    "min_class_accuracy_pct": evaluation.get("min_class_accuracy_pct"),
                    "open_evaluated": evaluation.get("open_evaluated", 0),
                    "closed_evaluated": evaluation.get("closed_evaluated", 0),
                    "not_field_validated": True,
                },
            },
            "sensor.hermes_gate_shape_accuracy": {
                "state": (str(shape["accuracy_pct"])
                          if shape.get("accuracy_pct") is not None else "unknown"),
                "attributes": {
                    "friendly_name": "Gate Structure Benchmark (Dry Run)",
                    "icon": "mdi:chart-timeline-variant",
                    "unit_of_measurement": "%",
                    "status": shape.get("status", "unknown"),
                    "model": shape.get("model", "none"),
                    "open_recall_pct": shape.get("open_recall_pct"),
                    "closed_recall_pct": shape.get("closed_recall_pct"),
                    "open_events": shape.get("open_events", 0),
                    "closed_events": shape.get("closed_events", 0),
                    "tested": shape.get("tested", 0),
                    "split": shape.get("split", "none"),
                    "ready_to_promote": bool(shape.get("ready_to_promote")),
                    "dry_run_only": True,
                    "metric": shape.get("metric", "none"),
                    "candidate_scores": shape.get("candidate_scores", {}),
                },
            },
            "sensor.hermes_gate_shadow_visual": {
                "state": self.shadow_live.get("prediction", "UNKNOWN"),
                "attributes": {
                    "friendly_name": "Active Structure Prediction (compatibility)",
                    "icon": "mdi:eye-check-outline",
                    "model": "mask_vertical_frozen_v1",
                    "reason": self.shadow_live.get("reason", "UNKNOWN"),
                    "frozen_model_id": self.shadow_live.get("model_id", "none"),
                    "controls_actuator": False,
                    "is_active_classifier": active,
                },
            },
            "sensor.hermes_gate_shadow_validation": {
                "state": (str(shadow.get("accuracy_pct"))
                          if shadow.get("accuracy_pct") is not None else "unknown"),
                "attributes": {
                    "friendly_name": "Shadow Validation Accuracy (Post-label)",
                    "icon": "mdi:check-decagram-outline",
                    "unit_of_measurement": "%",
                    "status": shadow.get("status", "unknown"),
                    "model": shadow.get("model", "none"),
                    "model_id": shadow.get("model_id", "none"),
                    "open_verified": shadow.get("open_verified", 0),
                    "closed_verified": shadow.get("closed_verified", 0),
                    "open_events": shadow.get("open_events", 0),
                    "closed_events": shadow.get("closed_events", 0),
                    "open_recall_pct": shadow.get("open_recall_pct"),
                    "closed_recall_pct": shadow.get("closed_recall_pct"),
                    "ready_for_manual_review": bool(
                        shadow.get("ready_for_manual_review", False)),
                    "no_auto_promotion": True,
                    "no_gate_actuation": True,
                },
            },
            "sensor.hermes_gate_detection_reason": {
                "state": diagnostic.get("reason", "NOT_YET_CHECKED"),
                "attributes": {
                    "friendly_name": "Why Vision Is UNKNOWN",
                    "icon": "mdi:help-circle-outline",
                    "model": diagnostic.get("model", "none"),
                    "similarity": diagnostic.get("similarity", 0.0),
                },
            },
            VISUAL_ENTITY: self.visual_payload(confidence),
            "sensor.hermes_gate_collection_errors": {
                "state": str(s["errors"]),
                "attributes": {"friendly_name": "Capture Errors", "icon": "mdi:alert-circle-outline"},
            },
        }

    def visual_payload(self, confidence=0.0):
        diagnostic = self.vision_diagnostic
        return {
            "state": self.latest,
            "attributes": {
                "friendly_name": "Visual Gate (CCTV estimate)", "icon": "mdi:gate",
                "confidence_margin": round(float(confidence), 3),
                "model": diagnostic.get("model", "none"),
                "model_id": diagnostic.get("model_id", "none"),
                "is_physical_sensor": False, "controls_actuator": False,
                "display_only": bool(diagnostic.get("provisional")),
                "last_check_utc": self.last_visual_check,
            },
        }

    def _observe_pulses(self, states, now):
        for entity in GATE_PULSE_ENTITIES:
            row = states.get(entity, {})
            marker = row.get("last_changed")
            if row.get("state") not in ("on", "off") or not marker:
                continue
            previous = self.pulse_markers.get(entity)
            self.pulse_markers[entity] = marker
            if previous is not None and previous != marker:
                self.burst_until = max(self.burst_until, now + BURST_SECONDS)

    async def _visual_states(self, session):
        async def read(entity):
            async with session.get(API + "/states/" + entity, headers=HEADERS, timeout=5) as r:
                return await r.json() if r.status == 200 else {}
        entities = (CAMERA, "sun.sun", *GATE_PULSE_ENTITIES)
        values = await asyncio.gather(*(read(e) for e in entities), return_exceptions=True)
        return {e: v for e, v in zip(entities, values) if isinstance(v, dict)}

    def _record_visual(self, current):
        # Fast checks may invalidate advisor history, but cannot build it.
        if (current not in ("OPEN", "CLOSED") or current != self.latest
                or self.vision_diagnostic.get("provisional")):
            self.visual_history.clear()
        self.latest = current
        self.last_visual_check = dt.datetime.now(dt.timezone.utc).isoformat()

    async def _publish_porch(self, session):
        if self.porch is None:
            return
        if not self.porch_frame_seen:
            self.porch.reset()
        self.porch_frame_seen = False
        with contextlib.suppress(Exception):
            async with session.post(API + '/states/' + PORCH_ENTITY, headers=HEADERS, json=self.porch.payload(), timeout=2) as r:
                await r.read()

    async def fast_check(self, session):
        if not self.dataset.enabled:
            return
        try:
            states = await self._visual_states(session)
            self._observe_pulses(states, time.monotonic())
            current, confidence = await self._visual(session, states)
        except Exception:
            current, confidence = "UNKNOWN", 0.0
            self.vision_diagnostic = {"reason": "SENSOR_READ_FAILED", "model": "none"}
        self._record_visual(current)
        # One virtual state only: no full dataset dashboard or GPS fetch on fast checks.
        try:
            async with session.post(API + "/states/" + VISUAL_ENTITY, headers=HEADERS,
                                    json=self.visual_payload(confidence), timeout=5) as resp:
                if resp.status not in (200, 201):
                    raise RuntimeError("visual_state_write_failed")
                await resp.read()
        except Exception:
            self.visual_history.clear()

        await self._publish_porch(session)

    async def publish_dashboard(self, session, confidence=0.0):
        """Push virtual HA states; no external network and NO service/actuator calls."""
        if not self.dataset.enabled:
            return
        payloads = self.dashboard_states(confidence)
        signature = json.dumps(payloads, sort_keys=True)
        now = time.monotonic()
        if signature == self.dashboard_signature and now - self.dashboard_publish_at < 600:
            return
        for entity_id, payload in payloads.items():
            async with session.post(API + "/states/" + entity_id,
                                    headers=HEADERS, json=payload, timeout=18) as resp:
                if resp.status not in (200, 201):
                    raise RuntimeError("dashboard_state_write_failed")
                await resp.read()
        self.dashboard_signature = signature
        self.dashboard_publish_at = now

    async def _states(self,session):
        async with session.get(API+"/states",headers=HEADERS,timeout=18) as r:
            if r.status != 200: raise RuntimeError("states_http")
            data=await r.json()
        if not isinstance(data,list): raise RuntimeError("states_payload")
        return {x.get("entity_id"):x for x in data if isinstance(x,dict)}

    async def _visual(self, session, states):
        self.vision_diagnostic = {
            "reason": "NOT_YET_CHECKED", "model": "none", "similarity": 0.0}
        self.shadow_live = {"prediction": "UNKNOWN", "reason": "NOT_CHECKED", "model_id": "none"}
        cam = states.get(CAMERA, {})
        if cam.get("state") in ("unknown", "unavailable", None):
            self.vision_diagnostic["reason"] = "CAMERA_UNAVAILABLE"
            return "UNKNOWN", 0.0
        sun = states.get("sun.sun", {})
        lighting = sun.get("state", "unknown")
        async with session.get(API + "/camera_proxy/" + CAMERA,
                               headers=HEADERS, timeout=23) as r:
            if r.status != 200:
                self.vision_diagnostic["reason"] = "CAMERA_HTTP_ERROR"
                return "UNKNOWN", 0.0
            image = await r.read()
            if len(image) > 6000000:
                self.vision_diagnostic["reason"] = "CAMERA_FRAME_TOO_LARGE"
                return "UNKNOWN", 0.0
        if self.dataset.due(lighting):
            if self.dataset.capture_routine(image, sun.get("state", "unknown")):
                print("HERMES_GATE_DATASET: sample_saved=true", flush=True)
        learned, margin, diagnostic = self.dataset.active_classify(image, lighting)
        if self.porch is not None:
            self.porch.observe(image, lighting)
            self.porch_frame_seen = True
        self.vision_diagnostic = diagnostic
        # Historical shadow entity remains a compatibility alias only.
        self.shadow_live = {"prediction": learned, "reason": diagnostic["reason"],
                            "model_id": diagnostic.get("model_id", "none")}
        return learned, margin

    @staticmethod
    def _presence(states):
        members=[r for k,r in states.items() if k.startswith("person.")]
        if not members or len(members)<2: return False
        group=states.get("group.family",{}).get("state")
        # Fail closed: unknown person or group makes empty-home suggestion invalid.
        return group=="not_home" and all(r.get("state") not in ("home","unknown","unavailable",None) for r in members)

    def _approaching(self, states, now):
        """Only three distinct, recent, accurate GPS fixes can imply approach.

        Keep short-lived per-person distances, not raw coordinates. A nearby
        location alone (or a repeat of an unchanged HA timestamp) is not motion.
        """
        self.gps_trend = "UNKNOWN"
        home = (states.get("zone.home", {}).get("attributes") or {})
        hl, hn = _number(home.get("latitude")), _number(home.get("longitude"))
        if hl is None or hn is None:
            self.gps_history.clear()
            return None

        for pid, person in states.items():
            if not pid.startswith("person."):
                continue
            if person.get("state") in ("home", "unknown", "unavailable", None):
                self.gps_history.pop(pid, None)
                continue

            attrs = person.get("attributes") or {}
            source = attrs.get("source")
            tracker = (states.get(source, {}) if isinstance(source, str)
                       and source.startswith("device_tracker.") else {})
            gpsattrs = tracker.get("attributes") or {}
            # Match coordinates, accuracy and timestamp to the same source.
            tracker_lat = _number(gpsattrs.get("latitude"))
            tracker_lon = _number(gpsattrs.get("longitude"))
            if tracker_lat is not None and tracker_lon is not None:
                lat, lon = tracker_lat, tracker_lon
                accuracy = _number(gpsattrs.get("gps_accuracy"))
                updated = tracker.get("last_updated")
            else:
                lat = _number(attrs.get("latitude"))
                lon = _number(attrs.get("longitude"))
                accuracy = _number(attrs.get("gps_accuracy"))
                updated = person.get("last_updated")

            # Missing/poor accuracy is not evidence of movement.
            if (lat is None or lon is None or accuracy is None
                    or not 0 <= accuracy <= 50):
                self.gps_history.pop(pid, None)
                continue
            try:
                fix_time = dt.datetime.fromisoformat(str(updated).replace("Z", "+00:00"))
                if fix_time.tzinfo is None:
                    raise ValueError("gps_timestamp_without_timezone")
                age = (dt.datetime.now(dt.timezone.utc) - fix_time).total_seconds()
                if not -60 <= age <= 300:
                    self.gps_history.pop(pid, None)
                    continue
            except (ValueError, TypeError):
                self.gps_history.pop(pid, None)
                continue

            distance = _distance_m(lat, lon, hl, hn)
            if distance > 5000:
                self.gps_history.pop(pid, None)
                continue
            history = self.gps_history.get(pid, [])
            if history and fix_time <= history[-1]["updated"]:
                # An unchanged source timestamp is NOT another GPS sample.
                if distance <= 800 and self.gps_trend == "UNKNOWN":
                    self.gps_trend = "NEAR_HOME"
                continue
            if history and (fix_time - history[-1]["updated"]).total_seconds() > 600:
                history = []
            history = (history + [{"updated": fix_time, "distance": distance,
                                  "accuracy": accuracy}])[-3:]
            self.gps_history[pid] = history
            if distance <= 800 and self.gps_trend == "UNKNOWN":
                self.gps_trend = "NEAR_HOME"
            if len(history) < 3:
                continue

            first, middle, latest = history
            elapsed = (latest["updated"] - first["updated"]).total_seconds()
            gaps = [(middle["updated"] - first["updated"]).total_seconds(),
                    (latest["updated"] - middle["updated"]).total_seconds()]
            decreases = [first["distance"] - middle["distance"],
                         middle["distance"] - latest["distance"]]
            # Three stable nearby fixes should never become 'approaching'.
            if (distance <= 800 and
                    max(s["distance"] for s in history) -
                    min(s["distance"] for s in history) <= 60):
                self.gps_trend = "STATIONARY"
                continue
            if not (120 <= distance <= 800 and 120 <= elapsed <= 900
                    and all(45 <= gap <= 600 for gap in gaps)
                    and all(step >= 60 for step in decreases)
                    and sum(decreases) >= 150):
                continue

            self.gps_trend = "APPROACHING"
            return {
                "name": str(attrs.get("friendly_name") or "Ahli keluarga")[:50],
                "from_m": round(first["distance"] / 10) * 10,
                "to_m": round(distance / 10) * 10,
                "minutes": round(elapsed / 60, 1),
                "accuracy_m": round(accuracy),
                "samples": 3,
            }
        return None

    async def check_once(self,session):
        now=time.monotonic()
        date=dt.datetime.now().strftime("%Y-%m-%d")
        if date!=self.day:
            self.day=date
            self.sent_today=0
        try:
            states=await self._states(session)
            self._observe_pulses(states, now)
            current, confidence=await self._visual(session,states)
        except Exception:
            self._record_visual("UNKNOWN")
            self.vision_diagnostic = {
                "reason": "SENSOR_READ_FAILED", "model": "none", "similarity": 0.0}
            self.shadow_live = {"prediction": "UNKNOWN", "reason": "SENSOR_READ_FAILED", "model_id": "none"}
            self.visual_history=[]
            self._save(reason="sensor_read_failed")
            with contextlib.suppress(Exception):
                await self.publish_dashboard(session)
            await self._publish_porch(session)
            return
        self._record_visual(current)
        if self.vision_diagnostic.get("provisional"):
            self.visual_history.clear()  # never use display-only estimates in advice
        else:
            self.visual_history.append((now,current))
        self.visual_history=self.visual_history[-4:]
        recent=self.visual_history[-3:]
        stable=(len(recent)==3 and recent[-1][0]-recent[0][0]>=210
                and current in ("CLOSED","OPEN") and all(s==current for _,s in recent))
        away=self._presence(states)
        arriving=self._approaching(states,now)
        self._save(stable=stable,confidence_margin=confidence,people_all_away=away,
                   gps_approaching=bool(arriving), gps_trend=self.gps_trend)
        with contextlib.suppress(Exception):
            await self.publish_dashboard(session, confidence)
        await self._publish_porch(session)
        if self.vision_diagnostic.get("provisional") or not self.enabled or not stable or self.sent_today>=4:
            return
        key=None
        message=""
        if current=="OPEN" and away:
            key="open_when_away"
            message=("🤖 Hermes Gate Advisor (POC)\nCCTV nampak gate TERBUKA dan semua "
                     "presence keluarga di HA menunjukkan away. Cadangan: semak dan tutup gate "
                     "jika laluan selamat.\nNota: GPS bukan bukti rumah benar-benar kosong. "
                     "Tiada arahan gate dihantar.")
        elif current=="CLOSED" and arriving:
            key="closed_on_approach"
            message=(f"🤖 Hermes Gate Advisor (POC)\n"
                     f"{arriving['name']} dikesan menghampiri rumah (3 bacaan GPS baharu).\n"
                     f"Jarak GPS anggaran: {arriving['from_m']}m → {arriving['to_m']}m "
                     f"dalam {arriving['minutes']} minit; ketepatan terkini "
                     f"±{arriving['accuracy_m']}m. Ini jarak garis lurus, bukan laluan jalan.\n"
                     "CCTV nampak gate TERTUTUP. Cadangan: pertimbangkan buka gate "
                     "apabila sesuai.\nTiada arahan gate dihantar.")
        if not key: return
        if now-self.last_alert.get(key, -1e12)<3600: return
        try:
            await self.owner_send(session,message)
        except Exception:
            return
        self.last_alert[key]=now
        self.sent_today+=1
        self._save(stable=stable,last_suggestion=key,notifications_today=self.sent_today)

    async def loop(self,session):
        if not self.enabled:
            self._save(reason="disabled_by_option")
            return
        await asyncio.sleep(10)
        next_advisor = 0.0
        while True:
            started = time.monotonic()
            if started >= next_advisor:
                await self.check_once(session)
                next_advisor = started + INTERVAL_SECONDS
            else:
                await self.fast_check(session)
            now = time.monotonic()
            interval = visual_poll_interval(self.latest, now < self.burst_until, resource_pressure())
            if not self.dataset.enabled:
                interval = INTERVAL_SECONDS
            # No overlapping inference; slow camera or resource pressure reduces rate.
            await asyncio.sleep(max(1.0, min(interval, next_advisor - now)))
