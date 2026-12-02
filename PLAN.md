# Layer Manager Plan

## Current responsibility

Keep layer composition atomic, inspectable and reversible while remaining
independent of any specific layer implementation.

## Current work

- Preserve the existing disabled-motor precondition, daemon restart, exact
  verification and rollback behavior after the repository split.
- Whole-set transaction done (2026-12-02): `set [LAYER...]`, and
  `enable`/`disable` accept several layers; one restart and one verification
  per change, unchanged sets are a no-op. Restarts first stop the daemon
  through `POST /api/daemon/stop?goto_sleep=false` (only while motors are
  disabled), so stock 1.15.1 no longer lifts and refolds the robot on each
  restart. Still to do: machine-readable output before building a visual
  operator control surface.

## Startup gate (2026-12-01, deployed 2026-12-02)

- `bootstrap/sitecustomize.py` now refuses, before importing it, any hook
  whose catalog entry does not list the installed daemon version, and refuses
  every hook if `reachy_mini` is not loaded from the installed package. It
  fails closed (refuses all) if the catalog or version cannot be read. The
  daemon still starts, stock for each refused hook; the journal shows
  `[reachy-layers] REFUSED hook …`.
- `verify` runs the same installed-package check against the effective
  `PYTHONPATH`. The `import_path` verifier (package overlays) is removed.

## Rollout to the robot (done 2026-12-02; kept as the procedure for the next daemon update)

Preconditions: motors disabled (the manager refuses otherwise; fold safely
first), owner present.

1. `./manage.sh deploy` — installs files only. **Do step 2 straight after:**
   the current drop-in still puts the old package overlay on `PYTHONPATH`, so
   any daemon restart between steps 1 and 2 would refuse all hooks (stock,
   I-gain off).
2. `./manage.sh enable face-frame-sync` — re-renders the drop-in with the hook
   path (the old overlay path is a legacy path and is dropped), restarts and
   verifies every active layer. On failure it restores the previous files and
   restarts; with the new bootstrap that previous state runs stock 1.10
   overlay code with no hooks, which is safe but loses I-gain and face-loss
   return until fixed.
3. Check the journal: three `enabled hook` lines, `capture-time probe
   attached`, `position_i_gain = 25 (verified)`, no `REFUSED`.
4. Remove the inert drop-ins `frame_pose_sync.conf` and
   `zz-movement-diagnostic-targets.conf` (both overridden by the manager's
   drop-in), `daemon-reload`, and archive `/home/pollen/frame_pose_sync_08d9e40ca`
   after hardware acceptance.
5. Hardware acceptance: repeat the September face-following overshoot check
   on 1.15.1.

## Toward a public API (idea, not started)

Goal: something Pollen could offer so daemon modifications are done cleanly.
An interface to list layers (title, description, compatibility), switch
them on and off, and reorder them.

- On/off already exists: `set [LAYER...]` is the transaction an API needs.
- Missing: `title` and `description` in each catalog entry; JSON output.
- Ordering (decided 2026-12-02): no free reordering. Each layer declares
  the layers it must load after; the manager refuses an order that breaks a
  declaration. Order decides which wrapper is outermost (face-loss-return
  and face-frame-sync both wrap `step_head_tracking`).
- Security model (proposed 2026-12-02): split by risk. Installing layer
  code stays SSH/root-only (`deploy`). Choosing among installed, hash-checked,
  version-gated layers can go through the daemon: a route records the
  desired set (no root), and a root-owned systemd path unit runs the
  existing `set`, restarting the daemon from outside. Listing is read-only.
  Access is then exactly the daemon API's, which today is unauthenticated
  on the LAN and already exposes restart, so this adds no new kind of risk.
  Discuss with Pollen before building.
- Prerequisite: review the robot's SSH access (see the workspace backlog):
  SSH guards code installation.

## Boundaries

- Layer code and layer release history belong to the daemon-layer repository.
- The desired set for one robot belongs to workspace coordination.
- No manager change authorizes a robot connection, restart or movement.
