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


# Daemon states whose service shutdown cannot run the sleep motion: the stock
# stop returns at once when already stopped, and passes goto_sleep=False when
# the daemon is in error.
_NO_MOTION_STATES = frozenset({"stopped", "error"})


class AmbiguousStop(LayerError):
    """The daemon could not be confirmed stopped without motion; nothing restarted."""


def _service_active() -> bool:
    result = subprocess.run(
        [SYSTEMCTL, "is-active", "--quiet", UNIT], capture_output=True, timeout=30
    )
    return result.returncode == 0


def _invocation_id() -> str:
    """Identity of the current service instance (changes on every start)."""
    return _run([SYSTEMCTL, "show", UNIT, "-p", "InvocationID", "--value"])


def _daemon_state() -> str:
    state = _daemon_status().get("state")
    if not isinstance(state, str) or not state:
        raise LayerError(f"daemon status has no state: {state!r}")
    return state


def _wait_daemon(previous_invocation: str) -> str:
    """Wait for a new service instance whose daemon reports ``running``.

    Returns the new instance's invocation id. An answer from the old instance,
    or from a daemon in any other state (error included), never counts.
    """
    last = ""
    for _ in range(45):
        try:
            invocation = _invocation_id()
            if not invocation or invocation == previous_invocation:
                last = "service has not started a new instance"
            elif not _service_active():
                last = "service is not active"
            else:
                state = _daemon_state()
                if state == "running":
                    return invocation
                last = f"daemon state is {state!r}"
        except Exception as exc:  # daemon is expected to be temporarily absent
            last = str(exc)
        time.sleep(2)
    raise LayerError(f"daemon did not return to 'running' after restart: {last}")


def _stop_without_motion() -> None:
    """Leave the daemon where its service shutdown cannot move the robot.

    The stock 1.15.1 service stop runs ``reset_to_sleep`` (lift, then fold)
    unless the daemon is already stopped or in error. So a service restart is
    only allowed when one of these holds:

    * the service is not running at all;
    * the daemon already reports a no-motion state (stopped or error);
    * motors are confirmed disabled, the motion-free stop is accepted and
      the daemon then reports a no-motion state.

    Anything else (daemon not answering while the service runs, motor mode
    unknown or not disabled, stop refused or not confirmed) raises
    ``AmbiguousStop``: the caller must not restart the service.
    """
    if not _service_active():
        return
    try:
        state = _daemon_state()
    except Exception as exc:  # noqa: BLE001
        raise AmbiguousStop(
            f"the service is running but the daemon does not answer ({exc})"
        ) from exc
    if state in _NO_MOTION_STATES:
        return
    try:
        mode = _motor_mode()
    except Exception as exc:  # noqa: BLE001
        raise AmbiguousStop(f"motor mode cannot be read ({exc})") from exc
    if mode != "disabled":
        raise AmbiguousStop(f"motors are {mode!r}, not disabled")
    try:
        with urlopen(Request(DAEMON_STOP_URL, data=b"", method="POST"), timeout=5):  # noqa: S310
            pass
    except Exception as exc:  # noqa: BLE001
        raise AmbiguousStop(f"the motion-free stop was refused ({exc})") from exc
    last = state
    for _ in range(40):
        try:
            last = _daemon_state()
        except Exception as exc:  # noqa: BLE001
            last = f"unreadable ({exc})"
        else:
            if last in _NO_MOTION_STATES:
                return
        time.sleep(0.5)
    raise AmbiguousStop(f"the daemon did not report stopped (last state: {last})")


def _restart() -> str:
    """Restart the service without motion; return the new invocation id.

    Raises ``AmbiguousStop`` before touching the service if the motion-free
    stop cannot be confirmed.
    """
    _run([SYSTEMCTL, "daemon-reload"])
    _stop_without_motion()
    previous = _invocation_id()
    _run([SYSTEMCTL, "restart", UNIT])
    return _wait_daemon(previous)


FACE_TRACKING_TUNING_STATUS_URL = os.environ.get(
    "REACHY_FACE_TRACKING_TUNING_STATUS_URL",
    "http://127.0.0.1:8000/api/layers/face-tracking-tuning/status",
)
BODY_CATCH_UP_STATUS_URL = os.environ.get(
    "REACHY_BODY_CATCH_UP_STATUS_URL",
    "http://127.0.0.1:8000/api/layers/body-catch-up/status",
)
HEAD_ENVELOPE_STATUS_URL = os.environ.get(
    "REACHY_HEAD_ENVELOPE_STATUS_URL",
    "http://127.0.0.1:8000/api/layers/head-envelope/status",
)


