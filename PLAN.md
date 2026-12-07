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

## Restart and verify safety (2026-12-07 review, done offline, not yet on the robot)

From `TECHNICAL_REVIEW_2026-12-07.md` (P1 restart, P1 live verify, P2 deploy):

- No service restart unless the daemon is confirmed in a no-motion state: service
  not running, daemon already `stopped`/`error` (the stock stop then skips the
  sleep motion), or motors confirmed disabled + `goto_sleep=false` stop accepted
  + `stopped`/`error` reported. Otherwise `AmbiguousStop`: nothing restarted.
- A failed change restores the files; it restarts again only if the first
  restart happened, and only through the same gate. Messages distinguish
  "daemon untouched", "NOT restarted", "did not come back", "did not verify"
  and "restored and verified".
- Success needs a *new* service instance (systemd `InvocationID`) whose daemon
  reports `running`; `error` no longer counts.
- `verify` now reads the live daemon's journal for that instance: exactly the
  expected hooks, each at its catalog version (the bootstrap now prints
  `enabled hook: <hook> <version>`), none refused or failed. The per-layer
  verifier scripts still run as an extra check. `turn-towards-person` is also
  checked through its live `/status` route. The unchanged-set shortcut verifies.
- New `restart` command (motion-free restart + verify, no change); needed once
  after deploying, because the running daemon's journal has the old lines.
- Deploy: the remote install chain stops at the first failure and says so.
  Still open: stage a versioned tree and switch it in one step, and take the
  same lock as layer changes.
- Still open: P3 triage ambiguity (keep advisory).
- Robot check to do: deploy, `restart`, `verify`, then one `set` of the same
  layers + one real change; and one deliberate refusal (motors enabled).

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

## Toward a public API (design, 2026-12-05; owner request)

Goal: a clean, documented way to change the daemon's behaviour that Pollen
could adopt, with three parts: (1) each layer says exactly what it touches,
(2) each daemon update is triaged automatically against that, (3) a guide
for people writing layers. Earlier notes (on/off, ordering, security) are
kept at the end of this section.

### 1. Each layer declares what it touches (catalog entry)

New fields in `layers.json`, next to the existing ones:

- `title`, `description` (plain words, for a list in an app).
- `wraps`: the daemon functions or classes the layer replaces with a
  wrapper, as `path::Qual.name` (e.g. `daemon/backend/abstract.py::Backend.step_head_tracking`).
- `relies_on`: what it calls or reads without wrapping (functions, and
  attributes as `attr:path::Class._name`, e.g. `Backend._last_face_seen`).
- `routes`: the HTTP routes it adds (always under `/api/layers/<name>/`).
- `after`: layers it must load after (ordering rule, decided 2026-12-02).

Kept honest by a test: after `apply()`, the layer's `patched_attributes()`
must equal its declared `wraps` (two layers already expose it). `relies_on`
cannot be proved automatically; the layer's own tests against the real
daemon code catch omissions.

### 2. Update triage: "probably fine" vs "needs a check"

Owner idea: compare what a new daemon release changes with what each layer
touches. Prototype: `compat/triage.py` (run 2026-12-05 on 1.15.1 → 1.16.0rc1
with `compat/example_declarations.json`).

- Comparison is per function, not per file: the code of each declared
  function (comments and docstrings ignored) in the old and the new version.
  Results: unchanged / moved (same code in another file) / changed / missing;
  for attributes, whether any function using them changed.
- Per layer: **low risk** (nothing changed), **low risk, moved** (an import
  path may need updating), **needs a check** (show the diff of just those
  functions), **will break** (something is gone).
- Why per function: 1.16.0rc1 moves about 1,800 lines out of
  `abstract.py` (file-level: every layer "needs a check"); per function only
  `Backend.step_head_tracking` changed for the two face layers, and it is a
  real behaviour change (on face loss it now fades the weight and clears the
  aim itself), which is exactly what to read.
- Also report shared hook points: several layers wrapping the same function
  (today `step_head_tracking`: face-loss-return, turn-towards-person,
  face-frame-sync), where order and the change matter most.
- Proposed workflow for each new release (owner decides the rule):
  low risk → run the layer's offline tests against the new version, add the
  version to `compatible_daemon_versions`, quick `verify` on the robot;
  needs a check → read the listed diffs, adapt, full tests, robot test.
  The startup gate keeps refusing a layer until its entry lists the version.
- Run it early on Pollen's release candidates and `main`, to see breakage
  before a release reaches the robot. Later, offered to Pollen, the same check
  could run on their pull requests ("this changes a function used by a
  published layer").

### 3. Guide for people writing layers (to write, in the layers repository)

`CONTRIBUTING-layers.md`, from what building the current layers taught:

- Wrap, never copy: call the original function; keep other layers' markers
  (`functools.update_wrapper`); never patch `create_app` (hooks run before
  the daemon's main module); add routes to `routers.sdk_ws.router` under
  `/api/layers/<name>/`.
- All or nothing: `apply()` installs every wrapper or none; `revert()`
  restores everything; `is_applied()` and `patched_attributes()` exist.
- Declare `wraps` / `relies_on` / `after` in the catalog; files are
  hash-checked and version-gated (the startup gate refuses otherwise).
- Safe by default: settings in memory, defaults restored on restart; reset
  state when motors go off; never move the robot from `apply()`.
- Test against the real stock code of every version listed as compatible
  (export each tag; fake only hardware), and ship a `verify` script that
  proves on the robot that the layer is active.
- A layer is a bridge: when the change becomes a Pollen pull request and is
  released, retire the layer.

### 4. Layers page on the robot (owner decisions, 2026-12-05)

A page served by the daemon itself (an always-on layer adding routes under
`/api/layers/`), opened in any browser; no robot app, so the user's startup
app is never touched (owner rejected using the startup-app slot).

- For each layer: **now** (on/off, version, verified) and **after relaunch**
  (a switch; saves the wish only).
- "Put to sleep" first; then the button **"Relaunch to apply"**, with below:
  "The robot will be turned off and on again. Refresh after this is done to
  check the result." (owner's wording)
- Behind it: the wish goes to a configuration file (no root); a small
  root-owned helper does the full restart with motors off, verifies, and
  falls back to the previous set on failure (Pollen's in-process restart
  would not reload layers). The page cannot install code.
- Build after the 2026-12-06 robot session; page and switches testable in
  the simulator, the relaunch helper only on the robot.

### 5. Machine interface (unchanged plan)

`layerctl list|verify|set --json` first; then the daemon route + root-owned
systemd path unit described below, discussed with Pollen first.

### Order of work

1. Add `title`, `description`, `wraps`, `relies_on`, `routes`, `after` to
   every catalog entry, with the `patched_attributes()` test.
2. Turn the prototype into `layerctl triage <old> <new>` reading the catalog.
3. Write `CONTRIBUTING-layers.md`.
4. JSON output; then the route proposal to Pollen (with the RFC, after the
   robot tests).

### Earlier notes (2026-12-02)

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
