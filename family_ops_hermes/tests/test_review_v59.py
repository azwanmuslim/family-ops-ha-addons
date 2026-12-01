import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from PIL import Image, ImageDraw
from ha_gate_dataset import GateDataset
from ha_porch_dataset import features, ROI, REVIEW_ROI

class ReviewFixTests(unittest.TestCase):
    def test_prune_missing_file_does_not_crash(self):
        with tempfile.TemporaryDirectory() as root:
            ds=GateDataset(enabled=True,root=root)
            missing=Path(root)/"gone.json"
            with patch.object(ds,"entries",return_value=[(missing,{"timestamp":0})]):
                ds.prune()

    def test_preview_is_larger_and_color_but_feature_vector_unchanged(self):
        im=Image.new("RGB",(640,360),"#aabbee")
        ImageDraw.Draw(im).rectangle((39,72,110,230),fill="#202020")
        out=io.BytesIO()
        im.save(out,format="JPEG")
        preview,v,a=features(out.getvalue())
        with Image.open(io.BytesIO(preview)) as p:
            self.assertEqual(p.mode,"RGB")
            self.assertGreater(p.height,150)
            self.assertGreater(p.width,400)
        self.assertEqual(ROI,(.43,.78,.93,1.0))
        self.assertEqual(len(v),32)
        self.assertEqual(len(a),12)
