# Layer Manager Plan

## Current responsibility

Keep layer composition atomic, inspectable and reversible while remaining
independent of any specific layer implementation.

## Current work

- Preserve the existing disabled-motor precondition, daemon restart, exact
  verification and rollback behavior after the repository split.
- Add the already-designed machine-readable whole-layer-set transaction before
  building a visual operator control surface.

## Boundaries

- Layer code and layer release history belong to the daemon-layer repository.
- The desired set for one robot belongs to workspace coordination.
- No manager change authorizes a robot connection, restart or movement.
