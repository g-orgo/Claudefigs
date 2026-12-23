---
description: Mark a split session as done by hand (or undo with --undo), so the items waiting on it start
allowed-tools: Bash(python3:*)
---

!`python3 "${CLAUDE_PLUGIN_ROOT}/scripts/mark_done.py" $ARGUMENTS`

Pass the split's 8-char id or its name (with or without `split-`); `--undo <ref>` removes the mark and `--list` lists the marks. A marked split counts as finished for the queue, `/prompt-splitter:sessions` and the pane, even while its session is still busy.

Show the output above to the user as is. Do not add commentary beyond one line.
