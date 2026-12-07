# Technical review · Reachy Mini layer manager

Reviewed the December 2–5 changes through `93d052e`, including the startup gate, whole-set transaction, deployment and compatibility prototype. The batch command validates compatible layers, serializes mutations with `flock` and performs one restart on the successful change path. The recorded December hardware check covers the path where the daemon accepted the motion-free stop.

## Findings

### P1 · Abort a restart when the motion-free stop cannot be confirmed

`_stop_without_motion()` returns `False` when the rechecked motor mode is no longer disabled, the stop API fails, or the daemon never reports it stopped. `_restart()` ignores that result and issues `systemctl restart` anyway, including during rollback. In an offline check, forcing `False` still produced `daemon-reload` and `restart`. The 1.15.1 default stop can invoke `reset_to_sleep`, the exact lift-and-fold path this change is meant to avoid. Gate the service restart on a positive stop confirmation. Restore staged configuration without restarting an untouched service, and report an ambiguous stop separately from a verified rollback. [layerctl.py](layerctl.py#L198) · [Transaction and rollback](layerctl.py#L434) · [Daemon stop default](../../upstream/reachy_mini/src/reachy_mini/daemon/daemon.py)

### P1 · Verify the running daemon before reporting success

`_wait_daemon()` accepts a JSON object with `state: error`. Most hook verifiers, including both newly reviewed hooks, then launch a fresh Python interpreter that applies those hooks to itself. That proves the files can load in the verifier's environment. It cannot establish which hooks applied in the live daemon, and the equal-set shortcut performs no verification at all. Require the current service instance to report `running`, then verify applied hook names and versions from that process. For `turn-towards-person`, use the live status endpoint and active version. Confirm recovery by checking the restored layer set after rollback. [Readiness](layerctl.py#L186) · [Hook verifier subprocesses](layerctl.py#L253) · [Equal-set shortcut](layerctl.py#L425) · [Turn-layer verifier](../reachy_mini_daemon_layers/layers/turn_towards_person/verify.py#L15)

### P2 · Make deployment fail as soon as an install fails

The quoted SSH install command runs the `sudo install` operations in sequence with semicolons. Local `set -e` does not apply inside that remote shell. A failed copy can be masked by the final successful cleanup, leaving the manifest, bootstrap and hook files from different releases. Use a remote script with explicit failure handling, stage all files in a versioned tree, validate it, and activate the tree as one operation. Use the same maintenance lock for deployment and layer-set mutations. [manage.sh](manage.sh#L70)

### P3 · Keep compatibility triage advisory

The AST prototype searches the tree for the first matching qualified name when a symbol disappears from its declared file. Attribute analysis matches the leaf name on any receiver. The output can therefore call a different implementation “moved” or report unchanged usage after losing the intended receiver. Mark ambiguous matches unresolved and keep these results advisory until the declared symbols pass focused compatibility tests. Cache the per-revision attribute index if the prototype expands to many layers. [compat/triage.py](compat/triage.py#L72) · [Risk labels](compat/triage.py#L122)

## Verification

All 37 manager tests passed with an isolated, non-editable package-layout fixture. Two startup tests failed with the workspace's editable SDK because the shadowing check compared the source path with a site-packages path. The isolated fixture checked the bootstrap's import and refusal behavior. The restart and readiness findings were reproduced with mocked service operations. No robot service was contacted.
