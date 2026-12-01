import unittest
from unittest.mock import patch, MagicMock
from ha_porch_vision import PorchVision, classify_features, classify, REFERENCES

class PorchTests(unittest.TestCase):
    def test_seed_examples(self):
        for label,roi,anchor in REFERENCES:
            self.assertEqual(classify_features(roi,anchor)[0],label)

    def test_flat_frame_unknown(self):
        self.assertEqual(classify_features([10]*12,[100]*12)[0],"UNKNOWN")

    def test_wrong_pose_unknown(self):
        _,roi,anchor=REFERENCES[0]
        self.assertEqual(classify_features(roi,anchor[::-1])[0],"UNKNOWN")

    def test_night_unknown(self):
        self.assertEqual(classify(b"invalid","below_horizon")[0],"UNKNOWN")

    def test_two_distinct_frames_and_unknown_reset(self):
        dataset=MagicMock()
        dataset.model.return_value=({"qualified":True},[("EMPTY",[],[])])
        dataset.policy.return_value="PAUSED_THRESHOLD_MET"
        p=PorchVision(dataset)
        with patch("ha_porch_vision.features",return_value=(b"",[],[])),patch("ha_porch_vision.predict",return_value=("EMPTY",1.0)),patch("ha_porch_vision.time.monotonic",side_effect=[10,10,12,12,14,14]):
            p.observe(b"one","above_horizon")
            self.assertEqual(p.state,"UNKNOWN")
            p.observe(b"one","above_horizon")
            self.assertEqual(p.state,"UNKNOWN")
            p.observe(b"two","above_horizon")
            self.assertEqual(p.state,"EMPTY")
        p.reset()
        self.assertEqual(p.state,"UNKNOWN")
        self.assertFalse(p.payload()["attributes"]["controls_actuator"])
        self.assertTrue(p.payload()["attributes"]["display_only"])

if __name__=="__main__":
    unittest.main()