def _verify_live_status(layer: Any, url: str) -> None:
    """The live daemon must serve the layer's status at the catalog version."""
    try:
        with urlopen(url, timeout=4) as response:  # noqa: S310 - fixed local URL
            status = json.load(response)
    except Exception as exc:  # noqa: BLE001
        raise LayerError(f"{layer.name}: live status route does not answer ({exc})") from exc
    versions = {str(value) for value in _find_values(status, "version")}
    if versions != {str(layer.version)}:
        raise LayerError(
            f"{layer.name}: live daemon reports version {sorted(versions) or 'none'}, "
            f"catalog has {layer.version}"
        )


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

    if verifier_type == "face_tracking_tuning":
        _run(
            [DAEMON_PYTHON, str(Path(active_path) / "verify.py")], env=env
        )
        _verify_live_status(layer, FACE_TRACKING_TUNING_STATUS_URL)
        return

    if verifier_type == "body_catch_up":
        _run(
            [DAEMON_PYTHON, str(Path(active_path) / "verify.py")], env=env
        )
        _verify_live_status(layer, BODY_CATCH_UP_STATUS_URL)
        return

    if verifier_type == "camera_model":
        _run(
            [DAEMON_PYTHON, str(Path(active_path) / "verify.py")], env=env
        )
        return

    if verifier_type == "head_envelope":
        _run(
            [DAEMON_PYTHON, str(Path(active_path) / "verify.py")], env=env
        )
        _verify_live_status(layer, HEAD_ENVELOPE_STATUS_URL)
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


_HOOK_LINE = "[reachy-layers] "


def _journal_lines(invocation: str) -> list[str]:
    output = _run(
        ["journalctl", f"_SYSTEMD_INVOCATION_ID={invocation}", "-o", "cat", "--no-pager"]
    )
    return output.splitlines()


def _verify_live_hooks(manifest: Manifest, expected_hooks: list[str], invocation: str) -> None:
    """Check from the running daemon's own journal which hooks it applied.

    The bootstrap prints one line per hook as the daemon process starts.
    Exactly the expected hooks must be reported enabled, each with the
    catalog version, and none refused or failed. The journal can lag a
    little behind the process, so missing lines are retried briefly.
    """
    versions = {layer.hook: layer.version for layer in manifest.layers if layer.hook}
    expected = {hook: versions.get(hook, "?") for hook in expected_hooks}
    problem = ""
    for _ in range(10):
        enabled: dict[str, str] = {}
        problems: list[str] = []
        for line in _journal_lines(invocation):
            index = line.find(_HOOK_LINE)
            if index < 0:
                continue
            message = line[index + len(_HOOK_LINE):]
            if message.startswith("enabled hook: "):
                parts = message[len("enabled hook: "):].split()
                if parts:
                    enabled[parts[0]] = parts[1] if len(parts) > 1 else "?"
            elif message.startswith(("REFUSED hook", "failed hook")):
                problems.append(message)
        if problems:
            raise LayerError("the running daemon reports: " + "; ".join(problems))
        if enabled == expected:
            return
        problem = (
            f"the running daemon applied {enabled or 'no hooks'}, "
            f"expected {expected or 'no hooks'}"
        )
        if set(enabled) - set(expected):
            break  # an extra hook will not disappear by waiting
        time.sleep(1)
    raise LayerError(problem)


def verify(manifest: Manifest, state: dict[str, object], managed: bool) -> None:
    _run([SYSTEMCTL, "is-active", "--quiet", UNIT])
    invocation = _invocation_id()
    if not invocation:
        raise LayerError("the daemon service has no running instance")
    state_now = _daemon_state()
    if state_now != "running":
        raise LayerError(f"daemon state is {state_now!r}, not 'running'")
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

    live_hooks = [
        hook
        for hook in effective.get("REACHY_LOCAL_LAYER_HOOKS", "").split(",")
        if hook
    ]
    _verify_live_hooks(manifest, live_hooks, invocation)
    if invocation != _invocation_id():
        raise LayerError("the daemon restarted during verification")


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


