#!/usr/bin/env bash
# Delete review prose after one delegated phase is safely shrunk and checkpointed.

set -euo pipefail

SESSION_DIR="${1:?Usage: clear_phase_review.sh <session_dir> <phase_id>}"
PHASE_ID="${2:?Usage: clear_phase_review.sh <session_dir> <phase_id>}"

if [[ ! -d "${SESSION_DIR}" || "${SESSION_DIR}" == "/" || "${SESSION_DIR}" == "${HOME}" \
    || ! -f "${SESSION_DIR}/progress_history_state.json" ]]; then
  printf 'ERROR: unsafe or missing session directory: %s\n' "${SESSION_DIR}" >&2
  exit 2
fi
if [[ ! "${PHASE_ID}" =~ ^[[:alnum:]._-]+$ ]]; then
  printf 'ERROR: invalid phase id: %s\n' "${PHASE_ID}" >&2
  exit 2
fi

# A file program keeps the working directory off the import path; a failed read stops the script.
SCRIPT_DIR="${BASH_SOURCE[0]%/*}"
PHASE_DIR="$("${SCRIPT_DIR}/../lib/py" "${SCRIPT_DIR}/phase_paths.py" "${SESSION_DIR}" "${PHASE_ID}")"

shopt -s nullglob
FILES=(
  "${SESSION_DIR}/phase_review_retrospective_${PHASE_ID}.md"
  "${SESSION_DIR}/phase_review_outcomes_${PHASE_ID}.md"
  "${SESSION_DIR}/architect_prompt_${PHASE_ID}.md"
  "${SESSION_DIR}/review_findings.txt"
  "${SESSION_DIR}/review_agent.log"
  "${SESSION_DIR}/review_agent"
  "${SESSION_DIR}/review_status"
  "${SESSION_DIR}"/review_prompt_*.md
  "${SESSION_DIR}"/review_findings_*.txt
  "${SESSION_DIR}"/review_agent_*.log
  # A phase's broad review runs one reviewer per lens, and each suffixes its own
  # copy of the four unnumbered names above.
  "${SESSION_DIR}"/review_findings_*
  "${SESSION_DIR}"/review_agent_*
  "${SESSION_DIR}"/review_status_*
  # A launch that names its phase keeps its review files in that phase's directory,
  # so only this phase's are cleared and a phase running beside it keeps its own.
  "${PHASE_DIR}"/review_*
  "${PHASE_DIR}"/ux_shots_*
)

# Select reviewers from staff before removing their phase files.
REVIEWERS="$("${SCRIPT_DIR}/../lib/py" "${SCRIPT_DIR}/phase_reviewers.py" "${SESSION_DIR}")"
while IFS= read -r worker; do
  [[ -n "${worker}" ]] || continue
  FILES+=(
    "${PHASE_DIR}/${worker}_status"*
    "${PHASE_DIR}/${worker}_pid"*
    "${PHASE_DIR}/${worker}_summary"*
    "${PHASE_DIR}/${worker}_reply"*
    "${PHASE_DIR}/${worker}_agent"*.log
  )
done <<< "${REVIEWERS}"

if ((${#FILES[@]})); then
  rm -f -- "${FILES[@]}"
fi
