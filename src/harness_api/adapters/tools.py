from ..common import require
from ..services.broker import fetch
from ..services.files import local
from ..storage import atomic


def spec(name, description, properties):
    return dict(
        type="function",
        name=name,
        description=description,
        inputSchema=dict(
            type="object", properties=properties, required=list(properties), additionalProperties=False
        ),
    )


def declarations(cfg, r, features):
    if "isolated_commands" not in features or r["mode"] == "image":
        return []
    result = [
        spec(
            "harness_exec",
            "Execute an argv array in the project's isolated /workspace. Use this tool for all project file access. The controller's own directory is empty.",
            {"argv": {"type": "array", "items": {"type": "string"}}},
        )
    ]
    if cfg.isolation.approved_read_mounts and "read_reference" in features:
        result.append(
            spec(
                "harness_read_reference",
                "Ask permission to read one registered public text reference.",
                {"name": {"type": "string", "enum": sorted(cfg.isolation.approved_read_mounts)}},
            )
        )
    if cfg.isolation.development_sources and r["mode"] != "plan":
        result.append(
            spec(
                "harness_fetch",
                "Fetch a declared pinned dependency into downloads/ by its hash.",
                {
                    "source": {"type": "string", "enum": sorted(cfg.isolation.development_sources)},
                    "package": {"type": "string"},
                },
            )
        )
    return result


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
