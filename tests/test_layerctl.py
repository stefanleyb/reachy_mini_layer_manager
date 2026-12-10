from __future__ import annotations

import io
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
        self.manifest_path = manifest_path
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
        with mock.patch.object(C, "verify", side_effect=[C.LayerError("bad live state"), None]):
            with self.assertRaisesRegex(C.LayerError, "previous configuration was restored and verified"):
                C.change(self.manifest, "face-frame-sync", enable=True)
        self.assertEqual(self.state.read_text(), previous_state)
        self.assertEqual(self.dropin.read_text(), previous_dropin)
        self.assertEqual(C._restart.call_count, 2)

    def test_unconfirmed_stop_restores_files_and_never_restarts(self) -> None:
        previous_state = '{"schema": 1, "enabled": [], "base_pythonpath": []}\n'
        self.state.write_text(previous_state)
        self.dropin.write_text("previous drop-in\n")
        C._restart.side_effect = C.AmbiguousStop("motors are 'enabled', not disabled")
        with mock.patch.object(C, "verify") as verify, \
                mock.patch.object(C, "_run") as run:
            with self.assertRaisesRegex(C.LayerError, "daemon untouched"):
                C.change(self.manifest, "face-frame-sync", enable=True)
        self.assertEqual(self.state.read_text(), previous_state)
        self.assertEqual(self.dropin.read_text(), "previous drop-in\n")
        self.assertEqual(C._restart.call_count, 1)
        verify.assert_not_called()
        self.assertEqual([call.args[0][-1] for call in run.call_args_list], ["daemon-reload"])

    def test_rollback_with_an_unconfirmed_stop_says_the_daemon_was_not_restarted(self) -> None:
        C._restart.side_effect = [None, C.AmbiguousStop("daemon does not answer")]
        with mock.patch.object(C, "verify", side_effect=C.LayerError("hook refused")):
            with self.assertRaisesRegex(C.LayerError, "NOT restarted.*does not answer"):
                C.change(self.manifest, "face-frame-sync", enable=True)
        self.assertFalse(self.state.exists())
        self.assertFalse(self.dropin.exists())
        self.assertEqual(C._restart.call_count, 2)

    def test_rollback_that_does_not_verify_is_reported_as_such(self) -> None:
        with mock.patch.object(C, "verify", side_effect=C.LayerError("bad")):
            with self.assertRaisesRegex(C.LayerError, "restored configuration did not verify"):
                C.change(self.manifest, "face-frame-sync", enable=True)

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

    def test_unchanged_set_does_not_restart_but_verifies(self) -> None:
        with mock.patch.object(C, "verify") as verify:
            C.apply_set(self.manifest, ["face-loss-return"])
            C._motor_mode.return_value = "enabled"  # not even consulted
            C.apply_set(self.manifest, ["face-loss-return"])
        self.assertEqual(C._restart.call_count, 1)
        self.assertEqual(verify.call_count, 2)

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

    def test_a_layer_without_its_required_layers_is_refused_before_any_change(self) -> None:
        raw = json.loads(Path(self.manifest_path).read_text())
        for layer in raw["layers"]:
            if layer["name"] == "face-frame-sync":
                layer["requires"] = ["body-motor-igain", "face-loss-return"]
        Path(self.manifest_path).write_text(json.dumps(raw))
        manifest = Manifest.load(Path(self.manifest_path))
        with self.assertRaisesRegex(C.LayerError, "face-frame-sync requires face-loss-return"):
            C.apply_set(manifest, ["body-motor-igain", "face-frame-sync"])
        self.assertFalse(self.state.exists())
        C._restart.assert_not_called()
        with mock.patch.object(C, "verify"):
            C.apply_set(manifest, ["body-motor-igain", "face-loss-return", "face-frame-sync"])
        C._restart.assert_called_once()

    def test_disabling_a_required_layer_alone_is_refused(self) -> None:
        raw = json.loads(Path(self.manifest_path).read_text())
        for layer in raw["layers"]:
            if layer["name"] == "face-frame-sync":
                layer["requires"] = ["face-loss-return"]
        Path(self.manifest_path).write_text(json.dumps(raw))
        manifest = Manifest.load(Path(self.manifest_path))
        with mock.patch.object(C, "verify"):
            C.apply_set(manifest, ["face-loss-return", "face-frame-sync"])
            with self.assertRaisesRegex(C.LayerError, "requires face-loss-return"):
                C.change(manifest, "face-loss-return", enable=False)

    def test_unknown_layer_refuses_the_whole_set(self) -> None:
        with self.assertRaises(KeyError):
            C.apply_set(self.manifest, ["face-loss-return", "no-such-layer"])
        C._restart.assert_not_called()


