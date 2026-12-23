# typesafe

> **Status: IMPLEMENTATION PLAN — phased, direct-ready; approved by the user 2026-10-26.** A script that has TypeSafe's Jev score each hanadocs issue field, measured against the values the vault holds now, and then used by `/issue` to propose fields for a new issue.


## Source

2026-10-26 20:16 AST

research how to use typesafe - i want you to become a resource for other sessions on its use. your first task will be to create a script that will score each of the fields we use for issues - i want a plan for how it works first - so we can review it. also i want to use typesafe on creation of new issues so it can appropriately cateogorize fields for an issue. we'll need to come up with appropriate prompts and thresholds but for now i just want you to use the skill to research how to approach these - as well as search the web - and come up with a plan and let natedev know when the plan is ready to review

## Design — how the scorer works

### What the vault holds now

Measured 2026-10-26 on natedev's `~/rust/hanadocs`:

- 543 open issues. 96 of them are style-rule proposals (`tags: style`, `style_rule:` set). The style production writes those in bulk with fixed ratings and an empty body, so the scorer skips them.
- That leaves 447 open issues, 40 of them unrated, so about 400 rated open issues to measure against. Closed issues are never scored (Review decisions 3).
- 163 open issues have a body under 200 characters, so the title is almost all the state. The evaluation reports these as their own group.
- The values are skewed. Goal is `1 - Ship Hana` on 81% of rated issues, and urgency is one star on 86%.
- `area` has 118 values, and some are spelling variants of each other (`tool`/`tooling`, `ui`/`"[[ui]]"`). `category` is single-valued on all but 3 issues.
- Bodies carry Obsidian wikilinks that were added automatically (`[[tool]]`, `[[issue structure#example|example]]`). The model sees these as noise.
- An agent proposed each rating and the user confirmed it, in `/issue` or `/prioritize`. `/prioritize` also re-rates alignment and impact *against the other issues in a band*, while Jev rates each issue alone. So expect less agreement on alignment and impact in the score ≥ 20 band.

### What TypeSafe gives us

Jev answers typed questions about state we send. A **Noul** gives the probability that a statement is true. A **Choice** picks one option and gives a probability for each. A **Score** gives a probability for each described level, plus `score`, which is the probability-weighted mean. Jev reads each question alone: questions in one request cannot see each other's answers. Output is free, and input costs $0.042 per million tokens. The docs list these weak spots: counting, arithmetic, date comparison, large state full of detail that does not matter, a bias toward the first Choice option, and literal reading of the words. Confidence measures how concentrated an answer is. It is not a calibrated chance that the answer is right, so we calibrate on our own labels.

The governing rule, from the skill: **Jev makes the judgments, and code makes the decisions.** Each field is one or more atomic questions, and a table in code maps the answers to a star value or option.

### One request per issue

**State** (the same for every question in the request):

```json
{"issue": {"title": "...", "project": "hana_diegetic",
           "project_about": "one line: what this project is",
           "body": "body with wikilinks reduced to their display text"}}
```

- `project_about` comes from a table in `questions.py`, one line per project, written from each repo's README. It supplies facts Jev does not have, for example that `cargo-port` is a contributor tool and not the product.
- Never sent: the current ratings, category, area, rank, stage or dates. They are the labels, or they are noise.
- The body is capped at 24,000 characters, cut at a heading. Only a few issues reach the cap. The 32k-token limit for one question is far above it.

**Questions:**

| Field | Questions | Code's decision |
| --- | --- | --- |
| `backlog_goal` | One Choice over `ship_hana`, `find_collaborators`, `seek_investors`, `business_viability`, with each goal's definition from `prioritization goals.md` as its criterion. It is asked twice in the same request, in the listed order and in reverse, because Jev favors the first option. | Average the two distributions and take the top goal. If the two orders pick different goals, the answer is unsure. |
| `backlog_alignment` | Four Scores, one per goal: "How strongly does `issue` advance this goal: …?". The five rubric levels are each written as a situation. | Read the Score for the chosen goal. This is a speculative fan-out: the alignment question depends on the goal answer, and questions cannot see each other's answers. |
| `backlog_impact` | One Score: "How large is the benefit to Hana or its users once the work in `issue` is done?". Each level is a situation, and the criteria say not to count how soon or how hard the work is. | Median level (see below). |
| `backlog_urgency` | Four Nouls for evidence: `deadline_named` (a date or event the work must meet), `outside_cutoff` (an outside offer or opportunity that ends), `current_harm` (something broken now that harms users, data or other work), `blocks_planned_work` (other planned work cannot start). One 3-level Score for pressure: can wait / pressure building / pressing. | If no evidence Noul is above 0.7, stars = 1 + the pressure level, at most 3. If any evidence Noul is above 0.7, propose 4. **The tool never proposes 5**: five stars puts an issue at the top of the backlog, and a hard cutoff needs date math Jev cannot do. It flags "possible 5" instead. A Noul between 0.3 and 0.7 makes the answer unsure. |
| `backlog_effort` | One Score with the five XS–XL levels. Each level is a situation with two short examples taken from real issues. | Median level, always marked "check". Published studies find effort estimates from issue text weak: GPT2SP's gains came from an evaluation bug, and Deep-SE beat a median baseline in 8 of 42 cases. Phase 3 measures whether ours does better. |
| `category` | One Choice over the nine categories, asked in both orders. The criteria name the cases people mix up: an enhancement improves something that exists, while a feature adds something that does not; a refactor changes no behavior; research has a question to answer, while an idea is not yet actionable. | Top option after averaging. One category, matching 99% of the vault. |
| `area` | **A second request**, so the area list does not mislead the other questions. State: the issue plus `areas`, the normalized vocabulary (about 110 values). Questions: a Choice over the areas in two orders, plus a Noul: "Does one of the areas in `areas` name the part of the work `issue` is about?". | If the Noul is below 0.3, propose `unfiled` and show the top area as a hint. Otherwise take the top area. |

`project` is not scored: the `/issue` shorthand gives it. `depends_on` is not scored either. It links one issue to another, which means searching all the issues, and that is a separate tool.

### Reading the answers

