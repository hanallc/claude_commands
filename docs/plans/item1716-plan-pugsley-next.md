# Item 1716 — Route results and notices by staff identity — Next

## Delivery edge cases deferred under the three-round rule

nate's rule limits each phase to three repair rounds. These rare cases are no worse than main. Pugsley Phase 5 owns these four cases. Run their private gates before the live cutover.

- [ ] **A delivery can stay pending after transport acceptance** (F006)
  - Target: `scripts/message/send.py`, `scripts/production/staff.py`, `scripts/accounts/test_unit_watchdog.py`, `scripts/message/test_send.py`
  - Why needed: if transport accepts the delivery and the proof write fails, the started reservation stays unproved.
  - Completion condition: fail the proof write after transport acceptance for a test role. Transfer the owner and retry the same saved delivery before and after the cutoff (`staff.py:4028–4033` can remove an unproved start). Require one transport acceptance and a pending result until durable evidence proves the same attempt.
  - Revealed by: Phase 1 review, rounds 1 to 4.

- [ ] **A Claude once-per-key retry can acknowledge an unsettled receipt** (F032)
  - Target: `scripts/message/send.py`, `scripts/herdr/turn_end.py`, `scripts/message/notifier.sh`, `scripts/message/test_notifier.py`
  - Why needed: Phase 2 removed the document-job retry consumer. The test-role job consumer that Phase 5 restores must prove staff acceptance before it clears its saved notice.
  - Completion condition: fail settlement after the local once key records acceptance, then retry after an owner transfer. Require the notice to persist until the matching staff receipt settles, with one transport acceptance.
  - Revealed by: Phase 1 round 3 closure review.

- [ ] **A lost peer reply can leave a broadcast without a retry command** (F022)
  - Target: `scripts/production/broadcast.py`, `scripts/production/test_broadcast.py`
  - Why needed: when the peer host is the only recipient host and its reply is lost, the user gets no retry command.
  - Completion condition: lose the sole peer reply for a broadcast with recorded test recipients and durable recipient and delivery IDs. Require the printed command to reuse those IDs and deliver each eligible message at most once. Keep the base output when any unreached recipient lacks retry proof.
  - Revealed by: Phase 1 round 3 closure review.

- [ ] **The printed broadcast retry can repeat a legacy send** (F034)
  - Target: `scripts/production/broadcast.py`, `scripts/production/test_broadcast.py`
  - Why needed: Phase 2 excludes legacy rows from a printed retry and proves this for local sends. After F022, prove that a lost mixed-peer reply keeps legacy dispositions and that the retry selects only the proved recorded test deliveries.
  - Completion condition: keep ordinary legacy sends unchanged. Exclude accepted legacy sends from the printed retry and report any legacy outcome that remains uncertain. Execute the printed command after losing the only peer reply in a mixed broadcast. Require one send per accepted recipient and delivery to each recorded recipient that still needs it.
  - Revealed by: Phase 1 round 3 closure review.
- [ ] **The turn-end watcher retries a failed phone push in manual mode** (brain note 8)
  - Target: `scripts/whoami/quota_alert.py` (near line 4096), `scripts/herdr/turn_end.py`
  - Why needed: under manual family selection, a failed phone push leaves the refusal unmarked, so the turn-end watcher retries it.
  - Completion condition: decide the retry rule for a failed push in manual mode, and prove that one refusal gives one phone push and one director relay.
  - State on main (2026-12-22, read in the code): only a private test role repeats the push. For a live role, `report_quota_refusals()` marks the pass after one attempt. If that push fails, `blocked()` returns before the director relay, so the director gets no message.
  - Revealed by: brain review of checkpoint ab2bff120c (phase 6b), 2026-12-07.
- [ ] **`production codex` omits the legacy kept line** (brain, part A review)
  - Target: `scripts/agents/models_config.sh`, `scripts/agents/test_models_config.sh`
  - Why needed: with a unit role row and a legacy showrunner row, `production codex` prints only the role notice, while bare `codex` also prints the legacy kept line (inferred by brain).
  - Completion condition: both forms print the same kept lines, with a test.
  - Revealed by: brain review of checkpoint 1c278dfdb9 (phase 6a), 2026-12-07.
