#!/bin/sh
# Bring work done on the server into this repo: commit whatever is uncommitted there, then merge it here.
set -eu
cd "$(dirname "$0")/.."
export GIT_SSH_COMMAND="ssh -o ControlMaster=auto -o ControlPath=$HOME/.ssh/cm-%r@%h:%p -o ControlPersist=10m"
host=$(git remote get-url server | cut -d: -f1)

$GIT_SSH_COMMAND "$host" 'cd ~/reader && git add -A && if ! git diff --cached --quiet; then git commit -q -m "Edits made on the server, $(date -u +%Y-%m-%d)" && git show --stat --format="Committed on the server:" HEAD; fi'
git pull --no-rebase server main
