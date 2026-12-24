---
description: Publish a Rust crate or workspace.
---

# Unified Release Command

Perform a release for any Rust crate or workspace project.

## Usage
- `/release` or `/release help` - Show this usage information
- `/release patch` - Release the next patch on this branch's line (main at `0.23.0-dev` with `0.22.8` published → `0.22.9`)
- `/release patch dry-run` - Rehearse patch release without mutations
- `/release X.Y.Z` - Release as final version (e.g., `0.18.0`)
- `/release X.Y.Z-rc.N` - Release as RC version (e.g., `0.18.0-rc.1`)
- `/release X.Y.Z dry-run` - Rehearse release without mutations

**Releasing a single package from a multi-crate workspace** (only when the workspace does NOT use coordinated `[[publish_phases]]` config):
- `/release <package> X.Y.Z` - Release only that crate (e.g., `/release bevy_lagrange 0.0.4`)
- `/release <package> patch` - Patch-bump and release only that crate
- `/release <package> X.Y.Z-rc.N` - Release only that crate as an RC
- `/release <package> X.Y.Z dry-run` - Rehearse a single-package release without mutations

**Releasing several packages in one run** (same workspace rule):
- `/release patch <package> <package>...` - Patch-bump and release each named crate, in `publish_order` order
- `/release <package>@X.Y.Z <package>@X.Y.Z...` - Release each crate at its own version
- `/release X.Y.Z <package> <package>@X.Y.Z dry-run` - Mix both forms; a bare package takes the run's version

The package token is optional and identified by name — any argument that is not `help`, `patch`, `dry-run`, or a version. Argument order does not matter. Without it, the whole workspace releases together (unchanged). In single-package mode the release branch is `release-<package>-<version>` and the tag is `<package>-v<version>`, so single-package releases never collide with whole-workspace ones.

