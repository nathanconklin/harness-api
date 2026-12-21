"""Authorization across gateway declarations, Codex configuration and the broker."""

import asyncio
import json
import runpy
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from harness_api.adapters import Registry, qualification_identity
from harness_api.adapters.diagnostics import Verification
from harness_api.adapters.probe import probe
from harness_api.adapters.tools import (
    MANAGED_TOOLS,
    ManagedTool,
    Outcome,
    client_functions,
    effective_features,
    managed_tools,
)
from harness_api.common import Fault
from harness_api.config import CODEX, Harness


@pytest.fixture
def policy(env, tmp_path):
    _, svc, _, _ = env
    svc.cfg.isolation.development_sources = {"pypi"}
    ref = (tmp_path / "reference.txt").resolve()
    ref.write_text("withheld")
    svc.cfg.isolation.approved_read_mounts = {"manual": ref}
    return svc.cfg


@pytest.fixture
def bridge():
    if sys.platform != "linux":
        pytest.skip("WSL controller requires Linux")
    return runpy.run_path(str(Path("scripts/codex-cli-linux.py")))


FEATURES = [
    "isolated_commands",
    "questions",
    "permissions",
    "read_reference",
    "image_input",
    "client_tools",
]


def test_eligible_tools_and_approval_boundaries(policy):
    def tools(mode):
        return managed_tools(policy, dict(mode=mode, tasks=["work"], input_images=["test"]), FEATURES)

    common = {
        "harness_progress",
        "harness_exec",
        "harness_read_reference",
        "harness_view_image",
        "harness_question",
        "harness_questions",
    }
    assert set(tools("normal")) == common | {"harness_fetch"}
    assert set(tools("plan")) == common | {"harness_propose_checks"}
    assert set(tools("goal")) == common | {"harness_fetch", "harness_task"}
    assert not tools("image")
    assert not managed_tools(policy, dict(mode="normal", startup_check=True), FEATURES)
    assert set(managed_tools(policy, dict(mode="normal"), [])) == {"harness_progress"}
    ref = tools("normal")["harness_read_reference"]
    pending = asyncio.run(ref.handler(policy, None, {}, {"name": "manual"}))
    assert pending.result is None and pending.event["type"] == "permission"
    assert "withheld" not in str(pending.event)
    granted = {"granted_operations": [pending.event["operation"]]}
    assert asyncio.run(ref.handler(policy, None, granted, {"name": "manual"})).result == "withheld"


def test_automatic_future_registration_and_exclusion(policy, bridge, monkeypatch):
    async def future(cfg, workspace, run, args):
        return Outcome("registered")

    name = "harness_future"
    before = qualification_identity(policy)
    monkeypatch.setitem(MANAGED_TOOLS, name, ManagedTool("Future test tool", {}, future))
    registered = qualification_identity(policy)
    assert before != registered
    run = dict(mode="normal")
    enabled = managed_tools(policy, run, FEATURES)
    assert asyncio.run(enabled[name].handler(policy, None, run, {})).result == "registered"
    tools = [tool.schema(k, policy, run) for k, tool in enabled.items()]
    config = tomllib.loads(bridge["mcp_config"](sorted(enabled), False))
    server = config["mcp_servers"]["harness"]
    assert server["enabled_tools"] == sorted(enabled)
    assert server["tools"] == {key: {"approval_mode": "approve"} for key in enabled}
    assert "default_tools_approval_mode" not in server
    assert bridge["check_tools"](dict(op="configure", tools=tools), config) == enabled.keys()
    policy.harnesses["codex"].disabled_managed_tools = [name, "harness_fetch"]
    assert qualification_identity(policy) != registered
    restricted = managed_tools(policy, run, FEATURES)
    assert set(enabled) - set(restricted) == {name, "harness_fetch"}
    with pytest.raises(ValueError):
        bridge["check_tools"](
            dict(op="configure", tools=tools),
            tomllib.loads(bridge["mcp_config"](sorted(restricted), False)),
        )
    server["tools"][name]["approval_mode"] = "auto"
    with pytest.raises(ValueError):
        bridge["check_tools"](dict(op="configure", tools=tools), config)


def test_toml_validation_and_empty_sessions(bridge):
    make = bridge["mcp_config"]
    for bad in [
        None,
        "tool",
        [1],
        ["duplicate", "duplicate"],
        ["x.y"],
        ["x\n[features]"],
        ['x"'],
        ["x" * 65],
    ]:
        with pytest.raises(ValueError):
            make(bad, False)
    with pytest.raises(ValueError):
        make(["harness_exec"], True)
    for image in (True, False):
        assert not make([], image)
        assert not bridge["check_tools"](dict(op="configure", tools=[]), {})
        with pytest.raises(ValueError):
            bridge["check_tools"](dict(op="configure", tools=[{"name": "unexpected"}]), {})


@pytest.mark.parametrize("name", ["harness_exec", "harness_progress", "harness_typo", "*"])
def test_invalid_exclusions(name):
    with pytest.raises(ValidationError):
        Harness(enabled=True, default_model="test", models={}, disabled_managed_tools=[name])


