# List 554: four rare cases of a failed save (code mode test, List 1116)

Owner: sdlc. Producer of the test: morty. Order: nate, morty tab, Dec 1 18:17 EST.
Two units get this same brief, word for word: `code-on` (code mode on, no Remote Control) and `code-off` (as each unit of today).
Each unit works on its own branch and does not read the other unit's branch, worktree or messages.
Workers have no capacity: each director writes the code, runs the tests and does the reviews directly.

## Delegation Context

- **Project:** `~/.claude` review links, List 554
- **Project started:** 2026-12-01T23:34:11.388+00:00

## The task

Source: investigation I100 (follow-up of List 495). All four cases are in `scripts/review_links/serve.py` (line numbers of Nov 27; read the current code).

1. A failed record write after the native save, plus a restart: the save report stays pending (near serve.py:2795).
2. A confirmed delivery, a failed completion receipt write, a lost reply and a restart: recovery files a false unconfirmed-delivery Bug and keeps Got it (near serve.py:1099).
3. Save receipts are kept with no end (near serve.py:824 and 988).
4. Two attempts on one Undo hold: a good retry can leave the other attempt with the old failure (near serve.py:986).

## Done when

- Each case has a repair and a test that fails before the repair and passes after it.
- basedpyright reports 0 errors and 0 warnings on the changed files.
- The direct tests of the changed test functions pass. Whole modules run only through the queue.
- One `--affected` queued run of the tip is green.
- No change to what the user sees on a page.

## Rules for the test

- Start: the same time for both units, set by sdlc.
- List 713 stays first. This work takes no queue place before it and gets no bump.
- No Codex workers, for both units (nate, Dec 1 18:27 EST).
- Record each step with `progress_history.py` as usual, so the times can be compared.
- Record a step when you start each case and when its test passes (`case 1 start`, `case 1 done`, and so on), so the tokens of each case can be read.
- Commit each of the four cases as its own commit when its test passes.
- Send sdlc: the tip hash, the green log, and one line per case (cause, repair, test name).

## Measures (sdlc collects them)

nate, Dec 1 18:27 EST: "Token reduction is really the biggest goal here".
For each unit, first: tokens by kind (input, cache write, cache read, output), the total, one cost at the model's list prices, and the tokens of each case.
Then: work time (brief to green tip, without build line waits; nate: "Not penalized"), total time, time from brief to tip (code done, direct tests green); time of the queued run; usage; number of tool calls; test result; sdlc's review of the diff.
Only the better tip goes to the merge line. The other branch is removed after the result.
