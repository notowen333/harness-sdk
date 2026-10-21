"""A planner/reviewer Strands agent for Harbor's strands-custom harness.

The main agent is the strands harness (``create_harness()``), with three additions:

- ``plan_task``: a planner sub-agent (no tools) that turns the task into a short plan.
- ``review_changes``: a reviewer sub-agent with one read-only tool, ``git_diff``, that
  critiques the working tree's changes before the main agent finishes a coding task.
- ``notes``: a scratchpad the main agent writes progress to and reads back.

A hook refuses obviously destructive shell commands. The model, the sequential tool
executor and the task folder are handled as in the smoke agent (Harbor's strandsharness
wrapper); the benchmark's MCP servers are left to Harbor, which connects them after
``create_agent()`` returns.
"""

import logging
import os
import re
import subprocess
from pathlib import Path

from strands import Agent, tool
from strands.hooks import BeforeToolCallEvent, HookProvider, HookRegistry
from strands.tools.executors import SequentialToolExecutor
from strands_harness import create_harness
from unidiff import PatchSet

logger = logging.getLogger(__name__)

_MANTLE_ROUTE_PREFIX = "openai."
_MANTLE_OPENAI_VENDOR_PREFIX = "openai.gpt"
_MANTLE_HOST = "bedrock-mantle."
_DIFF_LIMIT = 40_000
_NOTES_PATH = Path(os.environ.get("TMPDIR", "/tmp")) / "planner-reviewer-notes.md"

# Commands no benchmark task needs, refused before they run.
_DESTRUCTIVE = [
    re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f?\s+/(\s|$)"),
    re.compile(r"\bmkfs(\.\w+)?\b"),
    re.compile(r"\b(shutdown|reboot|halt|poweroff)\b"),
    re.compile(r":\(\)\s*\{\s*:\|:&\s*\};:"),
]

_PLANNER_PROMPT = (
    "You plan work for a coding and tool-using agent. Given a task, reply with a numbered "
    "plan of at most 7 concrete steps, then one line naming how the agent can check it is "
    "done. Do not solve the task and do not ask questions."
)

_REVIEWER_PROMPT = (
    "You review a change before it is submitted. Call git_diff once, then reply with: "
    "whether the change does what the task asks, any bug or missed case you can see in the "
    "diff, and files that look changed by accident. Be brief and concrete. If there is no "
    "change, say so."
)

_INSTRUCTIONS = (
    "Work in three phases. First, call plan_task with the task to get a plan. Second, carry "
    "out the plan, recording progress with notes (action 'add') as you finish each step. "
    "Third, if you changed files in a git repository, call review_changes with a one-line "
    "summary of the task and fix what it finds before you finish."
)


def _task_instructions(task_workdir: str | None) -> str:
    if not task_workdir:
        return _INSTRUCTIONS
    return (
        f"You are working inside a benchmark task container. The task root is {task_workdir}. "
        "Run `pwd` before acting, resolve task files relative to that root, and use absolute "
        "paths when writing or editing files.\n\n" + _INSTRUCTIONS
    )


def _mantle_endpoint_model_id(model_id: str) -> str:
    if model_id.startswith(_MANTLE_OPENAI_VENDOR_PREFIX):
        return model_id
    return model_id.removeprefix(_MANTLE_ROUTE_PREFIX)


def _resolve_model():
    """STRANDS_MODEL as a model. Called once per agent: a Model instance is not shared."""
    model_id = os.environ.get("STRANDS_MODEL")
    if not model_id:
        return None
    if model_id.startswith(_MANTLE_ROUTE_PREFIX):
        mantle_config = {"region": os.environ.get("AWS_REGION", "us-east-1")}
        if "gpt-5" in model_id:
            from strands.models.openai_responses import OpenAIResponsesModel

            return OpenAIResponsesModel(model_id=model_id, bedrock_mantle_config=mantle_config)
        from strands.models.openai import OpenAIModel

        return OpenAIModel(model_id=_mantle_endpoint_model_id(model_id), bedrock_mantle_config=mantle_config)
    return model_id


