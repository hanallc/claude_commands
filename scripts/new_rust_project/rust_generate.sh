#!/usr/bin/env bash
# Generate a Rust project from the local rust-template checkout.
#
# Fast-forward the template only when it is clean and behind origin/main.
#
# Two modes:
#   standalone (default)        -> ~/rust/<name>, own git repo, standalone CI
#   workspace member (--workspace-root) -> <root>/crates/<name>, thin manifest,
#                                          wired into the host workspace
#
# NOTE: `gh` commands require dangerouslyDisableSandbox: true in Claude Code.
set -euo pipefail

# python3 goes through the repo shim, which picks an interpreter by VERSION
# rather than by path: the python3 on PATH is Apple 3.9 on the Mac, and this
# repo needs >= 3.12.
PY="${BASH_SOURCE[0]%/*}/../lib/py"

TEMPLATE_DIR="$HOME/rust/rust-template"
TEMPLATE_GENERATE_TOML="$TEMPLATE_DIR/cargo-generate.toml"
TEMPLATE_CI="$TEMPLATE_DIR/.github/workflows/ci.yml.liquid"
CARGO_VERSION_PATTERN='([0-9]+\.[0-9]+\.[0-9]+([-+][[:alnum:].+-]+)?)'

usage() {
  cat >&2 <<'EOF'
Usage: rust_generate.sh <name> [options]

Common:
  --lib                     Generate a library crate (default: bin)
  --no-bevy                 Skip Bevy support

Workspace member (omit for a standalone ~/rust/<name> project):
  --workspace-root <path>   Generate <path>/crates/<name> as a member of the
                            Cargo workspace rooted at <path>
  --published               Per-crate version (publishes to crates.io on its own
                            cadence). Default: inherit version.workspace.
  --description <text>      Crate description for the thin manifest
  --keywords <csv>          Comma-separated keywords (required; clippy denies empty)
  --categories <csv>        Comma-separated crates.io category slugs (required)
  --shared-dep              Register <name> = { path = "crates/<name>" } in the
                            workspace's [workspace.dependencies]
EOF
  exit 1
}

if [[ $# -lt 1 ]]; then
  usage
fi

NAME="$1"
GENERATION_OPTIONS="$(printf '%q ' "$@")"
shift

CRATE_TYPE="bin"
BEVY="true"
WORKSPACE_ROOT=""
PUBLISHED="false"
DESCRIPTION=""
KEYWORDS=""
CATEGORIES=""
SHARED_DEP="false"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --lib)            CRATE_TYPE="lib" ;;
    --no-bevy)        BEVY="false" ;;
    --workspace-root) WORKSPACE_ROOT="${2:?--workspace-root needs a path}"; shift ;;
    --published)      PUBLISHED="true" ;;
    --description)    DESCRIPTION="${2:-}"; shift ;;
    --keywords)       KEYWORDS="${2:-}"; shift ;;
    --categories)     CATEGORIES="${2:-}"; shift ;;
    --shared-dep)     SHARED_DEP="true" ;;
    -h|--help)        usage ;;
    *)                echo "Unknown option: $1" >&2; usage ;;
  esac
  shift
done

# Every complete-file write uses a sibling, synced temporary file. Python's
# fsync works on both supported platforms; mv publishes only complete bytes.
publish_file() (
  local destination="$1" temporary="$1.rust-generate-tmp"
  shift
  trap 'rm -f "$temporary"' EXIT
  "$@" > "$temporary"
  "$PY" -c 'import os, sys
with open(sys.argv[1], "rb") as handle:
    os.fsync(handle.fileno())' "$temporary"
  mv -f "$temporary" "$destination"
)

cleanup_generation() {
  rm -f "$DEST/.rust-generate-owner"
  rm -f "$GENERATION_STATE"
}

complete_generation() {
  publish_file "$GENERATION_STATE" printf '%s\n%s\ncompleted\n' "$GENERATION_OPTIONS" "$GENERATION_TOKEN"
  cleanup_generation
}

