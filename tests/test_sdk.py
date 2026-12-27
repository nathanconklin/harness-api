import base64

import openai
import pytest

if int(openai.__version__.split(".")[0]) >= 3:
    import httpx2 as httpx
else:
    import httpx


def test_official_python_sdk(env):
    client, svc, auth, clock = env

    async def run():
        async with openai.AsyncOpenAI(
            api_key=auth[0]["Authorization"].split()[1],
            base_url="https://localhost/v1/",
            max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.ASGITransport(app=client.client._transport.app)),
        ) as sdk:
            rows = await sdk.models.list()
            assert len(rows.data) == 4
            assert (await sdk.models.retrieve("harness-api-agy")).id == "harness-api-antigravity"
            first = await sdk.chat.completions.with_raw_response.create(
                model="harness-api-agy", messages=[{"role": "user", "content": "Hi"}]
            )
            cid = first.headers["x-harness-conversation-id"]
            assert first.parse().choices[0].message.content == "Mock response: Hi"
            stream = await sdk.chat.completions.create(
                model="harness-api-agy",
                messages=[{"role": "user", "content": "Hello"}],
                stream=True,
                extra_headers={"X-Harness-Conversation-Id": cid},
                extra_body={"harness": {"underlying_model": "mock-antigravity-alt"}},
                reasoning_effort="high",
            )
            assert (
                "".join([chunk.choices[0].delta.content or "" async for chunk in stream])
                == "Mock response: Hello"
            )
            conv = await sdk.conversations.create()
            res = await sdk.responses.create(model="harness-api-claude", conversation=conv.id, input="Yes")
            assert res.output_text == "Mock response: Yes"
            events = await sdk.responses.create(
                model="harness-api-claude", previous_response_id=res.id, input="Again", stream=True
            )
            values = [e async for e in events]
            assert values[-1].response.output_text == "Mock response: Again"
            file = await sdk.files.create(file=("input.txt", b"fixture"), purpose="user_data")
            assert (await sdk.files.content(file.id)).content == b"fixture"
            generated = await sdk.images.generate(
                model="harness-api-codex-image", prompt="campus", size="1024x1024", n=1, output_format="png"
            )
            assert base64.b64decode(generated.data[0].b64_json).startswith(b"\x89PNG")

    client.runner.run(run())


def test_image_model_alias_requires_matching_qualification(env):
    from harness_api import application_key
    from harness_api.config import CODEX_DEFAULT_IMAGE, IMAGE

    client, svc, _, _ = env
    application_key.setup(svc.auth, "alice", None)
    registry = svc.router.registry
    report = registry.reports[IMAGE]

    async def check():
        async with openai.AsyncOpenAI(
            api_key=application_key.reveal(svc.auth, "alice"),
            base_url="https://localhost/v1/",
            max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.ASGITransport(app=client.client._transport.app)),
        ) as sdk:
            with pytest.raises(openai.BadRequestError):
                await sdk.images.generate(model=CODEX_DEFAULT_IMAGE, prompt="test")
            report["image_generator"] = CODEX_DEFAULT_IMAGE
            svc.cfg.harnesses["codex"].image_generator = CODEX_DEFAULT_IMAGE
            assert (await sdk.models.retrieve(CODEX_DEFAULT_IMAGE)).id == IMAGE
            ids = [m.id for m in (await sdk.models.list()).data]
            assert ids.count(IMAGE) == 1 and CODEX_DEFAULT_IMAGE not in ids
            for model in (IMAGE, CODEX_DEFAULT_IMAGE):
                request = dict(
                    model=model,
                    prompt="sky",
                    size="1024x1024",
                    n=1,
                    output_format="png",
                    extra_headers={"Idempotency-Key": model},
                )
                answer = await sdk.images.generate(**request)
                assert base64.b64decode(answer.data[0].b64_json).startswith(b"\x89PNG")
                assert not svc.sessions.live
                retry = await sdk.images.generate(**request)
                assert retry.data[0].b64_json == answer.data[0].b64_json
            assert registry.starts == registry.stops == len(registry.commands) == 2
            with pytest.raises(openai.BadRequestError):
                await sdk.responses.create(model=CODEX_DEFAULT_IMAGE, input="test")
            registry.reports.pop(IMAGE)
            with pytest.raises(openai.NotFoundError):
                await sdk.models.retrieve(CODEX_DEFAULT_IMAGE)
            with pytest.raises(openai.BadRequestError):
                await sdk.images.generate(model=CODEX_DEFAULT_IMAGE, prompt="test")

    client.runner.run(check())
