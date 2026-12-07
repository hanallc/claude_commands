# Item 1716 — Route results and notices by staff identity — Next

## Delivery edge cases deferred under the three-round rule

nate's rule: a phase gets at most three repair rounds. These rare cases are no worse than main. They are due at the item 1716 phase 4 checkpoint.

- [ ] **A delivery accepted before its ID is saved can repeat on the successor** (F006)
  - Target: `scripts/message/send.py`, `scripts/production/staff.py`
  - Why needed: if the receipt write fails after the transport accepts a delivery, and the owner then changes, a retry can deliver the same ID again.
  - Completion condition: settlement reads the saved attempt under the staff lock (token and generation). It confirms an accepted attempt, releases a rejected one and keeps an unproved one. A test makes the receipt write fail after acceptance, changes the owner, retries, and counts one delivery.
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

- [ ] **The printed broadcast retry repeats successful legacy sends** (F034, minor)
  - Target: `scripts/production/broadcast.py`
  - Why needed: the retry runs the full selection again, and the legacy path passes no delivery ID. This is the same as a rerun on main.
  - Completion condition: a retry skips legacy recipients that the first run reached. A test retries a partial legacy broadcast and counts one send for each recipient.
  - Revealed by: Phase 1 round 3 closure review.
