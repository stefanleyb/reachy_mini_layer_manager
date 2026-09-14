from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
FIXTURE_MANIFEST = HERE / "fixtures" / "layers.json"
sys.path.insert(0, str(ROOT))

import layerctl as C  # noqa: E402
from layer_plan import Manifest  # noqa: E402


class ChangeTransactionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.state = self.root / "state.json"
        self.dropin = self.root / "zzzz-reachy-local-layers.conf"
        self.lock = self.root / "layer.lock"
        raw = json.loads(FIXTURE_MANIFEST.read_text())
        raw["bootstrap_path"] = str(self.root / "bootstrap")
        for layer in raw["layers"]:
            layer["path"] = str(self.root / layer["name"])
            layer["legacy_paths"] = []
            layer["sha256"] = {}
            target = Path(layer["path"])
            target.mkdir()
            for relative in layer["required_files"]:
                file = target / relative
                file.parent.mkdir(parents=True, exist_ok=True)
                file.touch()
        manifest_path = self.root / "layers.json"
        manifest_path.write_text(json.dumps(raw))
        self.manifest = Manifest.load(manifest_path)
        self.patches = [
            mock.patch.object(C, "STATE_PATH", self.state),
            mock.patch.object(C, "DROPIN_PATH", self.dropin),
            mock.patch.object(C, "LOCK_PATH", self.lock),
            mock.patch.object(C, "_daemon_version", return_value="1.10.0"),
            mock.patch.object(C, "_motor_mode", return_value="disabled"),
            mock.patch.object(C, "_effective_environment", return_value={"PYTHONPATH": "/vendor/base"}),
            mock.patch.object(C, "_restart"),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self) -> None:
        for patch in reversed(self.patches):
            patch.stop()
        self.temporary.cleanup()

    def test_enable_adopts_base_and_writes_single_authoritative_dropin(self) -> None:
        with mock.patch.object(C, "verify") as verify:
            C.change(self.manifest, "face-frame-sync", enable=True)
        state = json.loads(self.state.read_text())
        self.assertEqual(state["enabled"], ["face-frame-sync"])
        self.assertEqual(state["base_pythonpath"], ["/vendor/base"])
        body = self.dropin.read_text()
        self.assertEqual(body.count("Environment=PYTHONPATH="), 1)
        self.assertIn(str(self.root / "face-frame-sync"), body)
        verify.assert_called_once()

    def test_failed_live_verification_restores_previous_files(self) -> None:
        previous_state = '{"schema": 1, "enabled": [], "base_pythonpath": []}\n'
        previous_dropin = "previous drop-in\n"
        self.state.write_text(previous_state)
        self.dropin.write_text(previous_dropin)
        with mock.patch.object(C, "verify", side_effect=C.LayerError("bad live state")):
            with self.assertRaisesRegex(C.LayerError, "previous configuration was restored"):
                C.change(self.manifest, "face-frame-sync", enable=True)
        self.assertEqual(self.state.read_text(), previous_state)
        self.assertEqual(self.dropin.read_text(), previous_dropin)
        self.assertEqual(C._restart.call_count, 2)

    def test_enabled_motors_refuse_before_any_file_change(self) -> None:
        C._motor_mode.return_value = "enabled"
        with self.assertRaisesRegex(C.LayerError, "motors are 'enabled'"):
            C.change(self.manifest, "face-frame-sync", enable=True)
        self.assertFalse(self.state.exists())
        self.assertFalse(self.dropin.exists())
        C._restart.assert_not_called()

    def test_missing_layer_can_still_be_disabled(self) -> None:
        body = self.manifest.by_name("body-yaw-calibration")
        for relative in body.required_files:
            (Path(body.path) / relative).unlink()
        self.state.write_text(
            json.dumps(
                {
                    "schema": 1,
                    "enabled": ["body-yaw-calibration", "face-frame-sync"],
                    "base_pythonpath": [],
                }
            )
        )
        with mock.patch.object(C, "verify"):
            C.change(self.manifest, "body-yaw-calibration", enable=False)
        state = json.loads(self.state.read_text())
        self.assertEqual(state["enabled"], ["face-frame-sync"])

    def test_face_loss_return_can_be_enabled_without_changing_other_layers(self) -> None:
        self.state.write_text(
            json.dumps(
                {
                    "schema": 1,
                    "enabled": ["body-yaw-calibration", "face-frame-sync"],
                    "base_pythonpath": [],
                }
            )
        )
        with mock.patch.object(C, "verify"):
            C.change(self.manifest, "face-loss-return", enable=True)
        state = json.loads(self.state.read_text())
        self.assertEqual(
            state["enabled"],
            ["body-yaw-calibration", "face-loss-return", "face-frame-sync"],
        )


if __name__ == "__main__":
    unittest.main()
