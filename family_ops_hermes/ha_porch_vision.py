"""Daylight-only provisional parking occupancy POC. No actuator, image storage or cloud calls."""
import datetime as dt
import hashlib
import io
import math
import time
from PIL import Image, ImageOps
from ha_porch_dataset import PorchDataset, features, predict

ENTITY = "sensor.hermes_porch_visual"
ROI = (.53, .80, .78, .98)  # x1,y1,x2,y2; lower parking surface, not street/gate
ANCHOR = (.06, .20, .33, .64)
# Coarse 4x3 luminance means only, derived from the three owner-provided images.
# No source photos, personal identifiers or image files in repository.
REFERENCES = (
    ("OCCUPIED", (22,35,13,8,12,41,7,5,19,31,7,3), (51,15,78,116,164,22,148,196,109,37,68,137)),
    ("EMPTY", (181,174,163,149,166,160,147,142,158,151,135,134), (58,19,106,137,147,24,136,200,91,36,64,128)),
    ("EMPTY", (167,167,153,132,157,153,137,126,142,138,129,117), (66,13,113,146,165,19,144,191,97,33,63,128)),
)

def _mean(v):
    return sum(v)/len(v)

def _corr(a,b):
    x=[v-_mean(a) for v in a]; y=[v-_mean(b) for v in b]
    den=math.sqrt(sum(v*v for v in x)*sum(v*v for v in y))
    return sum(p*q for p,q in zip(x,y))/den if den>1 else 0.0

def classify_features(roi,anchor):
    light=_mean(anchor)
    if not 55 <= light <= 180 or max(anchor)-min(anchor)<55:
        return "UNKNOWN","EXPOSURE_OR_POSE",0.0
    pose=max(_corr(anchor,a) for _,_,a in REFERENCES)
    if pose<.88:
        return "UNKNOWN","POSE_UNCERTAIN",0.0
    norm=[v/light for v in roi]
    scores={}
    for label,ref,a in REFERENCES:
        score=_mean([abs(x-y/_mean(a)) for x,y in zip(norm,ref)])
        scores[label]=min(scores.get(label,99),score)
    best=min(scores,key=scores.get)
    margin=abs(scores["OCCUPIED"]-scores["EMPTY"])
    if scores[best]>.35 or margin<.45:
        return "UNKNOWN","LOW_SIMILARITY",round(margin,3)
    return best,"DAYLIGHT_PROVISIONAL",round(margin,3)

def classify(image,lighting):
    if lighting!="above_horizon":
        return "UNKNOWN","NIGHT_NOT_TRAINED",0.0
    if not image.startswith(b"\xff\xd8") or len(image)>6000000:
        return "UNKNOWN","INVALID_FRAME",0.0
    with Image.open(io.BytesIO(image)) as raw:
        w,h=raw.size
        if not (640<=w<=5000 and 360<=h<=3000 and 1.72<w/h<1.84):
            return "UNKNOWN","INVALID_GEOMETRY",0.0
        im=ImageOps.exif_transpose(raw).convert("L")
        w,h=im.size
        def tiles(box):
            x1,y1,x2,y2=box
            return list(im.crop((round(w*x1),round(h*y1),round(w*x2),round(h*y2))).resize((4,3),Image.Resampling.BOX).tobytes())
        return classify_features(tiles(ROI),tiles(ANCHOR))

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
