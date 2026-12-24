#!/bin/bash
# Delete finished throwaway gate/* branches (cloud-gate.sh) in the backend and frontend repos.
#
# Why: cloud-gate.sh deletes its gate/* branch when it finishes, but inside a Claude Code cloud session the GitHub
# proxy rejects branch deletions, so every gate run from a cloud builder leaves its branch behind (cloud-builder
# pilot, 2026-12-09). Run this from the Mac (SSH push) after cloud builders finish, or on a schedule.
#
# Usage: scripts/agents/gate-cleanup.sh [--dry-run]
# A branch is deleted only when every agent-gate run on it has completed, so a gate still running is never cut off.
set -euo pipefail

dry=""
[ "${1:-}" = "--dry-run" ] && dry=1

for repo in Eximflow/eximflow-backend Eximflow/eximflow-frontend; do
  refs=$(gh api "repos/${repo}/git/matching-refs/heads/gate/" --jq '.[].ref' 2>/dev/null || true)
  for ref in $refs; do
    branch=${ref#refs/heads/}
    open=$(gh run list -R "$repo" --branch "$branch" --limit 10 --json status \
      --jq '[.[] | select(.status != "completed")] | length')
    if [ "$open" != "0" ]; then
      echo "keep   ${repo} ${branch} (run in progress)"
      continue
    fi
    if [ -n "$dry" ]; then
      echo "would delete ${repo} ${branch}"
    else
      git push -q "git@github.com:${repo}.git" --delete "$branch" && echo "deleted ${repo} ${branch}"
    fi
  done
done