- **The stored star value is the median level** of the Score distribution. The median minimizes absolute error, and the vault stores whole stars. The probability-weighted mean (`score`) is kept for ranking and for the evaluation.
- **Split answers.** Two levels that are not neighbors, each at 0.25 or more, mark the answer split. A split answer is always unsure.
- **Sure or unsure.** An answer is sure when the probability of its proposed level or option is at or above that field's threshold, nothing is split, and the two orders agree. Every field starts at 0.6. Phase 3 replaces these values with ones measured on a risk-coverage curve.
- Failed API calls raise errors. A failed call never becomes a value.

### Evaluation — the `compare` report

- **Labels:** the ratings of about 400 rated, open, non-style issues. A hash of each file name splits them, the same way on every run, into a 70% tuning set and a 30% held-out set. The held-out set is scored once, after tuning ends.
- **Ordinal fields:** exact match, within one star, MAE, quadratic-weighted kappa, ranked probability score and a 5×5 confusion matrix. Each is shown for the whole set, for title-only issues and for the score ≥ 20 band.
- **Choice fields:** accuracy, a confusion matrix, Brier score, and reliability by confidence bucket.
- **Ordering:** apply `renumber.py`'s score formula to the Jev stars, and report the Spearman correlation with the current `backlog_score`. The formula is imported, not copied. Ordering is what the ratings are for.
- **Risk-coverage table** for each field: at each threshold, the share of issues marked sure and the error rate among them. Choose the lowest threshold that meets that field's error target on the tuning set, then check it on the held-out set.
- **Repeat check:** score the tuning set twice and report how often a value changes. The TypeSafe self-consistency cookbooks show small changes between runs.
- **Disagreement list:** for each field, the 20 issues with the largest gap between Jev and the vault, with title and both values. Some of these will be wrong labels and not wrong answers. The user reads them.

### Using it in `/issue`

`score_issues.py propose --project <short> --title … --body …` prints one line in `/issue`'s existing format, for example `goal 1 - Ship Hana · alignment ⭐⭐⭐ · impact ⭐⭐⭐ · urgency ⭐ · effort ⭐⭐ (check) · category feature · area rendering`. A field that is unsure shows its top two values. `/issue` step 4 uses this line as its proposal, and the user still confirms in one reply, as now. A proposal filed by a unit puts the same line on its `Proposed ranking:` line. If the API fails, `/issue` says so and proposes the values itself, as it does today. Only the fields the user approves after Phase 3 use Jev. The others stay with the agent.

### Code layout

- New folder `scripts/issue_score/`, Python standard library only, like the rest of the repo. The HTTP API is one POST, so the client uses `urllib` with backoff on 429/529, not the SDK. That avoids a virtualenv, which no checkout here has.
- The model is pinned to `jev-1.14.0`, not the `jev-latest` alias, because the thresholds are tuned against one version. Each result records the model that answered.
- All question wording, criteria, option names, thresholds and project lines live in `questions.py`. That file is the one people audit and edit.
- A spend ledger, `~/.local/state/issue-score/spend.jsonl`, logs each request's input tokens and cost. The client refuses a request once the total reaches the cap, `BUDGET_USD = 20.0` in `questions.py`.
- Results go to `~/.local/state/issue-score/`: one JSONL line per issue per run, holding the exact request payload, every probability and the model ID, so any case can be rerun. A run reuses a cached result when the issue text, the question set version and the model are unchanged.
- The tool never writes to the vault. Ratings change only through `/issue` and `/prioritize`, with the user's confirmation, as now.

### Cost, key, data

- One full pass is about 450 issues × about 4k input tokens (state plus about 25 questions) × 2 requests, or about 3.6M tokens. That costs about $0.15. Phase 3 tuning should stay under $5.
- The key is already on both machines, encrypted at `~/.config/typesafe/token.gpg` (nixos a289e23, `modules/common/typesafe.nix`). Every live call runs as `with-typesafe <cmd>`. That nixos command decrypts the key through gpg-agent and sets `TYPESAFE_API_KEY` for that one command only. The scorer reads only that variable. No code, log, payload or message reads, prints or stores the key. If the variable is missing, the scorer stops with an error that names `with-typesafe`. If gpg-agent is cold, `with-typesafe` fails, and the user runs `github-warmup`.
- The data sent is the title and body of each non-style issue, including the business, investor, legal and financial notes. TypeSafe states that it does not train on requests. Zero data retention is offered only on enterprise plans.

### Questions for the user (needed before Phase 1's live call)

1. A go to send issue titles and bodies to TypeSafe on a standard plan. The key is in place.
2. A budget for experiments. The proposal is $20, about four times the expected need.
3. A human baseline. Answered in Review decisions 4: a blind preference test.

### Review decisions (the user, 2026-10-26, /adhoc_review)

1. **Data: send all of it.** The title, project and body of every non-style issue may go to TypeSafe on a standard plan, business, investor and legal notes included. The user added: "we did create a bunch of proposals at a deafult level (which is still happening because we don't have jev in use yet) so we can't use those to determine anything". Default-rated proposals are therefore not labels, and they are left out of tuning and evaluation.

   The style unit's answer (2026-10-26) fixes the label filter in `vault.py`:
   - No code writes defaults into frontmatter. A style proposal is filed with the five fields empty and a `Proposed ranking:` body line. That line comes from a formula in `scripts/style/style_proposals.py` (`proposed_ranking()` ~:204, `project_goal()` ~:189):
     - goal: the project's most common goal among open non-style issues, falling back to `1 - Ship Hana`;
     - alignment ⭐⭐;
     - impact ⭐ for a rename, ⭐⭐ otherwise;
     - urgency ⭐;
     - effort ⭐ for ≤ 3 findings, ⭐⭐ for ≤ 15, ⭐⭐⭐ for more.
   - The `stars` verb of `scripts/production/proposal_issue.py` writes the five fields when the user confirms a proposal on review, and deletes the line. Empty fields plus a `Proposed ranking:` line mean not rated.
   - All 86 rated style issues match the formula exactly. Frontmatter cannot tell an accepted proposal from a copied default.
   - **Rule:** a style issue (`style_rule:` or `style_rules:` set) is a label only when its values differ from the formula. Every other style issue is left out.
   - A non-style issue with a `Proposed ranking:` line is unrated (12 open now): its values are the filer's judgment, not yet confirmed. Non-style proposals rated through `stars` (tool-based-ui, research-unit and others) were confirmed by the user, so they count as labels.
   - The user, after this answer: "once we get jef working - we should apply it to the defaulted and missing - and in fact i want to reassess all of our issues in case i like jev's categorization better". So the plan adds a reassessment phase (Phase 6) that scores every open issue, including style issues, issues with default ratings and unrated issues. Style issues need their own state, built from their rule fields because their body is empty.