def test_clients_are_never_managed(policy):
    def client(*names):
        return dict(
            mode="normal",
            tools=[dict(function=dict(name=name, parameters={"type": "object"})) for name in names],
        )

    for bad in [("harness_future",), ("harness_exec",), ("a", "a"), ("invalid.key",)]:
        with pytest.raises(Fault):
            client_functions(policy, client(*bad), FEATURES)
    assert set(client_functions(policy, client("document_search"), FEATURES)) == {"document_search"}
    assert "document_search" not in managed_tools(policy, client("document_search"), FEATURES)
    h = policy.harnesses["codex"]
    h.allow_client_tools = False
    h.disabled_managed_tools = [
        "harness_question",
        "harness_questions",
        "harness_view_image",
        "harness_read_reference",
    ]
    assert effective_features(h, FEATURES) == ["isolated_commands"]
    with pytest.raises(Fault, match="disabled"):
        client_functions(policy, client("document_search"), FEATURES)


@pytest.mark.parametrize("endpoint", ["chat/completions", "responses"])
def test_client_policy_blocks_before_dispatch(env, endpoint):
    api, svc, _, _ = env
    svc.cfg.harnesses["codex"].allow_client_tools = False
    fn = dict(name="compute", parameters={"type": "object", "properties": {}})
    body = (
        dict(messages=[dict(role="user", content="test")], tools=[dict(type="function", function=fn)])
        if endpoint.startswith("chat")
        else dict(input="test", tools=[dict(type="function", **fn)])
    )
    result = api.post("/v1/" + endpoint, json=dict(model=CODEX, **body))
    assert result.status_code == 403 and result.json()["error"]["code"] == "tool_not_authorized"
    assert not svc.router.registry.starts
    assert not api.get("/v1/harness/conversations").json()["data"]


@pytest.mark.parametrize(
    "code,reply,hint",
    [
        ("missing_tools", "incorrect", None),
        ("missing_tools", "NO_TOOL_CATALOG", "catalog_unavailable"),
        ("missing_tools", "TOOL_NOT_FOUND", "tool_not_discovered"),
        ("missing_tools", "TOOL_DENIED", "provider_tool_denied"),
        ("missing_tools", "TOOL_ERROR", "provider_tool_error"),
        ("missing_tools", "TOOL_ERROR withheld", None),
        ("tool_session_rejected", "TOOL_ERROR", "tool_session_rejected"),
        ("tool_not_authorized", "incorrect", "tool_not_authorized"),
        ("probe_failed", "incorrect", None),
    ],
)
def test_probe_distinguishes_missing_tools_from_wrong_marker(env, monkeypatch, code, reply, hint):
    api, svc, _, _ = env
    svc.cfg.runtime_root.mkdir(exist_ok=True, parents=True)
    trace = Verification()

    class Driver:
        def __init__(self, *args):
            pass

        async def start(self, *args):
            pass

        async def turn(self, conversation, run):
            assert "harness_exec" in run["prompt"]
            assert "harness_progress" in run["prompt"]
            if code == "probe_failed":
                yield dict(type="activity", text="probe-start")
                yield dict(type="tool", kind="harness_exec")
            elif code != "missing_tools":
                self.trace.observe(
                    dict(event="tool_rejected", reason=code, arguments="withheld"), None, None
                )
            yield dict(type="text", text=reply)

        async def close(self):
            pass

    monkeypatch.setattr(
        Registry, "validate", lambda *a, **kw: dict(transport="codex-cli", features=["isolated_commands"])
    )
    monkeypatch.setattr("harness_api.adapters.probe.CodexCLI", Driver)
    with pytest.raises(Fault) as failure:
        api.runner.run(
            probe(svc.cfg, SimpleNamespace(live=True, model=None, effort=None, image=False, trace=trace))
        )
    assert failure.value.code == code
    assert trace.hint == hint
    assert "withheld" not in json.dumps(list(trace.events))


def test_discovery_matches_eligible_tools(policy, env, monkeypatch):
    api, svc, _, _ = env
    registry = svc.router.registry
    monkeypatch.setattr(registry, "simulation", False)
    monkeypatch.setattr(registry, "available", lambda route: route == CODEX)
    registry.reports[CODEX]["features"] = FEATURES
    policy.harnesses["codex"].disabled_managed_tools = [
        "harness_fetch",
        "harness_view_image",
        "harness_read_reference",
    ]
    caps = api.get("/v1/harness/capabilities").json()["models"][0]
    assert caps["id"] == CODEX
    assert caps["input_modalities"] == ["text"]
    assert "read_reference" not in caps["features"]
    assert "harness_propose_checks" in caps["managed_tools"]["plan"]
    assert "harness_task" in caps["managed_tools"]["goal"]
    for mode, names in caps["managed_tools"].items():
        assert set(names) == set(
            managed_tools(policy, dict(mode=mode, tasks=["task"], input_images=["image"]), FEATURES)
        )
