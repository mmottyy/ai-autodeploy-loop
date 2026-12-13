# Project guidance for automated development

Replace the path lists with reviewed copies of the host's `ALLOW`, `DENY`, and `URL_CHECK_PATHS` before enabling the loop. Until this is done, return `needs-human`. The host applies its own configuration at deployment time.

- Example `ALLOW` for a web project includes `web/`, `tests/`, `docs/manual-checks.md` and `BACKLOG.md`. The cycle script checks off the selected backlog item.
- Example `DENY` includes dependency files, build and CI files, deployment scripts, security headers and their callers, agent configuration, instructions, and the complete `.autoloop/` and `.deploy/` trees.
- Example `URL_CHECK_PATHS` includes `web/`. Keep new external URLs out of paths covered by it.
- Use the installed dependencies and `sh .autoloop/verify.sh`. A human handles dependency and policy changes.
- Keep credentials and private data outside the workspace, including Git, test fixtures and output. Avoid reading login state. Do not push, deploy, or use host services from the dev container.
