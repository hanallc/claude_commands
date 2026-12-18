---
description: Retire a producer.
argument-hint: 'NAME [--to PRODUCER]'
---

Run only on the user’s direct instruction. Verify that `NAME` identifies a producer. The program refuses to retire the List producer.

1. Run `agents retire NAME [--to PRODUCER]` with the supplied arguments.
2. Show the output. Success prints `NAME: retired`.

The program refuses while the producer has an open question. If the producer's `handoff.md` is absent, the program asks the producer for it, exits 0 and does not retire. Run the command again after the file exists.
Open List items move to the List producer by default. Use `--to PRODUCER` to move them to another live producer.

A producer clone needs no handoff. The command removes the producer record and tab and keeps the conversation files.
See [agents.md](../agents.md#rename-or-retire-a-producer) in `~/.claude/commands`.
