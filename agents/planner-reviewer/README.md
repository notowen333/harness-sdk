# planner-reviewer

A `strands-custom` agent for Harbor, more involved than `agents/smoke`: the strands harness
plus a planner sub-agent (`plan_task`), a reviewer sub-agent with a read-only `git_diff`
tool (`review_changes`), a `notes` scratchpad, and a hook that refuses destructive shell
commands. It has one PyPI requirement (`unidiff`).

Run it with `agent_source = {"repo": "notowen333/harness-sdk", "sha": "<commit>",
"path": "agents/planner-reviewer"}`, and the SDK and harness from the same commit.

Known gap: the sub-agents' tokens are not added to the main agent's usage in the Python SDK,
so a run's token counts cover the main agent only.
