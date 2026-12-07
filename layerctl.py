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
from urllib.request import Request, urlopen

from layer_plan import Manifest, adopt, render_dropin, resolve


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
# Stock daemon endpoint: stop without the sleep motion. Without it, every stop
# runs reset_to_sleep (lift to the awake pose, then the sleep motion) even
# when the robot is already folded with motors off.
DAEMON_STOP_URL = os.environ.get(
    "REACHY_DAEMON_STOP_URL", "http://127.0.0.1:8000/api/daemon/stop?goto_sleep=false"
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


def _stop_without_motion() -> bool:
    """Stop the daemon logic without its sleep motion; True if it stopped.

    Only used while motors are disabled. The manager refuses any change unless
    they are, which means the robot is already folded and limp, so the sleep
    motion has nothing to do. With motors in any other state, or if the daemon
    does not answer, the caller falls back to a plain restart, whose stock stop
    folds the robot safely.
    """
    try:
        if _motor_mode() != "disabled":
            return False
        with urlopen(Request(DAEMON_STOP_URL, data=b"", method="POST"), timeout=5):  # noqa: S310
            pass
        for _ in range(40):
            states = {str(v) for v in _find_values(_daemon_status(), "state")}
            if "stopped" in states:
                return True
            time.sleep(0.5)
    except Exception as exc:  # noqa: BLE001 - fall back to the plain restart
        print(f"note: daemon not stopped without motion ({exc}); plain restart",
              file=sys.stderr)
    return False


def _restart() -> None:
    _run([SYSTEMCTL, "daemon-reload"])
    _stop_without_motion()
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

    if verifier_type == "movement_diagnostics":
        # No package overlay is expected any more: reachy_mini must be the
        # installed package, which verify() checks for every configuration.
        _run(
            [
                DAEMON_PYTHON,
                str(Path(active_path) / "verify_overlay.py"),
                "127.0.0.1",
                "8000",
            ],
            env=env,
        )
        return

    if verifier_type == "face_frame_sync":
        _run(
            [DAEMON_PYTHON, str(Path(active_path) / "verify.py")], env=env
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

    if verifier_type == "turn_towards_person":
        _run(
            [DAEMON_PYTHON, str(Path(active_path) / "verify.py")], env=env
        )
        return

    if verifier_type == "camera_model":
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


# Prints the file reachy_mini would be imported from and the installed one.
_PACKAGE_LOCATION_PROBE = (
    "import importlib.metadata as m, importlib.util as u, os; "
    "d = m.distribution('reachy-mini'); "
    "print(os.path.realpath(u.find_spec('reachy_mini').origin)); "
    "print(os.path.realpath(str(d.locate_file('reachy_mini/__init__.py'))))"
)


def _check_installed_package_in_use(effective_pythonpath: str) -> None:
    """Refuse a PYTHONPATH that shadows the installed reachy_mini package.

    A package copy on PYTHONPATH makes the daemon run code other than the
    version it reports, which every compatibility check here relies on.
    """
    env = dict(os.environ)
    env["PYTHONPATH"] = effective_pythonpath
    env["REACHY_LAYER_BOOTSTRAP_NO_RUN"] = "1"
    output = _run([DAEMON_PYTHON, "-c", _PACKAGE_LOCATION_PROBE], env=env)
    lines = output.splitlines()
    if len(lines) < 2:
        raise LayerError(f"cannot locate the reachy_mini package: {output!r}")
    loaded, installed = lines[-2], lines[-1]
    if loaded != installed:
        raise LayerError(
            f"reachy_mini is loaded from {loaded}, not the installed package "
            f"{installed}; a package copy on PYTHONPATH shadows the daemon"
        )


def verify(manifest: Manifest, state: dict[str, object], managed: bool) -> None:
    _run([SYSTEMCTL, "is-active", "--quiet", UNIT])
    _daemon_status()
    effective = _effective_environment()
    actual_pythonpath = effective.get("PYTHONPATH", "")
    active_names = set(str(value) for value in state.get("enabled", []))
    daemon_version = _daemon_version()
    _check_installed_package_in_use(actual_pythonpath)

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


def apply_set(manifest: Manifest, wanted: list[str]) -> None:
    """Make exactly ``wanted`` the enabled layer set: one restart, one verify.

    Every layer of the new set is checked before anything changes; then the
    state and drop-in are written, the daemon restarted once, and the whole
    configuration verified. Any failure restores the previous files and
    restarts once more. A set equal to the current one changes nothing.
    """
    names = list(dict.fromkeys(wanted))
    for name in names:
        manifest.by_name(name)  # unknown names raise before anything else
    version = _daemon_version()
    for name in names:
        layer = manifest.by_name(name)
        integrity = _integrity_errors(layer)
        if integrity:
            raise LayerError(f"{name} cannot be enabled: " + "; ".join(integrity))
        if not _is_compatible(layer, version):
            raise LayerError(
                f"{name} has not been checked against daemon {version}; "
                "rebuild and review it for that daemon before enabling it"
            )

    effective_before = _effective_environment().get("PYTHONPATH", "")
    state, _ = _load_state(manifest, effective_before)
    before = [str(value) for value in state.get("enabled", [])]
    state = dict(state)
    state["enabled"] = [
        item.name
        for item in sorted(manifest.layers, key=lambda value: value.order)
        if item.name in names
    ]
    paths, hooks = resolve(manifest, state)
    dropin = render_dropin(paths, hooks)
    if (
        state["enabled"] == before
        and STATE_PATH.exists()
        and DROPIN_PATH.exists()
        and DROPIN_PATH.read_text() == dropin
    ):
        print(f"no change: enabled layers already {state['enabled'] or 'none'}")
        return

    mode = _motor_mode()
    if mode != "disabled":
        raise LayerError(
            f"refusing to restart the daemon while motors are {mode!r}; fold safely and disable them first"
        )

    old_state = STATE_PATH.read_bytes() if STATE_PATH.exists() else None
    old_dropin = DROPIN_PATH.read_bytes() if DROPIN_PATH.exists() else None
    try:
        _atomic_write(STATE_PATH, json.dumps(state, indent=2, sort_keys=True) + "\n")
        _atomic_write(DROPIN_PATH, dropin)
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

    added = [n for n in state["enabled"] if n not in before]
    removed = [n for n in before if n not in state["enabled"]]
    for name in added:
        print(f"{name}: enabled and verified")
    for name in removed:
        print(f"{name}: disabled and verified")
    print(f"enabled layers: {', '.join(state['enabled']) or 'none'} (one daemon restart)")


def change(manifest: Manifest, names: str | list[str], enable: bool) -> None:
    """Enable or disable one or several layers in a single transaction."""
    requested = [names] if isinstance(names, str) else list(names)
    for name in requested:
        manifest.by_name(name)
    effective_before = _effective_environment().get("PYTHONPATH", "")
    state, _ = _load_state(manifest, effective_before)
    current = [str(value) for value in state.get("enabled", [])]
    if enable:
        wanted = current + [n for n in requested if n not in current]
    else:
        wanted = [n for n in current if n not in requested]
    apply_set(manifest, wanted)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="reachy-layers")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="show daemon and layer inventory without changing it")
    sub.add_parser("verify", help="verify the active configuration")
    for command in ("enable", "disable"):
        child = sub.add_parser(command, help=f"{command} one or more layers (one restart)")
        child.add_argument("layers", nargs="+")
    exact = sub.add_parser(
        "set", help="make exactly these layers enabled (none = all off), one restart"
    )
    exact.add_argument("layers", nargs="*")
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
                if args.command == "set":
                    apply_set(manifest, args.layers)
                else:
                    change(manifest, args.layers, enable=args.command == "enable")
        return 0
    except (LayerError, KeyError, ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
