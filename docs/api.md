# Client and HTTP guide

From the project root, start the live API and dashboards with `.\start.ps1` in Windows PowerShell or `./start.sh` in WSL 2. Wait for the first terminal dashboard before sending requests. Quitting that terminal stops the API. Additional launches attach to the same session. See [startup and device setup](operations.md#start-the-app).

Use an HTTPS base ending in `/v1`. Application requests including discovery, file downloads and event replay require `Authorization: Bearer <HARNESS_API_KEY>`. Browser applications must call a trusted backend. The [built-in dashboard](dashboard.md) supports automatic local access during a launcher session, remote pairing and standalone read-only enrollment. No API key, provider login or permission belongs in a prompt.

## Application API key

The launcher registers `HARNESS_API_KEY` from the project-root `.env`. Press **K** in the launcher's terminal or select **API key → Reveal** in the local dashboard. Put the value in the trusted client's secret store and supply it to that process as `HARNESS_API_KEY`. The examples below read the process environment. They do not load this project's file automatically. Keep the launcher's own device credential separate.

Send the key in the HTTP `Authorization` header using the Bearer scheme, including for streaming requests and calls to localhost. With an OpenAI-compatible SDK, pass the raw key as `api_key`. Missing or invalid credentials return HTTP 401. An operation outside the key's permissions returns HTTP 403.

The application key supports [steering and limited run replay](steering.md) on its own runs, model and capability discovery, Codex Chat Completions and Responses, client function results, and image generation when enabled. It can create, list, read and continue its own conversations and read their items and responses. All clients using this key share that history. Personal conversations are hidden from these clients. The owner can still monitor application sessions. Rotation preserves history and retry records on the same installation.

Use a device key with the appropriate policy for file access, underlying model overrides, approvals, run controls, dashboard access or the public mTLS listener. See [application key management](operations.md#application-key).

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
| `harness-api-codex` | Interactive Codex CLI | Chat, Responses, shorthand on Images |
| `harness-api-claude` | Deferred, fixture only | Chat, Responses |
| `harness-api-antigravity` | Deferred, fixture only | Chat, Responses |
| `harness-api-codex-image` | Dedicated Codex image task | Images generations |

Use `GET /models` and `GET /models/{id}`. The latter accepts aliases such as `harness-api-agy` and `harness-api/codex`. Only canonical names appear in the list. `GET /harness/capabilities` includes the actual profile, simulation flag, defaults, settings, allowed choices and verified features for this key. Live discovery includes only approved Codex CLI routes. The simulator can exercise all four routes if allowed by policy. The sample policy selects the two Codex routes. Model names such as `mock-codex-alt` are fixture-only.

For live Codex text routes, `models[].managed_tools` in the capability response lists the eligible tool names by mode (`normal`, `plan`, `goal`). The list reflects deployment exclusions and qualified features. Individual requests can further limit availability. For example, `harness_view_image` needs an attached image. External reads require an exact approval. Image routes and fixture adapters return an empty mapping.

Check `models[].features` for `client_tools` before declaring functions. Administrators can disable client functions independently. Requests for administratively disabled functions return HTTP 403 with `tool_not_authorized`. See [managed tool authorization](isolation.md#managed-tool-authorization).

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

The public model wins, then the conversation model, then the endpoint default. For a cross-adapter fixture test, finish pending work, stop the session and POST `{"model":"harness-api-claude"}` to `/harness/conversations/{cid}/migrate` with a current conversation `If-Match`. Workspace and history transfer. Native threads and grants are cleared. Review plans again.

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

Run this on an idle conversation. The next independent invocation uses configured defaults. The Codex CLI receives model and explicit effort at startup. Changes to settings, instructions, tools or mode checkpoint and replace the worker, including a return to omitted effort. Tool continuations and question replies retain pinned settings.

### Public activity and final answers

Chat streams send confirmed public updates through `choices[0].delta.reasoning_content` as they arrive. The last update contains the completed answer. The same answer appears once in `delta.content`, followed by the finish reason and `[DONE]`. Render the two fields separately. Clients interested only in the answer can keep reading `content` as shown above. Non-streaming Chat exposes `message.reasoning_content` and `message.content`.

Updates include confirmed dispatch, public progress sent through the CLI tool, and broker activity. Raw screen frames, diagnostics and private reasoning are excluded. The CLI may emit no intermediate progress messages. Responses streams use standard final output events. Send `X-Harness-Activity: true` for additional `harness.activity.delta` events. The conversation event log uses `activity.delta` and `text.delta` for replay.

## Supported HTTP surface

All paths below are relative to `/v1`. Collection pages use `limit` and `after` with `last_id` or `next_cursor`. Look up the current revision via GET before protected writes. Use quoted numeric `If-Match` values from the resource's ETag.

| Method and path | Behavior |
| --- | --- |
| GET `/harness/dashboard`, GET `/harness/dashboard/history` | Paged status or 24-hour lifecycle history using `page` and `limit`. Reads never renew idle timers |
| POST `/harness/dashboard/pair` | Replace the calling device key's pairing code. Requires a private API key with dashboard and conversation read scopes |
| POST `/harness/dashboard/pair/current` | Return the same key's active single-use `code` and remaining `expires_in` seconds, issuing a five-minute code if needed. Both pairing endpoints reject browser sessions |
| POST `/harness/dashboard/client-key/reveal` | Returns the application key only to the launching device key on local HTTPS or the automatic local dashboard with its origin and CSRF checks. Responses use `no-store` |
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
| POST `/harness/runs/{rid}/steer` | [Send a human instruction](steering.md) using `X-Harness-Turn-Id` and `Idempotency-Key` |
| GET `/harness/runs/{rid}/steering/{sid}`, GET `/harness/conversations/{cid}/steering` | Delivery evidence and intervention history. Filter with `run_id` |
| POST `/harness/plans/{pid}/approve`, POST `/harness/plans/{pid}/reject` | [Decide a pending goal revision](steering.md#plans-and-goals) on the original turn |
| GET `/harness/runs/{rid}/recovery` | Review changed paths, before and after hashes and a workspace digest for a paused or interrupted run |
| GET `/harness/conversations/{cid}/interactions` | List pending interactions. Use `status=resolved` for answered requests |
| POST `/harness/interactions/{iid}/{ack,answer,decision}` | Acknowledge, submit grouped answers or decide an exact permission |
| POST `/harness/plans/{pid}/approve` | Approve `{"conversation_id":"conv_…","revision":1}` after reviewing the plan |
| GET `/harness/conversations/{cid}/events` | Replay with `Last-Event-ID` or `after`. Use `poll=true` for a bounded JSON page |
| POST `/harness/files/{fid}/inspect` | Return bounded UTF-8 text and an input digest |
| DELETE `/harness/conversations/{cid}/grants` | Revoke stored grants after work has settled |
| GET `/harness/conversations/{cid}/imported` | Inspect historical tasks, events and interactions carried by an import |

### Output, files and images

Chat accepts `response_format` and Responses accepts `text.format` with `text`, `json_object` or `json_schema`. A Chat example follows.

```json
{
  "model": "harness-api-codex",
  "messages": [{"role": "user", "content": "Return a count of three."}],
  "response_format": {
    "type": "json_schema",
    "json_schema": {
      "name": "count",
      "strict": true,
      "schema": {
        "type": "object",
        "properties": {"count": {"type": "integer"}},
        "required": ["count"],
        "additionalProperties": false
      }
    }
  }
}
```

For Responses place `name`, `schema` and `strict` alongside `type` in `text.format`. The gateway supplies the schema to Codex and validates the final result before publishing answer text. Invalid results return `invalid_structured_output` or a stream failure. The [supported subset](../src/harness_api/services/contracts.py) covers objects, arrays, scalar types, lengths, numeric bounds, enums and constants. Remote references, regexes and recursive schemas are disabled. Function arguments are validated against the declared schema. Calls are sequential.

Use Chat `max_completion_tokens` or `max_tokens`, or Responses `max_output_tokens`. Live limits require the selected model's approved tokenizer. The gateway limits returned text at a valid UTF-8 boundary and marks truncation with `length` or `incomplete`. A truncated response may be incomplete JSON. A function call that cannot fit is rejected. This limit does not cap upstream work or billing. Unreported usage remains absent or null. Activity frames are public progress updates. Only a confirmed final CLI message becomes answer text.

Upload a file with purpose `user_data`. Attach the original with `{"file_id":"file_…"}`, request a text copy with `{"file_id":"file_…","text":true}` or explicitly extract ZIP or TAR content with `{"file_id":"file_…","extract":true}`. Use the attachments endpoint or an array in `harness.attachments`. Attachments are copied under `uploads/` with independent file IDs. Live processing runs in a disposable sandbox. Limits include upload size, expanded size, member count and compression ratio. Links, unsafe paths and case collisions are rejected.

Inspection supports UTF-8, BOM-marked UTF-16, JSON, CSV, TSV and bounded text extraction from PDF, DOCX, XLSX and PPTX. Office extraction rejects external relationships and embedded active content. Encrypted PDFs and OCR are unsupported. Keep original bytes for fidelity. For qualified image input use a new user message with a Responses `input_image` or Chat `image_url` part. Supply a file ID or a base64 data URI. Up to four still JPEG, PNG or WebP images are normalized to PNG. Remote URLs are rejected.

Portable ZIP format 3 adds human interventions when present. Format 2 carries history, plans, criteria, task progress, sanitized events, pending interactions and workspace members with SHA-256 digests. Export requires a settled workspace. Pending questions can remain open. Import verifies paths and member hashes and assigns new resource IDs. Ordinary pending questions can be answered on the imported project. Prior goal progress, permissions and client operations are historical. Review commands before reapproving a plan. No native login, grant or automatic execution transfers. Version 1 exports are still accepted. Treat imports as untrusted project content. Hashes alone cannot establish who produced an archive.

## Conversations, interaction and replay

Use `/plan <objective>` to ask for a read-only plan. With no configured checks, a new standalone live `/goal <objective>` starts with read-only planning. Review the revision, workspace, criteria, task list and exact argument arrays. Operator-configured `goal_checks` take precedence over proposals. An approval applies to that revision. Submit `/goal plan_…@1` with approval scope or approve the current revision separately and send `/goal`. A changed workspace or revoked approving key requires another review.

The supervisor checks results independently in read-only isolation. It can return failed diagnostics to Codex for correction within the configured budgets. A missing command, missing checks or exhausted attempts leave the goal paused. Inspect the run's `tasks`, `steps`, `blocker` and elapsed time. Check evidence includes command and output hashes and exit codes. While a goal is active, [request a revision](steering.md#plans-and-goals) through steering. If different checks are needed after a pause, cancel the paused attempt and request a revised plan.

The CLI can ask a group of text, yes/no, single choice or multiple choice questions. A recommended option is a hint. Answer each ID in one submission. An ordinary chat client may respond to one pending text question on the same endpoint. Approval always requires the dedicated permission operation.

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

Use `harness-api-codex-image` as the public model ID. A successful [image qualification](operations.md#qualify-image-generation) for `gpt-image-2` also enables that alias. `GET /models` lists the canonical model once. `GET /models/gpt-image-2` resolves to the same model for an authorized client.

```python
import base64

result = client.images.generate(
    model="gpt-image-2", prompt="A watercolor of a hillside", size="1024x1024", n=1
)
png = base64.b64decode(result.data[0].b64_json, validate=True)
```

POST `/images/generations` with a nonempty prompt. Allow one opaque PNG, `size=auto` or `1024x1024`, `quality=auto`, `stream=false`. Explicit 1024 square output fits and pads on white as needed. Unsupported formats, compression, partial images, image edits, image reasoning overrides and the Responses image generation tool are rejected. Harness requires a matching Codex turn and one new, complete image in the active session’s private output directory. The gateway validates and stores it under `artifacts/<run_id>/image-1.png`, then returns `created` and `data[0].b64_json`. In simulation this is a deterministic blue test image. Retry identical requests with the same idempotency key to retrieve the existing result.

The [chatbot registry example](../examples/chatbot/registry.env.example) is for server-side configuration only. Merge IDs with the existing lists and choose defaults intentionally. Use a separate key with the chatbot policy. Keep TLS verification enabled and legacy search disabled. Merge the DNS name into ALLOWED_PROVIDER_HOSTS. Qualify the configured reasoning effort, tokenizer, client tools and image route first. The Chat bridge accepts native function calling for document_search, document_read and python_analysis. The trusted client executes the requested tool and submits its actual result with the original assistant call. The gateway does not run browser-supplied Python. Browser and adjacent application integration still require an end-to-end check.

## Connection profiles and bookmarks

```bash
harness-client profile home https://localhost:9443/v1 --ca /path/to/localhost.pem
harness-client --profile home credentials
harness-client --profile home models
harness-client --profile home create
harness-client --profile home bookmark project '<conversation_id>'
harness-client --profile home upload project.zip
harness-client --profile home attach '@project' '<file_id>' --extract
harness-client --profile home plan '@project' 'Implement the requested changes'
harness-client --profile home watch '<run_id>'
harness-client --profile home questions '@project'
harness-client --profile home show '@project'
harness-client --profile home conversations
```

The client stores URLs, file paths and bookmarks in `client.json` in the platform data directory. Named profiles use a separate OS keyring entry per name and URL. They ignore ambient bearer and certificate variables. Set `HARNESS_PROFILE` to select a profile by default. List saved entries with `profiles` and `bookmarks`. For a reviewed public deployment add `--cert /path/to/device.pem --private-key /path/to/device.key` to `profile`. Windows clients can supply Windows paths.

`watch` stops when a run finishes or needs attention. Use `ack <interaction_id>` to mark delivery, `answer` or `decide` to continue and `revoke-grants '@project'` to clear stored approvals for broker operations. Use `inspect <file_id>` for text preview or `attach '@project' <file_id> --text` for a text copy. Use `archive '@project' --output work.zip` for the workspace, `export '@project' --output project.zip` for a portable project, `import project.zip` to restore it and `imported <new_conversation_id>` for prior progress.
