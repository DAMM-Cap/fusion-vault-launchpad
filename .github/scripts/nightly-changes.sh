#!/usr/bin/env bash
# Decide whether the nightly long-running suites must run for HEAD.
#
# Baseline: the newest completed run of this workflow on main whose `changes` job succeeded, so
# a run that failed before deciding (API error, checkout failure, timeout) never counts as tested.
#   - forced, no baseline, or baseline not an ancestor of HEAD  -> run
#   - any non-doc file changed since the baseline                -> run
#   - no code change and the baseline run concluded success      -> skip (code=false)
#   - no code change and the baseline run did not succeed        -> fail without running, so a red
#     nightly stays red until code changes or someone forces a run (only while the baseline is within
#     the newest 30 runs; after that it is treated as no baseline and the suites run again)
# Any API or git failure exits non-zero (set -e); that run is never a baseline.
# Writes `code=true|false` to $GITHUB_OUTPUT and the reason to $GITHUB_STEP_SUMMARY.
#
# Env: GH_TOKEN, GITHUB_REPOSITORY, GITHUB_OUTPUT, GITHUB_STEP_SUMMARY, FORCE (true|false),
#      WORKFLOW_FILE (e.g. nightly.yml), GATE_JOB (display name of the job running this script;
#      must not change, or no baseline is found and every night runs).
#      Needs full history (checkout fetch-depth: 0).
set -euo pipefail

: "${GITHUB_REPOSITORY:?}" "${GITHUB_OUTPUT:?}" "${WORKFLOW_FILE:?}" "${GATE_JOB:?}"
summary="${GITHUB_STEP_SUMMARY:-/dev/null}"

decide() {
  echo "code=$1" >>"$GITHUB_OUTPUT"
  echo "nightly: code=$1 ($2)" | tee -a "$summary"
  exit 0
}

if [[ "${FORCE:-false}" == "true" ]]; then
  decide true "forced by workflow_dispatch"
fi

# "<run id> <conclusion> <head sha>", newest first.
runs="$(gh api "repos/${GITHUB_REPOSITORY}/actions/workflows/${WORKFLOW_FILE}/runs?branch=main&status=completed&per_page=30" \
  --jq '.workflow_runs[] | "\(.id) \(.conclusion) \(.head_sha)"')"

base=""
base_conclusion=""
while read -r run_id conclusion head_sha; do
  [[ -n "$run_id" ]] || continue
  gate="$(gh api "repos/${GITHUB_REPOSITORY}/actions/runs/${run_id}/jobs?per_page=100" \
    --jq "[.jobs[] | select(.name == \"${GATE_JOB}\")][0].conclusion // empty")"
  if [[ "$gate" == "success" ]]; then
    base="$head_sha"
    base_conclusion="$conclusion"
    break
  fi
done <<<"$runs"

if [[ -z "$base" ]]; then
  decide true "no previous run with a successful changes job"
fi
if ! git cat-file -e "${base}^{commit}" 2>/dev/null || ! git merge-base --is-ancestor "$base" HEAD; then
  decide true "baseline ${base} is not an ancestor of HEAD"
fi

# Docs and top-level markdown never change test behavior. Markdown below the root
# is not excluded: spec_lint reads strategies/*.md.
changed="$(git diff --name-only "$base" HEAD -- . \
  ':(exclude,glob)*.md' ':(exclude,glob)docs/**')"
if [[ -n "$changed" ]]; then
  decide true "$(wc -l <<<"$changed" | tr -d ' ') code file(s) changed since ${base}"
fi
if [[ "$base_conclusion" != "success" ]]; then
  message="last nightly at ${base} concluded ${base_conclusion} and no code changed since; push code or run with force=true"
  echo "::error::${message}"
  echo "nightly: ${message}" >>"$summary"
  exit 1
fi
decide false "no code changes since ${base}"
