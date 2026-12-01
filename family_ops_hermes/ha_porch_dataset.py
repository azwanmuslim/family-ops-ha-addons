"""Private, bounded, owner-labelled porch dataset. No gate control."""
import io
import json
import math
import os
import secrets
import sqlite3
import time
from pathlib import Path
from PIL import Image, ImageOps

ROOT=Path("/data/porch_vision")
LABELS=("OCCUPIED","EMPTY")
LIGHTS=("above_horizon","below_horizon")
ROI=(.43,.78,.93,1.0)
REVIEW_ROI=(.30,.47,.99,1.0)  # wider owner context; training ROI unchanged
ANCHOR=(.06,.20,.33,.64)
INTERVAL=1800
RETENTION=14*86400
PENDING_MAX=48
MAX_ROWS=240
MIN_SESSIONS=6
THRESHOLD=.90

def features(jpeg):
    if len(jpeg)>6000000 or not jpeg.startswith(b"\xff\xd8"):
        raise ValueError("invalid_jpeg")
    with Image.open(io.BytesIO(jpeg)) as raw:
        w,h=raw.size
        if not (640<=w<=5000 and 360<=h<=3000 and 1.72<w/h<1.84):
            raise ValueError("invalid_geometry")
        color=ImageOps.exif_transpose(raw).convert("RGB")
        im=color.convert("L")
        w,h=im.size
        def crop(box):
            x1,y1,x2,y2=box
            return im.crop((round(w*x1),round(h*y1),round(w*x2),round(h*y2)))
        porch=crop(ROI)
        anchor=list(crop(ANCHOR).resize((4,3),Image.Resampling.BOX).tobytes())
        tile=list(porch.resize((8,4),Image.Resampling.BOX).tobytes())
        if max(anchor)-min(anchor)<25:
            raise ValueError("weak_pose")
        norm=max(25,sum(anchor)/len(anchor))
        vector=[v/norm for v in tile]
        x1,y1,x2,y2=REVIEW_ROI
        preview=color.crop((round(w*x1),round(h*y1),round(w*x2),round(h*y2)))
        preview.thumbnail((800,500))
        out=io.BytesIO()
        preview.save(out,format="JPEG",quality=78)
        return out.getvalue(),vector,anchor

def corr(a,b):
    am,bm=sum(a)/len(a),sum(b)/len(b)
    x=[v-am for v in a];y=[v-bm for v in b]
    den=math.sqrt(sum(v*v for v in x)*sum(v*v for v in y))
    return sum(p*q for p,q in zip(x,y))/den if den else 0.

def predict(vector,anchor,train):
    scores={}
    for label,v,a in train:
        if corr(anchor,a)<.88:
            continue
        d=sum(abs(x-y) for x,y in zip(vector,v))/len(vector)
        scores[label]=min(scores.get(label,99),d)
    if len(scores)!=2:
        return "UNKNOWN",0.
    label=min(scores,key=scores.get)
    margin=abs(scores[LABELS[0]]-scores[LABELS[1]])
    if scores[label]>.40 or margin<.12:
        return "UNKNOWN",round(margin,3)
    return label,round(margin,3)

