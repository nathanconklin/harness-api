"""Server-owned tool definitions. The model and client cannot register a managed handler."""

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from ..common import require
from ..security import check_content
from ..services.broker import fetch
from ..services.files import local
from ..services.planning import CHECK_DESCRIPTIONS, CHECKS, ITEMS, proposal, questions, review_proposal
from ..services.references import describe, read_approved
from ..services.vision import image_content
from ..storage import atomic


def visible(value):
    require(
        isinstance(value, str) and not re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", value),
        502,
        "invalid_output",
        "Invalid CLI message.",
    )
    check_content(value)
    return value


async def perform(cfg, r, workspace, name, args):
    if name == "harness_exec":
        require(
            cfg.execution_profile in ("linux", "wsl2"),
            503,
            "isolation_unavailable",
            "Linux sandbox required.",
        )
        from ..platforms.linux import execute

        return await execute(cfg, workspace, args["argv"], r["mode"] == "plan")
    require(name == "harness_fetch" and r["mode"] != "plan")
    sha, data = await fetch(cfg, r.get("dependency_lock", {}), args["source"], args["package"])
    target = local(workspace, "downloads/" + sha)
    require(not target.exists(), 409, "collision", "Dependency already present.")
    atomic(target, data)
    return {"path": "downloads/" + sha, "sha256": sha}


@dataclass
class Outcome:
    result: object = None
    event: dict | None = None
    content: dict | None = None


async def execute_command(cfg, workspace, run, args):
    return Outcome(await perform(cfg, run, workspace, "harness_exec", args))


async def download(cfg, workspace, run, args):
    return Outcome(await perform(cfg, run, workspace, "harness_fetch", args))


async def reference(cfg, workspace, run, args):
    op = describe(cfg, args["name"])
    if op in run.get("granted_operations", []):
        return Outcome(read_approved(cfg, op))
    return Outcome(
        event=dict(
            type="permission",
            operation=op,
            justification="Read this registered reference into the current Codex session.",
        )
    )


async def progress(cfg, workspace, run, args):
    text = visible(args["message"])
    require(0 < len(text) <= 2048)
    return Outcome("Delivered.", dict(type="activity", text=text))


async def view_image(cfg, workspace, run, args):
    return Outcome(content=image_content(workspace, run, args.get("index"), cfg.limits))


async def propose(cfg, workspace, run, args):
    return Outcome(*review_proposal(run, args))


async def goal_scope(cfg, workspace, run, args):
    if args == {"assessment": "within_scope"}:
        return Outcome("Continue only the approved objective.")
    require(
        set(args) - {"check_descriptions"} == {"assessment", "objective", "tasks", "criteria", "checks"}
        and args["assessment"] == "revision"
        and isinstance(args["objective"], str)
        and 0 < len(args["objective"].strip()) <= 8192
    )
    details = proposal({k: v for k, v in args.items() if k not in {"assessment", "objective"}})
    return Outcome(event=dict(type="plan_revision", objective=args["objective"], proposal=details))


async def task(cfg, workspace, run, args):
    return Outcome(
        "Progress recorded.", dict(type="progress", index=args.get("index"), status=args.get("status"))
    )


async def ask_group(cfg, workspace, run, args):
    return Outcome(event=dict(type="question", questions=questions(args.get("questions"))))


async def ask(cfg, workspace, run, args):
    text = visible(args["question"])
    require(0 < len(text) <= 2048)
    return Outcome(
        event=dict(
            type="question", questions=[dict(id="reply", type="text", text=text, allow_free_text=True)]
        )
    )


@dataclass(frozen=True)
class ManagedTool:
    description: str
    properties: dict | Callable
    handler: Callable[..., Awaitable[Outcome]]
    modes: tuple[str, ...] = ("normal", "plan", "goal")
    features: tuple[str, ...] = ()
    available: Callable = lambda cfg, run: True
    activity: str | None = None
    required: tuple[str, ...] | None = None

    def schema(self, name, cfg, run):
        props = self.properties(cfg, run) if callable(self.properties) else self.properties
        return dict(
            name=name,
            description=self.description,
            inputSchema=dict(
                type="object",
                properties=props,
                required=list(self.required or props),
                additionalProperties=False,
            ),
        )


