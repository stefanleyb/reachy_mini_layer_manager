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
            mock.patch.object(C, "_daemon_version", return_value="1.15.1"),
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

    def test_layer_not_checked_for_the_installed_daemon_is_refused(self) -> None:
        C._daemon_version.return_value = "1.10.0"
        with self.assertRaisesRegex(C.LayerError, "not been checked against daemon 1.10.0"):
            C.change(self.manifest, "face-frame-sync", enable=True)
        self.assertFalse(self.state.exists())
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
                    "enabled": ["body-motor-igain", "face-frame-sync"],
                    "base_pythonpath": [],
                }
            )
        )
        with mock.patch.object(C, "verify"):
            C.change(self.manifest, "face-loss-return", enable=True)
        state = json.loads(self.state.read_text())
        self.assertEqual(
            state["enabled"],
            ["body-motor-igain", "face-loss-return", "face-frame-sync"],
        )


    def test_set_applies_several_layers_with_one_restart(self) -> None:
        with mock.patch.object(C, "verify") as verify:
            C.apply_set(self.manifest, ["face-frame-sync", "body-motor-igain", "face-loss-return"])
        state = json.loads(self.state.read_text())
        self.assertEqual(
            state["enabled"], ["body-motor-igain", "face-loss-return", "face-frame-sync"]
        )
        self.assertEqual(C._restart.call_count, 1)
        verify.assert_called_once()
        self.assertIn(
            "REACHY_LOCAL_LAYER_HOOKS=body_motor_igain,face_loss_return,face_frame_sync",
            self.dropin.read_text(),
        )

    def test_enable_accepts_several_layers_in_one_transaction(self) -> None:
        with mock.patch.object(C, "verify"):
            C.change(self.manifest, ["body-motor-igain", "face-loss-return"], enable=True)
        self.assertEqual(C._restart.call_count, 1)
        state = json.loads(self.state.read_text())
        self.assertEqual(state["enabled"], ["body-motor-igain", "face-loss-return"])

    def test_disable_accepts_several_layers_in_one_transaction(self) -> None:
        with mock.patch.object(C, "verify"):
            C.apply_set(self.manifest, ["body-motor-igain", "face-loss-return", "face-frame-sync"])
            C.change(self.manifest, ["body-motor-igain", "face-frame-sync"], enable=False)
        self.assertEqual(C._restart.call_count, 2)
        self.assertEqual(json.loads(self.state.read_text())["enabled"], ["face-loss-return"])

    def test_unchanged_set_does_not_restart(self) -> None:
        with mock.patch.object(C, "verify"):
            C.apply_set(self.manifest, ["face-loss-return"])
            C._motor_mode.return_value = "enabled"  # not even consulted
            C.apply_set(self.manifest, ["face-loss-return"])
        self.assertEqual(C._restart.call_count, 1)

    def test_empty_set_disables_everything(self) -> None:
        with mock.patch.object(C, "verify"):
            C.apply_set(self.manifest, ["face-loss-return", "face-frame-sync"])
            C.apply_set(self.manifest, [])
        self.assertEqual(json.loads(self.state.read_text())["enabled"], [])
        self.assertIn("REACHY_LOCAL_LAYER_HOOKS=\n", self.dropin.read_text())

    def test_one_incompatible_layer_refuses_the_whole_set_before_any_change(self) -> None:
        C._daemon_version.return_value = "1.10.0"
        with self.assertRaisesRegex(C.LayerError, "face-frame-sync has not been checked"):
            C.apply_set(self.manifest, ["face-loss-return", "face-frame-sync"])
        self.assertFalse(self.state.exists())
        C._restart.assert_not_called()

    def test_unknown_layer_refuses_the_whole_set(self) -> None:
        with self.assertRaises(KeyError):
            C.apply_set(self.manifest, ["face-loss-return", "no-such-layer"])
        C._restart.assert_not_called()


class RestartWithoutMotionTest(unittest.TestCase):
    """The stock daemon folds the robot on every stop; skip that when limp."""

    def test_restart_stops_the_daemon_without_motion_first(self) -> None:
        calls = []
        with mock.patch.object(C, "_stop_without_motion", side_effect=lambda: calls.append("stop")), \
                mock.patch.object(C, "_run", side_effect=lambda argv, **_: calls.append(argv[-1])), \
                mock.patch.object(C, "_wait_daemon"):
            C._restart()
        self.assertEqual(calls, ["daemon-reload", "stop", C.UNIT])

    def test_posts_the_stop_and_waits_for_stopped(self) -> None:
        statuses = iter([{"state": "running"}, {"state": "stopped"}])
        with mock.patch.object(C, "_motor_mode", return_value="disabled"), \
                mock.patch.object(C, "urlopen") as post, \
                mock.patch.object(C, "_daemon_status", side_effect=lambda: next(statuses)), \
                mock.patch.object(C.time, "sleep"):
            self.assertTrue(C._stop_without_motion())
        request = post.call_args.args[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertTrue(request.full_url.endswith("/api/daemon/stop?goto_sleep=false"))

    def test_motors_not_disabled_keep_the_stock_folding_stop(self) -> None:
        with mock.patch.object(C, "_motor_mode", return_value="enabled"), \
                mock.patch.object(C, "urlopen") as post:
            self.assertFalse(C._stop_without_motion())
        post.assert_not_called()

    def test_unreachable_daemon_falls_back_to_plain_restart(self) -> None:
        with mock.patch.object(C, "_motor_mode", return_value="disabled"), \
                mock.patch.object(C, "urlopen", side_effect=OSError("refused")):
            self.assertFalse(C._stop_without_motion())


class InstalledPackageCheckTest(unittest.TestCase):
    """verify() refuses a PYTHONPATH whose reachy_mini is not the installed one."""

    def test_installed_package_passes(self) -> None:
        out = "/venv/site/reachy_mini/__init__.py\n/venv/site/reachy_mini/__init__.py"
        with mock.patch.object(C, "_run", return_value=out) as run:
            C._check_installed_package_in_use("/opt/reachy-mini-layers/bootstrap")
        env = run.call_args.kwargs["env"]
        self.assertEqual(env["PYTHONPATH"], "/opt/reachy-mini-layers/bootstrap")
        self.assertEqual(env["REACHY_LAYER_BOOTSTRAP_NO_RUN"], "1")

    def test_shadowing_copy_is_refused(self) -> None:
        out = "/home/pollen/overlay/reachy_mini/__init__.py\n/venv/site/reachy_mini/__init__.py"
        with mock.patch.object(C, "_run", return_value=out):
            with self.assertRaisesRegex(C.LayerError, "shadows the daemon"):
                C._check_installed_package_in_use("/home/pollen/overlay")

    def test_unreadable_location_is_refused(self) -> None:
        with mock.patch.object(C, "_run", return_value=""):
            with self.assertRaisesRegex(C.LayerError, "cannot locate"):
                C._check_installed_package_in_use("")

if __name__ == "__main__":
    unittest.main()