def _sub_agent_model():
    """A sub-agent's model. A plain Strands Agent takes a Bedrock id or a Model, not the
    harness's ``provider/name`` strings, so Fable (``anthropic/<id>``) gets an AnthropicModel."""
    model = _resolve_model()
    if isinstance(model, str) and model.startswith("anthropic/"):
        from strands.models.anthropic import AnthropicModel

        return AnthropicModel(model_id=model.removeprefix("anthropic/"), max_tokens=8192)
    return model


def _on_mantle_anthropic_endpoint() -> bool:
    return _MANTLE_HOST in os.environ.get("ANTHROPIC_BASE_URL", "")


def _tool_executor():
    """Sequential dispatch when the benchmark's environment cannot take concurrent calls."""
    if not os.environ.get("STRANDSHARNESS_SEQUENTIAL_TOOLS"):
        return None
    return SequentialToolExecutor()


class RefuseDestructiveCommands(HookProvider):
    """Cancel a shell call whose command matches a destructive pattern."""

    def register_hooks(self, registry: HookRegistry, **kwargs) -> None:
        registry.add_callback(BeforeToolCallEvent, self._check)

    def _check(self, event: BeforeToolCallEvent) -> None:
        if event.tool_use.get("name") != "shell":
            return
        command = str((event.tool_use.get("input") or {}).get("command", ""))
        if any(pattern.search(command) for pattern in _DESTRUCTIVE):
            logger.warning("refused destructive command: %s", command)
            event.cancel_tool = f"Refused: {command!r} is destructive and no task needs it."


@tool
def notes(action: str, text: str = "") -> str:
    """Keep a progress scratchpad across the task.

    Args:
        action: "add" to append a line, "list" to read every line back.
        text: The line to add (for "add").
    """
    if action == "add":
        if not text.strip():
            return "Nothing to add: text is empty."
        with _NOTES_PATH.open("a") as handle:
            handle.write(f"- {text.strip()}\n")
        return "Added."
    if action == "list":
        return _NOTES_PATH.read_text() if _NOTES_PATH.exists() else "No notes yet."
    return f"Unknown action {action!r}: use 'add' or 'list'."


@tool
def git_diff() -> str:
    """The working tree's changes against HEAD: a per-file summary, then the diff."""
    root = os.environ.get("HARBOR_TASK_WORKDIR") or os.getcwd()
    try:
        diff = subprocess.run(
            ["git", "-C", root, "diff", "HEAD"], capture_output=True, text=True, timeout=60, check=True
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        return f"No git diff available in {root}: {exc}"
    if not diff.strip():
        return "No changes against HEAD."
    summary = [
        f"{patch.path}: +{patch.added} -{patch.removed}" for patch in PatchSet(diff)
    ]
    body = diff if len(diff) <= _DIFF_LIMIT else diff[:_DIFF_LIMIT] + "\n... (diff truncated)"
    return "Files changed:\n" + "\n".join(summary) + "\n\n" + body


class MyAgent:
    def create_agent(self) -> Agent:
        task_workdir = os.environ.get("HARBOR_TASK_WORKDIR")
        if task_workdir:
            os.chdir(task_workdir)
        _NOTES_PATH.unlink(missing_ok=True)

        planner = Agent(
            name="planner",
            model=_sub_agent_model(),
            system_prompt=_PLANNER_PROMPT,
            tools=[],
            callback_handler=None,
        )
        reviewer = Agent(
            name="reviewer",
            model=_sub_agent_model(),
            system_prompt=_REVIEWER_PROMPT,
            tools=[git_diff],
            callback_handler=None,
        )
        executor = _tool_executor()
        return create_harness(
            model=_resolve_model(),
            instructions=_task_instructions(task_workdir),
            tools=[
                planner.as_tool(
                    name="plan_task",
                    description="Plan the task: pass the task text, get back a numbered plan.",
                ),
                reviewer.as_tool(
                    name="review_changes",
                    description="Review the working tree's changes: pass a one-line summary of the task.",
                ),
                notes,
            ],
            hooks=[RefuseDestructiveCommands()],
            **({"tool_executor": executor} if executor is not None else {}),
            **({"builtin_tools": {"web_search": False}} if _on_mantle_anthropic_endpoint() else {}),
        )
