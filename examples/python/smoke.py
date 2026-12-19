"""Use the official SDK with an authenticated server. Image generation is opt-in."""

import base64
import os
import uuid
from pathlib import Path

from openai import OpenAI

base = os.environ["HARNESS_BASE_URL"]
key = os.environ["HARNESS_API_KEY"]
if not base.startswith("https://") or not key:
    raise SystemExit("Use HTTPS and a private key.")
sdk = OpenAI(api_key=key, base_url=base, max_retries=0, timeout=600)
model = os.environ.get("HARNESS_ROUTE", "harness-api/codex")
print([m.id for m in sdk.models.list()])
first = sdk.chat.completions.with_raw_response.create(
    model=model,
    messages=[{"role": "user", "content": "Reply with one sentence."}],
    extra_headers={"Idempotency-Key": str(uuid.uuid4())},
)
cid = first.headers["X-Harness-Conversation-Id"]
print("Reopen", cid)
assert first.parse().choices[0].message.content
override = os.environ.get("HARNESS_UNDERLYING_MODEL")
stream = sdk.chat.completions.create(
    model=model,
    messages=[{"role": "user", "content": "Reply with one word."}],
    stream=True,
    extra_headers={"X-Harness-Conversation-Id": cid},
    extra_body={"harness": {"underlying_model": override}} if override else {},
)
print("".join(c.choices[0].delta.content or "" for c in stream if c.choices))
response = sdk.responses.create(model=model, conversation=cid, input="Summarize briefly.")
assert response.output_text
events = sdk.responses.create(model=model, previous_response_id=response.id, input="Continue.", stream=True)
assert any(event.type == "response.completed" for event in events)
if os.environ.get("HARNESS_IMAGE_TEST") == "1":
    result = sdk.images.generate(
        model="harness-api-codex-image",
        prompt="An autumn view of a university campus in watercolor",
        n=1,
        size="1024x1024",
        output_format="png",
        extra_headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    data = base64.b64decode(result.data[0].b64_json, validate=True)
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    with Path(os.getenv("HARNESS_OUTPUT", "campus.png")).open("xb") as target:
        target.write(data)
