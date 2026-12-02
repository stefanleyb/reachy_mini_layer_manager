from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
FIXTURE_MANIFEST = HERE / "fixtures" / "layers.json"
sys.path.insert(0, str(ROOT))

from layer_plan import Manifest, adopt, detect_enabled, render_dropin, resolve  # noqa: E402


class LayerPlanTest(unittest.TestCase):
    def setUp(self) -> None:
        self.manifest = Manifest.load(FIXTURE_MANIFEST)

    def test_adoption_recognises_legacy_diagnostic_and_preserves_unknown_base(self) -> None:
        effective = (
            "/opt/movement-diagnostic-instrument:"
            "/home/pollen/frame_pose_sync_08d9e40ca:/vendor/other-overlay"
        )
        state = adopt(self.manifest, effective)
        self.assertEqual(
            state["enabled"], ["movement-diagnostics", "face-frame-sync"]
        )
        self.assertEqual(state["base_pythonpath"], ["/vendor/other-overlay"])

    def test_resolve_uses_canonical_paths_and_one_hook_loader(self) -> None:
        state = {
            "enabled": [
                "movement-diagnostics",
                "body-yaw-calibration",
                "face-frame-sync",
            ],
            "base_pythonpath": ["/vendor/base"],
        }
        paths, hooks = resolve(self.manifest, state)
        self.assertEqual(
            paths,
            [
                "/opt/reachy-mini-layers/bootstrap",
                "/opt/reachy-mini-layers/movement-diagnostics",
                "/opt/reachy-mini-layers/body-yaw-calibration",
                "/opt/reachy-mini-layers/face-frame-sync",
                "/vendor/base",
            ],
        )
        self.assertEqual(
            hooks, ["expose_targets", "body_yaw_calibration", "face_frame_sync"]
        )

    def test_disabling_diagnostics_does_not_change_permanent_layers(self) -> None:
        state = {
            "enabled": [
                "movement-diagnostics",
                "body-yaw-calibration",
                "face-frame-sync",
            ],
            "base_pythonpath": [],
        }
        state["enabled"].remove("movement-diagnostics")
        paths, hooks = resolve(self.manifest, state)
        self.assertNotIn("/opt/reachy-mini-layers/movement-diagnostics", paths)
        self.assertNotIn("expose_targets", hooks)
        self.assertIn("/opt/reachy-mini-layers/body-yaw-calibration", paths)
        self.assertIn("/opt/reachy-mini-layers/face-frame-sync", paths)
        self.assertIn("face_frame_sync", hooks)

    def test_face_loss_return_is_an_independent_ordered_hook(self) -> None:
        state = {
            "enabled": [
                "body-yaw-calibration",
                "face-loss-return",
                "face-frame-sync",
            ],
            "base_pythonpath": [],
        }
        paths, hooks = resolve(self.manifest, state)
        self.assertEqual(
            hooks, ["body_yaw_calibration", "face_loss_return", "face_frame_sync"]
        )
        self.assertLess(
            paths.index("/opt/reachy-mini-layers/body-yaw-calibration"),
            paths.index("/opt/reachy-mini-layers/face-loss-return"),
        )
        self.assertLess(
            paths.index("/opt/reachy-mini-layers/face-loss-return"),
            paths.index("/opt/reachy-mini-layers/face-frame-sync"),
        )

    def test_resolving_the_adopted_overlay_drops_the_package_copy(self) -> None:
        # The migration: an adopted state with the old 1.10 package overlay on
        # PYTHONPATH resolves to the hook path only, never the old copy.
        state = adopt(self.manifest, "/home/pollen/frame_pose_sync_08d9e40ca")
        self.assertEqual(state["enabled"], ["face-frame-sync"])
        paths, hooks = resolve(self.manifest, state)
        self.assertNotIn("/home/pollen/frame_pose_sync_08d9e40ca", paths)
        self.assertIn("/opt/reachy-mini-layers/face-frame-sync", paths)
        self.assertEqual(hooks, ["face_frame_sync"])

    def test_detect_enabled_understands_canonical_and_legacy_paths(self) -> None:
        canonical = "/opt/reachy-mini-layers/movement-diagnostics"
        legacy = "/opt/movement-diagnostic-instrument"
        self.assertEqual(
            detect_enabled(self.manifest, canonical), ["movement-diagnostics"]
        )
        self.assertEqual(
            detect_enabled(self.manifest, legacy), ["movement-diagnostics"]
        )

    def test_dropin_has_one_resolved_pythonpath_and_hook_assignment(self) -> None:
        body = render_dropin(
            ["/opt/reachy-mini-layers/bootstrap", "/vendor/base"],
            ["expose_targets"],
        )
        self.assertEqual(body.count("Environment=PYTHONPATH="), 1)
        self.assertEqual(body.count("Environment=REACHY_LOCAL_LAYER_HOOKS="), 1)
        self.assertIn(
            "Environment=PYTHONPATH=/opt/reachy-mini-layers/bootstrap:/vendor/base",
            body,
        )

    def test_invalid_path_is_refused_instead_of_shell_quoted(self) -> None:
        with self.assertRaises(ValueError):
            render_dropin(["/safe", "/not safe"], [])

    def test_manifest_rejects_duplicate_hook_names(self) -> None:
        data = json.loads(FIXTURE_MANIFEST.read_text())
        data["layers"][1]["hook"] = data["layers"][0]["hook"]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "layers.json"
            path.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "hook module names"):
                Manifest.load(path)


if __name__ == "__main__":
    unittest.main()
