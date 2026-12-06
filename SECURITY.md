# Security policy

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub Security Advisories:
<https://github.com/mmottyy/ai-autodeploy-loop/security/advisories/new>

Do not open a public issue for a vulnerability. Include what you did, what you expected, and what happened
(a minimal reproduction with the stubs in `tests/` is ideal).

## What counts as a vulnerability here

This project assumes that **the agent in the dev container is untrusted**. The defenses are the checks that run
on the host (`host/bin/autodeploy.sh`). Examples of what we want to hear about:

- a way for code in the workspace to get a change outside `ALLOW` (or inside `DENY`) deployed without `--reviewed`
- a way to make the host run commands from the workspace (git hooks, git config, symlinks, FIFOs, file names, ...)
- a way to make the host write outside `.deploy/` or read a config file it should refuse
- a way to get a new external URL past `URL_CHECK_PATHS` that the README does not already list as a known limit
- a way for the agent to change a watched file without `container/autoloop.sh` noticing

Known limits are listed in the README ("Risks" and "Design"). Reports that make them worse are welcome too.

## Supported versions

Only the latest commit on `main` is supported.
