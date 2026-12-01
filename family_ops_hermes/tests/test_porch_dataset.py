import io
import tempfile
import unittest
from unittest.mock import patch
from PIL import Image, ImageDraw
from ha_porch_dataset import PorchDataset, evaluate, features

def frame():
    im=Image.new("RGB",(640,360),"#aaaaaa")
    d=ImageDraw.Draw(im)
    d.rectangle((39,72,110,230),fill="#202020")
    out=io.BytesIO()
    im.save(out,format="JPEG")
    return out.getvalue()

class DatasetTests(unittest.TestCase):
    def test_capture_interval_and_review_correction(self):
        with tempfile.TemporaryDirectory() as root:
            ds=PorchDataset(root,enabled=True)
            with patch("ha_porch_dataset.time.time",return_value=2000000):
                self.assertTrue(ds.routine(frame(),"above_horizon"))
                self.assertFalse(ds.routine(frame(),"above_horizon"))
                rows=ds.review_queue()
                self.assertEqual(len(rows),1)
                sid=rows[0]["id"]
                self.assertTrue(ds.review_photo(sid))
                ds.confirm_existing(sid,"OCCUPIED")
                ds.confirm_existing(sid,"EMPTY",expected="OCCUPIED")
                with self.assertRaises(ValueError):
                    ds.confirm_existing(sid,"OCCUPIED",expected="OCCUPIED")
                self.assertEqual(ds.stats()["empty"],1)
                self.assertEqual(ds.policy("above_horizon"),"COLLECTING")
                self.assertTrue(ds.save(frame(),sun="below_horizon",return_id=True))
    def test_holdout_and_threshold(self):
        a=[20,40,80,110]*3
        occupied=[.2]*32
        empty=[1.5]*32
        rows=[(i*600, "OCCUPIED" if i%2==0 else "EMPTY",occupied if i%2==0 else empty,a) for i in range(12)]
        report,train=evaluate(rows)
        self.assertTrue(report["qualified"])
        self.assertEqual(report["recall"],{"OCCUPIED":100.,"EMPTY":100.})
        self.assertEqual(len(train),6)
        self.assertFalse(evaluate(rows[:-1])[0]["qualified"])
        self.assertFalse(evaluate([(i,"EMPTY",empty,a) for i in range(50)])[0]["qualified"])
        self.assertFalse(evaluate([(t,l,occupied,a) for t,l,v,a in rows])[0]["qualified"])
    def test_day_night_pause_separate_and_resume(self):
        import json
        with tempfile.TemporaryDirectory() as root:
            ds=PorchDataset(root,enabled=True)
            a=json.dumps([20,40,80,110]*3)
            with patch("ha_porch_dataset.time.time",return_value=2000000):
                with ds.connect() as c:
                    for i in range(12):
                        label="OCCUPIED" if i%2==0 else "EMPTY"
                        c.execute("INSERT INTO samples VALUES(?,?,?,?,?,?,?,?)",(str(i),1990000+i*600,"above_horizon",label,"manual_request",b"",json.dumps([.2 if i%2==0 else 1.5]*32),a))
                self.assertEqual(ds.policy("above_horizon"),"PAUSED_THRESHOLD_MET")
                self.assertEqual(ds.policy("below_horizon"),"COLLECTING")
                ds.confirm_existing("11","UNKNOWN",expected="EMPTY")
                self.assertEqual(ds.policy("above_horizon"),"COLLECTING")