update_template() {
  local status counts ahead behind merge_error upstream=refs/remotes/origin/main
  if [[ ! -e "$TEMPLATE_DIR/.git" ]] ||
    ! status=$(git -C "$TEMPLATE_DIR" status --porcelain --untracked-files=normal 2>/dev/null); then
    echo "Error: $TEMPLATE_DIR: cannot read the Git checkout" >&2
    return 1
  fi
  if [[ -n "$status" ]]; then
    echo "Using $TEMPLATE_DIR: the checkout has local changes" >&2
    return 0
  fi
  if ! git -C "$TEMPLATE_DIR" fetch --quiet --no-tags origin "+refs/heads/main:$upstream" >/dev/null 2>&1; then
    echo "Using $TEMPLATE_DIR: cannot fetch origin/main" >&2
    return 0
  fi
  if ! counts=$(git -C "$TEMPLATE_DIR" rev-list --left-right --count "HEAD...$upstream" 2>/dev/null); then
    echo "Error: $TEMPLATE_DIR: cannot fast-forward to origin/main" >&2
    return 1
  fi
  read -r ahead behind <<< "$counts"
  if (( ahead > 0 && behind > 0 )); then
    echo "Using $TEMPLATE_DIR: the checkout diverged from origin/main" >&2
    return 0
  fi
  if (( ahead > 0 )); then
    echo "Using $TEMPLATE_DIR: the checkout is ahead of origin/main" >&2
    return 0
  fi
  if (( behind == 0 )); then
    return 0
  fi
  if ! merge_error=$(LC_ALL=C git -C "$TEMPLATE_DIR" merge --ff-only --no-overwrite-ignore --quiet "$upstream" 2>&1); then
    local file_conflict='The following untracked working tree files would be overwritten by merge'
    local directory_conflict='Updating the following directories would lose untracked files in them'
    local conflict_pattern=$'(^|\n)error: '"($file_conflict|$directory_conflict)"$':\n\t([^\n]+)'
    if [[ "$merge_error" =~ $conflict_pattern ]]; then
      printf 'Error: %s: the update would replace a local path: %s\n' "$TEMPLATE_DIR" "${BASH_REMATCH[3]}" >&2
    else
      echo "Error: $TEMPLATE_DIR: cannot fast-forward to origin/main" >&2
    fi
    return 1
  fi
}

read_template_pin() {
  local file="$1" name="$2" pattern="$3" value
  if ! value=$(sed -nE "$pattern" "$file" 2>/dev/null) || [[ -z "$value" || "$value" == *$'\n'* ]]; then
    printf 'Error: %s: expected one exact %s pin\n' "$file" "$name" >&2
    return 1
  fi
  printf '%s\n' "$value"
}

