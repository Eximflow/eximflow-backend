#!/bin/bash
# usage: train_go.sh <issue#> <branch> <prev-branch> <pr#>
# One merge-train step after <prev-branch> was squash-merged: merge prev's final state, then dev,
# resolving append conflicts keep-both (API_PLAN rows restored), checks, push, cancel the CI the
# push starts, squash-merge the PR. Stops at the first problem.
set -u
D=$(cd "$(dirname "$0")" && pwd); R=Eximflow/eximflow-backend
W=/Users/kushaldulani/Documents/projects/nt/eximflow/eximflow-wt
cd "$W/t-$1" || exit 2
git fetch -q origin
for ref in "origin/$3" origin/dev; do
  if ! git merge --no-edit -q "$ref" >/dev/null 2>&1; then
    echo "merge $ref: conflicts $(git diff --name-only --diff-filter=U | tr '\n' ' ')"
    python3 "$D/keep_both_merge.py" || { echo "STOP: unresolved after $ref"; exit 1; }
    git add -A app tests docs alembic 2>/dev/null; git commit -q --no-edit || exit 1
  fi
done
"$D/train_finish.sh" "$2" || exit 1
sleep 8
for id in $(gh run list -R $R --branch "$2" --limit 3 --json databaseId,status -q '.[]|select(.status!="completed")|.databaseId'); do
  gh run cancel -R $R "$id" >/dev/null 2>&1 && echo "cancelled CI $id"
done
gh pr merge "$4" -R $R --squash 2>&1 | grep -v -i -E 'hint|event|listen|subscri|timeout|details' | head -3
gh pr view "$4" -R $R --json state,mergeCommit -q '"PR '"$4"' \(.state) \(.mergeCommit.oid[0:8])"'
