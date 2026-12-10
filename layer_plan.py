"""Pure planning helpers for the Reachy Mini local-layer manager."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import json


@dataclass(frozen=True)
class Layer:
    name: str
    version: str
    kind: str
    path: str
    order: int
    hook: str | None
    required_files: tuple[str, ...]
    legacy_paths: tuple[str, ...]
    compatible_daemon_versions: tuple[str, ...]
    verifier: dict[str, object]
    sha256: dict[str, str]
    requires: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, value: dict[str, object]) -> "Layer":
        return cls(
            name=str(value["name"]),
            version=str(value["version"]),
            kind=str(value["kind"]),
            path=str(value["path"]),
            order=int(value["order"]),
            hook=str(value["hook"]) if value.get("hook") else None,
            required_files=tuple(str(v) for v in value.get("required_files", [])),
            legacy_paths=tuple(str(v) for v in value.get("legacy_paths", [])),
            compatible_daemon_versions=tuple(
                str(v) for v in value.get("compatible_daemon_versions", [])
            ),
            verifier=dict(value.get("verifier", {})),
            sha256={str(k): str(v) for k, v in dict(value.get("sha256", {})).items()},
            requires=tuple(str(v) for v in value.get("requires", [])),
        )

    @property
    def all_paths(self) -> tuple[str, ...]:
        return (self.path, *self.legacy_paths)


@dataclass(frozen=True)
class Manifest:
    bootstrap_path: str
    layers: tuple[Layer, ...]

    @classmethod
    def load(cls, path: Path) -> "Manifest":
        raw = json.loads(path.read_text())
        layers = tuple(Layer.from_dict(v) for v in raw["layers"])
        names = [layer.name for layer in layers]
        if len(names) != len(set(names)):
            raise ValueError("layer names must be unique")
        paths = [layer.path for layer in layers]
        if len(paths) != len(set(paths)):
            raise ValueError("canonical layer paths must be unique")
        hooks = [layer.hook for layer in layers if layer.hook]
        if len(hooks) != len(set(hooks)):
            raise ValueError("layer hook module names must be unique")
        for layer in layers:
            for required in layer.requires:
                if required not in names:
                    raise ValueError(f"{layer.name} requires unknown layer {required!r}")
        return cls(str(raw["bootstrap_path"]), layers)

    def missing_requirements(self, names: list[str]) -> dict[str, list[str]]:
        """For each layer in ``names``, the layers it requires that are not in ``names``."""
        wanted = set(names)
        missing: dict[str, list[str]] = {}
        for name in names:
            absent = [r for r in self.by_name(name).requires if r not in wanted]
            if absent:
                missing[name] = absent
        return missing

    def by_name(self, name: str) -> Layer:
        for layer in self.layers:
            if layer.name == name:
                return layer
        choices = ", ".join(layer.name for layer in self.layers)
        raise KeyError(f"unknown layer {name!r}; choose one of: {choices}")


def split_pythonpath(value: str) -> list[str]:
    return [part for part in value.split(":") if part]


def detect_enabled(manifest: Manifest, effective_pythonpath: str) -> list[str]:
    paths = set(split_pythonpath(effective_pythonpath))
    return [
        layer.name
        for layer in sorted(manifest.layers, key=lambda item: item.order)
        if any(path in paths for path in layer.all_paths)
    ]


def adopt(manifest: Manifest, effective_pythonpath: str) -> dict[str, object]:
    """Adopt known paths and preserve every unknown pre-existing path."""
    parts = split_pythonpath(effective_pythonpath)
    known = {path for layer in manifest.layers for path in layer.all_paths}
    known.add(manifest.bootstrap_path)
    return {
        "schema": 1,
        "enabled": detect_enabled(manifest, effective_pythonpath),
        "base_pythonpath": [part for part in parts if part not in known],
    }


def resolve(manifest: Manifest, state: dict[str, object]) -> tuple[list[str], list[str]]:
    enabled = set(str(v) for v in state.get("enabled", []))
    unknown = enabled.difference(layer.name for layer in manifest.layers)
    if unknown:
        raise ValueError(f"state names unknown layers: {sorted(unknown)}")

    paths = [manifest.bootstrap_path]
    hooks: list[str] = []
    for layer in sorted(manifest.layers, key=lambda item: item.order):
        if layer.name not in enabled:
            continue
        if layer.path not in paths:
            paths.append(layer.path)
        if layer.hook:
            hooks.append(layer.hook)
    for path in (str(v) for v in state.get("base_pythonpath", [])):
        if path and path not in paths:
            paths.append(path)
    return paths, hooks


def render_dropin(paths: list[str], hooks: list[str]) -> str:
    # Managed paths are deliberately restricted to colon/comma-safe Unix paths
    # and Python module names; validate instead of trying to quote arbitrary data.
    for path in paths:
        if any(char in path for char in "\n\r: \t\""):
            raise ValueError(f"unsupported character in layer path: {path!r}")
    for hook in hooks:
        if not hook.replace("_", "a").replace(".", "a").isalnum():
            raise ValueError(f"invalid hook module name: {hook!r}")
    return (
        "# Generated by reachy-layers; do not edit by hand.\n"
        "[Service]\n"
        f"Environment=PYTHONPATH={':'.join(paths)}\n"
        f"Environment=REACHY_LOCAL_LAYER_HOOKS={','.join(hooks)}\n"
    )
