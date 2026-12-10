"""The startup gate in bootstrap/sitecustomize.py.

``decide`` is tested directly. The end-to-end tests start a fresh interpreter
with the bootstrap on PYTHONPATH, as the daemon's systemd drop-in does, and
build their own small installed copy of ``reachy-mini`` (package and metadata,
as pip lays them out on the robot), so they run with any interpreter, including
one where reachy-mini is installed in editable mode from a source folder.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
BOOTSTRAP_DIR = HERE.parent / "bootstrap"

os.environ["REACHY_LAYER_BOOTSTRAP_NO_RUN"] = "1"
_spec = importlib.util.spec_from_file_location("bootstrap_under_test", BOOTSTRAP_DIR / "sitecustomize.py")
assert _spec is not None and _spec.loader is not None
bootstrap = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bootstrap)
del os.environ["REACHY_LAYER_BOOTSTRAP_NO_RUN"]

INSTALLED = "1.16.0"  # version of the installed copy the start-up tests build

CATALOG = {
    "layers": [
        {"name": "a", "version": "1", "hook": "hook_a", "compatible_daemon_versions": ["1.15.1"]},
        {"name": "b", "version": "1", "hook": "hook_b", "compatible_daemon_versions": ["1.10.0"]},
    ]
}
SITE = "/venv/site-packages/reachy_mini/__init__.py"


class DecideTest(unittest.TestCase):
    def test_compatible_hook_is_allowed(self) -> None:
        allowed, refused = bootstrap.decide(["hook_a"], CATALOG, "1.15.1", SITE, SITE)
        self.assertEqual(allowed, ["hook_a"])
        self.assertEqual(refused, {})

    def test_hook_not_checked_for_this_daemon_is_refused(self) -> None:
        allowed, refused = bootstrap.decide(["hook_a", "hook_b"], CATALOG, "1.15.1", SITE, SITE)
        self.assertEqual(allowed, ["hook_a"])
        self.assertIn("not checked against daemon 1.15.1", refused["hook_b"])

    def test_hook_missing_from_the_catalog_is_refused(self) -> None:
        allowed, refused = bootstrap.decide(["stray"], CATALOG, "1.15.1", SITE, SITE)
        self.assertEqual(allowed, [])
        self.assertIn("not in the layer catalog", refused["stray"])

    def test_a_shadowing_package_copy_refuses_every_hook(self) -> None:
        overlay = "/home/pollen/overlay/reachy_mini/__init__.py"
        allowed, refused = bootstrap.decide(["hook_a"], CATALOG, "1.15.1", overlay, SITE)
        self.assertEqual(allowed, [])
        self.assertIn("not the installed", refused["hook_a"])

    def test_unreadable_facts_fail_closed(self) -> None:
        for catalog, version in ((None, "1.15.1"), (CATALOG, None)):
            allowed, refused = bootstrap.decide(["hook_a"], catalog, version, SITE, SITE)
            self.assertEqual(allowed, [])
            self.assertEqual(set(refused), {"hook_a"})


class StartupTest(unittest.TestCase):
    """A fresh interpreter, started the way the daemon's drop-in starts it."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        hooks = self.root / "hooks"
        hooks.mkdir()
        (hooks / "probe_hook.py").write_text(
            "import sys\ndef apply():\n    print('PROBE APPLIED', file=sys.stderr)\n"
        )
        self.hooks = hooks
        # An installed reachy-mini, laid out as pip does it in site-packages.
        site = self.root / "site-packages"
        (site / "reachy_mini").mkdir(parents=True)
        (site / "reachy_mini" / "__init__.py").write_text("")
        metadata = site / f"reachy_mini-{INSTALLED}.dist-info"
        metadata.mkdir()
        (metadata / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: reachy-mini\nVersion: {INSTALLED}\n"
        )
        self.site = site

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def start(self, compatible: list[str], extra_path: list[Path] | None = None) -> str:
        manifest = self.root / "layers.json"
        manifest.write_text(json.dumps({"layers": [{
            "name": "probe", "version": "1", "hook": "probe_hook",
            "compatible_daemon_versions": compatible,
        }]}))
        env = {k: v for k, v in os.environ.items() if not k.startswith("REACHY_")}
        env["PYTHONPATH"] = ":".join(
            [str(BOOTSTRAP_DIR), str(self.hooks), *map(str, extra_path or []), str(self.site)]
        )
        env["REACHY_LOCAL_LAYER_HOOKS"] = "probe_hook"
        env["REACHY_LAYER_MANIFEST"] = str(manifest)
        result = subprocess.run(
            [sys.executable, "-c", "pass"], env=env, capture_output=True, text=True, timeout=60
        )
        return result.stderr

    def test_hook_checked_for_the_installed_daemon_runs(self) -> None:
        log = self.start([INSTALLED])
        self.assertIn("PROBE APPLIED", log)
        self.assertIn("enabled hook: probe_hook 1", log)

    def test_hook_not_checked_for_the_installed_daemon_is_refused(self) -> None:
        log = self.start(["0.0.1"])
        self.assertNotIn("PROBE APPLIED", log)
        self.assertIn(f"REFUSED hook probe_hook: probe 1 is not checked against daemon {INSTALLED}", log)

    def test_package_copy_on_pythonpath_refuses_the_hook(self) -> None:
        overlay = self.root / "overlay"
        (overlay / "reachy_mini").mkdir(parents=True)
        (overlay / "reachy_mini" / "__init__.py").write_text("")
        log = self.start([INSTALLED], extra_path=[overlay])
        self.assertNotIn("PROBE APPLIED", log)
        self.assertIn("REFUSED hook probe_hook: reachy_mini is loaded from", log)


if __name__ == "__main__":
    unittest.main()
