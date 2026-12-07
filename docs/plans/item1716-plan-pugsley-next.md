# Item 1716 — Route results and notices by staff identity — Next

## Delivery edge cases deferred under the three-round rule

nate's rule: a phase gets at most three repair rounds. These rare cases are no worse than main. They are due at the item 1716 phase 4 checkpoint.

- [ ] **A delivery can stay pending after transport acceptance** (F006)
  - Target: `scripts/message/send.py`, `scripts/production/staff.py`, `scripts/accounts/test_unit_watchdog.py`
  - Why needed: if transport accepts the delivery and the proof write fails, the started reservation stays unproved.
  - Completion condition: settle only from durable transport evidence for the same attempt. Fail the proof write after acceptance, transfer the owner and retry. Require one transport acceptance and a pending result until matching evidence becomes available.
  - Revealed by: Phase 1 review, rounds 1 to 4.

- [ ] **A Claude once-per-key retry can acknowledge an unsettled receipt** (F032)
  - Target: `scripts/message/send.py`, `scripts/herdr/turn_end.py`
  - Why needed: the proof write comes before `record_once` and staff settlement. If settlement fails, `send_once` returns the local skip, and the document job deletes its retry file.
  - Completion condition: a retry checks the staff receipt before it returns the local skip. A test fails settlement once and proves that the retry file stays until settlement succeeds.
  - Revealed by: Phase 1 round 3 closure review.

- [ ] **A lost peer reply can leave a broadcast without a retry command** (F022)
  - Target: `scripts/production/broadcast.py`
  - Why needed: when the peer host is the only recipient host and its reply is lost, the user gets no retry command.
  - Completion condition: the broadcast prints the retry command for each uncertain peer send. A test loses the only peer reply and reads the printed command.
  - Revealed by: Phase 1 round 3 closure review.

- [ ] **The printed broadcast retry can repeat a legacy send** (F034)
  - Target: `scripts/production/broadcast.py`, `scripts/production/test_broadcast.py`
  - Why needed: the retry repeats the selection, and a lost peer reply can hide a successful legacy send.
  - Completion condition: keep ordinary legacy sends unchanged. Exclude accepted legacy sends from the printed retry and report any legacy outcome that remains uncertain. Execute the printed command after losing the only peer reply in a mixed broadcast. Require one send per accepted recipient and delivery to each recorded recipient that still needs it.
  - Revealed by: Phase 1 round 3 closure review.