2. **Budget: $20.** The user: "i am happy to add $20 to jev". The scorer keeps a running total from each response's `usage.input_tokens` at $0.042 per million. It stops before a request that would pass $20, and asks the user before it spends more.
3. **Open issues only.** The user: "we only need to score open issues - not closed". `score`, `compare` and `reassess` read open issues only, and closed issues are not labels either.
4. **Baseline: blind preference.** The user: "blind preference for our teating". In Phase 3, about 20 held-out issues where Jev and the vault disagree are shown to the user. Each issue shows its two values as A and B, in random order, with no label saying which is Jev's. The user picks A, B or same. The share of picks for Jev decides how far the reassessment trusts Jev. This replaces the blind re-rating.
5. **Plan approved.** The user: "approve" (2026-10-26). `/unit:direct` starts at Phase 1.

### Resource for other sessions

`typesafe-unit` stays on to answer other sessions' TypeSafe questions. Phase 7 writes `docs/typesafe.md` so the knowledge outlasts this session: how to run a command under `with-typesafe`, how to reuse the client, the `questions.py` pattern, and the measured lessons from Phase 3. Those lessons cover which wordings won, the order-bias results, threshold values, and where Jev was wrong.

## Delegation Context

- **Project:** `~/.claude` — the user's Claude Code configuration; this unit adds `scripts/issue_score/`, a TypeSafe-backed scorer for hanadocs issue fields.
- **Project started:** 2026-10-27T00:44:08.723+00:00
- **Stack:** Python ≥ 3.11, standard library only, run through `~/.claude/scripts/lib/py`; TypeSafe HTTP API `POST https://api.typesafe.ai/v1/systemone`, model `jev-1.14.0`; schemas at `https://api.typesafe.ai/openapi.json` and `https://docs.typesafe.ai/api/system-one.md`.
- **Layout:**
  - `scripts/issue_score/` — new: `client.py`, `vault.py`, `questions.py`, `decide.py`, `evaluate.py`, `score_issues.py` (CLI), `test_*.py`, `fixtures/`
  - `commands/issue.md` — `/issue`; step 4 gains the `propose` call (Phase 5)
  - `docs/typesafe.md` — new guide (Phase 7)
  - `pyrightconfig.json` — one execution-environment entry for `scripts/issue_score`
