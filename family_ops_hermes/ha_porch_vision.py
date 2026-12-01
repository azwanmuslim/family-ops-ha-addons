"""Daylight-only provisional parking occupancy POC. No actuator, image storage or cloud calls."""
import datetime as dt
import hashlib
import io
import math
import time
from PIL import Image, ImageOps
from ha_porch_dataset import PorchDataset, features, predict

ENTITY = "sensor.hermes_porch_visual"
class PorchVision:
    def __init__(self, dataset=None):
        self.dataset=dataset if dataset is not None else PorchDataset()
        self.policy="NOT_CHECKED"
        self.learning={}
        self.lighting="unknown"
        self.unknown_since=None
        self.recheck_at=0.0
        self.previous=None
        self.previous_at=0
        self.previous_hash=None
        self.count=0
        self.state="UNKNOWN"
        self.reason="NOT_CHECKED"
        self.margin=0.0
        self.checked=None
    def reset(self,reason="NO_FRAME"):
        self.previous=None
        self.previous_at=0
        self.previous_hash=None
        self.count=0
        self.state="UNKNOWN"
        self.reason=reason
        self.margin=0.0
        self.checked=dt.datetime.now(dt.timezone.utc).isoformat()
    def observe(self,image,lighting):
        try:
            self.lighting=lighting
            now=time.monotonic()
            if now>=self.recheck_at or not self.learning:
                self.learning={sun:self.dataset.model(sun)[0] for sun in ("above_horizon","below_horizon")}
                self.recheck_at=now+30
            report,train=self.dataset.model(lighting)
            self.policy=self.dataset.policy(lighting)
            if train:
                _,vector,anchor=features(image)
                label,margin=predict(vector,anchor,train)
                reason="VALIDATED_LOCAL_MODEL" if label!="UNKNOWN" else "LOW_SIMILARITY_OR_POSE"
            else:
                label,reason,margin="UNKNOWN","COLLECTING_OWNER_LABELS",0.0
            if label=="UNKNOWN" and report.get("qualified"):
                if self.unknown_since is None:self.unknown_since=now
                if now-self.unknown_since>=300:
                    self.policy="COLLECTING_LOW_CONFIDENCE"
                    self.dataset.save(image,source="periodic",sun=lighting)
            else:
                self.unknown_since=None
            if self.policy=="COLLECTING":
                self.dataset.routine(image,lighting)
            if label=="UNKNOWN":
                self.reset(reason)
                return
            now=time.monotonic()
            digest=hashlib.sha256(image).digest()
            if self.previous!=label or now-self.previous_at>45:
                self.count=1
                self.previous_at=now
            elif digest!=self.previous_hash and now-self.previous_at>=1:
                self.count+=1
                self.previous_at=now
            self.previous=label
            self.previous_hash=digest
            self.state=label if self.count>=2 else "UNKNOWN"
            self.reason=reason if self.count>=2 else "WAITING_SECOND_FRAME"
            self.margin=margin
            self.checked=dt.datetime.now(dt.timezone.utc).isoformat()
        except Exception:
            self.reset("FRAME_PROCESSING_FAILED")
    def payload(self):
        return {"state":self.state,"attributes":{"friendly_name":"Car Porch Vision (observation only)","icon":"mdi:car","model":"owner_labelled_porch_v2","reason":self.reason,"margin":self.margin,"last_check_utc":self.checked,"display_only":True,"controls_actuator":False,"is_physical_sensor":False,"capture_policy":self.policy,"lighting":self.lighting,"day_validation":self.learning.get("above_horizon",{}),"night_validation":self.learning.get("below_horizon",{}),"night_supported":self.learning.get("below_horizon",{}).get("qualified",False)}}
