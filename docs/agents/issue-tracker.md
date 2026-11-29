# Issue tracker: GitHub

Issues and specs for VirtualMate live in GitHub Issues (`siyuruolii/VirtualMate`). Use the `gh` CLI for all operations.

## Conventions

- **Confirm repo target**: `gh` infers the repo from `git remote -v`; verify with `gh repo view --json nameWithOwner` before creating issues if unsure.
- **Create an issue**: `gh issue create --title "..." --body "..."` (use `--body-file` or a heredoc for multi-line bodies).
- **Read an issue**: `gh issue view <number> --json number,title,body,labels,comments`.
- **List open issues**: `gh issue list --state open --json number,title,body,labels,comments --jq '[.[] | {number, title, body, labels: [.labels[].name], comments: [.comments[].body]}]'`.
- **Sub-issues**: `gh issue create --parent <parent> ...` or `gh issue edit <parent> --add-sub-issue <child>` (`gh` 2.94+). Fallback: put `Part of #<parent>` at the top of the child body.
- **Blocking dependencies**: `gh issue create --blocked-by <n>,<n> ...` or `gh issue edit <child> --add-blocked-by <blocker>`. Fallback: `Blocked by: #<n>, #<n>` at the top of the child body.
- **Count open blockers**: `gh api repos/{owner}/{repo}/issues/<n> --jq .issue_dependencies_summary.blocked_by` (0 means startable), or `gh issue view <n> --json blockedBy --jq '[.blockedBy.nodes[] | select(.state == "OPEN")] | length'`.
- **Comment / label / close**: `gh issue comment <n> --body "..."`, `gh issue edit <n> --add-label "..."` / `--remove-label "..."`, then `gh issue close <n>`.

## Pull requests as a triage surface

**PRs as a request surface: no.** External PRs are not triaged as feature requests. Note that GitHub shares one number space across issues and PRs (`gh pr view <n>` or `gh issue view <n>`).