class RestartWithoutMotionTest(unittest.TestCase):
    """The stock daemon folds the robot on a service stop: never risk that."""

    def setUp(self) -> None:
        self.patches = [
            mock.patch.object(C, "_service_active", return_value=True),
            mock.patch.object(C, "_motor_mode", return_value="disabled"),
            mock.patch.object(C, "urlopen"),
            mock.patch.object(C.time, "sleep"),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self) -> None:
        for patch in reversed(self.patches):
            patch.stop()

    def _states(self, *states):
        values = iter(states)

        def next_state():
            value = next(values)
            if isinstance(value, Exception):
                raise value
            return value

        return mock.patch.object(C, "_daemon_state", side_effect=next_state)

    def test_restart_happens_only_after_the_motion_free_stop(self) -> None:
        calls = []
        with mock.patch.object(C, "_stop_without_motion", side_effect=lambda: calls.append("stop")), \
                mock.patch.object(C, "_run", side_effect=lambda argv, **_: calls.append(argv[-1])), \
                mock.patch.object(C, "_invocation_id", return_value="old"), \
                mock.patch.object(C, "_wait_daemon", return_value="new") as wait:
            self.assertEqual(C._restart(), "new")
        self.assertEqual(calls, ["daemon-reload", "stop", C.UNIT])
        wait.assert_called_once_with("old")

    def test_unconfirmed_stop_never_reaches_systemctl_restart(self) -> None:
        calls = []
        with mock.patch.object(C, "_stop_without_motion", side_effect=C.AmbiguousStop("x")), \
                mock.patch.object(C, "_run", side_effect=lambda argv, **_: calls.append(argv)):
            with self.assertRaises(C.AmbiguousStop):
                C._restart()
        self.assertEqual(calls, [[C.SYSTEMCTL, "daemon-reload"]])

    def test_posts_the_stop_and_waits_for_stopped(self) -> None:
        with self._states("running", "running", "stopped"):
            C._stop_without_motion()
        request = C.urlopen.call_args.args[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertTrue(request.full_url.endswith("/api/daemon/stop?goto_sleep=false"))

    def test_inactive_service_needs_no_stop(self) -> None:
        C._service_active.return_value = False
        C._stop_without_motion()
        C.urlopen.assert_not_called()

    def test_already_stopped_or_error_daemon_needs_no_stop(self) -> None:
        for state in ("stopped", "error"):
            with self._states(state):
                C._stop_without_motion()
        C.urlopen.assert_not_called()

    def test_silent_daemon_on_a_running_service_is_ambiguous(self) -> None:
        with self._states(OSError("refused")):
            with self.assertRaisesRegex(C.AmbiguousStop, "does not answer"):
                C._stop_without_motion()
        C.urlopen.assert_not_called()

    def test_motors_not_disabled_are_ambiguous(self) -> None:
        C._motor_mode.return_value = "enabled"
        with self._states("running"):
            with self.assertRaisesRegex(C.AmbiguousStop, "not disabled"):
                C._stop_without_motion()
        C.urlopen.assert_not_called()

    def test_unreadable_motor_mode_is_ambiguous(self) -> None:
        C._motor_mode.side_effect = C.LayerError("field missing")
        with self._states("running"):
            with self.assertRaisesRegex(C.AmbiguousStop, "cannot be read"):
                C._stop_without_motion()
        C.urlopen.assert_not_called()

    def test_refused_stop_is_ambiguous(self) -> None:
        C.urlopen.side_effect = OSError("500")
        with self._states("running"):
            with self.assertRaisesRegex(C.AmbiguousStop, "refused"):
                C._stop_without_motion()

    def test_stop_never_confirmed_is_ambiguous(self) -> None:
        with self._states(*(["running"] + ["stopping"] * 40)):
            with self.assertRaisesRegex(C.AmbiguousStop, "did not report stopped"):
                C._stop_without_motion()


class RestartCommandTest(unittest.TestCase):
    def test_restart_refuses_with_motors_on_and_reports_an_unconfirmed_stop(self) -> None:
        manifest = Manifest.load(FIXTURE_MANIFEST)
        with mock.patch.object(C, "_motor_mode", return_value="enabled"), \
                mock.patch.object(C, "_restart") as restart:
            with self.assertRaisesRegex(C.LayerError, "motors are 'enabled'"):
                C.restart_and_verify(manifest)
        restart.assert_not_called()
        with mock.patch.object(C, "_motor_mode", return_value="disabled"), \
                mock.patch.object(C, "_restart", side_effect=C.AmbiguousStop("no answer")), \
                mock.patch.object(C, "verify") as verify:
            with self.assertRaisesRegex(C.LayerError, "not restarted: no answer"):
                C.restart_and_verify(manifest)
        verify.assert_not_called()


class WaitDaemonTest(unittest.TestCase):
    def setUp(self) -> None:
        self.sleep = mock.patch.object(C.time, "sleep")
        self.sleep.start()

    def tearDown(self) -> None:
        self.sleep.stop()

    def test_old_instance_answering_does_not_count(self) -> None:
        with mock.patch.object(C, "_invocation_id", side_effect=["old", "old", "new"]), \
                mock.patch.object(C, "_service_active", return_value=True), \
                mock.patch.object(C, "_daemon_state", return_value="running") as state:
            self.assertEqual(C._wait_daemon("old"), "new")
        self.assertEqual(state.call_count, 1)

    def test_error_state_is_not_success(self) -> None:
        with mock.patch.object(C, "_invocation_id", return_value="new"), \
                mock.patch.object(C, "_service_active", return_value=True), \
                mock.patch.object(C, "_daemon_state", return_value="error"):
            with self.assertRaisesRegex(C.LayerError, "'error'"):
                C._wait_daemon("old")


class LiveHookTest(unittest.TestCase):
    def setUp(self) -> None:
        self.manifest = Manifest.load(FIXTURE_MANIFEST)
        self.sleep = mock.patch.object(C.time, "sleep")
        self.sleep.start()

    def tearDown(self) -> None:
        self.sleep.stop()

    def _journal(self, *lines):
        return mock.patch.object(C, "_journal_lines", return_value=list(lines))

    def test_expected_hooks_with_catalog_versions_pass(self) -> None:
        with self._journal("noise", "[reachy-layers] enabled hook: face_frame_sync 2026-12-01.1"):
            C._verify_live_hooks(self.manifest, ["face_frame_sync"], "id")

    def test_missing_hook_fails(self) -> None:
        with self._journal("[reachy-layers] enabled hook: face_frame_sync 2026-12-01.1"):
            with self.assertRaisesRegex(C.LayerError, "expected"):
                C._verify_live_hooks(self.manifest, ["face_frame_sync", "face_loss_return"], "id")

    def test_wrong_version_fails(self) -> None:
        with self._journal("[reachy-layers] enabled hook: face_frame_sync 2020-01-01.1"):
            with self.assertRaises(C.LayerError):
                C._verify_live_hooks(self.manifest, ["face_frame_sync"], "id")

    def test_refused_or_failed_hook_fails_at_once(self) -> None:
        for line in ("[reachy-layers] REFUSED hook x: no", "[reachy-layers] failed hook x: boom"):
            with self._journal(line):
                with self.assertRaisesRegex(C.LayerError, "running daemon reports"):
                    C._verify_live_hooks(self.manifest, [], "id")

    def test_extra_hook_fails(self) -> None:
        with self._journal("[reachy-layers] enabled hook: face_frame_sync 2026-12-01.1"):
            with self.assertRaises(C.LayerError):
                C._verify_live_hooks(self.manifest, [], "id")

    def test_verify_requires_a_running_daemon(self) -> None:
        with mock.patch.object(C, "_run"), \
                mock.patch.object(C, "_invocation_id", return_value="id"), \
                mock.patch.object(C, "_daemon_state", return_value="error"):
            with self.assertRaisesRegex(C.LayerError, "not 'running'"):
                C.verify(self.manifest, {"enabled": []}, managed=False)


class TurnStatusTest(unittest.TestCase):
    def _status(self, body):
        response = mock.MagicMock()
        response.__enter__.return_value = io.BytesIO(json.dumps(body).encode())
        return mock.patch.object(C, "urlopen", return_value=response)

    def test_matching_version_passes(self) -> None:
        layer = mock.Mock(version="2026-12-05.1")
        layer.name = "body-catch-up"
        with self._status({"version": "2026-12-05.1"}):
            C._verify_live_status(layer, C.BODY_CATCH_UP_STATUS_URL)

    def test_other_version_or_no_answer_fails(self) -> None:
        layer = mock.Mock(version="2026-12-05.1")
        layer.name = "body-catch-up"
        with self._status({"version": "old"}):
            with self.assertRaisesRegex(C.LayerError, "reports version"):
                C._verify_live_status(layer, C.BODY_CATCH_UP_STATUS_URL)
        with mock.patch.object(C, "urlopen", side_effect=OSError("404")):
            with self.assertRaisesRegex(C.LayerError, "does not answer"):
                C._verify_live_status(layer, C.BODY_CATCH_UP_STATUS_URL)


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