- **Key files:**
  - `~/rust/hanadocs/issues/*.md` — issues; `vault.load_scoring_issues()` scores open issues, style-rule issues included (the owning repository's rule text resolves through the feature-log registry); skip directories. Only `apply_labels.py` writes issue frontmatter, and only values the user approved
  - `~/rust/hanadocs/prioritization goals.md` — goal definitions, the goal Choice criteria
  - `~/rust/hanadocs/issue structure.md` — category definitions and the star rubric
  - `commands/issue.md` — the rubric levels for alignment, impact, urgency and effort (step 4)
  - `scripts/prioritize/renumber.py` — score formula (lines ~420–436: `4*(alignment-1) + 3*(impact-1) + URGENCY_BONUSES[...] - (effort-1) + goal bonus`); imported by `evaluate.py`, never copied
- **Test lanes:** `scripts/issue_score/test_*.py`; tests never call the live API, they replay recorded responses from `scripts/issue_score/fixtures/`
- **Build:** none
- **Test:** `HERDR_BIN=/nonexistent/herdr python3 scripts/production/gate.py --repo . --tests-only`
- **Lint:** `basedpyright scripts/issue_score` — pass is its `0 errors, 0 warnings` line
- **Invariants:**
  - The scorer never writes inside `~/rust/hanadocs`.
  - A failed API call is an error, never an answer.
  - Question text, criteria and option names live in `questions.py`; the numbers live in `config/issue_score.conf`.
  - Current field values are never sent in the state.
  - Live API calls only after the user's go (Questions for the user 1–2), only within the budget, and always as `with-typesafe <cmd>`.
  - The key is never read, printed, logged or stored. Code sees it only as `TYPESAFE_API_KEY` in its own environment.

## Phases

### Phase 1 — client, state and questions; the `score` command  · status: done

#### As-built

- `score_issues.py score [--only glob] [--limit N]` scores open non-style issues, 8 workers at a time. Each issue gets a main request and an area request. The run writes one JSONL line per issue to `~/.local/state/issue-score/runs/<run-id>.jsonl` and prints that path.
- A result line holds `issue_path`, `content_hash`, `question_set_version`, `model`, both `payloads`, all `answers` and `decided_fields`. A failed issue writes `{"issue_path","error"}`. `score()` returns `ScoreRun(result_path, failure_count)`; `main` exits 1 on any failure.
- The cache reuses a line when (path, content hash), `QUESTION_SET_VERSION` and model all match. The hash covers title, project, body and the area vocabulary, never labels. A partial last line from a killed run is ignored.
- `BudgetExceeded` stops the run: no new batch starts, and finished lines stay.

**Files:**
- `scripts/issue_score/client.py` — `system_one`, response `TypedDict`s (`NoulAnswer`, `ChoiceAnswer`, `ScoreAnswer`, `Usage`, `Response`), `TypeSafeError`, `BudgetExceeded`, spend ledger and reservations
- `scripts/issue_score/questions.py` — all question wording, `PROJECT_ABOUT`, constants, `main_questions()`, `area_questions(areas)`
- `scripts/issue_score/decide.py` — median, split, two-order Choice average, urgency table, `decide_answers`
- `scripts/issue_score/vault.py` — `Issue`, issue loaders, `clean_body`, `normalize_area`, `area_vocabulary`, `build_state`
- `scripts/issue_score/score_issues.py` — the command line and `score` subcommand
- `scripts/issue_score/test_*.py`, `fixtures/*.json` — client, questions, decide, vault and command tests on recorded responses
- `pyrightconfig.json` — an entry for `scripts/issue_score`
- `scripts/production/merge_gate.py` — `issue_score` in `TEST_SUITES` (`test_merge_gate` `EXPECTED_SUITES` matches)

**Binds later work:**
- `client.system_one(state, questions, model=MODEL, *, ledger_path=SPEND_LEDGER) -> Response`. The key comes only from `TYPESAFE_API_KEY`; missing gives `TypeSafeError("TYPESAFE_API_KEY not set: run under with-typesafe")`. It retries 429/529 at most 5 times. The budget is the `spend.jsonl` ledger plus byte-bounded reservations in `spend.pending.json` under an fcntl lock. A reservation persists after a killed process (fail closed). Over budget raises `BudgetExceeded`. `score` puts the ledger at `<state_dir>/spend.jsonl`.
- `questions.py` holds all wording, `QUESTION_SET_VERSION` (`"2"`), `MODEL` (`"jev-1.14.0"`), `BUDGET_USD = 20.0`, `THRESHOLDS` (0.6 each), `EVIDENCE_PRESENT` 0.7 / `EVIDENCE_ABSENT` 0.3, `SPLIT_PROBABILITY` 0.25, `BODY_CHARACTER_LIMIT` (24,000). Production question names are fixed: `goal`/`goal_reverse`, `category`/`category_reverse`, `impact`, `effort`, `pressure`, `alignment_<goal>`, the 4 urgency evidence Nouls (`deadline_named`, `outside_cutoff`, `current_harm`, `blocks_planned_work`), and `area`/`area_reverse`/`area_fits`.
- `decide.decide_answers(main, area) -> dict[str, FieldDecision]`; `FieldDecision(value, confidence, certainty, split, check, possible_five, probabilities, hint)`. Urgency evidence > 0.7 gives 4 with `possible_five` and probabilities `{"4": confidence}`; urgency never returns 5. `area_fits` < 0.3 gives `unfiled`, keeps the top area as `hint`, and takes certainty from 1 − fits.
- `vault.load_open_issues()` returns open non-style issues. `vault.load_rated_issues() -> RatedIssues(issues, skipped)` gives each skip a reason (not open, unconfirmed Proposed ranking, missing or invalid ratings, style ratings match proposal formula). `vault.build_state(issue)` raises on an unknown (non-canonical) project. Labels are never in the state.

**Gotchas:**
- `EFFORT_LEVELS` examples name open issues (enum variant index, NonZeroSize) that are in the evaluation set.
- A version-titled issue (for example "0.20.0 …") fires `deadline_named`, so it gets urgency 4 with `possible_five`.
- Category leans feature/research where the vault says enhancement.
- 9 style issues pass as labels, because their values differ from the style formula on current counts.
- A live run of 5 issues cost about $0.0019; the whole vault costs about $0.17.

### Phase 2 — the `compare` report  · status: done

#### As-built

- `score_issues.py compare <run-id> [--split tune|holdout|all] [--repeat <run-id>]` calls `evaluate.compare(run_id, *, split="all", repeat_run_id="", issues_dir, state_dir, goals_path) -> Path`. It reads only saved run lines and current vault labels, never the API, and writes `~/.local/state/issue-score/reports/<run-id>-<split>.md`. It refuses a state dir inside the vault.
- `evaluate.split_for(filename)` gives tune when `sha1(filename) % 10 < 7`, else holdout; `in_split(filename, split)` applies it. `score` gains `--split` (default `all`), so a tune run sends no holdout issue, and `--fresh`, which skips the cache read but still writes results.
- The header counts scored, failed and unscored eligible issues; the title says "partial" when any issue failed or is unscored. Labels and `backlog_score` come from `vault.load_rated_issues()` at compare time.
- Groups: all, title-only (cleaned body under 200 characters), and `backlog_score` ≥ 20. Ordinal fields get exact, within one, MAE, quadratic-weighted kappa, RPS normalized by K−1, and a confusion matrix. Choice fields (`backlog_goal`, `category`, `area`) get accuracy, confusion, Brier (sum over classes) and reliability in 5 confidence buckets. Each group gets the Spearman correlation between `renumber.calculate_score` on the Jev stars and the current `backlog_score`. A metric with no defined value prints its `UndefinedMetric` reason.
- After the groups: a risk-coverage table per field at thresholds 0.40–0.95, the 20 largest disagreements per field, and with `--repeat` a per-field change rate over issues whose hash, question version and model match.
- Probability metrics read the question answers in `answers`, never `decided_fields.probabilities`. Urgency RPS uses the `pressure` Score. Urgency 4 from evidence and a derived `unfiled` area get exact match only (`ExactMatchOnly`). Alignment reads `alignment_<goal>` for the decided goal, at the lower of its own and the goal confidence. Split answers, two-order disagreement and urgency evidence between 0.3 and 0.7 stay unsure at every threshold.
- Baseline run `20261027T085930.573291Z-970cbc23` (tune, 330 issues, 0 failures, $0.12; 317 scored after 9 effort examples and 6 style issues are excluded): goal 96%; urgency 77% exact but kappa 0.08; category 68%; impact 54% (within one 96%); effort 52% (91%); alignment 51% (92%); area 47%; composite Spearman 0.55.

**Files:**
- `scripts/issue_score/evaluate.py` — `Split`, `split_for`, `in_split`, the metric functions (`confusion_matrix`, `quadratic_weighted_kappa`, `ranked_probability_score`, `brier_score`, `spearman`), `FieldObservation`, `ExactMatchOnly`, `UndefinedMetric`, `compare`
- `scripts/issue_score/records.py` — the run line shapes (`RequestPayload`, `ScoredIssue`, `FailedIssue`, `ScoreRun`) and the one `STATE_DIR`; `score_issues.py` and `evaluate.py` import them
- `scripts/issue_score/score_issues.py` — the `compare` subcommand; `score --split` and `--fresh`
- `scripts/issue_score/questions.py` — `EFFORT_EXAMPLE_STEMS`
- `scripts/issue_score/vault.py` — `Issue.is_style`; `LABEL_FIELDS` includes `backlog_score`
- `scripts/issue_score/test_evaluate.py`, `test_score_issues.py`, `test_questions.py` — hand-computed kappa, RPS and Spearman cases; `--split` and `--fresh` cases

**Binds later work:**
- `questions.EFFORT_EXAMPLE_STEMS` is a frozenset of 10 exact open vault filename stems. `compare` excludes these by `issue.path.stem`, and also excludes admitted style issues, which it lists for review. The baseline run had these issues in its prompt, so they stay excluded from every comparison with it, also after the `EFFORT_LEVELS` examples change.
- `unfiled` has two meanings. It is a real vault area (4 issues) and so an ordinary Choice option. It is also the derived fallback when `area_fits` < `EVIDENCE_ABSENT`. Only the derived one is exact-match only.
- The baseline to beat is run `20261027T085930.573291Z-970cbc23`. Area and category are the weakest fields. The 1-star majority inflates urgency exact match; judge urgency by kappa and the 4–5 rows.

**Gotchas:**
- `renumber.py` imports `writer_lock` by bare name, so `evaluate.py` inserts `scripts/prioritize` into `sys.path` once (guarded) before it imports `renumber`.

**Ruled out:**
- Effort-example exclusion by title text: substring matches select the wrong issues; exact filename stems replace it.

### Phase 3 — tune wordings and thresholds; the user's review  · status: done

#### As-built

- `questions.py` holds the tuned wordings at `QUESTION_SET_VERSION` "3" (adopted wordings in `fixtures/adopted_wordings_v3.json`). `THRESHOLDS` maps each field to a named outcome, never a nullable number: `Supported(threshold)`, `Unsupported` (no threshold meets the error target, or sure coverage is zero; the field is agent-only) or `ReportOnly`. Goal, impact and alignment are `Supported(0.40)`; category is `Supported(0.90)`; area is `Unsupported`; urgency and effort are `ReportOnly`.
- `JEV_FIELDS` = `backlog_goal`, `backlog_impact`, `backlog_alignment`: the user's verdict after the blind preference test, 2026-10-29.
- One sure predicate in `decide.py`; `evaluate.py` risk coverage calls it, sweeps one field's threshold and holds every other field at its `THRESHOLDS` value. Split answers and Choice orders that disagree stay unsure at every threshold.
- `compare <candidate> --baseline <run-id>` judges both runs on one cohort: the issues eligible in both, the same labels read once, `HISTORICAL_EFFORT_EXAMPLE_STEMS` excluded from both. That set is never empty.
- `experiment.py` asks wording variants as `<name>__<variant>` questions in one request over one state, and maps each back to its production name before `decide`. A variant file replaces whole questions by production name, and a variant must keep the production option set.
- `score_issues.py blind <run-id> --count 20` writes an A/B sheet of held-out disagreements across fields, shuffled by a recorded seed, with the key in a separate file. `blind-score <sheet>` reports the Jev, vault and same shares per field.
- Held-out result: goal, impact and alignment pass; category at 0.90 fails (error .15). Blind result: Jev 12, vault 8.

**Files:**
- `scripts/issue_score/questions.py` — wordings, `THRESHOLDS`, `JEV_FIELDS`, `QUESTION_SET_VERSION`, `HISTORICAL_EFFORT_EXAMPLE_STEMS`
- `scripts/issue_score/decide.py` — threshold outcome type and the shared sure predicate
- `scripts/issue_score/evaluate.py` — risk coverage through the shared predicate; one cohort
- `scripts/issue_score/experiment.py` — variant questions in one request, mapped back to production names
- `scripts/issue_score/blind.py` — blind sheet, key and tally
- `scripts/issue_score/records.py` — variant runs and the blind key
- `scripts/issue_score/score_issues.py` — `blind`, `blind-score`, `compare --baseline`, `--variants`

**Binds later work:** **`/issue` proposes with Jev** and **reassess every open issue** read `JEV_FIELDS`; `test_questions.py` pins it, and it grows only on the user's verdict. **area and category definitions; route unsure answers to the user** re-tunes the category and area thresholds.

**Gotchas:**
- The derived `unfiled` fallback (`area_fits < EVIDENCE_ABSENT`) and a Choice pick of the real area `unfiled` differ by the decision's origin, never by the value string.
- A cache hit recomputes decisions under the current policy.
- Area options carry no definitions, and each project has its own area names, so a variant file cannot express a defined-area variant; that needs code.
- Feature, enhancement and research are the main category confusion.

**Ruled out:** Jev proposes category at 0.90 — held-out error .15.

### Phase 4 — area and category definitions; route unsure answers to the user  · status: done

#### As-built

- `~/rust/hanadocs/conf/issue-areas.md` holds one draft definition line for each of the 116 areas in the global vocabulary, as a table `area | definition | issues`. The definitions are drafts that the user can correct. The file is outside `issues/`, which the prioritize and dailies scripts scan.
- `vault.load_area_definitions()` reads the file read-only. It accepts the table with or without outer pipes. A missing file, or a file with no usable definitions, raises `ValueError` that names the path. An area with no line keeps the name-only option text.
- `area_questions(areas, definitions)` uses each definition as the option criteria of that area, and keeps the production option keys. `content_hash(issue, areas, definitions)` puts the definitions in the cache key. Both functions take the definitions as required arguments.
- `THRESHOLDS["area"]` is `Supported(0.90)` and `QUESTION_SET_VERSION` is "4". Category stays `Supported(0.90)` with the Phase 3 criteria, and stays agent-proposed.
- The risk-coverage report names, for each field, the share taken (sure) and the share routed to the user (unsure).
- Tune split: area accuracy .51 -> .67; at 0.90 the error is .083 and 38% is taken. Held-out run `20261029T125753.317576Z-3ac444e7` against the v3 held-out run `20261027T113121.673734Z-77e4d5ef`: area accuracy .49 -> .67; at 0.90 the error is .091, with 39% taken and 61% routed to the user. Category error at 0.90 is .15.

**Files:**
- `~/rust/hanadocs/conf/issue-areas.md` — draft area definitions (vault file)
- `scripts/issue_score/vault.py` — `AREA_DEFINITIONS_PATH`, `load_area_definitions`
- `scripts/issue_score/questions.py` — defined area options, area threshold, version
- `scripts/issue_score/score_issues.py` — loads the definitions for scoring; definitions in `content_hash`
- `scripts/issue_score/evaluate.py` — taken and routed shares in the risk-coverage report
- `scripts/issue_score/experiment.py` — states its definitions explicitly

**Binds later work:** **`/issue` proposes with Jev** and **reassess every open issue** load the definitions with `vault.load_area_definitions()` and pass them to `area_questions` and `content_hash`. A definition edit changes the hash of every issue, so a run scored before the edit is stale. Area joins `JEV_FIELDS` only after the user approves the drafted definitions.

**Gotchas:** `THRESHOLDS["area"]` is calibrated on the defined options. Scoring with name-only options takes answers under an uncalibrated wording, so the loader fails loudly and never falls back to an empty mapping.

**Ruled out:** sharper feature, enhancement and research criteria in `CATEGORIES` — they lowered category accuracy on the tune split (.74 -> .71).

### Phase 5 — `/issue` proposes with Jev  · status: done

#### As-built

- `score_issues.py propose --project <short> --title <t> [--body-file <f>]` runs `propose(project, title, body="", *, issues_dir, state_dir, model, area_definitions_path) -> str`. It reuses `_score_issue` and `decide_answers` unchanged. It exits 0 on success, and exits 2 with the error on stderr on `TypeSafeError`, `OSError` or `ValueError` (unknown shorthand, definitions-file error, API failure, unreadable body file).
- The first output line has one top value per field (`_ranking_field`), with flags. An `Alternatives:` line follows when any field is unsure, with its top two values (`_proposal_field`).
- Flags: `unsure`, `split`, `check` (effort), `possible 5` (urgency), `hint: <area>` (the derived `unfiled` fallback only, told apart from a real `unfiled` pick by the decision's origin), and `agent proposes` for each field not in `JEV_FIELDS`, which `propose` reads at call time.
- `PROJECT_NAMES` maps the 18 `/issue` shorthands to canonical projects before `vault.build_state`.
- `GoalState = ResolvedGoal | UnresolvedGoal` over `GoalCandidate(goal, alignment)`, built by `_proposal_goal(main, decisions)`. Each candidate carries the alignment from its own `alignment_<goal>` answer, so the user's pick of an unsure goal needs no second call.
- `commands/issue.md` step 4 runs `propose` under `with-typesafe` and uses its values for `JEV_FIELDS`; the agent proposes the rest, and every field on exit 2. A unit proposal puts only the first line on `Proposed ranking:`, with unsure choices on `Alternatives:`.

**Files:**
- `scripts/issue_score/score_issues.py` — `propose`, `PROJECT_NAMES`, the goal state, the formatters, the `propose` subcommand
- `scripts/issue_score/test_score_issues.py` — propose tests, including a `proposals_table.proposal_score` regression on the ranking line
- `scripts/issue_score/fixtures/proposal_expected.txt` — the pinned two-line output
- `scripts/issue_score/fixtures/proposal_unsure_goal.json` — an unsure goal whose two candidates have different alignments
- `commands/issue.md` — step 4 and the unit-proposal line

**Binds later work:** **reassess every open issue** reuses `_proposal_goal`, `_proposal_field` and `_ranking_field` for its review rows. If area joins `JEV_FIELDS`, the pinned `(agent proposes)` text changes.

**Gotchas:**
- `scripts/production/proposals_table.py` counts every star on a `Proposed ranking:` line. Alternative values there corrupt the queue score (16, or -inf on an unsure goal).
- `PROJECT_NAMES` copies the shorthand table in `commands/issue.md`, and a test pins a third copy. A shorthand added only to `/issue` makes `propose` exit 2, so the agent proposes every field with no test failure.
- `~/.claude` main runs `propose` with a loader that reads only the three-column area table. A two-column vault table makes every `/issue` call exit 2 until the loader that reads both forms reaches main.

**Ruled out:** unsure alternatives inline on the ranking line — they break the star count in `proposals_table.py`; changing `proposals_table.py` — another unit owns it.

### Phase 6 — reassess every open issue  · status: done

#### As-built

- `score_issues.reassess(run_id, *, issues_dir, state_dir, area_definitions_path, rules_dirs, goals_path) -> Path` rebuilds decisions from a saved run's raw answers under the current policy. It writes only review files, and refuses a `state_dir` inside the vault. A field is taken when it is in `JEV_FIELDS` and `decide.is_sure()` holds; all other fields go to the user, by `/prioritize` band ("Score >= 20", "Score 10–19", "Score < 10"). Unrated and default-rated issues sort first, then rated issues by largest difference. The score >= 20 group gets its own field table. Failed and unscored issues show in separate lists, and the title says "(partial)".
- Unrated and default-rated rows need agent values for every field not in `JEV_FIELDS`. `reassess` writes a blank form to `<run>-agent-proposals.json`. After the form is filled, a rerun gives each row a provisional score and band.
- `apply_labels.apply_labels(approvals_path, *, issues_dir, area_definitions_path, rules_dirs) -> list[Path]` reads `{"review_path": "...-reassess.json", "approvals": [{"issue_path", "fields"}]}`. It checks all approvals before it writes, edits only the approved fields among `backlog_goal`, the four ratings, `category` and `area` (template formats), and writes each file atomically. Refusals exit 2 on stderr: not an open issue in the review, duplicate approval, invalid value, area definitions changed, content hash changed (rescore needed), approved field changed since review.
- `vault.load_scoring_issues()` adds open style issues. `StyleInputs(rules, style_crate, finding_count)` holds a `RuleSummary(name, summary)` or `MissingStyleRule(name)` per `style_rule`/`style_rules` entry. Local rules resolve through `project_rule_roots()` (the feature-log registry), then `STYLE_RULES_DIRS`. These inputs are part of the cache key.
- `vault.load_project_names()` reads each shorthand's project from `~/rust/hanadocs/home-base/issues - <short>.base`; `propose` refuses a shorthand with no base file.
- `client._write_pending()` replaces the spend reservations file atomically (temp file, fsync, `os.replace`).

**Files:**
- `scripts/issue_score/score_issues.py` — `reassess` subcommand and review formatters; no `PROJECT_NAMES`
- `scripts/issue_score/apply_labels.py` — approved-field writer
- `scripts/issue_score/vault.py` — style inputs, both area table forms, `load_project_names`
- `scripts/issue_score/records.py` — `ReviewRow`, `Reassessment`, `AgentProposals` and routing types
- `scripts/issue_score/client.py` — atomic spend reservations write
- `commands/issue.md` — step 4 Area bullet names the `area` column of `conf/issue-areas.md` or "unfiled"
- `~/.local/state/issue-score/lessons.md` — the 116 -> 64 and 64 -> 62 area reruns (outside the repository)

**Binds later work:**
- `vault.load_area_definitions()` reads both `area | definition` and `area | definition | issues` tables (the `issues` cell is ignored) until "the TypeSafe guide for other sessions" rewrites the vault table to two columns and drops the three-column form and its `test_vault.py` case.
- `THRESHOLDS["area"]` and `JEV_FIELDS` are unchanged; "area threshold from the user's answer; run the reassess" sets them.
- `QUESTION_SET_VERSION` is "5" (area merge). A saved record with another version or hash goes to the failed list.
- Project names have one source: the vault base files. Add no second copy.
- `reassess` writes `reports/<run>-reassess.md`, `<run>-reassess.json` (the input `apply_labels` reads) and `<run>-agent-proposals.json`. The scorer never writes to the vault.

**Gotchas:**
- `reassess` uses the run's saved area vocabulary, not the live one, so an interrupted label batch still matches its review. A run with mixed vocabularies refuses.
- An area definition edit changes every content hash; `apply_labels` then refuses until a rescore.
- In the area table, a row whose column count differs from its header ends the table.

### Phase 6b — area threshold from the user's answer  · status: done

#### As-built

- `questions.py` has a `MinimumGap(gap)` threshold kind beside `Supported(threshold)`. `THRESHOLDS["area"]` is `MinimumGap(0.3)`, the one place the value lives; `area` is in `JEV_FIELDS`. The comment above it states the measurement: stored 62-area run `20261029T155801.891126Z-3015dbcf`, tune 21% to the user and 24.6% taken-wrong, held-out 19% and 25.3%.
- `decide.is_sure()` applies the gap to the top two averaged area probabilities (both option orders). When `area_fits` is below `EVIDENCE_ABSENT`, it compares `unfiled` (1 - fits) with filed (fits). The split and disagreeing-order guards still apply first.
- When area is unsure, `propose` shows Jev's top 2 areas as alternatives; the user confirms every value either way.
- `evaluate.py` sweeps and reports the gap rule (shares to the user and taken-wrong, held-out); a run recorded at 0.90 stays readable under its historical policy.
- `docs/typesafe.md` names `MinimumGap` where it lists the outcome kinds.

**Files:**
- `scripts/issue_score/questions.py` — threshold kinds, `THRESHOLDS`, `JEV_FIELDS`
- `scripts/issue_score/decide.py` — applies the gap rule
- `scripts/issue_score/evaluate.py` — gap sweep and report
- `docs/typesafe.md` — outcome kinds

**Binds later work:** area is Jev-proposed, so the reassess agent-proposals form no longer asks for area; sure area shows under Taken and unsure area shows Jev's top 2 to pick from.

**Gotchas:** the gap is measured on averaged probabilities over both option orders, never on one order's answer.

**Ruled out:** a top-probability threshold of 0.95 (sends about 70% of issues to the user); at equal load it gives the same error as the gap rule.

### Phase 6c — run the reassess; the user review and writes  · status: todo

**Depends on:** Phase 6b

#### Work Order

**Goal:** every open issue has a Jev proposal for each field in `JEV_FIELDS`, and the user reviews current values against Jev's and decides which to write. Split from Phase 6b on 2026-10-30.

**Spec:**
- Follow the reassess workflow in `docs/typesafe.md` (artifacts, snapshot, refusal recovery); do not copy it here.
- Run the full reassess: a fresh version-5 `score --fresh` run over every open issue, then `score_issues.py reassess <run-id>`.
- Readiness gate: `complete=True` proves only scoring coverage. Fill `<run>-agent-proposals.json` for every row that waits on agent values, and run `reassess` again until every row reaches band routing (`test_unrated_and_default_issues_require_agent_values_before_provisional_score_and_band` shows this step). Fill only the fields the form generates: area is Jev-proposed now and is not in the form, and adding it is refused. Present the review only when the run reports `complete=True` and every row's routing status is `ready`; failed or unscored issues never become rows. Only then give the user the review file.
- Record the user's approvals in an approvals file against that review's JSON snapshot, run `apply_labels.py`, then read back each written issue and check that its frontmatter holds the approved values.
- Run `apply_labels.py` and the read-back from a `git archive` export of `0d33026e3`, the tree that made the review snapshot. Phase 8 added the sent request state to `content_hash`. The current tree therefore refuses every snapshot row with "content hash changed; rescore needed". The old tree checks the same issue content with the same formula, so no rescore or second review is needed. A review snapshot made after Phase 8 uses the current tree.

**Files:**
- `~/.local/state/issue-score/` — the run, the review file and the approvals file (outside the repository)
- `~/rust/hanadocs/` — the approved frontmatter edits (outside the repository; absolute paths or `git -C`, never `cd`)

**Constraints from prior phases:**
- Phase 6 made the version-5 bump, so version-5 cache entries can exist now. The full reassess run uses `score --fresh` with no further bump (estimate about $0.20 for the vault). Before the run, read the current recorded and reserved spend against `budget_usd` in `config/issue_score.conf` (`questions.budget_usd()`), as `docs/typesafe.md` describes; the client refuses a call past the cap. Version-4 runs, `3015dbcf` included, are not reassess input.
- Live calls run as `with-typesafe <cmd>`; the key is never read, printed or logged.

**Workers:** none — the unit director runs the live score, the reassess, the user review and `apply_labels.py`.

**Acceptance gate:** a full reassess run on version 5 is within budget; the run reports `complete=True` and every row reaches band routing; in the review, sure area shows under Taken for the user to confirm and unsure area shows Jev's top 2 to pick from; the user has the review file; the values the user approved are written and read back.

### Phase 7 — the TypeSafe guide for other sessions  · status: done

#### As-built

- `docs/typesafe.md` (149 lines, STE) lets any session use TypeSafe without `typesafe-unit`: live calls as `with-typesafe <cmd>` and the data rule, client and `questions.py` reuse, question rules (the area `unfiled` fallback included), `/issue` and `score_issues.py propose`, score/compare/reassess with each `apply_labels.py` refusal and its recovery, spend and stale reservations, and the measured lessons. It sends anything it does not cover to `typesafe-unit`.
- The vault area table is a two-column `area | definition` table (hanadocs 8cfc18f4), with each area and definition text unchanged.
- `vault.load_area_definitions()` reads only the two-column form. Any other header gives a `ValueError` that names the path and the required header.
- `/issue` has no shorthand allowlist; a shorthand is valid when its base file exists.

**Files:**
- `docs/typesafe.md` — the TypeSafe guide for other sessions
- `~/rust/hanadocs/conf/issue-areas.md` — the two-column area table (vault file; `conf/` is the current place, not a permanent one)
- `scripts/issue_score/vault.py` — `load_area_definitions()` reads the two-column form only
- `scripts/issue_score/test_vault.py` — the three-column header is refused with the path and the required header
- `scripts/issue_score/test_apply_labels.py` — a duplicate approval is refused before any write
- `commands/issue.md` — names the vault base files as the only shorthand source

**Binds later work:** The guide names `THRESHOLDS` and `JEV_FIELDS` in `questions.py` and copies no values, so "area threshold from the user's answer; run the reassess" changes them with no guide edit. The area table has two columns, and the loader refuses a three-column header. Project shorthands come only from the vault base files (`vault.load_project_names()`); `commands/issue.md` holds no copy. A new canonical project also needs a `PROJECT_ABOUT` entry in `questions.py`.

**Gotchas:** The Mac vault is far behind origin. Its `conf/issue-areas.md` is an untracked copy of the published table, not a pulled file; a later pull can conflict with it. The guide's sure rule has one exception: below `EVIDENCE_ABSENT`, area becomes `unfiled` with confidence `1 - fits`, sure only when that passes the area threshold.

### Phase 8 — tunable values move to config  · status: done

#### As-built

- `config/issue_score.conf` holds 30 issue-scoring values, each with its meaning and a limit, at the same value as before the move. It includes the model, endpoint, budget and spend settings, the threshold and evidence numbers, the body limits, the retry and worker counts, the state and vault roots, and the report counts (`blind_sample_count`, `disagreement_count`, `reliability_bucket_count`).
- Each owning module reads its values at use through `scripts/lib/conf.py`. `questions.thresholds()` replaces the `THRESHOLDS` constant. Question text, criteria and option names stay in `questions.py`.
- `selection.UseConfiguredValue.CURRENT` is the named default that means "read the current config" in the domain APIs, in place of `None`.
- `content_hash` covers the exact request state that was sent. `_issue_judgments` hashes the state before either request, so a changed body limit misses the cache.
- One storage resolver serves `score`, `propose` and `experiment`. An explicit `state_dir` keeps `spend.jsonl` beside its run; no `state_dir` uses the configured state root and spend ledger. A resolved ledger or state path inside the vault is refused before any request.
- Tests set `CONF_DIR`. `test_config.py` pins every shipped key, its limit and its pre-move value, and checks that the readers see file edits without a reload.

**Files:**
- `config/issue_score.conf` — the 30 values
- `scripts/issue_score/selection.py` — `UseConfiguredValue`
- `scripts/issue_score/{questions,client,records,vault,score_issues,decide,evaluate,blind,apply_labels}.py` — the readers
- `scripts/issue_score/test_config.py` and the changed `test_*.py` modules
- `docs/typesafe.md` — names the config file and the readers

**Binds later work:** A value change is a user decision through `/tune`; a move with the same value needs no approval. Code that names `questions.THRESHOLDS` or `questions.BUDGET_USD` now calls `questions.thresholds()` or `questions.budget_usd()`. Scores made before this phase carry the old `content_hash` formula: the current tree misses their cache and `apply_labels.py` refuses their review rows.

**Gotchas:** `basedpyright` exits 3 in this repository because `.venv` is absent; the pass check is the `0 errors, 0 warnings, 0 notes` footer.

### Phase 9 — style scripts stop and time out with no signal handler  · status: done

#### As-built

- `scripts/style` has no signal handler, signal mask or signal disposition, tests included. `LintStopped`, `stop_signals_raise`, `signal_mask`, `STOP_SIGNALS`, `HELD_SIGNALS` and the `SIGALRM` split timer are gone.
- Lint: `style_sync.py` starts `lint_keeper.py` (`python -m scripts.style.lint_keeper`) in a new session with stdin and stdout pipes. The keeper owns the `style-sync-lint-*` folder and the standing checkout. It runs `verify.sh` with its output in a temporary file, reads the final Git status, and stops what remains of the verifier group when `verify.sh` exits. When the caller pipe closes, it stops the verifier group and adopted children, deletes the folder and releases the checkout. A stopped lint run ends by the default signal action.
- Split: `split_time_limit` yields a `SplitDeadline` on `time.monotonic()`. `bounded_split_measurement` forks a keeper in a new session; the keeper runs the scan and the ledger path lookup in a worker group, bounded by the deadline and by caller death, and deletes its `style-split-*` folder.
- `style_ledger.record_split_at(database, unit, split, *, deadline)` sets the busy timeout to the remaining time, opens `BEGIN EXCLUSIVE` (the ledger uses rollback journaling, so the lock covers insert and commit) and checks the deadline before commit. The commit result is the final result. `record_split(repo, unit, split)` writes with `BUSY_TIMEOUT_SECONDS`.

**Files:**
- `scripts/style/lint_keeper.py` — the lint keeper process.
- `scripts/style/style_sync.py` — lint caller: starts the keeper, prints and records the result.
- `scripts/style/style_plan.py` — split deadline, split keeper and worker.
- `scripts/style/style_ledger.py` — `record_split_at`, `record_split`.
- `scripts/style/test_style_sync.py`, `scripts/style/test_style_plan_split.py`, `scripts/style/test_style_ledger.py` — stop, cleanup and deadline tests.

**Gotchas:**
- A stopped lint run has no `128 + signum` exit and no `lint stopped by` text; a shell reads 143, 129 or 130.
- A deadline check with no time left, or a lock wait that reaches the deadline, raises `SplitTimedOut`; any other SQLite error keeps its own cause, and a commit that ends after the deadline reports success.
- A SQLite busy timeout given to `connect` applies again to each statement and to commit; bound a write with one absolute deadline.

**Ruled out:** a timeout raised after a durable commit; converting every late SQLite error to a timeout; capturing verifier output through a pipe, which a background child holds open.

### Phase 9r — repair change rows C552 and C426  · status: done

Source: the natedev showrunner, 2026-11-24 21:22 PST, after fault verdicts on two rows of this unit.

**Goal:** the TypeSafe guide meets its 150-line limit, and `score_issues.py blind --help` explains how to write and score a blind sheet.

**Spec:**
- `docs/typesafe.md`: 150 lines or fewer. Keep every fact.
- `scripts/issue_score/score_issues.py`: `blind --help` explains how to write a shuffled A/B sheet, set each pick to A, B or same, and score it with `blind-score`. `blind-score --help` names the sheet and the results file. Each argument has help text.
- Acceptance: `wc -l docs/typesafe.md` prints 150 or less; both help texts show the steps above; basedpyright on `score_issues.py` reads `0 errors, 0 warnings, 0 notes`; the `--affected` gate passes.
