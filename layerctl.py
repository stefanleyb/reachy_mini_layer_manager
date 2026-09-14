#!/usr/bin/env python3
"""Small on-robot manager for independently switchable local daemon layers."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
from typing import Any
from urllib.request import urlopen

from layer_plan import Manifest, adopt, detect_enabled, render_dropin, resolve


UNIT = os.environ.get("REACHY_LAYER_UNIT", "reachy-mini-daemon.service")
SYSTEMCTL = os.environ.get("SYSTEMCTL", "systemctl")
DAEMON_PYTHON = os.environ.get(
    "REACHY_DAEMON_PYTHON", "/venvs/mini_daemon/bin/python"
)
MANIFEST_PATH = Path(
    os.environ.get(
        "REACHY_LAYER_MANIFEST", "/etc/reachy-mini-layer-manager/layers.json"
    )
)
STATE_PATH = Path(
    os.environ.get(
        "REACHY_LAYER_STATE", "/etc/reachy-mini-layer-manager/state.json"
    )
)
DROPIN_PATH = Path(
    os.environ.get(
        "REACHY_LAYER_DROPIN",
        f"/etc/systemd/system/{UNIT}.d/zzzz-reachy-local-layers.conf",
    )
)
LOCK_PATH = Path(
    os.environ.get("REACHY_LAYER_LOCK", "/run/lock/reachy-mini-layers.lock")
)
DAEMON_URL = os.environ.get(
    "REACHY_DAEMON_STATUS_URL", "http://127.0.0.1:8000/api/daemon/status"
)


class LayerError(RuntimeError):
    pass


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _run(argv: list[str], *, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(
        argv, capture_output=True, text=True, env=env, timeout=120
    )
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise LayerError(f"{shlex.join(argv)} failed: {detail}")
    return result.stdout.strip()


def _effective_environment() -> dict[str, str]:
    raw = _run([SYSTEMCTL, "show", UNIT, "-p", "Environment", "--value"])
    result: dict[str, str] = {}
    for item in shlex.split(raw):
        if "=" in item:
            key, value = item.split("=", 1)
            result[key] = value
    return result


def _daemon_status() -> dict[str, Any]:
    with urlopen(DAEMON_URL, timeout=4) as response:  # noqa: S310 - fixed local URL
        value = json.load(response)
    if not isinstance(value, dict):
        raise LayerError("daemon status was not a JSON object")
    return value


def _find_values(value: Any, key: str) -> list[Any]:
    found: list[Any] = []
    if isinstance(value, dict):
        for current_key, current_value in value.items():
            if current_key == key:
                found.append(current_value)
            found.extend(_find_values(current_value, key))
    elif isinstance(value, list):
        for item in value:
            found.extend(_find_values(item, key))
    return found


def _motor_mode() -> str:
    values = _find_values(_daemon_status(), "motor_control_mode")
    unique = {str(value) for value in values}
    if len(unique) != 1:
        raise LayerError(
            "cannot establish one motor_control_mode from daemon status: "
            f"{sorted(unique) if unique else 'field missing'}"
        )
    return unique.pop()


def _daemon_version() -> str:
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env.pop("REACHY_LOCAL_LAYER_HOOKS", None)
    try:
        return _run(
            [
                DAEMON_PYTHON,
                "-c",
                "import importlib.metadata as m; print(m.version('reachy-mini'))",
            ],
            env=env,
        )
    except LayerError:
        return "unknown"


def _load_state(manifest: Manifest, effective_pythonpath: str) -> tuple[dict[str, object], bool]:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text()), True
    return adopt(manifest, effective_pythonpath), False


def _active_path(layer: Any, effective_pythonpath: str) -> str:
    active = set(part for part in effective_pythonpath.split(":") if part)
    for path in layer.all_paths:
        if path in active:
            return path
    return layer.path


def _is_installed(layer: Any) -> bool:
    return all((Path(layer.path) / relative).is_file() for relative in layer.required_files)


def _integrity_errors(layer: Any) -> list[str]:
    errors: list[str] = []
    for relative in layer.required_files:
        path = Path(layer.path) / relative
        if not path.is_file():
            errors.append(f"missing {path}")
    for relative, expected in layer.sha256.items():
        path = Path(layer.path) / relative
        if not path.is_file():
            if relative not in layer.required_files:
                errors.append(f"missing {path}")
            continue
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual != expected:
            errors.append(f"changed {path} ({actual}, expected {expected})")
    return errors


def _is_compatible(layer: Any, daemon_version: str) -> bool:
    return not layer.compatible_daemon_versions or daemon_version in layer.compatible_daemon_versions


def _wait_daemon() -> None:
    last_error = ""
    for _ in range(45):
        try:
            _daemon_status()
            return
        except Exception as exc:  # daemon is expected to be temporarily absent
            last_error = str(exc)
            time.sleep(2)
    raise LayerError(f"daemon did not return after restart: {last_error}")


def _restart() -> None:
    _run([SYSTEMCTL, "daemon-reload"])
    _run([SYSTEMCTL, "restart", UNIT])
    _wait_daemon()


def _verify_layer(layer: Any, effective_pythonpath: str, manifest: Manifest) -> None:
    verifier_type = str(layer.verifier.get("type", ""))
    env = dict(os.environ)
    env["PYTHONPATH"] = effective_pythonpath
    env["REACHY_LOCAL_LAYER_HOOKS"] = _effective_environment().get(
        "REACHY_LOCAL_LAYER_HOOKS", ""
    )
    active_path = _active_path(layer, effective_pythonpath)

    if verifier_type == "import_path":
        module = str(layer.verifier["module"])
        source = _run(
            [
                DAEMON_PYTHON,
                "-c",
                f"import {module} as m; print(m.__file__)",
            ],
            env=env,
        )
        if not Path(source).resolve().is_relative_to(Path(active_path).resolve()):
            raise LayerError(
                f"{layer.name}: {module} resolved from {source}, not {active_path}"
            )
        return

    if verifier_type == "movement_diagnostics":
        face = manifest.by_name("face-frame-sync")
        expected_face = (
            _active_path(face, effective_pythonpath)
            if face.name in detect_enabled(manifest, effective_pythonpath)
            else ""
        )
        _run(
            [
                DAEMON_PYTHON,
                str(Path(active_path) / "verify_overlay.py"),
                "127.0.0.1",
                "8000",
                expected_face,
            ],
            env=env,
        )
        return

    if verifier_type == "body_yaw_calibration":
        _run(
            [DAEMON_PYTHON, str(Path(active_path) / "verify.py")], env=env
        )
        return

    if verifier_type == "face_loss_return":
        _run(
            [DAEMON_PYTHON, str(Path(active_path) / "verify.py")], env=env
        )
        return

    if verifier_type == "body_motor_igain":
        _run(
            [DAEMON_PYTHON, str(Path(active_path) / "verify.py")], env=env
        )
        return

    raise LayerError(f"{layer.name}: unknown verifier type {verifier_type!r}")


def verify(manifest: Manifest, state: dict[str, object], managed: bool) -> None:
    _run([SYSTEMCTL, "is-active", "--quiet", UNIT])
    _daemon_status()
    effective = _effective_environment()
    actual_pythonpath = effective.get("PYTHONPATH", "")
    active_names = set(str(value) for value in state.get("enabled", []))
    daemon_version = _daemon_version()

    if managed:
        expected_paths, expected_hooks = resolve(manifest, state)
        if actual_pythonpath != ":".join(expected_paths):
            raise LayerError(
                "effective PYTHONPATH differs from the manager state:\n"
                f"  expected: {':'.join(expected_paths)}\n"
                f"  actual:   {actual_pythonpath}"
            )
        actual_hooks = effective.get("REACHY_LOCAL_LAYER_HOOKS", "")
        if actual_hooks != ",".join(expected_hooks):
            raise LayerError(
                "effective hook list differs from the manager state:\n"
                f"  expected: {','.join(expected_hooks)}\n"
                f"  actual:   {actual_hooks}"
            )

    for name in active_names:
        layer = manifest.by_name(name)
        if not _is_compatible(layer, daemon_version):
            raise LayerError(
                f"{name}: not verified for installed daemon {daemon_version}"
            )
        integrity = _integrity_errors(layer)
        if integrity:
            raise LayerError(f"{name}: " + "; ".join(integrity))
        if not any(
            Path(path).exists() for path in layer.all_paths
        ):
            raise LayerError(f"{name}: active path is missing")
        _verify_layer(layer, actual_pythonpath, manifest)


def show_list(manifest: Manifest) -> None:
    effective = _effective_environment().get("PYTHONPATH", "")
    state, managed = _load_state(manifest, effective)
    enabled = set(str(value) for value in state.get("enabled", []))
    daemon_version = _daemon_version()
    try:
        service = _run([SYSTEMCTL, "is-active", UNIT]) or "active"
    except LayerError:
        service = "not active"
    try:
        motors = _motor_mode()
    except Exception as exc:
        motors = f"unknown ({exc})"

    print(f"daemon package : {daemon_version}")
    print(f"daemon service : {service}")
    print(f"motors         : {motors}")
    print(f"manager control: {'active' if managed else 'not adopted (read-only detection)'}")
    print(f"effective path : {effective or '<empty>'}")
    print()
    print(f"{'LAYER':24} {'VERSION':14} {'KIND':22} {'FILES':11} {'ACTIVE':8} COMPATIBLE")
    for layer in sorted(manifest.layers, key=lambda item: item.order):
        integrity = _integrity_errors(layer)
        installed = "verified" if not integrity else (
            "missing" if any(item.startswith("missing ") for item in integrity) else "CHANGED"
        )
        active = "yes" if layer.name in enabled else "no"
        compatible = "yes" if _is_compatible(layer, daemon_version) else "NO"
        print(
            f"{layer.name:24} {layer.version:14} {layer.kind:22} "
            f"{installed:11} {active:8} {compatible}"
        )


def change(manifest: Manifest, name: str, enable: bool) -> None:
    layer = manifest.by_name(name)
    integrity = _integrity_errors(layer)
    if enable and integrity:
        raise LayerError(f"{name} cannot be enabled: " + "; ".join(integrity))
    version = _daemon_version()
    if enable and not _is_compatible(layer, version):
        raise LayerError(
            f"{name} has not been checked against daemon {version}; "
            "rebuild and review it for that daemon before enabling it"
        )
    mode = _motor_mode()
    if mode != "disabled":
        raise LayerError(
            f"refusing to restart the daemon while motors are {mode!r}; fold safely and disable them first"
        )

    effective_before = _effective_environment().get("PYTHONPATH", "")
    state, _ = _load_state(manifest, effective_before)
    names = [str(value) for value in state.get("enabled", [])]
    if enable and name not in names:
        names.append(name)
    if not enable:
        names = [value for value in names if value != name]
    state["enabled"] = [
        item.name
        for item in sorted(manifest.layers, key=lambda value: value.order)
        if item.name in names
    ]
    paths, hooks = resolve(manifest, state)

    old_state = STATE_PATH.read_bytes() if STATE_PATH.exists() else None
    old_dropin = DROPIN_PATH.read_bytes() if DROPIN_PATH.exists() else None
    try:
        _atomic_write(STATE_PATH, json.dumps(state, indent=2, sort_keys=True) + "\n")
        _atomic_write(DROPIN_PATH, render_dropin(paths, hooks))
        _restart()
        verify(manifest, state, managed=True)
    except Exception as exc:
        if old_state is None:
            STATE_PATH.unlink(missing_ok=True)
        else:
            _atomic_write(STATE_PATH, old_state.decode())
        if old_dropin is None:
            DROPIN_PATH.unlink(missing_ok=True)
        else:
            _atomic_write(DROPIN_PATH, old_dropin.decode())
        try:
            _restart()
        except Exception as rollback_exc:
            raise LayerError(
                f"change failed ({exc}); rollback files restored but daemon recovery also failed: {rollback_exc}"
            ) from exc
        raise LayerError(f"change failed and previous configuration was restored: {exc}") from exc

    verb = "enabled" if enable else "disabled"
    print(f"{name}: {verb} and verified")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="reachy-layers")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="show daemon and layer inventory without changing it")
    sub.add_parser("verify", help="verify the active configuration")
    for command in ("enable", "disable"):
        child = sub.add_parser(command)
        child.add_argument("layer")
    args = parser.parse_args(argv)

    try:
        manifest = Manifest.load(MANIFEST_PATH)
        if args.command == "list":
            show_list(manifest)
        elif args.command == "verify":
            effective = _effective_environment().get("PYTHONPATH", "")
            state, managed = _load_state(manifest, effective)
            verify(manifest, state, managed)
            print("active daemon layers: verified")
        else:
            LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
            with LOCK_PATH.open("w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                change(
                    manifest,
                    args.layer,
                    enable=args.command == "enable",
                )
        return 0
    except (LayerError, KeyError, ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
