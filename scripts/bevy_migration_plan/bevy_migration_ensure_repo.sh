#!/usr/bin/env bash
# Ensure Bevy repository is cloned and migration guides are available.
#
# For RC versions: guides ship in the repo. The containing directory was named
#   release-content/migration-guides/ (<= 0.18) and renamed to
#   _release-content/migration-guides/ (0.19+); both are detected.
# For final releases: guides are fetched from bevy-website and split into files
#
# Prints the resolved migration-guides directory as the final stdout line;
# all progress output goes to stderr.
#
# Usage: bevy_migration_ensure_repo.sh <version>
# Example: bevy_migration_ensure_repo.sh 0.18.0
#
# Exit codes: 0 = success, 1 = error

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ $# -ne 1 ]; then
    echo "Usage: $0 <version>" >&2
    echo "Example: $0 0.18.0" >&2
    exit 1
fi

VERSION="$1"
BEVY_REPO_DIR="${HOME}/rust/bevy-${VERSION}"

# Clone or update repository
if [ -d "${BEVY_REPO_DIR}/.git" ]; then
    echo "Repository already exists at ${BEVY_REPO_DIR}" >&2
    git -C "${BEVY_REPO_DIR}" checkout "v${VERSION}" 2>/dev/null || true
else
    echo "Cloning Bevy ${VERSION} to ${BEVY_REPO_DIR}" >&2
    rm -rf "${BEVY_REPO_DIR}"
    mkdir -p "$(dirname "${BEVY_REPO_DIR}")"
    "${SCRIPT_DIR}/../lib/py" "${SCRIPT_DIR}/../lib/started/build_folders.py" editable-repository \
        --path "${BEVY_REPO_DIR}" --url https://github.com/bevyengine/bevy.git \
        --ref "v${VERSION}" --depth 1 >&2
fi

# Resolve the migration-guides directory. The containing dir was renamed from
# release-content (<= 0.18) to _release-content (0.19+); detect whichever holds
# guides. RC versions ship guides in the repo; final releases do not.
GUIDES_DIR=""
for candidate in \
    "${BEVY_REPO_DIR}/release-content/migration-guides" \
    "${BEVY_REPO_DIR}/_release-content/migration-guides"; do
    if "${SCRIPT_DIR}/../lib/py" "${SCRIPT_DIR}/bevy_migration_split_guide.py" --check-dir "${candidate}"; then
        GUIDES_DIR="${candidate}"
        break
    fi
done

if [ -n "${GUIDES_DIR}" ]; then
    GUIDE_COUNT=$(find "${GUIDES_DIR}" -maxdepth 1 -name "*.md" 2>/dev/null | wc -l | tr -d ' ')
    echo "Found ${GUIDE_COUNT} migration guides in ${GUIDES_DIR}" >&2
else
    # Final releases ship no guides in the repo; fetch and split from bevy-website.
    echo "No migration guides in repo, fetching from bevy-website..." >&2
    GUIDES_DIR="${BEVY_REPO_DIR}/release-content/migration-guides"

    # Use the split script to fetch and split the consolidated guide
    "${SCRIPT_DIR}/../lib/py" "${SCRIPT_DIR}/bevy_migration_split_guide.py" \
        --version "${VERSION}" \
        --output-dir "${GUIDES_DIR}" >&2

    # Verify guides were created
    GUIDE_COUNT=$(find "${GUIDES_DIR}" -maxdepth 1 -name "*.md" 2>/dev/null | wc -l | tr -d ' ')
    if ! "${SCRIPT_DIR}/../lib/py" "${SCRIPT_DIR}/bevy_migration_split_guide.py" --check-dir "${GUIDES_DIR}"; then
        echo "Error: Failed to fetch migration guides from bevy-website" >&2
        exit 1
    fi
    echo "Fetched ${GUIDE_COUNT} migration guides from bevy-website" >&2
fi

# Final stdout line: the resolved migration-guides directory (callers capture this).
echo "${GUIDES_DIR}"
