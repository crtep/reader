# Reader

This repo lives in two places: the laptop and the server that runs the site (the git remote `server`,
checked out there as `~/reader`). Both are git repos with the same history. GitHub (`origin`) is the public copy.

- On the laptop: commit, then `deploy/push.sh`. It refuses if the server has work the laptop lacks;
  `deploy/pull.sh` brings that work over.
- On the server: edit `~/reader` in place, restart with `systemctl --user restart reader`, and
  **commit what you changed** (`git add -A && git commit`). Don't leave `.bak` copies instead of commits.
- Never copy one tree over the other (rsync, scp): that once erased four days of server-side work.
- The repo is public. Keep names, addresses, hostnames and tokens out of it; they belong in the
  server's `.env` and in git remotes.
