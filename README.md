# Reachy Mini Layer Manager

A safe way to add small modifications to the software running on your Reachy
Mini — and, just as importantly, to take them back off again.

## The problem this solves

Sometimes you want to change how the robot's own software behaves: correct a
motor that consistently stops short, fix how the camera timestamps frames, or
add temporary instrumentation while you investigate something. The obvious way
is to edit the robot's files directly. That works right up until it doesn't, and
then you have a robot that won't start and no clear memory of what you changed.

A **layer** is one such modification, packaged so that it can be switched on and
off deliberately. This tool manages them. It keeps a record of what is active,
turns things on one at a time, checks the robot afterwards, and puts the previous
state back if the check fails.

You supply the layers. This repository is only the machinery — it contains no
modifications of its own and knows nothing about what any particular layer does.
A ready-made set lives in the companion repository,
[reachy_mini_daemon_layers](https://github.com/stefanleyb/reachy_mini_daemon_layers).

## Should you use this?

**Yes, if** you want to change the robot's internal behaviour and want a way
back. **No, if** you are writing a normal Reachy Mini app — apps don't need
this, and the app store is the right route for those.

⚠️ This tool restarts the robot's daemon and can change how your robot behaves.
It is a maintenance tool, not a toy.

## Before you start

- A Reachy Mini you can reach over SSH (`ssh pollen@reachy-mini.local`).
- The companion catalog repository cloned next to this one.
- Python 3.12 or newer on your own computer.

Your two folders should sit side by side:

```
some-folder/
├── reachy_mini_layer_manager/     ← this repository
└── reachy_mini_daemon_layers/     ← the catalog of layers
```

If you keep them somewhere else, set `REACHY_LAYER_CATALOG_DIR` to the catalog's
path.

## Step by step

**1. Install the manager onto the robot.** This copies files across. It does not
switch anything on, and it does not restart the robot.

```bash
./manage.sh deploy
```

**2. See what is available and what is currently active.**

```bash
./manage.sh list
```

**3. Switch layers on.** Name one layer or several; either way the daemon
restarts once.

```bash
./manage.sh enable body-motor-igain face-loss-return
```

Or state the exact set you want, and everything else is switched off. With no
names, every layer is switched off:

```bash
./manage.sh set body-motor-igain face-loss-return face-frame-sync
./manage.sh set
```

The robot's motors must be **disabled** first — the tool refuses otherwise,
because changing behaviour while the motors can move is how robots get damaged.
Each change restarts the daemon once, then checks every active layer really
took effect. If that check fails, the previous state is restored
automatically. Asking for the set that is already active changes nothing.

Because the motors are already off (and so the robot is already folded), the
tool asks the daemon to stop **without** its usual sleep motion before
restarting it. Otherwise the stock daemon lifts the head and folds it again on
every restart. If the daemon does not answer, the tool falls back to a plain
restart, which does fold the robot.

**4. Confirm everything is healthy.**

```bash
./manage.sh verify
```

**5. Take layers back off** whenever you want (again, one restart):

```bash
./manage.sh disable body-motor-igain face-loss-return
```

## If something goes wrong

- **"layer catalog not found"** — the catalog repository isn't beside this one.
  Clone it as a sibling, or set `REACHY_LAYER_CATALOG_DIR`.
- **A layer refuses to enable** — check the motors are disabled.
- **Verification failed** — the previous state has already been restored. The
  robot is back where it was; nothing is half-applied.
- **Deploying didn't change the robot's behaviour** — that is intentional.
  `deploy` only installs files. Use `enable` to activate a layer.

## For the technically curious

- **One owner of the daemon's `PYTHONPATH`.** The manager writes a single
  authoritative systemd drop-in, so independently written layers cannot
  overwrite each other's paths or fight over Python's single `sitecustomize`
  hook. Any pre-existing path already on the daemon is detected and preserved
  rather than clobbered.
- **Ordered composition.** Each layer declares an `order`, and enabled layers
  are resolved into one deterministic sequence.
- **Fail-closed verification.** A layer is only reported active when it is
  *confirmed* in force. Absence of evidence is treated as failure, never as
  success.
- **Transactional changes.** An activation change that does not verify is rolled
  back to the preceding state rather than left half-applied.
- **Motors-disabled precondition** is enforced by the tool, not by convention.

Key files: `layerctl.py` (the on-robot command), `layer_plan.py` (pure
resolution logic: ordering, adoption, drop-in rendering), `manage.sh` (your
local entry point), `bootstrap/sitecustomize.py` (the single hook point).

## Running the tests

No robot needed — these are pure logic tests:

```bash
python -m unittest discover -s tests
bash -n manage.sh remote_entrypoint.sh
```

## Status and licence

Developed against **daemon/SDK 1.10.0** on a Reachy Mini Wireless. It is working
tooling from a personal project rather than an officially supported product —
read what a layer does before you enable it.

Not affiliated with Pollen Robotics.
