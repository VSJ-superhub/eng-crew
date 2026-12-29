---
name: eng-crew-issues
description: Draft, create and update shared GitHub issues with eng-crew. Use when the user wants to split a goal into tasks for a group, file them as GitHub issues, or change or close an existing issue of a shared eng-crew project.
---
# Shared GitHub issues with eng-crew

eng-crew holds the rules and does every write. This skill says how to ask it.
Use the eng-crew MCP tools. If they are not there, use the `eng-crew` CLI.
Do not write issues with `gh` yourself: you lose the checks and the retry safety.

The project must be shared and have the GitHub import on. If eng-crew refuses,
tell the user the reason. Do not switch a project to shared unless the user asks.

## Create issues from a goal

1. Ask the user for the goal, if it is not clear.
2. Call `draft_issues(project_path, goal)`
   (CLI: `eng-crew issues draft <path> "<goal>"`).
3. Show the user the WHOLE list: each title, description, `Done when`, area,
   assignee and what blocks it. Do not summarize it.
4. Apply the user's changes with `edit_issue_draft(draft_id, tasks)`
   (CLI: `eng-crew issues edit <id> --file tasks.json`). Then show the whole
   list again.
5. Ask: "Create these issues on GitHub?" Wait for a clear yes to this exact list.
6. Call `publish_issues(draft_id, approval)` with the approval code of the list
   that the user saw (CLI: `eng-crew issues publish <id>`).
7. If it stops part way, call it again with the same code. It creates only what
   is missing. Do not draft the goal again.

## Change or close an issue

1. Call `preview_issue_update(project_path, number, ...)` with no change to read
   the issue (CLI: `eng-crew issues update <path> <number>`).
2. Call it again with the change. `body` is the whole new text.
3. Show the user the change that eng-crew returns.
4. Ask for a yes. Then call `apply_issue_update(change_id)`.
5. If the issue changed on GitHub, eng-crew refuses. Preview it again and show
   the new change to the user.

Never approve for the user. A request to plan the work is not an approval.
