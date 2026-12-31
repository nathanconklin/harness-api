"""Optional offline interoperability check against the neighboring chatbot checkout."""

import ast
import base64
import io
import json
import sys
from pathlib import Path

import pytest
from PIL import Image
from test_application_key import install

from harness_api.config import load_config

ROOT = Path(__file__).resolve().parents[1]
CHATBOT = ROOT.parent / "chatbot-with-cot-visualization"


def research_schemas(include_web=False):
    # Read literal schema arguments only. Avoid importing the unrelated research sandbox.
    tree = ast.parse((CHATBOT / "src/services/research_tools.py").read_text(encoding="utf-8"))
    assignments = {
        node.targets[0].id: node.value
        for node in tree.body
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
    }

    class Values(ast.NodeTransformer):
        def visit_Name(self, node):
            return assignments[node.id]

    result = []
    for call in assignments["TOOLS"].elts:
        assert call.func.id == "tool_schema"
        name, description, properties, required = [ast.literal_eval(Values().visit(a)) for a in call.args]
        if include_web or name not in ("web_search", "read_url"):
            result.append(
                dict(
                    type="function",
                    function=dict(
                        name=name,
                        description=description,
                        parameters=dict(
                            type="object",
                            properties=properties,
                            required=required,
                            additionalProperties=False,
                        ),
                    ),
                )
            )
    return result


@pytest.mark.skipif(not CHATBOT.is_dir(), reason="Requires the neighboring chatbot checkout")
@pytest.mark.parametrize("application", [True, False])
@pytest.mark.parametrize("stateless", [False, True])
def test_chatbot_registry_real_schemas_and_sse(env, monkeypatch, application, stateless):
    monkeypatch.syspath_prepend(str(CHATBOT))
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    from src.config.model_registry import load_registry
    from src.config.settings import Settings
    from src.services.provider_policy import validate_provider_target
    from src.services.streaming import SSEDecoder, parse_provider_event

    values = dict(
        line.replace("<HOST>", "localhost").split("=", 1)
        for line in (ROOT / "examples/chatbot/registry.env.example").read_text().splitlines()
        if line and not line.startswith("#")
    )
    registry = load_registry(values)
    profile = registry.text[registry.default_text].profile
    settings = Settings(registry=registry, allowed_provider_hosts=(values["ALLOWED_PROVIDER_HOSTS"],))
    assert validate_provider_target(profile, settings).base_url == "https://localhost:9443/v1"
    c, svc, _, _ = env
    if application:
        monkeypatch.delenv("HARNESS_API_KEY", raising=False)
        headers = install(svc)
    else:
        svc.cfg.key_policies["chatbot"] = load_config(ROOT / "config/harness.example.yaml").key_policies[
            "chatbot"
        ]
        headers = {"Authorization": "Bearer " + svc.auth.issue("alice", "browser-backend", "chatbot")}
    tools = research_schemas()
    assert len(tools) == 3
    messages = [{"role": "user", "content": "[tool] Search the document."}]
    payload = dict(
        model=profile.model,
        messages=messages,
        max_tokens=profile.output_limit,
        stream=True,
        reasoning_effort=profile.reasoning_effort,
        params={"function_calling": "native"},
        tools=tools,
    )

    chat_headers = dict(headers)
    if stateless:
        chat_headers["X-Harness-Interaction-Mode"] = "stateless"

    def exchange():
        result = c.post("/v1/chat/completions", headers=chat_headers, json=payload)
        assert result.is_success, result.text
        decoder = SSEDecoder()
        events = [parse_provider_event(item) for item in decoder.feed(result.text)]
        assert events[-1][1]
        return [frame["choices"][0]["delta"] for frame, done in events if not done]

    call = next(d["tool_calls"][0] for d in exchange() if "tool_calls" in d)
    assert call["function"]["name"] == "document_search"
    query = json.loads(call["function"]["arguments"])["query"]
    matches = [line for line in ["fixture evidence", "unrelated"] if query in line]
    assert matches == ["fixture evidence"]
    messages.extend(
        [
            dict(role="assistant", tool_calls=[call], content=None),
            dict(role="tool", tool_call_id=call["id"], content=json.dumps(matches)),
            dict(role="system", content="Answer now with no further calls."),
        ]
    )
    payload.update(tools=[], tool_ids=[], features={"web_search": False})
    assert any("Received client tool result" in delta.get("content", "") for delta in exchange())
    image = registry.images[registry.default_image]
    response = c.post(
        "/v1/images/generations",
        headers=headers,
        json=dict(
            model=image.model,
            prompt="a blue square",
            n=1,
            size=f"{image.width}x{image.height}",
            quality="auto",
            output_format="png",
            stream=False,
        ),
    )
    assert response.is_success
    with Image.open(
        io.BytesIO(base64.b64decode(response.json()["data"][0]["b64_json"], validate=True))
    ) as picture:
        assert picture.format == "PNG" and picture.size == (1024, 1024)
        picture.verify()
