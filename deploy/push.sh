#!/bin/sh
# Deploy: push this repo's main branch into the server's copy (itself a git repo) and restart the web UI.
# The server is the git remote named "server":  git remote add server you@example.com:reader
#
# Git does the guarding. The server's repo takes a push only if its files have no uncommitted edits and
# its history holds nothing this repo lacks, so work done on the server can't be overwritten from here.
# When the push is refused, run deploy/pull.sh to bring the server's work here, then deploy again.
set -eu
cd "$(dirname "$0")/.."
# One connection for the push and the restart.
export GIT_SSH_COMMAND="ssh -o ControlMaster=auto -o ControlPath=$HOME/.ssh/cm-%r@%h:%p -o ControlPersist=10m"
host=$(git remote get-url server | cut -d: -f1)

if [ -n "$(git status --porcelain)" ]; then
    echo "Not deploying: uncommitted changes here would not be included. Commit them first." >&2
    git status --short >&2
    exit 1
fi
if ! git push server main; then
    echo "Not deployed: the server's copy has work this repo lacks. Run deploy/pull.sh, then deploy again." >&2
    exit 1
fi
$GIT_SSH_COMMAND "$host" 'cd ~/reader && ~/.local/bin/uv sync --no-dev -q && systemctl --user restart reader'
