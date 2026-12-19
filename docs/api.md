# Client and HTTP guide

Use an HTTPS base ending in `/v1`. Every operation, including discovery, file downloads and event replay, requires `Authorization: Bearer <HARNESS_API_KEY>`. Browser applications must call a trusted backend. No API key, provider login or permission belongs in a prompt.

## SDK quick check

[Python](../examples/python/smoke.py) and [JavaScript](../examples/javascript/smoke.mjs) each perform discovery, a non-streaming Chat request, an explicitly rebound stream and Responses calls. Both can generate and decode a PNG. The examples use a private environment supplied by the caller and refuse missing keys. Use a private CA bundle for `SSL_CERT_FILE` in Python or `NODE_EXTRA_CA_CERTS` in Node when needed.

```bash
export HARNESS_BASE_URL=https://localhost:9443/v1
# Provide HARNESS_API_KEY from the client secret manager.
export HARNESS_ROUTE=harness-api-codex
python examples/python/smoke.py
npm --prefix examples/javascript install --ignore-scripts
node examples/javascript/smoke.mjs
```

Select any available text ID with `HARNESS_ROUTE`. Set `HARNESS_UNDERLYING_MODEL` to test a one-turn override. Set `HARNESS_IMAGE_TEST=1` and a new `HARNESS_OUTPUT` filename to opt into image generation. Each example creates persistent conversations and a live call can consume provider quota.

| Public ID | Adapter | Endpoints |
| --- | --- | --- |
| `harness-api-codex` | Codex app server | Chat, Responses, shorthand on Images |
| `harness-api-claude` | Claude Code stream JSON | Chat, Responses |
| `harness-api-antigravity` | Antigravity ACP | Chat, Responses |
| `harness-api-codex-image` | Dedicated Codex image task | Images generations |

Use `GET /models` and `GET /models/{id}`. The latter accepts aliases such as `harness-api-agy` and `harness-api/codex`. Only canonical names appear in the list. `GET /harness/capabilities` includes the actual profile, simulation flag, defaults, settings, allowed choices and verified features for this key. The fixture simulates all four routes. Model names such as `mock-codex-alt` are fixture-only.

## Binding and routing

Keep `X-Harness-Conversation-Id` and `X-Harness-Run-Id` from inference response headers. An unbound prompt creates a fresh context. The key and text never select a previous conversation. Send only new input for a bound turn. Exact replay of prior history is checked against the durable history. A mismatch returns 409. Do not use SDK retries for a new operation without generating an idempotency key. Reuse the same `Idempotency-Key` for an identical retry. Conflicting payloads return 409.

```python
import os
from openai import OpenAI

client = OpenAI(base_url=os.environ["HARNESS_BASE_URL"],
                api_key=os.environ["HARNESS_API_KEY"], max_retries=0)
file = client.files.create(file=open("project.zip", "rb"), purpose="user_data")
first = client.responses.with_raw_response.create(
    model="harness-api-codex",
    input="/plan Review the uploaded project.",
    extra_body={"harness": {"attachments": [{"file_id": file.id, "extract": True}]}},
)
cid = first.headers["X-Harness-Conversation-Id"]
print(cid, first.parse().output_text)
```

Use `conversation=cid` or the latest `previous_response_id` for Responses. Use `extra_headers={"X-Harness-Conversation-Id": cid}` for Chat or Images. A compatible conversation may also be selected with `harness.conversation_id`. Conflicting IDs are rejected. A response ID cannot serve as a host path. Explicit creation with `client.conversations.create()` allocates storage only.

The public model wins, then the conversation model, then the endpoint default. To change adapters, finish pending work, stop the session and POST `{"model":"harness-api-claude"}` to `/harness/conversations/{cid}/migrate` with a current conversation `If-Match`. Workspace and history transfer. Native threads and grants are cleared. Review plans again.

Use `harness.underlying_model` or `X-Harness-Underlying-Model`. Use `reasoning_effort` for Chat, `reasoning.effort` for Responses or `harness.reasoning_effort` for extensions. Effort precedence is explicit request, model default, adapter default, then `provider_default`, which omits the native effort argument. Contradictions and unsupported choices give 400. Policy restrictions give 403. Key scopes, route limits, model allowlists and effort lists apply together. Resolved choices and their sources are visible on the run. Provider confirmation remains false when unavailable.

