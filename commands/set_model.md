---
description: Set the model and effort for a staff role.
argument-hint: '<role> <model> [<effort>]'
---

Run `agents set-model $ARGUMENTS`. Relay its output.

MODEL is the short name from `models.conf`, such as fable, opus or astra.

`/set_model producers fable high` saves Fable with high effort for every producer profile and the producer default.
Use `agents transfer` to change a producer's harness.
Finish pending producer creations before changing producer profiles.
