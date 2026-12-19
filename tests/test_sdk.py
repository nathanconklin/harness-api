import base64

import openai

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