def _restore_files(old_state: bytes | None, old_dropin: bytes | None) -> None:
    if old_state is None:
        STATE_PATH.unlink(missing_ok=True)
    else:
        _atomic_write(STATE_PATH, old_state.decode())
    if old_dropin is None:
        DROPIN_PATH.unlink(missing_ok=True)
    else:
        _atomic_write(DROPIN_PATH, old_dropin.decode())


def _recover(manifest: Manifest, cause: Exception) -> LayerError:
    """Bring the daemon back on the restored files; say exactly how far it got."""
    try:
        _restart()
    except AmbiguousStop as stop_exc:
        return LayerError(
            f"change failed ({cause}); previous files restored, but the daemon was NOT "
            f"restarted because it could not be stopped without motion ({stop_exc}). "
            "It may still run the failed configuration: fold the robot, disable the "
            "motors and run 'reachy-layers verify'"
        )
    except Exception as restart_exc:  # noqa: BLE001
        return LayerError(
            f"change failed ({cause}); previous files restored but the daemon did not "
            f"come back: {restart_exc}"
        )
    try:
        effective = _effective_environment().get("PYTHONPATH", "")
        restored, managed = _load_state(manifest, effective)
        verify(manifest, restored, managed)
    except Exception as verify_exc:  # noqa: BLE001
        return LayerError(
            f"change failed ({cause}); previous files restored and the daemon restarted, "
            f"but the restored configuration did not verify: {verify_exc}"
        )
    return LayerError(
        f"change failed and the previous configuration was restored and verified: {cause}"
    )


def apply_set(manifest: Manifest, wanted: list[str]) -> None:
    """Make exactly ``wanted`` the enabled layer set: one restart, one verify.

    Every layer of the new set is checked before anything changes; then the
    state and drop-in are written, the daemon restarted once, and the whole
    configuration verified against the running daemon. Any failure restores
    the previous files. The daemon is restarted again only if it had already
    been restarted, and never unless it can be stopped without motion. A set
    equal to the current one changes nothing and is verified as it runs.
    """
    names = list(dict.fromkeys(wanted))
    for name in names:
        manifest.by_name(name)  # unknown names raise before anything else
    missing = manifest.missing_requirements(names)
    if missing:
        raise LayerError(
            "; ".join(
                f"{name} requires {', '.join(absent)} in the same set"
                for name, absent in missing.items()
            )
        )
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
        verify(manifest, state, managed=True)
        print(f"no change: enabled layers already {state['enabled'] or 'none'} (verified)")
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
        _restore_files(old_state, old_dropin)
        if isinstance(exc, AmbiguousStop):
            # _restart refuses before the service is touched: the daemon still
            # runs the previous configuration, which the restored files match.
            try:
                _run([SYSTEMCTL, "daemon-reload"])
            except Exception:  # noqa: BLE001 - files are restored either way
                pass
            raise LayerError(
                "change not applied: the daemon was not restarted because it could "
                f"not be stopped without motion ({exc}); previous files restored, "
                "daemon untouched"
            ) from exc
        raise _recover(manifest, exc) from exc

    added = [n for n in state["enabled"] if n not in before]
    removed = [n for n in before if n not in state["enabled"]]
    for name in added:
        print(f"{name}: enabled and verified")
    for name in removed:
        print(f"{name}: disabled and verified")
    print(f"enabled layers: {', '.join(state['enabled']) or 'none'} (one daemon restart)")


def restart_and_verify(manifest: Manifest) -> None:
    """Restart the daemon on its current layers, without motion, then verify.

    Needed once after deploying a new bootstrap: the running daemon's journal
    still has the previous bootstrap's lines until it restarts.
    """
    mode = _motor_mode()
    if mode != "disabled":
        raise LayerError(
            f"refusing to restart the daemon while motors are {mode!r}; fold safely and disable them first"
        )
    try:
        _restart()
    except AmbiguousStop as exc:
        raise LayerError(f"daemon not restarted: {exc}") from exc
    effective = _effective_environment().get("PYTHONPATH", "")
    state, managed = _load_state(manifest, effective)
    verify(manifest, state, managed)
    print(f"daemon restarted without motion; enabled layers verified: {', '.join(map(str, state.get('enabled', []))) or 'none'}")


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
    sub.add_parser(
        "restart",
        help="restart the daemon without motion (motors disabled) and verify; no layer change",
    )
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
                elif args.command == "restart":
                    restart_and_verify(manifest)
                else:
                    change(manifest, args.layers, enable=args.command == "enable")
        return 0
    except (LayerError, KeyError, ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