```python
stream = client.chat.completions.create(
    model="harness-api-codex", stream=True,
    messages=[{"role": "user", "content": "Review the last decision."}],
    reasoning_effort="high", extra_headers={"X-Harness-Conversation-Id": cid},
    extra_body={"harness": {"underlying_model": os.environ["HARNESS_UNDERLYING_MODEL"]}},
)
for part in stream:
    if part.choices:
        print(part.choices[0].delta.content or "", end="")
```

Run this on an idle conversation. The next independent invocation uses configured defaults. The Codex driver can send both fields per turn when qualified. Other changes checkpoint and replace the worker, including a return to omitted effort. Tool continuations and question replies retain pinned settings.

## Supported HTTP surface

All paths below are relative to `/v1`. Collection pages use `limit` and `after` with `last_id` or `next_cursor`. Look up the current revision via GET before protected writes. Use quoted numeric `If-Match` values from the resource's ETag.

| Method and path | Behavior |
| --- | --- |
| POST `/chat/completions` | Text messages with user, assistant, system and developer roles, file IDs, optional function calls and matching tool messages, JSON or SSE |
| POST `/responses`, GET `/responses/{id}` | String or message input, instructions, file IDs, single function call continuation, persisted result, JSON or SSE |
| POST `/conversations`, GET/POST/DELETE `/conversations/{cid}` | Create, retrieve, replace metadata, delete with current revision |
| GET/POST `/conversations/{cid}/items`, GET/DELETE `/conversations/{cid}/items/{mid}` | List, append, retrieve or remove messages. Edits invalidate native state and approvals |
| GET `/harness/conversations` | Caller-owned conversations, revisions, current route and plans |
| POST/GET `/files`, GET/DELETE `/files/{id}`, GET `/files/{id}/content` | Stage multipart file with `purpose=user_data`, list, metadata, deletion and binary content |
| POST `/harness/conversations/{cid}/attachments` | Copy `{"file_id":"file_…","extract":true}` or an attachments array into uploads |
| GET `/harness/conversations/{cid}/files`, PUT/DELETE `/harness/conversations/{cid}/files/{fid}` | List working paths and hashes, replace raw bytes or remove using file revision |
| POST `/harness/conversations/{cid}/archive`, POST `/harness/conversations/{cid}/export` | Download working files or portable ZIP of history, metadata, plans and files |
| POST `/harness/conversations/import` | Submit raw portable ZIP bytes. Creates new IDs and clears approvals |
| POST `/harness/conversations/{cid}/runs` | Submit Responses-style input, optionally mode, plan ID and revision, expected conversation version. Returns 202 and run state |
| GET `/harness/runs/{rid}`, POST `/harness/runs/{rid}/{pause,resume,cancel}` | Read progress, pause, resume or cancel. After reviewing uncertain effects, resume with `{"side_effects_reconciled":true}` |
| GET `/harness/runs/{rid}/recovery` | Review changed paths, before and after hashes and a workspace digest for a paused or interrupted run |
| GET `/harness/conversations/{cid}/interactions` | List pending interactions. Use `status=resolved` for answered requests |
| POST `/harness/interactions/{iid}/{ack,answer,decision}` | Acknowledge, submit grouped answers or decide an exact permission |
| POST `/harness/plans/{pid}/approve` | Approve `{"conversation_id":"conv_…","revision":1}` after reviewing the plan |
| GET `/harness/conversations/{cid}/events` | Replay with `Last-Event-ID` or `after`. Use `poll=true` for a bounded JSON page |

Text, code, JSON, Markdown and CSV are ordinary workspace files. Office files, PDFs and images are stored as bytes. Their interpretation depends on qualified tools. There is no automatic OCR, inline vision, arbitrary remote URL fetching, strict JSON schema, parallel tool execution or fabricated provider usage. Unsupported parameters are rejected. The Chat `max_tokens` compatibility limit conservatively counts output bytes and buffers limited replies. It does not meter provider tokens. Uploaded ZIP and uncompressed TAR extraction is explicit and bounded. Invalid paths, case collisions, links, archives above expansion limits and blocked configuration filenames fail closed. Working copies have independent IDs. Portable export requires quiescent work, and import has the configured request size limit. Use encrypted backup to preserve pending operations.

## Conversations, interaction and replay

