# Reachy Mini Layer Manager

Generic owner/agent maintenance tooling for composing, changing and verifying
independent Reachy Mini daemon layers. The manager is not a behavioral layer, a
Reachy app or a resident service.

The adjacent `reachy_mini_daemon_layers` repository owns the layer catalog and
implementations. `manage.sh` uses that sibling by default or accepts an explicit
catalog location through `REACHY_LAYER_CATALOG_DIR`.

## Responsibilities

- inspect and adopt the existing effective daemon `PYTHONPATH`;
- resolve one ordered set of enabled layers and bootstrap hooks;
- require disabled motors before an activation change;
- install one authoritative systemd drop-in;
- restart and verify the daemon after a change;
- restore the preceding state if verification fails.

Deployment installs manager and catalog files but does not enable a layer or
restart the daemon. Layer activation remains a separate operation.

## Commands

```bash
./manage.sh deploy
./manage.sh list
./manage.sh verify
./manage.sh enable LAYER
./manage.sh disable LAYER
```

These commands can contact and restart the robot daemon. Follow the workspace
`AGENTS.md` and the active workstream instructions before using them.

## Offline verification

```bash
python -m unittest discover -s tests
bash -n manage.sh remote_entrypoint.sh
```