strings = {"type": "array", "items": {"type": "string"}}
MANAGED_TOOLS = {
    "harness_exec": ManagedTool(
        "Execute an argv array in the project's isolated /workspace. Use this tool for all project file access. The controller's own directory is empty.",
        {"argv": {"type": "array", "items": {"type": "string"}}},
        execute_command,
        features=("isolated_commands",),
        activity="Running an isolated command.",
    ),
    "harness_fetch": ManagedTool(
        "Fetch a declared pinned dependency into downloads/ by its hash.",
        lambda cfg, r: {
            "source": {"type": "string", "enum": sorted(cfg.isolation.development_sources)},
            "package": {"type": "string"},
        },
        download,
        modes=("normal", "goal"),
        features=("isolated_commands",),
        available=lambda cfg, r: bool(cfg.isolation.development_sources),
        activity="Fetching a pinned dependency.",
    ),
    "harness_read_reference": ManagedTool(
        "Ask permission to read one registered public text reference.",
        lambda cfg, r: {"name": {"type": "string", "enum": sorted(cfg.isolation.approved_read_mounts)}},
        reference,
        features=("isolated_commands", "read_reference", "permissions"),
        available=lambda cfg, r: bool(cfg.isolation.approved_read_mounts),
    ),
    "harness_progress": ManagedTool(
        "Post a short user-visible work update. Never include secrets or internal reasoning.",
        {"message": {"type": "string", "maxLength": 2048}},
        progress,
    ),
    "harness_propose_checks": ManagedTool(
        "Record success criteria, ordered tasks and read-only verification argv arrays for human approval. Use an empty checks list if no checks apply.",
        {"tasks": ITEMS, "criteria": ITEMS, "checks": CHECKS, "check_descriptions": CHECK_DESCRIPTIONS},
        propose,
        required=("tasks", "criteria", "checks"),
        modes=("plan",),
        features=("isolated_commands",),
    ),
    "harness_goal_scope": ManagedTool(
        "After human steering or web research assess the approved goal before further work. Use within_scope alone for unchanged scope. For revision supply the full revised objective, tasks, criteria and independent checks for approval.",
        {
            "assessment": {"type": "string", "enum": ["within_scope", "revision"]},
            "objective": {"type": "string"},
            "tasks": strings,
            "criteria": strings,
            "checks": CHECKS,
            "check_descriptions": CHECK_DESCRIPTIONS,
        },
        goal_scope,
        required=("assessment",),
        modes=("goal",),
        features=("steering",),
    ),
    "harness_task": ManagedTool(
        "Report progress for an approved task by 1-based index. Only the supervisor can mark work verified.",
        {
            "index": {"type": "integer", "minimum": 1},
            "status": {"type": "string", "enum": ["working", "done", "blocked"]},
        },
        task,
        modes=("goal",),
        available=lambda cfg, r: bool(r.get("tasks")),
    ),
    "harness_question": ManagedTool(
        "Pause to ask the user a question.",
        {"question": {"type": "string", "maxLength": 2048}},
        ask,
        features=("questions",),
    ),
    "harness_questions": ManagedTool(
        "Ask a group of related questions. Recommended is an option ID.",
        {
            "questions": {
                "type": "array",
                "maxItems": 10,
                "items": {
                    "type": "object",
                    "required": ["id", "text", "type"],
                    "properties": {
                        "id": {"type": "string"},
                        "text": {"type": "string"},
                        "context": {"type": "string"},
                        "type": {"enum": ["text", "yes_no", "single_select", "multiple_select"]},
                        "allow_free_text": {"type": "boolean"},
                        "recommended": {"type": "string"},
                        "options": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "required": ["id", "label"],
                                "properties": {
                                    "id": {"type": "string"},
                                    "label": {"type": "string"},
                                },
                            },
                        },
                    },
                },
            }
        },
        ask_group,
        features=("questions",),
    ),
    "harness_view_image": ManagedTool(
        "Inspect an image explicitly supplied with this turn.",
        lambda cfg, r: {"index": {"type": "integer", "minimum": 1, "maximum": len(r["input_images"])}},
        view_image,
        features=("image_input",),
        available=lambda cfg, r: bool(r.get("input_images")),
    ),
}


def managed_tools(cfg, run, features):
    if run["mode"] == "image" or run.get("startup_check"):
        return {}
    disabled = cfg.harnesses["codex"].disabled_managed_tools
    return {
        name: tool
        for name, tool in MANAGED_TOOLS.items()
        if name not in disabled
        and not (
            run.get("interaction_mode") == "stateless" and name in {"harness_question", "harness_questions"}
        )
        and (not run.get("search_probe") or name in ("harness_progress", "harness_goal_scope"))
        and run["mode"] in tool.modes
        and set(tool.features) <= set(features)
        and tool.available(cfg, run)
    }


def effective_features(harness, features):
    disabled = harness.disabled_managed_tools
    blocked = set()
    if not harness.allow_client_tools:
        blocked.add("client_tools")
    if "harness_view_image" in disabled:
        blocked.add("image_input")
    if "harness_read_reference" in disabled:
        blocked.update(("permissions", "read_reference"))
    if {"harness_question", "harness_questions"} <= set(disabled):
        blocked.add("questions")
    return [feature for feature in features if feature not in blocked]


def declarations(cfg, r, features):
    """Legacy transcript adapter only uses the workspace broker tools."""
    return [
        dict(type="function", **tool.schema(name, cfg, r))
        for name, tool in managed_tools(cfg, r, features).items()
        if name in {"harness_exec", "harness_fetch", "harness_read_reference"}
    ]


def client_functions(cfg, run, features):
    tools = run.get("tools", [])
    if not tools:
        return {}
    require(
        run["mode"] in ("normal", "goal")
        and not run.get("startup_check")
        and cfg.harnesses["codex"].allow_client_tools
        and "client_tools" in features,
        403,
        "tool_not_authorized",
        "Client functions are disabled for this run.",
        "tools",
    )
    result = {}
    for entry in tools:
        f = entry["function"]
        name = f["name"]
        require(
            isinstance(name, str)
            and name.isidentifier()
            and len(name) <= 64
            and not name.startswith("harness_")
            and name not in MANAGED_TOOLS
            and name not in result,
            param="tools",
        )
        result[name] = dict(name=name, description=f.get("description", ""), inputSchema=f["parameters"])
    return result
