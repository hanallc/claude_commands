# Behavior check before landing

The check finds existing tests that a commit alters or removes. It adds no marks to tests.

Run `scripts/lib/py scripts/production/behavior_check.py find --repo CHECKOUT --base BASE --commit COMMIT` to see the test changes. The command prints the key and each test's old and new text.
The `find`, `run`, `check`, and `status` commands compare the result of `git merge-base BASE COMMIT` with COMMIT.

The finder reads Python test functions and Rust functions with test attributes. It skips new tests and tests that move with the same text.
It includes the attributes of enclosing Rust modules in the test text.

The key hashes the origin identity, the changed files, and the old and new test text.
Each changed file contributes its path, its old and new Git modes, and its old and new Git object IDs.

`land_main.py` and direct checkpoint pushes read the default branch from origin.
They check default-branch pushes against the fetched tip.
The legacy direct-main gate checks from the merge base to the checkpoint before it merges.
Promotion checks behavior once for a new default-branch tip before it moves live main or pushes the commit.
The PR script checks the range from the merge base to the PR head.
It reads the head and base again before merge and supplies the checked head to GitHub.

## Public names in Hana

Under the main push lock, `land_main.py` checks new plain `pub` declarations in Hana libraries before it pushes `refs/heads/main`.
The push requires the same remote tip that the check used.
One Git tree comparison finds changed paths. Git reads the manifests and candidate Rust files in batches.
The check compares names by crate, kind, and name. Fields and methods include the parent type.
The check includes `pub use`, `pub mod`, and test-build items in library source.
It accepts moves within a crate and renames to a type name ending in `Error` within the same crate.

Name each declaration in a Studio Approval ask's What.
Use backticks around `crate kind name` or `crate kind Parent::name`.
The check requires Nate's saved Studio Go, a saved yes record, or an entry in `scripts/lib/public_items_start.toml`.
Nate gives the yes in the dwight tab, or on the Review, List or Mockups page. He types nothing more for a page yes.
After the yes, dwight or the producer runs
`~/.claude/scripts/lib/py ~/.claude/scripts/review_links/public_yes.py record --names-file <file> [--source <source>]`.
The names file holds one name a line in the check form. `--at <ISO time with zone>` selects a past yes.
`--source` takes a session id, a List item such as `L2615`, a picture id, or a record path. The caller's session is the default.
For a List item, the tool reads the List record and each staff question filed on the item, found by the `filed_exchanges` source key.
So a yes saved only in the staff question record counts, as in List 2615. A picture id selects the List item of the picture.
`behavior_request.source_words` reads the words: typed prompts with a prompt record line, List page Tell feedback, Mockups page answers, and Review page answers.
The tool refuses a question, a part yes, no yes word, and a prompt not in the prompt record.
A part yes holds a word such as "but", "rename", "next", "skip" or "more" in any line. It refuses the whole prompt.
Otherwise the tool reads each line. One line that is a clear yes makes the prompt a yes.
A line is not a clear yes when it holds a question mark or a question word, for example "what", "does", "mean", "should" or "concern".
So "approved" in one line and a question in the next line is a yes. A question in the next line can be about the same item, so dwight reads the prompt before he runs `record`.
The text that Nate saw must show each name.
In a session, that is the assistant text before the yes. It starts after the last earlier clear yes, so it holds a question of Nate and its answer.
In a saved record, each answer keeps only the text it answers (`behavior_request.source_answers`): a Mockups answer the texts of its picture, a List question answer the words of the question, a List page Tell the item text, and a staff question answer its own fields.
A refusal makes no record and tells dwight to ask Nate again.
Each record in `typed-yes` under the review root keeps the session or the source record path, the time, Nate's exact words and the names.
The check reads each source again, so a changed or hand-written record approves nothing.
Known limit: an agent can write the session record, and the prompt record covers only the prompt words, so the shown text before the yes is not chained.
A `pub use` can use an approval for a declaration of the same name and a different kind in the same crate.
Known limit: a session that holds the Studio page token can submit a Go as Nate.
Review of the start file is the guard for changes to the start approvals.
The check lists the crate, file, and declaration for each missing approval.
The stop message directs the caller to ask the item's producer to open an Approval ask that names each item.