Only the final intentional user input can start `/plan` or `/goal`. A plan produces a revision and workspace version. Review the plan, then submit `/goal plan_…@1` with approval scope or approve that revision separately. A stale plan requires review again. A standalone goal needs an objective. Configure appropriate independent `goal_checks` for the actual project. A live goal without verification pauses. An ordinary client receives questions as assistant text and can answer one pending question with new text on the same endpoint. An ordinary “yes” never authorizes permissions.

For a harness-aware client, read the pending interaction, its options, revision and exact target. Submit answers keyed by the question IDs, for example `{"answers":{"choice":"sqlite"}}`. Multiple selections use an array. A permission decision includes the received operation digest, for example `{"decision":"allow_once","operation_digest":"<digest>"}`. Available decisions include allow once, run or conversation, deny and cancel. Only the named read broker reuses matching grants, and a change of device, file identity or workspace invalidates reuse. Other native requests may require repeated approval. Acknowledgement is separate. A typical accepted answer returns `{"interaction_id":"question_…","run_id":"run_…","status":"resolved","continuation":"queued"}`.

Chat streams end with a finish reason and `data: [DONE]`. Responses streams have typed output items and a final completed, incomplete or failed event. For independent replay, store the highest committed per-conversation integer and ignore duplicate events.

```text
id: 17
event: question.created
data: {"id":17,"conversation_id":"conv_…","run_id":"run_…","type":"question.created","created_at":1800000000,"data":{"interaction_id":"question_…","blocking":true}}

```

Reconnection and heartbeats never renew the worker. A 410 replay gap requires a fresh snapshot. A 504 indicates that the wait budget ended. Check the existing run before submitting more work. Pending interactions survive disconnect, expiry and restart. When native recovery fails, the adapter rebuilds from durable context within a bounded input size. Missing essential context or uncertain effects block dispatch.

Use `harness-client recovery '<run_id>'` for the first paused or interrupted run. Review the actual effects before resuming. If normal or goal work changed files, supply the reviewed snapshot's digest in addition to the acknowledgement.

```bash
harness-client resume '<run_id>' --side-effects-reconciled --workspace-digest '<reviewed_digest>'
```

A changed snapshot triggers 409 and requires a new review. An uncertain image dispatch is blocked against automatic repetition. Check its original outcome before starting another separately authorized generation.

## Session controls

| HTTP | CLI equivalent |
| --- | --- |
| GET `/harness/sessions?limit=20&state=idle` | `harness-client sessions` lists active sessions without filters |
| GET `/harness/sessions/{cid}` | `harness-client session '<cid>'` |
| POST `/harness/sessions/{cid}/start` | `harness-client start '<cid>'` |
| POST `/harness/sessions/{cid}/stop` | `harness-client stop '<cid>'` |
| POST `/harness/sessions/{cid}/restart` | `harness-client restart '<cid>'` |

POSTs settle synchronously and return the same status shape as detail. Include an idempotency key on retries, especially restart. Busy or queued work conflicts with stop and restart. Cancel a run separately. A stopped session has null session ID, deadline and remaining seconds. An idle worker stops 1,800 seconds after acceptance, including when waiting only for an interaction. No-op starts, duplicate submissions and GETs do not renew it. If the deadline passes during active work, status reports zero and deferred shutdown. Renewals invalidate old timers. A replacement worker never replays a prior command merely because it was restarted.

## Images and the existing chatbot

POST `/images/generations` with a nonempty prompt. Allow one opaque PNG, `size=auto` or `1024x1024`, `quality=auto`, `stream=false`. Explicit 1024 square output fits and pads on white as needed. Unsupported formats, compression, partial images, image edits, image reasoning overrides and the Responses image generation tool are rejected. The Codex controller must deliver a completed inline result for the current thread, turn and item. The gateway validates and stores it under `artifacts/<run_id>/image-1.png`, then returns `created` and `data[0].b64_json`. In simulation this is a deterministic blue test image. Retry identical requests with the same idempotency key to retrieve the existing result.

The [chatbot registry example](../examples/chatbot/registry.env.example) is for server-side configuration only. Merge IDs with the existing lists and choose defaults intentionally. Use a separate key with the chatbot policy. Keep TLS verification enabled and legacy search disabled. The Chat bridge accepts native function calling for document_search, document_read and python_analysis. The trusted client executes the requested tool and submits its actual result with the original assistant call. The gateway does not run browser-supplied Python. Browser and adjacent application integration still require an end-to-end check.
