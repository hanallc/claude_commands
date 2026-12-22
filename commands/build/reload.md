---
description: Reload the build queue service in place.
---

Run `~/.claude/scripts/lib/py ~/.claude/scripts/build_queue/admission_client.py reload --words "$ARGUMENTS"`.
Show its output in a `text` block.

Only a producer or a showrunner session can reload the service.
Any other session gets a refusal and sends the reason to its showrunner.
The reason in words is required; the journal records it with the actor.
The service keeps its socket, its saved state and every waiting and running run.
The output gives the reload time, the source revision and the run counts before and after.
