# Coworker build — progress log

Living state for the autonomous build loop (design: specs/2026-12-05-manthana-coworker-design.md).
Read this first after any context reset.

## How the loop runs
- Claude orchestrates; Codex does the work: `codex exec -C <repo> -s workspace-write --json -o ~/code/codex-logs/<job>.final.md - < brief.md`
- Briefs in /private/tmp/claude-501/-Users-surajprasad/4b9fc713-274c-4f2f-a0a6-84ffbcced2ba/scratchpad/codex/, logs in ~/code/codex-logs/.
- Per version: plan → Codex critique → Codex builds task by task → Codex review → push → staging deploy → Chrome check → critic vs inventory → re-plan.
- Repos: ~/code/manthana (app), ~/code/manthana-infra (Terraform). Commit identity: Suraj Prasad <121998493+Jarus77@users.noreply.github.com>.

## Status
- 2026-12-05: prod redeployed (v0.7.9, ECS desired 1). Design approved + pushed (e167037).
- 2026-12-05: Codex drafting v0.8 plans: app (docs/superpowers/plans/2026-12-05-v0.8-foundation-app.md), infra (manthana-infra/docs/plans/2026-12-05-v0.8-staging-infra.md).

## Owner requests (standing)
- Use Claude in Chrome to walk the UI on staging/prod after each version and confirm everything works; send the owner links when ready for feedback.
- Landing page (latentspaces.in apex + Manthana marketing pages) must clearly explain what the product does. Reference: promptql.io landing + all sub-pages (structure and clarity only, own brand). Track: draft during v0.9, ship with each version reflecting only what's live.
- Parallelism approved: run several Codex sessions (and Codex subagents) at once. Parallel code tasks each get their own git worktree/branch (`codex exec --worktree` or `git worktree add`) and merge back after review, so they never clobber each other.
- UI verification split: Codex runs the routine browser checks with its Playwright MCP (`playwright` server is enabled in ~/.codex/config.toml) after every staging deploy (click through flows, screenshots to ~/code/codex-logs/screens/, console errors); Claude does the final Chrome walkthrough at version boundaries before sending the owner links.
- Ask the owner only for genuinely critical decisions. They will re-run `aws login` periodically.

## Blockers needing the owner
- (none yet)