The check counts only names that another crate can reach.
A `pub` item in a private module counts only when a `pub use` names it, its type, or one of its modules, or a glob `pub use` names one of its modules.
A member counts when its type is public in a reachable module or a `pub use` names the type, so an impl in a private module still counts.
A module file that no `mod` declaration reaches counts as reachable.
A library whose `crate-type` holds only `cdylib` or `staticlib` has no public names.
The check reads added public names. Dwight's review covers changed signatures, new trait impls, enum variants, and trait methods.
The check skips macro output.

## Behavior review records

A clear record names the saved reviewer reply.
The reviewer filters transcript files before parsing them and runs each command in one tool call without `write_stdin`.
For a `requested` finding, the reviewer quotes one source message.
If several messages contain relevant words, the reviewer quotes the newest message that sets the behavior.
The gate checks the finding for each changed test.
Source verification applies only to `requested` findings.
The check accepts typed Claude turns, sent List Tell feedback from Nate, and Nate's saved List or Question answers.
It also reads the words and time from Nate's Images answers saved on a linked List item.
It matches consecutive full sentences or lines and treats each run of whitespace as one space.
The check reports the date from the source. A `requested` finding needs a question if the source cannot prove the author or quote.
Status fails if it cannot read or parse the saved proof for a clear record.
For a Yes record, the gate reads the answer in the original question.

The reviewer gives a verdict for each `specified` finding.
Use `against` only when the change removes or changes behavior Nate explicitly asked for.
A refinement of a term Nate did not define, such as "history", does not warrant `against`.
The verdicts `against` and `unclear` need a question. The verdicts `follows` and `different` clear the finding.

The showrunner state root stores the records in `behavior_checks/`.
Each key has one state. The states are clear, waiting, invalid answer, Yes, and No.

Run `behavior_check.py run` with the same range before a land. Use the repository's `scripts/lib/py` launcher. Add `--production OWNER` to select the owner of a Review question.

1. If the range has no changed test, the command exits 0.
2. If the range has changed tests, the command starts an independent read-only review. Run the same command after the reviewer replies.
3. The command saves a clear record when no test needs a question. It lists each verified request with its test, quote, date, and source.
4. The command prints the evidence for findings that need a question. It includes requests with unverified quotes.
5. Send the finding to the unit named in `Ask UNIT (phase PHASE)`.
6. Ask the author to write the question and run the same command with `--question FILE`.
7. Run `behavior_check.py status --key KEY` to save the answer and its time. The command also accepts the original range.

`status` recovers a filed question if `run` stopped before it saved the local record.

The command traces each finding to the commit that last changed the test in the range.
If that commit is a phase merge, the command names its unit and phase.
For other commits, the command looks for a first-parent phase merge that brought in the commit.
If there is no such merge, it prints the commit hash and subject.
If the lookup fails, the command prints the range tip's hash and subject.
If the command cannot read the subject, it prints `Ask the author of COMMIT`.

Use the question template to write `ask`, `context`, `items`, `choices`, and `recommend` in the JSON file.
Include each finding's ISO date in the title or point.
Paraphrase Nate's words when needed. The review record and refusal output keep the exact quote.
Start one choice with `Yes (the change goes in` and the other with `No (the change stays out`.
Describe the result of each choice after its required start.
The command files one question per key with `blocks` urgency.
Once the command files the question, later runs track the answer without the file.

A retry starts a new review if the prior reviewer process ended before it saved a valid reply.
The collector reads the first word of the answer. It ignores letter case and punctuation at the end of that word.
If the Console review holds the question, the command prints the review's questions and failed rules.
Revise the JSON file and run the command again with `--question FILE`.
If the first word is neither Yes nor No, `behavior_check.py run` quotes the answer and the land stays refused.
A missing review, an incomplete review, a question without an answer, and a No answer stop the land. Review errors also stop the land.
