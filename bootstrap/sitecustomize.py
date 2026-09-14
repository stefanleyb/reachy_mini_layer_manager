"""Load each enabled local daemon hook from one deterministic bootstrap."""

from __future__ import annotations

import importlib
import os
import sys


for _name in filter(None, os.environ.get("REACHY_LOCAL_LAYER_HOOKS", "").split(",")):
    try:
        _module = importlib.import_module(_name)
        _apply = getattr(_module, "apply", None)
        if not callable(_apply):
            raise TypeError(f"{_name}.apply is not callable")
        _apply()
        print(f"[reachy-layers] enabled hook: {_name}", file=sys.stderr)
    except Exception as _exc:  # verification catches this after daemon startup
        print(f"[reachy-layers] failed hook {_name}: {_exc}", file=sys.stderr)

