"""Load each enabled local daemon hook, refusing any not checked for this daemon.

Runs at interpreter start (CPython imports ``sitecustomize`` from sys.path).
Before any hook is imported it checks, from the layer catalog:

* ``reachy_mini`` must be the installed package. A package copy earlier on
  PYTHONPATH would make the daemon run different code than it reports, and
  every hook would patch code nobody checked, so all hooks are refused.
* each hook's catalog entry must list the installed daemon version.

Refusing is fail-closed: the daemon still starts, as stock for that hook, and
the refusal is printed to the journal. The manager's ``verify`` then fails,
because the refused hook is not applied.
"""

from __future__ import annotations

import importlib
import os
import sys


DEFAULT_MANIFEST = "/etc/reachy-mini-layer-manager/layers.json"
PREFIX = "[reachy-layers]"


def decide(
    hooks: list[str],
    catalog: dict | None,
    installed_version: str | None,
    loaded_from: str | None,
    installed_at: str | None,
) -> tuple[list[str], dict[str, str]]:
    """Split requested hooks into (allowed, {refused hook: reason})."""
    if catalog is None or installed_version is None:
        return [], {hook: "layer catalog or daemon version unreadable" for hook in hooks}
    if loaded_from is None or installed_at is None or loaded_from != installed_at:
        reason = f"reachy_mini is loaded from {loaded_from}, not the installed {installed_at}"
        return [], {hook: reason for hook in hooks}
    by_hook = {
        layer.get("hook"): layer
        for layer in catalog.get("layers", [])
        if layer.get("hook")
    }
    allowed: list[str] = []
    refused: dict[str, str] = {}
    for hook in hooks:
        layer = by_hook.get(hook)
        if layer is None:
            refused[hook] = "not in the layer catalog"
        elif installed_version not in layer.get("compatible_daemon_versions", []):
            refused[hook] = (
                f"{layer.get('name')} {layer.get('version')} is not checked "
                f"against daemon {installed_version}"
            )
        else:
            allowed.append(hook)
    return allowed, refused


def _facts() -> tuple[dict | None, str | None, str | None, str | None]:
    import importlib.metadata
    import importlib.util
    import json

    try:
        with open(os.environ.get("REACHY_LAYER_MANIFEST", DEFAULT_MANIFEST)) as stream:
            catalog = json.load(stream)
    except Exception:  # noqa: BLE001
        catalog = None
    try:
        distribution = importlib.metadata.distribution("reachy-mini")
        version = distribution.version
        installed_at = os.path.realpath(
            str(distribution.locate_file("reachy_mini/__init__.py"))
        )
    except Exception:  # noqa: BLE001
        version = installed_at = None
    try:
        spec = importlib.util.find_spec("reachy_mini")  # locates, does not import
        loaded_from = os.path.realpath(spec.origin) if spec and spec.origin else None
    except Exception:  # noqa: BLE001
        loaded_from = None
    return catalog, version, loaded_from, installed_at


def run() -> None:
    hooks = [name for name in os.environ.get("REACHY_LOCAL_LAYER_HOOKS", "").split(",") if name]
    if not hooks:
        return
    facts = _facts()
    allowed, refused = decide(hooks, *facts)
    versions = {
        layer.get("hook"): str(layer.get("version"))
        for layer in (facts[0] or {}).get("layers", [])
        if layer.get("hook")
    }
    for hook, reason in refused.items():
        print(f"{PREFIX} REFUSED hook {hook}: {reason}", file=sys.stderr)
    for name in allowed:
        try:
            module = importlib.import_module(name)
            apply = getattr(module, "apply", None)
            if not callable(apply):
                raise TypeError(f"{name}.apply is not callable")
            apply()
            # The manager's verify reads this line from the live daemon's
            # journal: keep the format "enabled hook: <hook> <layer version>".
            print(f"{PREFIX} enabled hook: {name} {versions.get(name, '?')}", file=sys.stderr)
        except Exception as exc:  # verification catches this after daemon startup
            print(f"{PREFIX} failed hook {name}: {exc}", file=sys.stderr)


if os.environ.get("REACHY_LAYER_BOOTSTRAP_NO_RUN") != "1":
    run()
