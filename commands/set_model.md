---
description: Set the model and effort for a staff role.
argument-hint: '<role or producer name> <model> [<effort>]'
---

Run `agents set-model $ARGUMENTS`. Relay its output.
It updates live sessions during a turn or while idle.

MODEL is the short name from `models.conf`, such as fable, opus or astra.

`/set_model brain fable high` saves Fable with high effort for Brain.
`/set_model producers fable high` reads the current registry, saves each producer profile, then saves the producer default.
If a producer refuses the change, the command reports the refusal and continues with the next producer.
Use `agents transfer` to change a producer's harness.