def evaluate(rows):
    # Consecutive same-label observations are one event, even across days.
    # No random frame split or self-labelled training.
    groups=[]
    for row in sorted(rows,key=lambda x:x[0]):
        ts,label,v,a=row
        if not groups or groups[-1][0]!=label:
            groups.append((label,[],ts))
        groups[-1][1].append((label,v,a))
    # Require at least five minutes between starts of same-class sessions.
    by={label:[] for label in LABELS}
    last={}
    for label,items,ts in groups:
        if ts-last.get(label,-1e20)>=300:
            by[label].append(items)
            last[label]=ts
    counts={k:len(v) for k,v in by.items()}
    report={"sessions":counts,"recall":{k:None for k in LABELS},"qualified":False}
    if min(counts.values())<MIN_SESSIONS:
        return report,[]
    # Hold out latest three distinct events of each class. UNKNOWN counts as incorrect.
    train=[g[len(g)//2] for label in LABELS for g in by[label][:-3]]
    recalls={}
    for label in LABELS:
        scores=[]
        for group in by[label][-3:]:
            scores.append(sum(predict(v,a,train)[0]==label for _,v,a in group)/len(group))
        recalls[label]=sum(scores)/len(scores)
    report["recall"]={k:round(v*100,1) for k,v in recalls.items()}
    report["qualified"]=all(v>=THRESHOLD for v in recalls.values())
    # Deploy the evaluated training subset, not holdout images.
    return report,train if report["qualified"] else []

class PorchDataset:
    def __init__(self,root=None,enabled=None):
        self.enabled=(os.environ.get("HA_PORCH_VISION","false").lower()=="true" if enabled is None else enabled)
        self.root=Path(root) if root is not None else ROOT
        self.db=self.root/"samples.sqlite"
        self.errors=0
        self.cache={}
        if self.enabled:
            self.root.mkdir(mode=0o700,parents=True,exist_ok=True)
            with self.connect() as c:
                c.execute("CREATE TABLE IF NOT EXISTS samples (id TEXT PRIMARY KEY, ts REAL, sun TEXT, label TEXT, source TEXT, jpeg BLOB, vector TEXT, anchor TEXT)")
            self.db.chmod(0o600)

    def connect(self):
        c=sqlite3.connect(self.db,timeout=3)
        c.row_factory=sqlite3.Row
        return c

    def prune(self,c):
        c.execute("DELETE FROM samples WHERE ts<?",(time.time()-RETENTION,))
        c.execute("DELETE FROM samples WHERE id IN (SELECT id FROM samples ORDER BY ts DESC LIMIT -1 OFFSET ?)",(MAX_ROWS,))

    def model(self,sun):
        if not self.enabled or sun not in LIGHTS:
            return {"qualified":False,"sessions":{},"recall":{}},[]
        with self.connect() as c:
            # Read bounded metadata, never image blobs.
            rows=c.execute("SELECT id,ts,label,vector,anchor FROM samples WHERE sun=? AND label IN ('OCCUPIED','EMPTY') AND ts>=? ORDER BY ts",(sun,time.time()-RETENTION)).fetchall()
        sig=tuple((r["id"],r["label"]) for r in rows)
        if sun not in self.cache or self.cache[sun][0]!=sig:
            report,train=evaluate([(r["ts"],r["label"],json.loads(r["vector"]),json.loads(r["anchor"])) for r in rows])
            self.cache[sun]=(sig,report,train)
        return self.cache[sun][1:]

    def policy(self,sun):
        if not self.enabled:return "DISABLED"
        if sun not in LIGHTS:return "LIGHT_UNKNOWN"
        report,_=self.model(sun)
        if report["qualified"]:return "PAUSED_THRESHOLD_MET"
        with self.connect() as c:
            pending=c.execute("SELECT count(*) FROM samples WHERE label IS NULL AND source='periodic' AND sun=? AND ts>=?",(sun,time.time()-RETENTION)).fetchone()[0]
        return "PAUSED_REVIEW_QUEUE" if pending>=PENDING_MAX//2 else "COLLECTING"

    def save(self,jpeg,label="UNKNOWN",source="manual_request",sun="unknown",return_id=False):
        if not self.enabled or label!="UNKNOWN":raise ValueError("disabled_or_invalid")
        crop,vector,anchor=features(jpeg)
        sid=secrets.token_hex(12)
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            self.prune(c)
            if source=="periodic":
                last=c.execute("SELECT max(ts) FROM samples WHERE source='periodic'").fetchone()[0]
                pending=c.execute("SELECT count(*) FROM samples WHERE label IS NULL AND source='periodic' AND sun=?",(sun,)).fetchone()[0]
                if (last and time.time()-last<INTERVAL) or pending>=PENDING_MAX//2:return False
            c.execute("INSERT INTO samples VALUES (?,?,?,?,?,?,?,?)",(sid,time.time(),sun,None,source,crop,json.dumps(vector),json.dumps(anchor)))
            self.prune(c)
        return sid if return_id else True

    def routine(self,jpeg,sun):
        if self.policy(sun)!="COLLECTING":return False
        with self.connect() as c:
            last=c.execute("SELECT max(ts) FROM samples WHERE source='periodic'").fetchone()[0]
        if last and time.time()-last<INTERVAL:return False
        return self.save(jpeg,source="periodic",sun=sun)

    def stats(self):
        with self.connect() as c:
            self.prune(c)
            rows=c.execute("SELECT label,count(*) AS n FROM samples GROUP BY label").fetchall()
        counts={r["label"]:r["n"] for r in rows}
        return {"unverified":counts.get(None,0),"occupied":counts.get("OCCUPIED",0),"empty":counts.get("EMPTY",0),"legacy_samples":0}

    def queue(self,label,offset=0,limit=120):
        where="label IS NULL" if label=="pending" else "label IS NOT NULL" if label is None else "label=?"
        args=() if label in ("pending",None) else (label,)
        with self.connect() as c:
            self.prune(c)
            total=c.execute("SELECT count(*) FROM samples WHERE "+where,args).fetchone()[0]
            rows=c.execute("SELECT id,ts AS timestamp,sun,label FROM samples WHERE "+where+" ORDER BY ts DESC LIMIT ? OFFSET ?",args+(limit,offset)).fetchall()
        return [dict(r) for r in rows],total

    def review_queue(self,limit=120):
        return self.queue("pending",limit=limit)[0]

    def labelled_queue(self,label=None,offset=0,limit=120):
        return self.queue(label,offset,limit)

    def review_photo(self,sid,reviewed=False):
        with self.connect() as c:
            row=c.execute("SELECT jpeg,label FROM samples WHERE id=? AND ts>=?",(sid,time.time()-RETENTION)).fetchone()
        if not row or bool(row["label"])!=bool(reviewed):raise ValueError("not_found")
        return row["jpeg"]

    def confirm_existing(self,sid,label,expected=None):
        if label not in (*LABELS,"UNKNOWN"):raise ValueError("label")
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            row=c.execute("SELECT label FROM samples WHERE id=? AND ts>=?",(sid,time.time()-RETENTION)).fetchone()
            if not row or row["label"]!=expected:raise ValueError("conflict")
            c.execute("UPDATE samples SET label=? WHERE id=?",(None if label=="UNKNOWN" else label,sid))