generate_project() {
  local parent
  parent="$(dirname "$DEST")"
  GENERATION_STATE="$parent/.$NAME.rust-generate"
  GENERATION_TOKEN=""
  mkdir -p "$parent"
  if [[ -f "$GENERATION_STATE" ]]; then
    if [[ "$(sed -n '1p' "$GENERATION_STATE")" != "$GENERATION_OPTIONS" ]]; then
      echo "Error: $DEST has an unfinished generation with different options" >&2
      exit 1
    fi
    GENERATION_TOKEN="$(sed -n '2p' "$GENERATION_STATE")"
    [[ -n "$GENERATION_TOKEN" ]] || { echo "Error: invalid generation record" >&2; exit 1; }
    if [[ "$(sed -n '3p' "$GENERATION_STATE")" == "completed" ]]; then
      cleanup_generation
      exit 0
    fi
  elif [[ -e "$DEST" ]]; then
    echo "Error: $DEST already exists" >&2
    exit 1
  fi
  if [[ -e "$DEST" ]] && { [[ ! -f "$DEST/.rust-generate-owner" ]] || [[ "$(cat "$DEST/.rust-generate-owner")" != "$GENERATION_TOKEN" ]]; }; then
    echo "Error: $DEST already exists" >&2
    exit 1
  fi
  if [[ ! -d "$DEST" ]]; then
    update_template
    [[ -f "$TEMPLATE_GENERATE_TOML" ]] || {
      echo "Error: template file not found at $TEMPLATE_GENERATE_TOML" >&2; exit 1
    }
    if [[ -z "$GENERATION_TOKEN" ]]; then
      GENERATION_TOKEN="$("$PY" -c 'import uuid; print(uuid.uuid4().hex)')"
      publish_file "$GENERATION_STATE" printf '%s\n%s\n' "$GENERATION_OPTIONS" "$GENERATION_TOKEN"
    fi
    if [[ -n "$WORKSPACE_ROOT" ]]; then
      echo "=== Generating workspace member from template ==="
    else
      echo "=== Generating project from template ==="
    fi
    if ! command -v cargo-generate &>/dev/null; then
      local cargo_generate_version
      cargo_generate_version=$(read_template_pin "$TEMPLATE_GENERATE_TOML" cargo_generate_version \
        '/^[[:space:]]*\[template\][[:space:]]*(#.*)?$/,/^[[:space:]]*\[/ {
          s/^[[:space:]]*cargo_generate_version[[:space:]]*=[[:space:]]*"='"$CARGO_VERSION_PATTERN"'"[[:space:]]*(#.*)?$/\1/p
        }')
      echo "=== Installing cargo-generate ==="
      cargo install cargo-generate --version "$cargo_generate_version" --locked
    fi
    # Remove the stage on every exit. Keep it next to the destination
    # so publication uses one rename.
    (
      stage="$(mktemp -d "$parent/.$NAME.rust-generate-work.XXXXXX")"
      trap 'rm -rf "$stage"' EXIT
      cargo generate --path "$TEMPLATE_DIR" --silent --name "$NAME" \
        --destination "$stage" --define "bevy=$BEVY" "$@" "--$CRATE_TYPE"
      publish_file "$stage/$NAME/.rust-generate-owner" printf '%s\n' "$GENERATION_TOKEN"
      mv "$stage/$NAME" "$DEST"
    )
  fi
}

# =========================================================================
# Workspace member
# =========================================================================
if [[ -n "$WORKSPACE_ROOT" ]]; then
  ROOT="${WORKSPACE_ROOT%/}"
  [[ -f "$ROOT/Cargo.toml" ]] || { echo "Error: $ROOT/Cargo.toml not found" >&2; exit 1; }
  grep -q '^\[workspace\]' "$ROOT/Cargo.toml" || {
    echo "Error: $ROOT is not a Cargo workspace root (no [workspace] table)" >&2; exit 1
  }

  CRATES_DIR="$ROOT/crates"
  DEST="$CRATES_DIR/$NAME"
  mkdir -p "$CRATES_DIR"

  # clippy::cargo_common_metadata (denied via the workspace cargo lint group)
  # treats empty keywords/categories as missing on any publishable crate, so a
  # member must supply both.
  [[ -n "$KEYWORDS" ]]   || { echo "Error: member crates need --keywords (comma-separated, non-empty)" >&2; exit 1; }
  [[ -n "$CATEGORIES" ]] || { echo "Error: member crates need --categories (comma-separated, non-empty)" >&2; exit 1; }

  # Derive homepage from the workspace repository URL (the GitHub repo name,
  # which is not always the local workspace dir name).
  REPO_URL=$(grep -E '^\s*repository\s*=' "$ROOT/Cargo.toml" | head -1 | sed -E 's/.*=[[:space:]]*"([^"]+)".*/\1/')
  HOMEPAGE="${REPO_URL%/}/tree/main/crates/$NAME"

  generate_project --vcs none \
    --define "workspace_member=true" \
    --define "published=$PUBLISHED" \
    --define "description=$DESCRIPTION" \
    --define "keywords=$KEYWORDS" \
    --define "categories=$CATEGORIES" \
    --define "homepage_url=$HOMEPAGE"

  if [[ "$BEVY" == "true" ]]; then
    echo "=== Adding bevy ==="
    # Inherits `bevy.workspace = true` when the root declares bevy in
    # [workspace.dependencies]; otherwise adds a versioned dep.
    ( cd "$DEST" && cargo add bevy )
  fi

  if [[ "$SHARED_DEP" == "true" ]]; then
    echo "=== Registering $NAME in [workspace.dependencies] ==="
    publish_file "$ROOT/Cargo.toml" "$PY" - "$ROOT/Cargo.toml" "$NAME" <<'PY'
import re, sys
path, name = sys.argv[1], sys.argv[2]
src = open(path).read()
if re.search(rf'^\s*{re.escape(name)}\s*=', src, re.M):
    print("  already present, skipping", file=sys.stderr)
    sys.stdout.write(src)
else:
    line = f'{name} = {{ path = "crates/{name}" }}\n'
    new = re.sub(r'^\[workspace\.dependencies\]\n', lambda m: m.group(0) + line, src, count=1, flags=re.M)
    if new == src:
        sys.exit("  [workspace.dependencies] not found — add the path dep manually")
    sys.stdout.write(new)
    print(f"  added {name} = {{ path = \"crates/{name}\" }}", file=sys.stderr)
PY
  fi

  ROOTDIR=$(basename "$ROOT")

  # clippy, not build: the workspace denies pedantic/cargo lint groups that a
  # plain `cargo build` never runs (e.g. cargo_common_metadata, doc_markdown).
  # clippy compiles as well, so this also serves as the build check.
  echo "=== Checking $NAME (clippy) ==="
  ( cd "$ROOT" && BUILD_QUEUE_LOCAL_REASON="the new project check lints the generated crate" cargo clippy -p "$NAME" )

  echo "=== Formatting ==="
  fmt_nightly=$(read_template_pin "$TEMPLATE_CI" FMT_NIGHTLY \
    's/^[[:space:]]*FMT_NIGHTLY:[[:space:]]+(nightly-[0-9]{4}-[0-9]{2}-[0-9]{2})[[:space:]]*$/\1/p')
  if ! RUSTUP_AUTO_INSTALL=0 rustup which --toolchain "$fmt_nightly" rustfmt >/dev/null 2>&1; then
    rustup toolchain install "$fmt_nightly" --profile minimal --component rustfmt
  fi
  ( cd "$ROOT" && cargo "+$fmt_nightly" fmt -p "$NAME" )
  # Run taplo from the workspace root so it loads the workspace's taplo.toml and
  # its include/exclude patterns match the relative paths. Running it from an
  # unrelated cwd loads the wrong config and silently excludes both files.
  ( cd "$ROOT" && taplo fmt Cargo.toml "crates/$NAME/Cargo.toml" )

  echo "=== Committing to the workspace repo ==="
  (
    cd "$ROOT"
    git add "crates/$NAME" Cargo.toml ":(exclude)crates/$NAME/.rust-generate-owner"
    if ! git diff --cached --quiet -- "crates/$NAME" Cargo.toml; then
      git commit --only -m "feat: scaffold $NAME workspace member" -- "crates/$NAME" Cargo.toml ":(exclude)crates/$NAME/.rust-generate-owner"
    fi
  )
  complete_generation

  echo "=== Done! ==="
  echo "Member: $DEST"
  echo "Built, formatted, and committed to $ROOTDIR. Push when ready."
  exit 0
fi

# =========================================================================
# Standalone (original behavior)
# =========================================================================
DEST="$HOME/rust/$NAME"

generate_project --define "workspace_member=false"

cd "$DEST"

if [[ "$BEVY" == "true" ]]; then
  echo "=== Adding Bevy dependencies ==="
  cargo add bevy --no-default-features
  if [[ "$CRATE_TYPE" == "lib" ]]; then
    cargo add --dev bevy
  fi
fi

echo "=== Excluding settings.local.json from git ==="
if ! grep -qxF 'settings.local.json' .git/info/exclude; then
  echo "settings.local.json" >> .git/info/exclude
fi

echo "=== Creating default settings.local.json ==="
mkdir -p .claude
if [[ ! -f .claude/settings.local.json ]]; then
  publish_file .claude/settings.local.json cat "$HOME/.claude/templates/settings_local.json"
fi

if ! command -v cargo-mend &>/dev/null; then
  cargo_mend_version=$(read_template_pin "$TEMPLATE_CI" cargo-mend \
    's/^[[:space:]]*(run:[[:space:]]+)?cargo install cargo-mend --version '"$CARGO_VERSION_PATTERN"' --locked[[:space:]]*$/\2/p')
  echo "=== Installing cargo-mend ==="
  rustup component add rustc-dev llvm-tools-preview
  # Allow cargo-mend to use the unstable rustc_private feature on stable Rust.
  RUSTC_BOOTSTRAP=1 cargo install cargo-mend --version "$cargo_mend_version" --locked
fi

echo "=== Formatting Cargo.toml ==="
taplo fmt Cargo.toml

echo "=== Generating Cargo.lock ==="
cargo generate-lockfile

echo "=== Creating initial commit ==="
git add -A -- . ':(exclude).rust-generate-owner'
if ! git diff --cached --quiet; then
  git commit -m "Initial commit"
fi
complete_generation

echo "=== Done! ==="
echo "Project: $DEST"