**Releasing from a non-`main` branch**: When the current branch is not `main`, the branch alone can't say whether it's a hotfix or an isolated release, so STEP 1 asks which mode applies:
- **Hotfix mode** — a fix branched off an old release tag. Finalizes and publishes from the current branch, then cherry-picks the fix back to main (STEP 12). The branch is a fire-and-forget record.
- **Isolated branch release** — the current branch is the future mainline (e.g. a Bevy-update branch you'll merge to main yourself later). Runs the full normal-mode sequence rooted on the current branch in place of main: finalizes there, cuts a `release-X.Y.Z` snapshot off it, publishes, then restores `[Unreleased]` and bumps the branch to the next `-dev`. **Main is never touched and nothing is cherry-picked.**

**If `$ARGUMENTS` is empty or `help`**: First read `.claude/config/release.toml` if it exists and display the progress checklist (with config-aware sub-items), then display the usage block above, then stop. Do not proceed with any release steps beyond displaying the checklist and usage.

## Dry-Run Mode

When `dry-run` is present in `$ARGUMENTS`, set `${DRY_RUN_FLAG}` to `--dry-run` (otherwise empty string).

**All mutating scripts accept `--dry-run`** as a parameter. In dry-run mode, pass `${DRY_RUN_FLAG}` to every script call. The scripts themselves handle reporting what they would do without making changes.

For agent judgment steps (README updates, changelog review, GitHub release notes), describe what would be done without making changes. For git commits, report what would be committed without running the command.

## Single-Package Mode

When a package selector is present in `$ARGUMENTS` (validated in STEP 1), set `${PACKAGE}` to that crate name and `${PACKAGE_FLAG}` to `--package ${PACKAGE}`. Otherwise both are empty and every step behaves exactly as a whole-workspace release.

In single-package mode the entire pipeline is scoped to the one crate: `${ALL_CRATE_NAMES}`, `${ALL_VERSION_FILES}`, `${ALL_CHANGELOG_FILES}`, the published README, and `${PROJECT_NAME}` all narrow to that crate. The release branch becomes `release-${PACKAGE}-${VERSION}` and the tag `${PACKAGE}-v${VERSION}`. All three modes (normal, isolated, hotfix) run unchanged apart from this scoping. `pre_release_checks.sh` (STEP 2) is scoped too, via `--package ${PACKAGE}`: `cargo publish` already verifies the packaged tarball by compiling it in isolation against registry dependencies, so building unrelated workspace members proves nothing about what ships. The scoped run keeps `--all-targets`, which builds the crate's examples and tests — where its path-only dev-dependencies live — and formatting stays workspace-wide. Run `/release ${VERSION}` without a package selector when you also want reverse-dependency coverage across the workspace.

**Single-package mode is incompatible with `[[publish_phases]]` config.** A workspace that defines publish phases releases its crates together with ordered cross-dependency updates; STEP 1 stops if a package is named there.

## Multi-Package Mode

Two or more package tokens select multi-package mode. Each token is `<crate>` or `<crate>@<version>`. A bare `<crate>` takes the run's version or `patch`; with neither, STEP 0 stops and asks for one. The run does the single-package pipeline once for each crate, with one user yes for all public pushes. The `[[publish_phases]]` guard applies. Multi-package mode runs in normal and isolated mode only. A run and its rerun start on `${BASE_BRANCH}`. On a branch that starts with `release-`, STEP 1 stops: "check out the base branch, then run the command again." In hotfix mode, STEP 1 stops and tells the user to release each crate alone.

**Before the first crate's pipeline** (after STEP 1 discovery):
1. Check each crate with items 2–3 of STEP 1's single-package scoping.
2. Order the crates by `publish_order` from `release.toml`. A named crate that is not in `publish_order` stops the run. With no `publish_order`, use the order given.
3. Resolve each crate's version once: the `@<version>` it names, else the run's version, else `next_patch_version.sh <crate>`. Never resolve a version again in this run.
4. Set `${RERUN}` to `/release` followed by each crate as `<crate>@<version>`, in run order. A rerun with it never resolves a new patch.
5. Find each crate's state. Its tag is `<crate>-v<version>`. Run `git fetch origin ${BASE_BRANCH}`. Read the crate's version from its `Cargo.toml` at `HEAD` and at `origin/${BASE_BRANCH}`.
   - **done**: neither version is the release version, `verify_published.sh <version> <crate>` exits 0, and `gh release view <tag> --repo ${GITHUB_REPO}` exits 0. Its STEP 11 commit is on origin. Report `<crate> <version>: done` and skip its pipeline.
   - **push**: the `HEAD` version is not the release version, the `origin/${BASE_BRANCH}` version is, and the crate is published and released. Its STEP 11 commit did not reach origin. Its pipeline is only STEP 11's `git push origin ${BASE_BRANCH}`.
   - **resume**: the `HEAD` version is the release version. Its pipeline resumes per STEP 0.
   - **new**: any other state. Its pipeline runs from STEP 2.
6. Find each crate's next dev version with STEP 11's rules. A version with a nonzero patch part is a patch release, whatever token gave it. Its previous dev version is the version at `HEAD`. On a resume, it is the version in the parent of the crate's version commit (`git log -1 --format=%H --grep='^<version>$' -- <its Cargo.toml>`).
7. Show the plan and ask for one yes:
   ```
   RELEASE PLAN — ${GITHUB_REPO}
   1. <crate> <version> (new | resume | push)  next dev: <next dev version>
      crates.io publish · origin: release branch and tag <tag> · post-publish hook · GitHub release <tag> · ${BASE_BRANCH} push
   2. ...
   done: <crate> <version>
   rerun after a failure: ${RERUN}
   ```
   Name `post-publish hook` only when `.claude/config/post_publish.sh` exists. In dry-run, show the plan and ask nothing. Otherwise: "Type **yes** to run this plan. Each push on it is public and cannot be undone."

**For each crate that is not done, in order:**
- A crate in the **push** state runs `git push origin ${BASE_BRANCH}` (sandbox off), reports the output, and is then done. In dry-run, it reports `[DRY-RUN] Would push ${BASE_BRANCH}` and pushes nothing.
- Every other crate runs these steps:

1. Set `${PACKAGE}` and `${VERSION}` to that crate and its version, and apply item 4 of STEP 1's single-package scoping.
2. Start on `${BASE_BRANCH}`. Run STEP 0's resume detection and version validation for the crate.
3. Display the progress list with the crate's `Package:` line. Run STEPs 2–11 in single-package mode.
4. The plan's yes replaces STEP 6's `publish` confirmation and STEP 11's dev-version confirmation when the dev version matches the plan. A different dev version, or a push that is not on the plan, needs a new yes. The STEP 3 and STEP 4 checks still ask.

**On a failure**, stop. Check out `${BASE_BRANCH}` when the working tree is clean; otherwise say which files keep the run on its branch. Report the crate and the step, then print `rerun: ${RERUN}`. The rerun starts on `${BASE_BRANCH}`, skips done crates and resumes the others.

**After the last crate**, report each crate with its version, its tag and its release URL (`https://github.com/${GITHUB_REPO}/releases/tag/<tag>`). Mark the crates that were done before this run.

## Versioning Strategy

All projects use a **branch-first release model**:
- **main branch**: Always has `-dev` versions (e.g., `0.18.0-dev`)
- **release branches**: Created BEFORE publishing, contain actual release versions
- **Publishing**: Always happens from release branches, never from main
- **No merge back**: Release branches are fire-and-forget snapshots
- **Hotfix releases**: When releasing from a non-main branch (e.g., a branch based on a previous release tag), STEP 1 offers hotfix mode. Changes are published from the current branch, then cherry-picked back to main with user verification before the hotfix branch is cleaned up.
- **Isolated branch releases**: When releasing from a branch that will later merge to main (not a hotfix), STEP 1 offers isolated mode. The whole model above applies with the current branch playing main's role: it keeps the `-dev` version and `[Unreleased]` section, and a fire-and-forget `release-X.Y.Z` snapshot is cut from it. Main is left untouched — you merge the branch when ready.

## Configuration

The command works with **zero config** by convention. It auto-detects:
- Single crate vs workspace from root `Cargo.toml`
- Crate names from each `Cargo.toml` `[package].name`
- Version files: `{crate_dir}/Cargo.toml`
- Changelogs: `{crate_dir}/CHANGELOG.md`
- Published READMEs: determined per-crate from `Cargo.toml` `readme` field or `{crate_dir}/README.md` auto-discovery
- GitHub release repository: `github_release_repo` from `release.toml`, else origin's repository when it is public (STEP 1)

**Optional config** at `.claude/config/release.toml` for projects that need overrides:

```toml
# The GitHub repository (owner/name) that gets the GitHub release.
# Required when origin is private: a release never goes to a private origin.
# When it is not origin, the release tag must be on it before STEP 8
# (for hana, its post_publish hook pushes the tag to the public mirror).
github_release_repo = "natepiano/bevy_hana"

# The order in which a multi-package run releases its crates. Put each crate
# after the crates it depends on. A run that names a crate not listed here stops.
publish_order = ["hana_kana", "hana_clerestory"]

# Post-release install verification (binary crates only).
# In single-package mode the crate released is the crate verified, and this
# value is only an on-switch — a multi-binary workspace has no one fixed crate.
install_verify = "crate_dir"
# Optional: custom install script (overrides default `cargo install`).
# Invoked as `<script> <version> <crate>`; reading $2 lets one script serve a
# workspace whose crates install differently.
install_verify_script = ".claude/scripts/release/install_verify.sh"

# Publish all workspace members in one `cargo publish --workspace` call
# (cargo >= 1.90). Members excluded by discovery get --exclude flags;
# publish = false members are skipped by cargo automatically.
# Incompatible with [[publish_phases]]. Ignored in single-package mode.
workspace_publish = true

# Pin path-only workspace deps to a published crates.io version during publish.
# cargo publish rejects path-only deps (no version requirement). Each entry's
# `^<dep> = ...` line in root Cargo.toml is rewritten to `<dep> = "<version>"`
# (path dropped) and committed on the fire-and-forget release branch just
# before publishing; main is never touched, so it keeps the path dep.
#
# Omit `version` to resolve it at release time from the crates.io sparse index.
# That also diffs the local crate against what the resolved version actually
# published and halts the release when the dep has unpublished changes, which a
# hardcoded version cannot do — it goes stale silently and ships the dependent
# crate against an older API than the repo builds. Set `version` only to force a
# specific pin against that check.
[[publish_path_pins]]
dep = "dep_name"

# Ordered publish phases (workspace dependency chains only)
[[publish_phases]]
name = "Display name"
crates = ["crate_dir"]
wait_seconds = 30
workspace_dep_updates = ["dep_name"]
post_script = ".claude/scripts/release/my_script.sh"

[[publish_phases]]
name = "Display name"
crates = ["crate_dir_a", "crate_dir_b"]

# Agent judgment checks at named checkpoints
[[judgment_checks]]
name = "Check name"
checkpoint = "pre_publish"
instructions = "What the agent should verify..."
```

## Scripts

All scriptable steps use shell scripts. The agent orchestrates script execution and reports results.

**Sandbox note**: Scripts that make network calls (marked with ⊘ below) must run with `dangerouslyDisableSandbox: true`. The sandbox proxy breaks git credential forwarding.

**Universal scripts** in `~/.claude/scripts/release/`:
- `validate_version.sh` — format, collision, and gap checking ⊘
- `next_patch_version.sh` — next patch on the current branch's line, for `/release patch` ⊘
- `pre_release_checks.sh` — git status, clippy, build, test, fmt ⊘ (deliberately ignores `config/lint.conf`; a check turned off with `/lint_config` still runs here, because a release gate that silently no-ops is worse than a noisy one). Takes an optional `--package <name>` to scope the compile-and-test gate to one crate
- `create_release_branch.sh` — branch creation; a rerun reuses a release branch at `HEAD` and refuses one at another commit
- `bump_versions.sh` — update [package] version fields
- `resolve_path_pins.sh` — resolve each path-only workspace dep to its latest published version and detect unpublished local changes ⊘
- `pin_path_deps.sh` — pin path-only workspace deps to published versions for publish; `--restore` undoes an uncommitted dry-run pin
- `finalize_changelogs.sh` — replace [Unreleased] with version header
- `publish_crate.sh` — dry-run and publish a single crate; a version already on crates.io prints `already published` and is skipped ⊘
- `update_workspace_deps.sh` — update internal cross-crate versions in root `Cargo.toml` `[workspace.dependencies]`; between publish phases with explicit names ⊘, or with `--edit-only --auto` (self-discovering, no crates.io wait, no commit) when bumping versions in STEP 4 and STEP 11
- `push_release.sh` — tag, push branch, push tag ⊘
- `verify_published.sh` — check each crate has the exact version published and not yanked ⊘
- `post_publish_hook.sh` — run the project's `.claude/config/post_publish.sh` after a publish, with `CRATE`, `VERSION` and `SHA`; absent hook is a pass
- `create_github_release.sh` — create the GitHub release on `${GITHUB_REPO}` from a tag already there; an existing release prints `already released` ⊘
- `restore_unreleased.sh` — add [Unreleased] sections back to changelogs

**Project-specific scripts** in each project's `.claude/scripts/release/` — referenced by config `post_script` fields.

## Checkpoints

Named checkpoints are defined at key points in the release sequence. The config `[[judgment_checks]]` reference these by name. If a judgment check's `checkpoint` matches, the agent runs the check at that point.

Available checkpoints:
- `quality_checks_complete` — after pre-release validation passes
- `readmes_updated` — after README changes committed
- `changelogs_finalized` — after changelogs finalized on `${BASE_BRANCH}`
- `branch_created` — after release branch exists
- `versions_bumped` — after version bump commit
- `pre_publish` — before any crate is published
- `post_publish` — after all crates are published
- `release_pushed` — after branch and tag pushed

## IMPORTANT: Version Handling in Commands

**Throughout this release process**, when you see `${VERSION}` in bash commands, you must substitute the actual version number directly (e.g., "0.17.0") instead of using shell variables. Shell variable assignments require user approval.

**Example:**
- Documentation shows: `~/.claude/scripts/release/create_release_branch.sh ${VERSION}`
- You should run: `~/.claude/scripts/release/create_release_branch.sh 0.17.0`

This applies to ALL bash commands and script invocations in this process.

<ProgressBehavior>
**IMPORTANT**: Before rendering the checklist for the first time, read `.claude/config/release.toml` if it exists. The checklist must incorporate project-specific config.

**AT START**: Dynamically generate the full progress list:

1. Scan this document for all `## STEP N:` headers
2. Extract step number and description from each header
3. If config has `[[publish_phases]]`, expand STEP 6 with sub-items for each phase
4. If config has `[[judgment_checks]]`, show them as sub-items under the step whose checkpoint they target
5. If config has `install_verify`, append it to STEP 9's description
6. Only show checkpoint sub-items when they have judgment checks or publish phases attached — bare checkpoints with nothing configured are invisible
7. If `${SINGLE_PACKAGE_MODE}`, add a `Package: ${PACKAGE}` line beneath the `RELEASE ${VERSION}` title. In multi-package mode, display one list for each crate when its pipeline starts
8. Display the full checklist

**Example with no config (e.g., bevy_window_manager):**
```
═══════════════════════════════════════════════════════════════
                 RELEASE ${VERSION} - PROGRESS
═══════════════════════════════════════════════════════════════
[ ] STEP 0:  Argument Validation
[ ] STEP 1:  Project Discovery
[ ] STEP 2:  Pre-Release Validation
[ ] STEP 3:  Update READMEs
[ ] STEP 4:  Finalize Changelogs and Bump Versions
[ ] STEP 5:  Create Release Branch
[ ] STEP 6:  Publish to crates.io
[ ] STEP 7:  Push Release Branch and Tag
[ ] STEP 8:  Create GitHub Release
[ ] STEP 9:  Post-Release Verification
[ ] STEP 10: Restore [Unreleased] Sections
[ ] STEP 11: Restore Dev Version on ${BASE_BRANCH}
═══════════════════════════════════════════════════════════════
```

**Example with config (e.g., bevy_brp):**
```
═══════════════════════════════════════════════════════════════
                 RELEASE ${VERSION} - PROGRESS
═══════════════════════════════════════════════════════════════
[ ] STEP 0:  Argument Validation
[ ] STEP 1:  Project Discovery
[ ] STEP 2:  Pre-Release Validation
[ ] STEP 3:  Update READMEs
[ ] STEP 4:  Finalize Changelogs and Bump Versions
[ ] STEP 5:  Create Release Branch
[ ] STEP 6:  Publish to crates.io
      ◇ pre_publish — API docs sync
      [ ] Phase 1: Publish macros → update workspace deps
      [ ] Phase 2: Publish extras and mcp
[ ] STEP 7:  Push Release Branch and Tag
[ ] STEP 8:  Create GitHub Release
[ ] STEP 9:  Post-Release Verification + install verify (mcp)
[ ] STEP 10: Restore [Unreleased] Sections
[ ] STEP 11: Restore Dev Version on ${BASE_BRANCH}
═══════════════════════════════════════════════════════════════
```

**Example hotfix mode:**
```
═══════════════════════════════════════════════════════════════
          HOTFIX RELEASE ${VERSION} - PROGRESS
              (from branch: ${HOTFIX_BRANCH})
═══════════════════════════════════════════════════════════════
[ ] STEP 0:  Argument Validation
[ ] STEP 1:  Project Discovery
[ ] STEP 2:  Pre-Release Validation
[—] STEP 3:  Update READMEs (skipped — hotfix)
[ ] STEP 4:  Finalize Changelogs and Bump Versions (on hotfix branch)
[—] STEP 5:  Create Release Branch (skipped — hotfix)
[ ] STEP 6:  Publish to crates.io
[ ] STEP 7:  Push Release Branch and Tag
[ ] STEP 8:  Create GitHub Release
[ ] STEP 9:  Post-Release Verification
[—] STEP 10: Restore [Unreleased] Sections (skipped — hotfix)
[—] STEP 11: Restore Dev Version on ${BASE_BRANCH} (skipped — hotfix)
[ ] STEP 12: Cherry-pick to main
═══════════════════════════════════════════════════════════════
```

**Example isolated branch release:**
```
═══════════════════════════════════════════════════════════════
        ISOLATED BRANCH RELEASE ${VERSION} - PROGRESS
              (base branch: ${BASE_BRANCH})
═══════════════════════════════════════════════════════════════
[ ] STEP 0:  Argument Validation
[ ] STEP 1:  Project Discovery
[ ] STEP 2:  Pre-Release Validation
[ ] STEP 3:  Update READMEs (on ${BASE_BRANCH})
[ ] STEP 4:  Finalize Changelogs and Bump Versions (on ${BASE_BRANCH})
[ ] STEP 5:  Create Release Branch
[ ] STEP 6:  Publish to crates.io
[ ] STEP 7:  Push Release Branch and Tag
[ ] STEP 8:  Create GitHub Release
[ ] STEP 9:  Post-Release Verification
[ ] STEP 10: Restore [Unreleased] Sections (on ${BASE_BRANCH})
[ ] STEP 11: Restore Dev Version on ${BASE_BRANCH}
═══════════════════════════════════════════════════════════════
```
Same sequence as normal mode, but every "on main" step runs on `${BASE_BRANCH}` and main is never modified. There is no STEP 12.

**BEFORE EACH STEP**: Re-render the full checklist showing:
- `[x]` for completed steps (and their sub-items)
- `[>]` for the step about to start
- `[ ]` for pending steps
- `[—]` for skipped steps (e.g., hotfix-skipped steps)

**AFTER FINAL STEP**: Re-render one last time with all steps showing `[x]` (or `[—]` if skipped).
</ProgressBehavior>

<ExecutionSteps>
    **EXECUTE THESE STEPS IN ORDER:**

    **STEP 0:** Execute <ArgumentValidation/>
    **STEP 1:** Execute <ProjectDiscovery/>

    Display <ProgressBehavior/> full list (requires project discovery to have completed first), then proceed:

    **If normal mode (on `main`) or isolated branch release (on your branch):**

    These two modes run the identical sequence; only the base branch differs. `${BASE_BRANCH}` is `main` in normal mode and your current branch in isolated mode. In isolated mode, main is never modified.

    **STEP 2:** Execute <PreReleaseChecks/>
    → Checkpoint: `quality_checks_complete`
    **STEP 3:** Execute <UpdateReadmesOnBase/>
    → Checkpoint: `readmes_updated`
    **STEP 4:** Execute <FinalizeOnBase/>
    → Checkpoint: `changelogs_finalized`
    **STEP 5:** Execute <CreateReleaseBranch/>
    → Checkpoint: `branch_created`
    → Checkpoint: `versions_bumped`
    **STEP 6:** Execute <PublishPhases/>
    → Checkpoint: `pre_publish` (before first publish)
    → Checkpoint: `post_publish` (after last publish)
    **STEP 7:** Execute <PushReleaseBranch/>
    → Checkpoint: `release_pushed`
    **STEP 8:** Execute <CreateGitHubRelease/>
    **STEP 9:** Execute <PostReleaseVerification/>
    **STEP 10:** Execute <RestoreUnreleasedSections/>
    **STEP 11:** Execute <RestoreDevVersion/>

    **If hotfix mode (not on main):**

    **STEP 2:** Execute <PreReleaseChecks/>
    → Checkpoint: `quality_checks_complete`
    **STEP 3:** [—] Skip (hotfix — READMEs already updated on hotfix branch)
    **STEP 4:** Execute <FinalizeOnHotfixBranch/>
    → Checkpoint: `changelogs_finalized`
    → Checkpoint: `versions_bumped`
    **STEP 5:** [—] Skip (hotfix — already on release branch)
    **STEP 6:** Execute <PublishPhases/>
    → Checkpoint: `pre_publish` (before first publish)
    → Checkpoint: `post_publish` (after last publish)
    **STEP 7:** Execute <PushReleaseBranch/>
    → Checkpoint: `release_pushed`
    **STEP 8:** Execute <CreateGitHubRelease/>
    **STEP 9:** Execute <PostReleaseVerification/>
    **STEP 10:** [—] Skip (hotfix — main manages its own unreleased sections)
    **STEP 11:** [—] Skip (hotfix — main manages its own dev version)
    **STEP 12:** Execute <HotfixCleanup/>

    At each checkpoint, check if the config defines any `[[judgment_checks]]` with a matching `checkpoint` value. If so, execute the agent judgment check and report findings before continuing. Stop and consult the user if the check reveals issues.
</ExecutionSteps>

<ArgumentValidation>
## STEP 0: Argument Validation

**Parse `$ARGUMENTS`** — it may contain, in any order: optional package selectors, at most one of a version (`X.Y.Z` / `X.Y.Z-rc.N`) or the literal `patch`, and an optional `dry-run`. Without a package that names its own version, the version or `patch` is required.
- The token matching `^[0-9]+\.[0-9]+\.[0-9]+(-rc\.[0-9]+)?$` is the version.
- `patch` selects patch mode; `dry-run` sets `${DRY_RUN_FLAG}`; `help` or empty shows usage.
- Any remaining token is a **package selector**: `<crate>` or `<crate>@<version>`. With one selector, set `${PACKAGE}` to it; `<crate>@<version>` also sets the version. It is validated against workspace members in STEP 1 (and rejected there if the workspace uses `[[publish_phases]]`).
- Two or more selectors select the Multi-Package Mode section: resolve versions there, then run STEP 0's resume detection and validation for each crate in its pipeline.

**If argument is `patch` (with or without `dry-run`):**
1. Detect the crate name: if `${PACKAGE}` is set, use it; otherwise the primary crate (single crate: from root `Cargo.toml`; workspace: from first `[workspace.members]` entry or first publish phase crate if config exists)
2. Derive the next patch from the line this branch is on (with `dangerouslyDisableSandbox: true`):
```bash
~/.claude/scripts/release/next_patch_version.sh ${CRATE_NAME}
```
→ stdout is the version; stderr names the branch version, the line, and that line's highest published patch — report it. **Never derive it from crates.io's `max_version`**: that is the newest version from any branch, so with `0.23.0-rc.1` published and main at `0.23.0-dev` it would give `0.23.1`, which `validate_version.sh` accepts as the next 0.23 patch — publishing main's older line above the prerelease. Stop if the script exits 1 and ask for an explicit version.
3. Set `${VERSION}` to the script's output
4. Mark this as a **patch release** (STEP 11 restores the dev version that preceded it)

**Otherwise, extract version from `$ARGUMENTS`** (strip `dry-run` if present).

**Detect a resume.** Read the version at `HEAD` from the `Cargo.toml` of `${PACKAGE}` when it is set, else of the primary crate. When it equals `${VERSION}`, STEP 4 already ran, and this run resumes a failed release:
1. Set `${RESUME_FLAG}` to `--resume`. Otherwise it is empty.
2. Skip STEPs 2–4. Their work is in the version commit.
3. In normal and isolated mode, check out the release branch at STEP 5 when it exists. `create_release_branch.sh` then reuses it.
4. Run every later step. Each one skips work that is done: `publish_crate.sh` prints `already published`, `push_release.sh` reuses its tag, `create_github_release.sh` prints `already released`, and `restore_unreleased.sh` keeps an `[Unreleased]` section that is present.

Start a resume from `${BASE_BRANCH}`, or from the hotfix branch in hotfix mode. STEP 1's stale release-branch warning does not apply to a resume.

**Run version validation** (with `dangerouslyDisableSandbox: true`):
```bash
~/.claude/scripts/release/validate_version.sh ${VERSION} ${RESUME_FLAG} ${ALL_CRATE_NAMES}
```

→ Report the script output to the user. Stop if validation fails. With `--resume`, a version already on crates.io passes; without it, that version stops the release.
</ArgumentValidation>

<ProjectDiscovery>
## STEP 1: Project Discovery

**Read optional config** from `.claude/config/release.toml` if it exists. Store any `github_release_repo`, `publish_order`, `install_verify`, `install_verify_script`, `workspace_publish`, `publish_phases`, `publish_path_pins`, and `judgment_checks` settings.

**If config sets both `workspace_publish = true` and `[[publish_phases]]`**, STOP with a clear error: the two are mutually exclusive — `workspace_publish` is for workspaces whose members publish together with no between-phase scripts or dep rewrites; `[[publish_phases]]` is for ordered chains that need them.

**If config references any `post_script` or `install_verify_script` files, verify they exist:**
→ Stop with clear error if any referenced script is missing.

**Detect project structure** from root `Cargo.toml`:

**Single crate** (no `[workspace]` section):
- One crate at `.` (root directory)
- Version file: `Cargo.toml`
- Changelog: `CHANGELOG.md`
- Published README: Check `Cargo.toml` for explicit `readme` field → use that path. Otherwise `README.md` if it exists. This is what ships to crates.io.

**Workspace** (`[workspace]` section present):
- Read `[workspace.members]` to find crate directories
- Exclude any member that contains `test`, `example`, or `benchmark` in its path
- For each crate directory:
  - Read crate name from `{dir}/Cargo.toml` `[package].name`
  - Version file: `{dir}/Cargo.toml`
  - Changelog: `{dir}/CHANGELOG.md` (if exists)
  - Published README: Check `{dir}/Cargo.toml` for explicit `readme` field → resolve path relative to crate dir. Otherwise `{dir}/README.md` if it exists. Only these ship to crates.io.
- Root README (`README.md`): tracked separately as **project README** — not published to crates.io for workspace projects. Only included in STEP 3 if it contains hardcoded version references.

**Choose the GitHub release repository** and set `${GITHUB_REPO}`:
1. When config sets `github_release_repo` (`owner/name`), use it.
2. Otherwise read origin's repository:
   ```bash
   git remote get-url origin | sed 's|.*github.com[:/]||;s|\.git$||'
   ```
   Then run `gh repo view <that repo> --json isPrivate -q .isPrivate` (sandbox off). When it prints `false`, use origin's repository.
3. When origin is private and config has no `github_release_repo`, STOP with: "origin is private; add `github_release_repo = \"owner/name\"` to `.claude/config/release.toml` to name the public repository for the GitHub release." A GitHub release never goes to a private origin.

**Detect release mode** from current branch:
```bash
git branch --show-current
```
- If branch is `main`: **normal mode**. Set `${BASE_BRANCH}` to `main`.
- If branch starts with `release-`: **possible stale release branch** — warn the user: "You are on branch `${BRANCH}` which looks like an existing release branch. Are you sure this is a hotfix? Type **yes** to continue in hotfix mode or **no** to abort." Stop if user says no. In multi-package mode, do not ask: STOP with "check out the base branch, then run the command again."
- If branch is anything else: **ask which mode applies** — the branch alone can't distinguish a hotfix from an isolated release, so present both with their behavior and let the user choose:

  > You're on branch `${BRANCH}`, not `main`. Which kind of release is this?
  >
  > **hotfix** — a fix branched off an old release tag. I finalize and publish from this branch, then cherry-pick the fix back onto main (with your verification). The branch stays as a fire-and-forget record. Pick this to patch an already-released version without pulling in main's newer work.
  >
  > **isolated** — this branch is the future mainline (e.g. a Bevy-update branch you'll merge to main yourself later). I run the full release here exactly as on main: finalize, cut a `release-${VERSION}` snapshot, publish, then restore `[Unreleased]` and bump this branch to the next `-dev`. **Main is never touched and nothing is cherry-picked.** Pick this when the release must not modify main at all.
  >
  > Type **hotfix** or **isolated**.

  - If **hotfix**: set `${HOTFIX_MODE}` to `true` and `${HOTFIX_BRANCH}` to the branch name.
  - If **isolated**: set `${ISOLATED_MODE}` to `true` and `${BASE_BRANCH}` to the current branch name. The release follows the normal-mode step sequence with `${BASE_BRANCH}` substituted for `main` everywhere.

**Single-package scoping** (only when `${PACKAGE}` is set from STEP 0):
1. **Guard:** if the config defines any `[[publish_phases]]`, STOP with: "This workspace uses coordinated publish_phases — its crates release together with ordered cross-dependency updates, so a single-package release isn't supported here. Run `/release ${VERSION}` to release the whole workspace." Do not proceed.
2. Verify `${PACKAGE}` matches exactly one discovered member's `[package].name`. If it matches none, STOP and list the available member crate names.
3. If the matched crate's `Cargo.toml` uses `version.workspace = true`, WARN: its version is shared with the whole workspace, so releasing it alone forces the shared version onto its siblings. Ask the user to confirm or pick an independently-versioned crate before continuing.
4. Narrow every "all crates" value to the matched crate only — `${ALL_CRATE_NAMES}`, `${ALL_VERSION_FILES}`, `${ALL_CHANGELOG_FILES}`, the published README list, and `${PROJECT_NAME}`. Set `${SINGLE_PACKAGE_MODE}` = true and `${PACKAGE_FLAG}` = `--package ${PACKAGE}`.

When `${PACKAGE}` is not set, `${SINGLE_PACKAGE_MODE}` is false and `${PACKAGE_FLAG}` is empty — discovery keeps every non-excluded member as before.

**Display discovered project info:**
```
Project: ${GITHUB_REPO}
Type: single crate | workspace
Crates: ${CRATE_LIST}
Package: ${PACKAGE} (single-package release) | (whole workspace)
Config: found | using defaults
Dry-run: yes | no
Mode: normal | hotfix (from branch: ${HOTFIX_BRANCH}) | isolated (base branch: ${BASE_BRANCH})
```
</ProjectDiscovery>

<PreReleaseChecks>
## STEP 2: Pre-Release Validation

**Run pre-release checks** (with `dangerouslyDisableSandbox: true`). `${PACKAGE_FLAG}` is `--package ${PACKAGE}` in single-package mode and empty otherwise, which scopes the compile-and-test gate to the crate being released:
```bash
~/.claude/scripts/release/pre_release_checks.sh ${PACKAGE_FLAG}
```

**This is long-running — background it** (`run_in_background: true`) and wait for the task notification rather than blocking. Redirect to a log file if you like, but **do not append `echo "EXIT=$?"` or any trailing command**: the task's reported exit code is the *last* command's, so a trailing echo masks a failed gate as success. Either let the script's own exit code stand as the command's, or capture it into the log with `&& echo PASS || echo FAIL`.

→ Report the full script output to the user. Stop if any check fails.

**Note**: This script is read-only apart from `cargo fmt`, which may rewrite formatting — runs the same in dry-run mode.
</PreReleaseChecks>

<UpdateReadmesOnBase>
## STEP 3: Update READMEs (on ${BASE_BRANCH})

**IMPORTANT**: This step happens on `${BASE_BRANCH}` BEFORE creating the release branch. This ensures README updates are on `${BASE_BRANCH}` and included in the release branch.

**Only published READMEs matter here.** The root `README.md` in a workspace is NOT published to crates.io — only per-crate READMEs ship with `cargo publish`.

**This is an agent judgment step.** For each **published README** (discovered in STEP 1):
- Update compatibility/version information
- Update the version range for the current series (e.g., `0.17.0` → `0.17.0-0.17.1` for patch releases)
- Update example version numbers in installation instructions
- Any version-specific notes

**For the root README** (workspace projects only):
- Check if it contains hardcoded version numbers (e.g., in installation instructions, compatibility tables)
- If yes, update them. If no hardcoded versions (e.g., uses dynamic badges), skip it.

**If no published READMEs exist or none need changes**, report that and move on — do not prompt the user unnecessarily.

→ **Manual verification** (only if changes were made): Confirm all READMEs updated with new version info
  - Type **continue** to proceed
  - Type **skip** if no README changes needed

**If changes were made, commit on `${BASE_BRANCH}`** (skip commit in dry-run mode):
```bash
git add ${CHANGED_README_FILES}
git commit -m "docs: update compatibility tables for v${VERSION}"
```
</UpdateReadmesOnBase>

<FinalizeOnBase>
## STEP 4: Finalize Changelogs and Bump Versions (on ${BASE_BRANCH})

**This step creates the clean version commit on `${BASE_BRANCH}` before branching.**

### Verify Changelog Entries

**This is an agent judgment step.** For each discovered changelog file:

1. Display the content under `## [Unreleased]` to the user. If this crate is being released, read `{crate_name}` from `{crate_dir}/Cargo.toml` `[package].name` and compare its log section beside it:
   `~/.claude/scripts/lib/py ~/.claude/scripts/feature_log/feature_log.py changelog --crate {crate_name} --version Unreleased --compare {crate_dir}/CHANGELOG.md --save ~/.local/state/claude/feature-log/release/{crate_name}.json`
   On exit 2 with `crate {crate_name} is not published` on stderr, report once, discard any saved contents for that crate, and continue without stamping it.
   Show `match` or the differences. The release owner reconciles with `amend` or changelog edits; an existing entry becomes pending with `amend --backfill --release {crate_name}@Unreleased` (add `--summary` if the wording differs). Rerun before finalizing. `not compared:` lists hand-written headings outside the six change headings and never prevents a `match`. Report remaining differences and continue without stamping that crate; only a match leaves saved contents.
2. Review the entries and verify:
   - Entries exist (not empty)
   - Entries accurately reflect the actual code changes since the last release
   - Categories are correct (Added, Changed, Fixed, Removed, etc.)
   - No significant changes are missing — cross-reference with `git log` since the last tag
   - Entries are clear and useful to someone reading the changelog
3. Report any concerns to the user

→ **Manual verification**: Verify all changelogs have accurate entries under `[Unreleased]`
  - Type **continue** to proceed
  - Type **stop** to add or fix entries

**Note**: For coordinated workspace releases where some crates have no feature changes, add:
```markdown
### Changed
- Version bump to X.Y.Z to maintain workspace version synchronization
```

### Finalize Changelogs

**Run changelog finalization:**
```bash
~/.claude/scripts/release/finalize_changelogs.sh ${VERSION} ${DRY_RUN_FLAG} ${ALL_CHANGELOG_FILES}
```

→ Report the script output to the user.

### Bump Versions

**Run version bumps** (only touches `[package] version` fields, not workspace dependency declarations):
```bash
~/.claude/scripts/release/bump_versions.sh ${VERSION} ${DRY_RUN_FLAG} ${ALL_VERSION_FILES}
```

→ Report the script output to the user.

### Update Workspace Dependencies

**This runs unconditionally** — it discovers its own targets and no-ops when there are none, so single crates and workspaces without internal cross-crate dependencies need no special handling.

`bump_versions.sh` rewrote only `[package] version` fields. An entry in root `Cargo.toml` `[workspace.dependencies]` that declares both a `path` into the workspace and a `version` still carries the *old* requirement, which no longer matches the just-bumped local crate. `cargo update --workspace` in the next subsection would then fail with:

```
error: failed to select a version for the requirement `<dep> = "^<old-version>"`
candidate versions found which didn't match: ${VERSION}
```

**Run the update:**
```bash
~/.claude/scripts/release/update_workspace_deps.sh ${VERSION} ${DRY_RUN_FLAG} --edit-only --auto
```

`--auto` finds the affected entries by reading root `Cargo.toml` rather than taking a list: an inline `[workspace.dependencies]` entry qualifies when it has both `path` and `version` **and** the crate at that path is already at `${VERSION}` — proof that `bump_versions.sh` just bumped it. Path-only entries state no requirement and cannot break the lockfile; external paths and unbumped or excluded members fail the version match. This is why the subsection must run *after* the version bump.

`--edit-only` rewrites just the version value, preserving `path` and every other key, then exits without the crates.io wait, the `cargo check`, or a commit — the version is not on crates.io yet, and the change belongs in this step's single version commit.

Deriving the list beats configuring it: a hand-maintained list silently goes stale the moment someone adds a `version` to an existing path dependency, which is exactly when it starts mattering.

If the script warns about `[workspace.dependencies.<name>]` sub-table entries, it could not inspect those — check them by hand and pass their names explicitly.

These entries are rewritten again after their crate publishes (STEP 6, same script with explicit names and no `--auto`). Setting them here makes that later pass a no-op, which is expected.

→ Report which entries were updated.

### Update Cargo.lock

**Regenerate the lockfile** to reflect the bumped versions (skip in dry-run mode):
```bash
cargo update --workspace
```

This syncs `Cargo.lock` with the new `[package] version` fields. Without this step, `Cargo.lock` remains stale and the next cargo command (publish dry-run, etc.) would create uncommitted changes that break the process.

**If this command fails, STOP — do not commit.** A failed `cargo update` leaves `Cargo.lock` stale, and committing anyway produces a version commit that cannot be published without an amend. Never chain the commit after it with `;`; use `&&` so a failure cannot fall through. The usual cause is a workspace dependency missed in the previous subsection.

→ Report that the lockfile was updated.

### Commit

**Commit everything in a single clean commit with just the version as the message** (skip in dry-run mode):
```bash
git add ${ALL_CHANGELOG_FILES} ${ALL_VERSION_FILES} Cargo.lock
git commit -m "${VERSION}"
```

If the "Update Workspace Dependencies" subsection changed root `Cargo.toml`, add it to the `git add` as well — it is not part of `${ALL_VERSION_FILES}`.

This produces a clean commit label visible in GitHub's file list for both CHANGELOG.md and Cargo.toml.
</FinalizeOnBase>

<CreateReleaseBranch>
## STEP 5: Create Release Branch

**Run branch creation:**
```bash
~/.claude/scripts/release/create_release_branch.sh ${VERSION} ${DRY_RUN_FLAG} ${PACKAGE_FLAG}
```

→ Report the script output to the user.

**Note**: All subsequent steps happen on this release branch (cut from `${BASE_BRANCH}`). `${BASE_BRANCH}` is done for now — it already has the finalized changelogs and bumped versions; STEP 10 and 11 return to it at the end.
</CreateReleaseBranch>

<PublishPhases>
## STEP 6: Publish to crates.io

Never stamp on a dry run. After each crate's publish succeeds, if `~/.local/state/claude/feature-log/release/${PACKAGE_NAME}.json` exists, run `~/.claude/scripts/lib/py ~/.claude/scripts/feature_log/feature_log.py release --crate ${PACKAGE_NAME} --version ${VERSION} --contents ~/.local/state/claude/feature-log/release/${PACKAGE_NAME}.json`. Report its output. For `cargo publish --workspace`, stamp each confirmed successful upload, including those before a later failure. Keep earlier stamps; a retry prints `unchanged`. Crates without saved contents are not stamped.

**IMPORTANT**: When `[[publish_phases]]` config exists, dry-runs and publishing happen **per-phase**, not all-upfront. This is critical for workspace dependency chains where later phases depend on earlier phases being published first (e.g., Phase 2 crates may depend on Phase 1 crates via workspace dependencies that get updated between phases).

### Pin path-only workspace deps (if `[[publish_path_pins]]` config exists)

**Run this once, before any dry-run below**, and only when the config defines `[[publish_path_pins]]`. cargo publish rejects path-only workspace deps (no version requirement), so each pinned dep must be rewritten to a published version first. On a real release this runs on the release branch (created in STEP 5) and commits the pin there — main is never modified, so it keeps the path dependency by construction (this is the "restore to path" guarantee; no later cleanup step is needed).

**Skip any entry whose `dep` names a crate being released in this run**, and proceed directly to the dry-run if that leaves nothing to pin. In single-package mode the pinned crate is often the release target itself. A crate never depends on itself, so it has nothing to pin — and resolving the entry would point the rest of the workspace at the *previous* crates.io release instead of the local one. Path-only *dev*-dependencies need no pin either, since cargo strips them from the packaged manifest.

**Resolve the pins.** Collect `${DEP_NAMES}` as one bare `dep` name per remaining entry that omits `version`. **If that list is empty, skip this command** — every entry already names its version, and the script rejects an empty argument list. Otherwise (with `dangerouslyDisableSandbox: true`):
```bash
~/.claude/scripts/release/resolve_path_pins.sh ${DEP_NAMES}
```
→ stdout is one `<dep>=<version>` token per dep, resolved from the crates.io sparse index. That is `${PIN_ARGS}`. Entries that set an explicit `version` skip resolution — append them to `${PIN_ARGS}` as `<dep>=<version>` directly.

**Exit 2 means a dep has changes that are not published.** The script lists the added, removed, and modified files against the published tarball. **Stop and report them.** Pinning anyway publishes the dependent crate against an older API than this repo builds and CI tested — usually a wall of "not found in crate" errors during the publish verify build, and if the drift happens to compile, a silent mismatch instead. The fix is to release the dependency first with `/release <dep> X.Y.Z`, then re-run this release. Choosing a version for the dependency is a semver judgment, so it belongs to the user. Continue past exit 2 only if the user, shown the drift, says to.

**Apply the pins** (with `dangerouslyDisableSandbox: true`):
```bash
~/.claude/scripts/release/pin_path_deps.sh ${DRY_RUN_FLAG} ${PIN_ARGS}
```
→ This rewrites root `Cargo.toml`, runs `cargo update --workspace`, and commits `chore: pin workspace path deps for publish`. Report the script output. Stop if it fails.

**In dry-run mode the pin is applied but not committed**, because a dry-run cuts no release branch — the edit lands on the working tree. Set `${PIN_DIRTY_FLAG}` to `--allow-dirty` for the dry-run publish commands below (cargo refuses a dirty tree otherwise), and once every dry-run publish has finished — **pass or fail** — restore the working tree before reporting results:
```bash
~/.claude/scripts/release/pin_path_deps.sh --restore
```
Leave `${PIN_DIRTY_FLAG}` empty when no dry-run pin was applied, and on real releases, where the pin is committed on the release branch.

If no `[[publish_path_pins]]` config exists, skip this entirely, leave `${PIN_DIRTY_FLAG}` empty, and proceed directly to the dry-run.

### If no config — single crate or simple workspace

**Dry-run** (with `dangerouslyDisableSandbox: true`):

Single crate:
```bash
~/.claude/scripts/release/publish_crate.sh ${PACKAGE_NAME} --dry-run ${PIN_DIRTY_FLAG}
```

Workspace (no config):
For each non-excluded workspace member:
```bash
~/.claude/scripts/release/publish_crate.sh ${PACKAGE_NAME} --dry-run ${PIN_DIRTY_FLAG}
```

→ Report all dry-run results to the user. When `${PIN_DIRTY_FLAG}` is set, run `pin_path_deps.sh --restore` now, before reporting or stopping — the pin is uncommitted and must not outlive the dry-run. Stop if any dry-run fails.

**If this is a dry-run release (`${DRY_RUN_FLAG}` is `--dry-run`), skip the rest of STEP 6 — do not publish.**

→ **Manual confirmation required**: All dry-run checks passed. Type **publish** to publish to crates.io. This is irreversible.

**Publish** (with `dangerouslyDisableSandbox: true`):

Single crate:
```bash
~/.claude/scripts/release/publish_crate.sh ${PACKAGE_NAME}
```

In multi-package mode, the plan's yes is this confirmation; do not ask again.

Workspace:
For each non-excluded workspace member:
```bash
~/.claude/scripts/release/publish_crate.sh ${PACKAGE_NAME}
```
→ Members are published in `[workspace.members]` order. If this fails due to dependency ordering, the project needs either `workspace_publish = true` (cargo >= 1.90, no between-phase scripts) or a `[[publish_phases]]` config.

### If config sets `workspace_publish = true`

Publish every member in a single cargo invocation. Cargo resolves intra-workspace dependency order itself and verifies later crates against a locally patched registry, so members that depend on not-yet-published siblings dry-run cleanly — no indexing waits or ordering config needed. This requires cargo >= 1.90 (check `cargo --version`; if older, fall back to the no-config per-crate flow and tell the user).

Build `${EXCLUDE_FLAGS}` as one `--exclude <name>` per member that STEP 1 discovery excluded (test/example/benchmark paths). `publish = false` members are skipped by cargo automatically. Single-package mode ignores `workspace_publish` entirely (it uses the single-crate flow).

**Dry-run** (with `dangerouslyDisableSandbox: true`):
```bash
cargo publish --workspace --dry-run ${EXCLUDE_FLAGS} ${PIN_DIRTY_FLAG}
```

→ Report dry-run results to the user. When `${PIN_DIRTY_FLAG}` is set, run `pin_path_deps.sh --restore` now, before reporting or stopping — the pin is uncommitted and must not outlive the dry-run. Stop if the dry-run fails.

**If this is a dry-run release (`${DRY_RUN_FLAG}` is `--dry-run`), skip the rest of STEP 6 — do not publish.**

→ **Manual confirmation required**: Dry-run checks passed. Type **publish** to publish to crates.io. This is irreversible.

**Publish** (with `dangerouslyDisableSandbox: true`):
```bash
cargo publish --workspace ${EXCLUDE_FLAGS}
```

→ Cargo publishes members in dependency order and waits for each upload before the next. Report the output to the user. Stop if it fails.

### If `[[publish_phases]]` config exists

Execute each phase in order. **Each phase does its own dry-run before publishing.**

**For each phase:**

1. Display: `Publishing phase: ${PHASE_NAME}`

2. **Dry-run** this phase's crates (with `dangerouslyDisableSandbox: true`):
```bash
~/.claude/scripts/release/publish_crate.sh ${PACKAGE_NAME} --dry-run ${PIN_DIRTY_FLAG}
```
→ Report dry-run results. When `${PIN_DIRTY_FLAG}` is set, run `pin_path_deps.sh --restore` now, before reporting or stopping — the pin is uncommitted and must not outlive the dry-run. Stop if any dry-run fails.

3. **If this is a dry-run release (`${DRY_RUN_FLAG}` is `--dry-run`)**: report what would be published for remaining phases, then skip the rest of STEP 6 — do not publish.

4. **Hard stop before first publish only** (skip for subsequent phases):
→ **Manual confirmation required**: Dry-run checks passed. Type **publish** to publish to crates.io. This is irreversible.

5. **Publish** this phase's crates (with `dangerouslyDisableSandbox: true`):
```bash
~/.claude/scripts/release/publish_crate.sh ${PACKAGE_NAME}
```
→ Report the script output to the user. Stop if any publish fails.

6. If `wait_seconds` is set:
```bash
echo "Waiting ${WAIT_SECONDS} seconds for crates.io indexing..."
sleep ${WAIT_SECONDS}
```

7. If `workspace_dep_updates` is set, update the named workspace dependencies to the release version (with `dangerouslyDisableSandbox: true`):
```bash
~/.claude/scripts/release/update_workspace_deps.sh ${VERSION} ${DRY_RUN_FLAG} ${DEP_NAMES}
```
→ This updates `[workspace.dependencies]` entries in root `Cargo.toml`, waits for crates.io indexing with fibonacci backoff, verifies the build, and commits. Report the script output. Stop if it fails.

8. If `post_script` is set, execute the project-specific script (with `dangerouslyDisableSandbox: true`):
```bash
${POST_SCRIPT_PATH} ${VERSION}
```
→ Report the script output to the user. Stop if script fails.

→ **Then proceed to the next phase** (which will dry-run against the now-updated workspace state).
</PublishPhases>

<PushReleaseBranch>
## STEP 7: Push Release Branch and Tag

**Run push** (with `dangerouslyDisableSandbox: true`):
```bash
~/.claude/scripts/release/push_release.sh ${VERSION} ${DRY_RUN_FLAG} ${PACKAGE_FLAG}
```

→ Report the script output to the user. Stop if push fails.

**Run the post-publish hook** (with `dangerouslyDisableSandbox: true`). `${RELEASE_SHA}` is the full `${BASE_BRANCH}` commit that the release branch was cut from: `git merge-base ${BASE_BRANCH} HEAD`. In hotfix mode, it is the version commit: `git log -1 --format=%H --grep='^${VERSION}$'`. In dry-run, it is `git rev-parse HEAD`.
```bash
~/.claude/scripts/release/post_publish_hook.sh ${PACKAGE_OR_PROJECT_NAME} ${VERSION} ${RELEASE_SHA} ${DRY_RUN_FLAG}
```
`${PACKAGE_OR_PROJECT_NAME}` is `${PACKAGE}` in single-package and multi-package mode, else `${PROJECT_NAME}`. When `.claude/config/post_publish.sh` exists, the script runs it with bash from the repository root, with `CRATE`, `VERSION` (no `v`) and `SHA` exported. It prints `post-publish hook: absent`, `post-publish hook: done`, or `post-publish hook: failed (exit N)` and a `rerun:` command. → Report the output. On a failure, stop before STEP 8; that crate gets no GitHub release. The hook is safe to rerun, so a rerun of the release runs it again.
</PushReleaseBranch>

<CreateGitHubRelease>
## STEP 8: Create GitHub Release

**This is an agent judgment step.** Gather CHANGELOG entries from all changelog files for version `${VERSION}` and combine them into release notes.

For workspace projects with multiple changelogs, format as:
```markdown
## crate_name
<entries from that crate's changelog>

## other_crate_name
<entries from that crate's changelog>
```

For single-crate projects, use the entries directly. In single-package mode, use the selected crate's entries directly (treat it like a single-crate project).

**Write the release notes and run the script in a single command** — the heredoc and the script that consumes it stay together:
```bash
NOTES_FILE="$TMPDIR/release-notes-${VERSION}.md"
cat > "$NOTES_FILE" << 'NOTES_EOF'
<release notes content here>
NOTES_EOF
~/.claude/scripts/release/create_github_release.sh ${VERSION} ${GITHUB_REPO} ${PROJECT_NAME} "$NOTES_FILE" ${DRY_RUN_FLAG} ${PACKAGE_FLAG}
```
→ This must use `dangerouslyDisableSandbox: true`. Report the script output to the user.

`${GITHUB_REPO}` is the repository STEP 1 chose. The script creates the release only from a tag that is already on that repository (`gh release create --verify-tag`). When `${GITHUB_REPO}` is not origin, the tag gets there from the project's own push (hana's `post_publish` hook). A missing tag stops this step with `ERROR: tag <tag> is not on <repo>`; push the tag to that repository, then run the step again. A release that already exists for the tag prints `already released` and the step passes, so a rerun is safe.
</CreateGitHubRelease>

<PostReleaseVerification>
## STEP 9: Post-Release Verification

**Run verification** (with `dangerouslyDisableSandbox: true`):
```bash
~/.claude/scripts/release/verify_published.sh ${VERSION} ${ALL_CRATE_NAMES}
```

→ Report the script output to the user.
  - If any crate doesn't show the correct version, ask the user to **retry** or **continue**

**If `install_verify` is set in config** (skip in dry-run mode, with `dangerouslyDisableSandbox: true`):

Resolve `${INSTALL_CRATE_NAME}` first. In single-package mode it is `${PACKAGE}`, and the config value acts only as an on-switch — a workspace holding several binaries cannot name one fixed crate to install, so the crate being released is the one to verify. Otherwise it is the `[package].name` of the crate at the `install_verify` directory.

If `install_verify_script` is also set, run the custom script instead of the default `cargo install`. The crate name is passed as `$2` so one script can serve a workspace whose crates install differently; a script that reads only `$1` ignores it:
```bash
${INSTALL_VERIFY_SCRIPT} ${VERSION} ${INSTALL_CRATE_NAME}
```

Otherwise, use the default:
```bash
cargo install ${INSTALL_CRATE_NAME} --version "${VERSION}"
```
→ Report success or failure. Stop if installation fails.

**Note**: `verify_published.sh` is read-only — runs the same in dry-run mode. `cargo install` is skipped in dry-run mode.
</PostReleaseVerification>

<RestoreUnreleasedSections>
## STEP 10: Restore [Unreleased] Sections

**This step always runs** (normal and isolated modes) — after STEP 4 finalized the changelogs on `${BASE_BRANCH}`, they need `[Unreleased]` sections added back. The script checks out `${BASE_BRANCH}`, restores the sections, commits, and pushes `${BASE_BRANCH}`.

**Run restore:**
```bash
~/.claude/scripts/release/restore_unreleased.sh ${VERSION} ${DRY_RUN_FLAG} --base-branch ${BASE_BRANCH} ${ALL_CHANGELOG_FILES}
```

→ Report the script output to the user.
</RestoreUnreleasedSections>

<RestoreDevVersion>
## STEP 11: Restore Dev Version on ${BASE_BRANCH}

**This step always runs** (normal and isolated modes). Step 4 set versions to the release version on `${BASE_BRANCH}` before branching. `${BASE_BRANCH}` must be restored to a dev version.

**Determine the dev version to restore:**
- **Patch release** (`/release patch`): Restore the dev version that was on `${BASE_BRANCH}` *before* Step 4 changed it. This is the version from the commit prior to the changelog/version bump commit. Check `git show HEAD~1:${FIRST_VERSION_FILE}` to find it. If it was already a dev version (e.g., `0.19.0-dev`), use that. If it wasn't (indicating a prior release also missed this step), determine the correct next dev version as below.
- **Minor/major release** (e.g., `0.18.0`): Next dev is `X.Y+1.0-dev`
- **RC release** (e.g., `0.18.0-rc.1`): Next dev is `X.Y.Z-dev`

→ **Ask the user**: The dev version will be set to `${NEXT_DEV_VERSION}`. Confirm or provide a different version. In multi-package mode, the plan's yes is this confirmation when `${NEXT_DEV_VERSION}` matches the plan; do not ask again.

**Run version bump:**
```bash
~/.claude/scripts/release/bump_versions.sh ${NEXT_DEV_VERSION} ${DRY_RUN_FLAG} ${ALL_VERSION_FILES}
```

**Update workspace dependencies** (runs unconditionally — no-ops when the project has none):
Internal cross-crate dependencies declared in root `Cargo.toml` `[workspace.dependencies]` must move to the dev version too, otherwise the workspace won't build.

**This must run before `cargo update --workspace` below.** `bump_versions.sh` just moved the local crates to `${NEXT_DEV_VERSION}` while these declarations still require the released version, so a lockfile regeneration attempted first fails with "failed to select a version for the requirement".

```bash
~/.claude/scripts/release/update_workspace_deps.sh ${NEXT_DEV_VERSION} ${DRY_RUN_FLAG} --edit-only --auto
```

`--auto` reads the affected entries out of root `Cargo.toml` instead of taking a list — those declaring both a `path` into the workspace and a `version`, whose target crate is already at `${NEXT_DEV_VERSION}`. `--edit-only` preserves `path` and every other key and skips the crates.io wait and the commit; no waiting applies here, since a `-dev` version is never published and the local path dep resolves without the registry.

**Regenerate the lockfile** to reflect the dev versions (skip in dry-run mode):
```bash
cargo update --workspace
```

→ Verify `cargo check` passes after updating (skip in dry-run mode).

**Bump any pinned `[[publish_path_pins]]` to the version just released** (skip in dry-run mode). For each `[[publish_path_pins]]` entry in `.claude/config/release.toml` that sets an explicit `version` and whose `dep` names a crate published in this run, set its `version` to `${VERSION}`. That version is on crates.io now, so the next dependent crate's release pins against it instead of the previous one — left stale, it silently publishes that crate against an older API.

**Do this without asking the user.** It records what the release just made true; it is not a judgment call.

Entries that omit `version` need no bump — `resolve_path_pins.sh` reads the current version from crates.io on every release, which is why omitting it is the better default.

**Commit and push** (skip in dry-run mode; push with `dangerouslyDisableSandbox: true`). Include `.claude/config/release.toml` in the `git add` when the pin bump above changed it:
```bash
git add ${ALL_VERSION_FILES} Cargo.toml Cargo.lock
git commit -m "chore: bump to ${NEXT_DEV_VERSION}"
git push origin ${BASE_BRANCH}
```

→ Report the script output to the user.

**Release complete!** All crates published from release branch. Release branch is fire-and-forget. `${BASE_BRANCH}` now at next dev version. In isolated mode, main was never touched — merge `${BASE_BRANCH}` into main yourself when ready.
</RestoreDevVersion>

<FinalizeOnHotfixBranch>
## STEP 4 (Hotfix): Finalize Changelogs and Bump Versions (on hotfix branch)

**This step runs on the current hotfix branch instead of main.**

### Verify Changelog Entries

**This is an agent judgment step.** For each discovered changelog file:

1. Display the content under `## [Unreleased]` to the user. If this crate is being released, read `{crate_name}` from `{crate_dir}/Cargo.toml` `[package].name` and compare its log section beside it:
   `~/.claude/scripts/lib/py ~/.claude/scripts/feature_log/feature_log.py changelog --crate {crate_name} --version Unreleased --compare {crate_dir}/CHANGELOG.md --save ~/.local/state/claude/feature-log/release/{crate_name}.json`
   On exit 2 with `crate {crate_name} is not published` on stderr, report once, discard any saved contents for that crate, and continue without stamping it.
   Show `match` or the differences. The release owner reconciles with `amend` or changelog edits; an existing entry becomes pending with `amend --backfill --release {crate_name}@Unreleased` (add `--summary` if the wording differs). Rerun before finalizing. `not compared:` lists hand-written headings outside the six change headings and never prevents a `match`. Report remaining differences and continue without stamping that crate; only a match leaves saved contents.
2. Review the entries and verify:
   - Entries exist (not empty)
   - Entries accurately reflect the actual code changes in the hotfix
   - Categories are correct (Added, Changed, Fixed, Removed, etc.)
   - Entries are clear and useful to someone reading the changelog
3. Report any concerns to the user

→ **Manual verification**: Verify all changelogs have accurate entries under `[Unreleased]`
  - Type **continue** to proceed
  - Type **stop** to add or fix entries

**Note**: For coordinated workspace releases where some crates have no feature changes, add:
```markdown
### Changed
- Version bump to X.Y.Z to maintain workspace version synchronization
```

### Finalize Changelogs

**Run changelog finalization:**
```bash
~/.claude/scripts/release/finalize_changelogs.sh ${VERSION} ${DRY_RUN_FLAG} ${ALL_CHANGELOG_FILES}
```

→ Report the script output to the user.

### Bump Versions

**Run version bumps** (only touches `[package] version` fields, not workspace dependency declarations):
```bash
~/.claude/scripts/release/bump_versions.sh ${VERSION} ${DRY_RUN_FLAG} ${ALL_VERSION_FILES}
```

→ Report the script output to the user.

### Update Workspace Dependencies

**This runs unconditionally** — it discovers its own targets and no-ops when there are none, so single crates and workspaces without internal cross-crate dependencies need no special handling.

`bump_versions.sh` rewrote only `[package] version` fields. An entry in root `Cargo.toml` `[workspace.dependencies]` that declares both a `path` into the workspace and a `version` still carries the *old* requirement, which no longer matches the just-bumped local crate. `cargo update --workspace` in the next subsection would then fail with:

```
error: failed to select a version for the requirement `<dep> = "^<old-version>"`
candidate versions found which didn't match: ${VERSION}
```

**Run the update:**
```bash
~/.claude/scripts/release/update_workspace_deps.sh ${VERSION} ${DRY_RUN_FLAG} --edit-only --auto
```

`--auto` finds the affected entries by reading root `Cargo.toml` rather than taking a list: an inline `[workspace.dependencies]` entry qualifies when it has both `path` and `version` **and** the crate at that path is already at `${VERSION}` — proof that `bump_versions.sh` just bumped it. Path-only entries state no requirement and cannot break the lockfile; external paths and unbumped or excluded members fail the version match. This is why the subsection must run *after* the version bump.

`--edit-only` rewrites just the version value, preserving `path` and every other key, then exits without the crates.io wait, the `cargo check`, or a commit — the version is not on crates.io yet, and the change belongs in this step's single version commit.

Deriving the list beats configuring it: a hand-maintained list silently goes stale the moment someone adds a `version` to an existing path dependency, which is exactly when it starts mattering.

If the script warns about `[workspace.dependencies.<name>]` sub-table entries, it could not inspect those — check them by hand and pass their names explicitly.

These entries are rewritten again after their crate publishes (STEP 6, same script with explicit names and no `--auto`). Setting them here makes that later pass a no-op, which is expected.

→ Report which entries were updated.

### Update Cargo.lock

**Regenerate the lockfile** to reflect the bumped versions (skip in dry-run mode):
```bash
cargo update --workspace
```

This syncs `Cargo.lock` with the new `[package] version` fields. Without this step, `Cargo.lock` remains stale and the next cargo command (publish dry-run, etc.) would create uncommitted changes that break the process.

**If this command fails, STOP — do not commit.** A failed `cargo update` leaves `Cargo.lock` stale, and committing anyway produces a version commit that cannot be published without an amend. Never chain the commit after it with `;`; use `&&` so a failure cannot fall through. The usual cause is a workspace dependency missed in the previous subsection.

→ Report that the lockfile was updated.

### Commit

**Commit everything in a single clean commit with just the version as the message** (skip in dry-run mode):
```bash
git add ${ALL_CHANGELOG_FILES} ${ALL_VERSION_FILES} Cargo.lock
git commit -m "${VERSION}"
```

If the "Update Workspace Dependencies" subsection changed root `Cargo.toml`, add it to the `git add` as well — it is not part of `${ALL_VERSION_FILES}`.

### Rename Branch

**Rename the hotfix branch to the standard release naming convention** (with `dangerouslyDisableSandbox: true`). In single-package mode the release branch is `release-${PACKAGE}-${VERSION}` — use that name in place of `release-${VERSION}` here and in every later step (push, cleanup):
```bash
git branch -m ${HOTFIX_BRANCH} release-${VERSION}
```

→ Report: "Renamed branch `${HOTFIX_BRANCH}` → `release-${VERSION}`"
→ Update `${HOTFIX_BRANCH}` to `release-${VERSION}` for subsequent steps (push, cleanup).
</FinalizeOnHotfixBranch>

<HotfixCleanup>
## STEP 12: Hotfix Cleanup (cherry-pick to main)

**This step only runs in hotfix mode.** It ensures the hotfix changes reach main.

### Identify commits to cherry-pick

Find all commits on the release branch that are not on the parent tag. The branch was created from a release tag, so identify the fix commits (excluding the version bump and workspace dep update commits which main doesn't need):

```bash
git log --oneline release-${VERSION} --not $(git describe --tags --abbrev=0 release-${VERSION}~1)
```

**In single-package mode**, the branch is `release-${PACKAGE}-${VERSION}` and tags are package-prefixed, so add `--match "${PACKAGE}-v*"` to `git describe` to find the crate's own previous tag:
```bash
git log --oneline release-${PACKAGE}-${VERSION} --not $(git describe --tags --abbrev=0 --match "${PACKAGE}-v*" release-${PACKAGE}-${VERSION}~1)
```

The fix commit(s) are everything before the version bump commit. The version bump commit itself and any workspace dependency update commits should NOT be cherry-picked — main has its own version management.

### Cherry-pick to main

Switch to main and cherry-pick the fix commit(s) using `--no-commit` to allow version restoration before committing (with `dangerouslyDisableSandbox: true`):
```bash
git checkout main
git pull origin main
git cherry-pick --no-commit ${FIX_COMMIT_HASHES}
```

→ If cherry-pick has conflicts, report them to the user and help resolve them interactively.
→ If the fix commit already exists on main (e.g., from a prior cherry-pick attempt), skip and note it.

### Restore main's version state

The cherry-pick may have overwritten main's dev versions (e.g., `0.19.0-dev`) with the release branch's versions (e.g., `0.18.8`). Restore all version files and Cargo.lock to their pre-cherry-pick state:

```bash
git checkout HEAD -- ${ALL_VERSION_FILES} Cargo.lock
```

Check if the staging area still has changes (the fix itself, minus version files):
```bash
git diff --cached --stat
```

→ If no changes remain after restoring versions, the fix commit only touched version files — skip committing and report this to the user.

**Commit the cherry-pick** with the original commit message:
```bash
git commit -m "fix: <original commit message from fix commit>"
```

### User verification

→ **Manual verification required**: The hotfix has been cherry-picked to main. Please verify:
  - The cherry-pick applied cleanly (or conflicts were resolved correctly)
  - Version files still have the correct dev versions (e.g., `0.19.0-dev`)
  - `cargo build` succeeds
  - The changes look correct on main

  Type **verified** to proceed.
  Type **abort** to stop (you can clean up manually later).

**Hotfix release complete!** Published from release branch, changes cherry-picked to main. The `release-${VERSION}` branch remains on local and remote as a permanent record, same as all release branches.
</HotfixCleanup>

## Rollback Instructions

For a failure after the push and before publishing, verify the release commit before rollback.

```bash
# Read the approved release commit before tag deletion.
EXPECTED_COMMIT=$(git rev-parse --verify "refs/tags/v${VERSION}^{commit}") || exit 1

# Delete local tag
git tag -d "v${VERSION}"

# Delete remote tag
git push origin ":refs/tags/v${VERSION}"

# Delete release branch
git branch -D release-${VERSION}
~/.claude/scripts/lib/py ~/.claude/scripts/worktree/delete_origin_branch.py \
  "$PWD" origin "refs/heads/release-${VERSION}" "$EXPECTED_COMMIT"

# Return to main
git checkout main
```

Report the origin branch operation's result.

**Single-package releases** use the package-scoped names instead: tag `${PACKAGE}-v${VERSION}` and branch `release-${PACKAGE}-${VERSION}`. Substitute those in the commands above.

If already published to crates.io, you cannot unpublish. Release a new patch version instead.

## Common Issues

1. **"Version already exists"**: Already published on crates.io
2. **"Version gap"**: Skipped a version number — use the next sequential version
3. **"Uncommitted changes"**: Run `git status` and commit or stash changes
4. **"Not on main branch"**: Releasing from a non-main branch makes STEP 1 prompt for **hotfix** vs **isolated** mode — if intentional, pick the right mode. If not, switch to main with `git checkout main`
5. **Build failures**: Fix compilation errors before releasing
6. **Workspace dependency ordering**: If publish fails due to dependency ordering, set `workspace_publish = true` in `.claude/config/release.toml` (cargo >= 1.90, members publish together, no between-phase scripts) or add `[[publish_phases]]` (ordered chains needing scripts or dep rewrites between phases, e.g. bevy_brp)
7. **crates.io indexing delay**: If a later phase fails because a just-published crate isn't indexed yet, increase `wait_seconds` in the config
8. **Missing post_script**: The config references a script that doesn't exist — create it or fix the path
9. **"all dependencies must have a version requirement specified when publishing"**: A workspace dep is path-only (e.g. a sibling crate referenced by `path` with no `version`). Add a `[[publish_path_pins]]` entry naming the dep, with no `version`, so STEP 6 pins it to its current crates.io release during publish
10. **Publish verify build fails with "not found in crate `<dep>`" for a pinned path dep**: the dependent crate uses API that exists locally but was never published. `resolve_path_pins.sh` reports this as unpublished drift before the dry-run; the fix is to release `<dep>` first, then re-run. If it slipped through, the `[[publish_path_pins]]` entry is carrying a stale explicit `version` — drop the `version` key so it resolves at release time
