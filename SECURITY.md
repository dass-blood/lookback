# Security

## Bugs in lookback

lookback reads projects you may not have written, unpacks downloaded archives and runs `blood`. If you can make it run code, write outside its folders or leak a token, please don't put the details in a public issue.

Use [Report a vulnerability](https://github.com/dass-blood/lookback/security/advisories/new) on the Security tab. If that form isn't available to you, open an issue that only says you have a security report, and we'll find a private channel.

Say which version or commit you used and how to reproduce it. Fixes go into the latest release. Older ones don't get updates.

`lookback check` never runs the project it looks at. `lookback verify` runs the repros in `advisories/`, and `scripts/triage.py scaffold --blood` runs code copied from an issue, so read that code first. `--dry-run` prints it and runs nothing. These are by design. The programs get a short list of environment variables without tokens, but they run as you and can read your files.

## Bugs in Blood

The advisories here are about bugs that are already public. Report a security problem in the Blood compiler or its packages to [the Blood project](https://github.com/anomalyco/blood/security), not here. It can be added to lookback once it's public.
