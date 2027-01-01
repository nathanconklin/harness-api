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

client = OpenAI(
    base_url=os.environ["HARNESS_BASE_URL"], api_key=os.environ["HARNESS_API_KEY"], max_retries=0
)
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
    model="harness-api-codex",
    stream=True,
    messages=[{"role": "user", "content": "Review the last decision."}],
    reasoning_effort="high",
    extra_headers={"X-Harness-Conversation-Id": cid},
    extra_body={"harness": {"underlying_model": os.environ["HARNESS_UNDERLYING_MODEL"]}},
)
for part in stream:
    if part.choices:
        print(part.choices[0].delta.content or "", end="")
```

Run this on an idle conversation. The next independent invocation uses configured defaults. The Codex CLI receives model and explicit effort at startup. Changes to settings, instructions, tools or mode checkpoint and replace the worker, including a return to omitted effort. Tool continuations and question replies retain pinned settings.

### Public activity and final answers

Concatenate `choices[0].delta.reasoning_content` exactly as received. Render the final answer separately from `delta.content`. Non-streaming Chat exposes the same strings in `message.reasoning_content` and `message.content`. On [qualified Codex text runs](operations.md#enable-codex-public-summaries) the answer appears only in content. Older non-search streams can still echo it in the last activity update.

| Conversation event source | Chat presentation | Origin |
| --- | --- | --- |
| `reasoning_summary` | Native text with paragraph breaks between sections | Public Codex summary deltas and missing suffixes from completed summaries |
| `commentary` | **Commentary** | Completed, visible Codex commentary |
| `progress` | **Progress** | Public `harness_progress` messages |
| `tool` | **Tool** | Fixed descriptions of managed operations or client tool requests |
| `status` | **Status** | Confirmed dispatch |
| Separate `web_search.*`, `web_page.*`, `source.*` and `citation.*` events | Existing optional Chat evidence frames | Structured observations with independent access controls |

Public summaries may be absent, intermittent, or available only on item completion. A status message or a mention of research in public text cannot prove retrieval. No extra inference generates summaries. The service excludes private reasoning, screen frames, diagnostics and raw tool results from this channel.

The existing chatbot can continue sending only `reasoning_effort: "xhigh"`. An authorized Chat client can add `extra_body={"harness": {"reasoning_summary": "concise"}}`. For Responses use `reasoning={"effort": "xhigh", "summary": "detailed"}`. Choices are `none`, `auto`, `concise` and `detailed` where qualified. `none` suppresses native summaries and leaves public commentary, managed progress and evidence independent. Explicit overrides require `settings:override_summary` and installation policy. Unsupported levels return 400, denied overrides 403, and changing a pinned level during a continuation 409. Omit overrides on continuation to inherit the original settings.

Check `GET /v1/harness/capabilities` for `reasoning_summary` on the Codex text model and `underlying_models[].reasoning_summary[effort]` for each permitted variant. Check `enabled`, `default`, `qualified_levels`, `override_authorized` and per-level `observations`. The latter record what a disposable test actually saw. An accepted setting cannot guarantee future delivery or a particular amount of detail. Run metadata reports the requested and effective level, its source, and bounded `public_activity` counts and flags when present.

Responses keeps its usual output shape unless a summary level other than `none` is requested. With opt-in, native summaries become `reasoning` output items containing `summary_text` parts. Streaming uses `response.output_item.added`, `response.reasoning_summary_part.added`, `response.reasoning_summary_text.delta`, `response.reasoning_summary_text.done`, `response.reasoning_summary_part.done` and `response.output_item.done`. Use the supplied output and summary indexes. Search items share this output order. The completed response and `GET /v1/responses/{id}` include the same items. `X-Harness-Activity: true` adds `harness.activity.delta` events for other public updates and includes summaries when standard summary events are off. No commentary is presented as a native summary.

Conversation replay uses `activity.delta` and `text.delta`. Enhanced activity carries `source`, `output_id`, `text`, `prefix_length` and, where applicable, a gateway `item_id` and `summary_index`. Use the event sequence to interleave evidence. The prefix length counts presentation characters already included in the text. Standard Responses replay uses a dense `response_summary_index` and may include `activity.summary_done`. Never copy these events into prompt history.

These synthetic Chat excerpts omit envelope fields. A legacy non-search exchange could end with the answer in both channels.

```text
data: {"choices":[{"index":0,"delta":{"reasoning_content":"Codex started working."}}]}

data: {"choices":[{"index":0,"delta":{"reasoning_content":"\n42"}}]}

data: {"choices":[{"index":0,"delta":{"content":"42"}}]}
```

A qualified exchange can deliver text before the answer.

```text
data: {"choices":[{"index":0,"delta":{"reasoning_content":"**Status** Codex started working."}}]}

data: {"choices":[{"index":0,"delta":{"reasoning_content":"\n\n**Checking the range**\n\n"}}]}

data: {"choices":[{"index":0,"delta":{"reasoning_content":"Both endpoints qualify."}}]}

data: {"choices":[{"index":0,"delta":{},"finish_reason":null}]}

data: {"choices":[{"index":0,"delta":{"reasoning_content":"\n\n**Commentary** I verified the count."}}]}

data: {"choices":[{"index":0,"delta":{"content":"42"}}]}

data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}

data: [DONE]
```

Ignore empty deltas with a null finish reason. On a non-live-search Chat stream one such frame after about 125 ms of inactivity releases a pending update in the existing chatbot. Idle SSE comments are keepalives. Normal Chat and Responses streams follow the active worker, including streams without reasoning summaries. Queue admission, non-streaming calls, asynchronous runs, plan, goal and image modes keep their existing limits.

### Text inactivity and reconnection

Each normal streaming exchange uses `limits.text_idle` (default 300 seconds). An optional `X-Harness-Text-Idle-Seconds` header overrides it for the exchange. Use an integer from 1 through 7200. Send the same header, body and idempotency key on a replay. A tool continuation starts its own exchange. The provider can impose separate limits.

New generated text, public summaries, commentary and validated search or tool activity restart the worker timer. The SSE comment `: harness-progress N` signals new work, including buffered generation. Only increasing values count within the current exchange. This transient signal contains no model text. Neither idle comments nor replayed messages renew the worker. A stalled worker reports `text_idle_timeout` with `timeout_seconds`.

If the last streaming client disconnects, a productive run has 300 seconds to finish or regain a listener. An authorized identical replay can reconnect to the same output. Deduplicate replayed content. Polling the dashboard does not attach a listener. After the grace period a detached worker is interrupted with `client_detached`. Earlier inactivity, explicit cancellation or shutdown can end work sooner. Completed results remain available.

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

POSTs settle synchronously and return the same status shape as detail. Include an idempotency key on retries, especially restart. Busy or queued work conflicts with stop and restart. Cancel a run separately. A stopped session has null session ID, deadline and remaining seconds. An ordinary idle worker expires 1,800 seconds after acceptance, including when waiting only for an interaction. [Capacity pressure](operations.md#session-capacity) can release an eligible idle worker earlier. No-op starts, duplicate submissions and GETs do not renew it. If the deadline passes during active work, status reports zero and deferred shutdown. Renewals invalidate old timers. A replacement worker never replays a prior command merely because it was restarted.

### Single-use visual workflows

**Codex image generation releases its worker automatically.** Use the existing bearer key and verified HTTPS connection. Every `POST /v1/images/generations` uses visual capacity, including calls through a qualified alias or an existing image conversation. After saving the PNG and response, the gateway closes the worker. Later generations can reuse the conversation and its files on a new worker.

`GET /v1/harness/capabilities` reports `automatic_cleanup_by_default: true` on the image model. Text requests, including image analysis, remain interactive by default. Check the text model's `visual_once` flag before opting a fresh prompt preparation request into automatic cleanup.

1. Send ordinary chat, research, document tasks and other nonvisual text requests exactly as before.
2. For **Thought (Visual)** prompt preparation, add the header below to the fresh text request, including a fresh correction attempt. Read the text from `choices[0].delta.content` across the stream. Stop on a structured error. Only a completed prompt should reach image generation.
3. Use that prompt in a separate image request with a different idempotency key. No session header is required. Decode the returned `data[0].b64_json`. Leave ARC and all other providers unchanged.

```http
POST /v1/chat/completions HTTP/1.1
Host: localhost:9443
Authorization: Bearer <existing-key>
Content-Type: application/json
X-Harness-Session-Mode: visual-once
Idempotency-Key: visual-63b284-prompt

{"model":"harness-api-codex","messages":[{"role":"user","content":"Write only a short illustration prompt for a red fox in an autumn forest."}],"features":{"web_search":false},"params":{"function_calling":"native"},"tool_ids":[],"stream":true}
```

```http
POST /v1/images/generations HTTP/1.1
Host: localhost:9443
Authorization: Bearer <existing-key>
Content-Type: application/json
Idempotency-Key: visual-63b284-image

{"model":"harness-api-codex-image","prompt":"A red fox in an autumn forest, soft watercolor.","n":1,"size":"1024x1024","quality":"auto","output_format":"png","stream":false}
```

Generate unique keys per operation. The image prompt above illustrates the substitution. The explicit `visual-once` header remains valid for fresh image requests and new normal text requests on Chat or Responses. **Only requests with this header require a fresh conversation.** When using it, omit `X-Harness-Conversation-Id`, `harness.conversation_id`, `conversation` and `previous_response_id`, even if null. Do not use the header on plan, goal, native run, interaction or tool-result requests. The mode grants no extra model, tool, file or web permissions.

Accepted marked requests echo `X-Harness-Session-Mode: visual-once`. Unmarked image requests omit this response header. Save the returned conversation and run IDs for diagnostics. On completion, failure or cancellation the gateway releases the visual worker and retains existing outputs, history, artifacts and search evidence under their usual retention rules. A disconnect alone does not cancel a run. Pending text questions, permission requests and tool calls keep the worker through its idle deadline. Send the usual reply **without** the mode header. It continues the same run and inherits cleanup. Existing process limits and recovery rules still apply.

#### Capacity errors and Retry

Check for `error.code == "session_capacity"` before generic rate-limit or connection handling. An ordinary request can reach its limit while two visual slots are free. A visual request can fail when all eligible slots are in use. The non-streaming response uses HTTP 429.

```json
{"error":{"type":"rate_limit_error","code":"session_capacity","param":null,"message":"No visual workflow session is available. Wait for an active request to finish, then retry.","capacity":{"pool":"visual","reason":"visual_capacity_exhausted","retryable":true}}}
```

After streaming starts, HTTP may already be 200. Chat sends a final SSE frame with the same top-level `error` and ends without `[DONE]`. Responses sends `response.failed` with `response.error`. Check each frame before interpreting deltas or handling an unexpected stream end.

```text
data: {"error":{"type":"rate_limit_error","code":"session_capacity","param":null,"message":"No ordinary session is available. Wait for a session to finish or close an idle session, then retry.","capacity":{"pool":"ordinary","reason":"ordinary_capacity_exhausted","retryable":true}}}

```

Show the capacity message and keep **Retry** available for the failed stage. For example, the chatbot can handle this in its Harness stream parser before the disconnect handler, and in its image gateway before generic HTTP 429 handling. Keep an already prepared prompt if only image generation failed. Do not suggest a VPN change.

* After a definite capacity refusal, wait for capacity and use a **new** key for a user-initiated retry. The old key replays the refusal. Only verified pre-dispatch capacity refusals are excluded from the daily image count.
* After a timeout or lost response, retry the **identical** request with its original key, body and mode to recover the recorded outcome. Changing the mode with that key conflicts (409). Never automatically repeat an uncertain image generation with a fresh key.

#### Developer handoff for Thought (Visual)

The following changes belong in the chatbot project. Select the provider independently for each stage so a mixed-provider workflow still works.

| Chatbot location | Integration change |
| --- | --- |
| `src/services/image_prompt.py` · `ImagePromptPreparer.prepare` | Pass a keyword-only `visual_once=True` to `stream_payload` for Harness prompt preparation and its correction attempt. Keep the current payload, including the web opt-out. Let the capacity error pass through the prompt error mapping. |
| `src/services/provider_gateway.py` · `ProviderGateway.stream_payload` | Default the new flag to false. Set the header on this request only when `profile.is_harness and visual_once`. Never put it on a shared client. Check a bounded Harness HTTP error body for the capacity code before generic 429 handling. |
| `src/services/harness_chat.py` · `harness_stream` | Recognize a capacity frame before the generic stream-interruption exception. Propagate a dedicated error through the gateway. Never turn it into a disconnect, and never generate an image from partial prompt text. |
| `src/api/openai_images.py` · `OpenAIImageGateway._request` | Keep the existing image POST and idempotency key. Automatic cleanup requires no client changes. Preserve the original headers on retries. Check bounded JSON for the capacity code before the generic Harness rate-limit mapping. |
| `src/services/thought_visual.py` and `src/web/src/thoughtVisual/types.ts` | Carry a stable error code through the saved job and map it to a local message such as “Harness image sessions are busy. Wait for a request to finish, then select Retry.” Keep Retry available. Avoid storing upstream error bodies or credentials. |

Test marked text preparation and correction attempts, unmarked image generation, mixed providers, ordinary Harness requests and header absence on all ARC requests. Simulate HTTP 429, an SSE error after HTTP 200, an unrelated rate limit, and a successful Retry. Assert that a failed prompt stage makes zero image calls and that a capacity error never suggests a connection or VPN problem.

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

The [chatbot registry example](../examples/chatbot/registry.env.example) is for server-side configuration only. On the private listener, set both the text and image API key fields to the existing application key. A separate enrolled chatbot key remains available for independently restricted access. Merge IDs with the existing lists, add the DNS name to `ALLOWED_PROVIDER_HOSTS` and keep TLS verification enabled. Qualify the configured reasoning effort, tokenizer, client tools and image route first. The trusted chatbot executes `document_search`, `document_read` and `python_analysis` and submits the actual result with the original assistant call. The gateway does not run browser-supplied Python.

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

## Web research

Use the existing bearer key, TLS connection and text model. No search account, browser extension or search-result submission is required. Check `GET /v1/harness/capabilities` for the authenticated model's `web_search` and `underlying_models[].web_search.variants`. Each variant lists a qualified source mode, run mode, effort, observation level and supported response contracts. The canonical Codex text model is `harness-api-codex`.

The following smoke tests each issue one inference request. Set `HARNESS_BASE_URL` to the trusted HTTPS base ending in `/v1`. For the asynchronous native route use an enrolled device key and an existing conversation.

```bash
curl --fail-with-body "$HARNESS_BASE_URL/chat/completions" \
  -H "Authorization: Bearer $HARNESS_API_KEY" -H "Content-Type: application/json" \
  -d '{"model":"harness-api-codex","messages":[{"role":"user","content":"Check the latest Python release. Link the primary source."}],"harness":{"web_search":{"execution":"native","mode":"live","usage":"auto"}}}'

curl --fail-with-body --no-buffer "$HARNESS_BASE_URL/responses" \
  -H "Authorization: Bearer $HARNESS_API_KEY" -H "Content-Type: application/json" \
  -d '{"model":"harness-api-codex","input":"Research current Python release notes and cite sources.","stream":true,"harness":{"web_search":{"mode":"live"}}}'

curl --fail-with-body "$HARNESS_BASE_URL/harness/conversations/$CID/runs" \
  -H "Authorization: Bearer $DEVICE_KEY" -H "Content-Type: application/json" \
  -d '{"model":"harness-api-codex","mode":"plan","input":"Research a Python upgrade. Include dated sources.","harness":{"web_search":{"mode":"live"}}}'
```

Keep the original conversation and run response headers. Reuse the same `Idempotency-Key` for an identical retry. Set `stream:true` on either inference interface for SSE. A native run returns 202 and uses the existing conversation event stream. For goals supply the approved `plan_id` and `plan_revision` with `mode:goal`. The approved plan records the research ceiling and source references. A plan without research authority cannot enable it during execution.

### Selecting a policy

| Request | Meaning |
| --- | --- |
| No extension | Use authorized automatic mode when qualified. Otherwise ordinary inference continues with disabled search |
| `{"harness":{"web_search":{"mode":"disabled"}}}` | Prevent new native search, even after a live turn |
| `{"harness":{"web_search":{"mode":"cached"}}}` | Request provider-indexed content. Provider communication is still possible |
| `{"harness":{"web_search":{"mode":"live"}}}` | Permit current retrieval. Individual results may be older |
| `usage:auto` | Codex decides whether and how often to search |
| `usage:required` or Chat `web_search_options:{}` | Requires verified execution. Unavailable with the current transport |
| `tool_choice:none` | Disable default search. Combining it with tool declarations is invalid |

An explicitly enabled search requires authorization and qualification. The server never silently substitutes another source mode, model or provider. The response headers `X-Harness-Web-Search-Mode`, `-Execution`, `-Usage`, `-Observability` and `-Reason` describe admission. Only observed events provide execution evidence. Reusing an old link does not demonstrate current retrieval.

The Responses built-in `{"type":"web_search"}` and optional boolean `external_web_access` require `standard_calls`. A false value selects cached access. Complete source inclusion via `include:["web_search_call.action.sources"]` additionally requires `complete_sources` and the source-read scope. The pinned App Server may expose individual results without guaranteeing completeness or standard call semantics. Use the extension above for that transport. Forced search, domain filters, location, result budgets and standalone URL reading are unavailable. Search declarations remain separate from authorized function calls. Planning continues to reject client functions.

### Chatbot compatibility

#### Stateless Chat

Clients that own their conversation history can send `X-Harness-Interaction-Mode: stateless` on ordinary Codex `POST /v1/chat/completions` requests, including streaming requests. Start each user turn with its relevant history. Omit conversation bindings and the visual session header. Send the same interaction mode on every tool-result continuation and idempotent retry. Use a fresh idempotency key for each distinct POST. Responses, images, planning and goals do not accept the header.

Codex receives instructions to ask for missing information in the final reply. Harness omits both managed question tools. A clarification with `finish_reason: "stop"` finishes the run. The next user reply starts a new run. Permissions still require an explicit decision. This mode leaves authorization, execution isolation, worker capacity, stored conversations and retention unchanged.

For `finish_reason: "tool_calls"`, return the original assistant declaration and matching tool result before the deadline. Each new call gets `session_idle_timeout_seconds` from the time Harness creates the interaction (default 1,800 seconds). This deadline is independent of the streaming inactivity timer and the worker lifetime. Stopping, restarting or inspecting the worker leaves the deadline unchanged. A missing result cancels the pending interaction and run at expiry, including during startup recovery. A late result receives HTTP 409 with `tool_result_expired`. Unmarked requests keep their interactive behavior, including existing pending interactions.

#### Research tools

Chat Completions accepts the existing chatbot format with either the private application key or an enrolled `chatbot: true` key. Each key retains its own permissions and history access. Set these registry values after [operator authorization](operations.md#qualify-native-web-search). If the client specifies a reasoning effort, use one that passed search qualification for that mode. For example, select `xhigh` if discovery lists only `xhigh` under live variants.

```dotenv
TEXT_MODEL_LOCAL_HARNESS_CODEX_SEARCH_MODE=auto
TEXT_MODEL_LOCAL_HARNESS_CODEX_TOOL_ALLOWLIST=server:websearch
```

| Request | Search behavior |
| --- | --- |
| `tool_ids:["server:websearch"]` or `features.web_search=true` | Request the authorized default mode |
| `features.web_search=false` | Disable search, including during image-prompt preparation |
| Native function calling with the three document and analysis tools alone | Disable search unless explicitly enabled |
| Native function calling with the five research tools | Request server-side research |
| Stateless native calling with only `python_analysis` | Disable search unless explicitly enabled |
| Stateless native calling with `python_analysis`, `web_search` and `read_url` | Request server-side research |
| Plain request with no chatbot fields or search extension | Application key inherits the authorized automatic default. Dedicated chatbot key defaults to disabled |

The gateway recognizes `params`, `features` and `tool_ids` on these Chat requests. Matching declarations may be combined. Contradictions fail before dispatch. The chatbot can omit all three fields when its ordinary search setting is off. **Omission cannot communicate an opt-out with the application key.** Use `harness.web_search.mode=disabled`, explicit false, a restricted server policy or the dedicated chatbot key when search must stay off. Ordinary application requests keep their general client functions.

Research mode may send `params.function_calling=native` plus the established five function schemas. The gateway consumes the exact web_search and read_url pair as an advertisement of optional provider research capabilities. No separate grant is needed for document-derived queries. This does not implement arbitrary page reads, offset extraction or find operations. The three remaining document and analysis functions use their existing client bridge. Finishing with an empty tool list and explicit false narrows the worker at the tool-result boundary. The legacy nested search callback protocol remains unsupported. The adjacent research UI may still warn about missing callback evidence. Ordinary chat can render the inline answer directly.

In stateless mode, omit both document tools when no searchable upload exists. Keep each turn's list stable across tool results, except for the existing empty-list finalization. The same schema validation, search qualification and authorization apply to every combination.

Upgrade Harness first, then restart the chatbot backend. To roll back, finish in-flight requests, set `HARNESS_STATELESS_CHAT=false` in the chatbot startup environment and restart that backend before reverting Harness. This restores the previous declarations and omits the header. Cancel any abandoned earlier waits from the [dashboard](dashboard.md).

### Evidence and reconnect

For a research panel, a trusted backend can opt into evidence on **the same Chat Completions stream**. The [Python example](../examples/chatbot/search_evidence.py) consumes one request. Keep the application key out of browser code.

```bash
curl --fail-with-body --no-buffer "$HARNESS_BASE_URL/chat/completions" \
  -H "Authorization: Bearer $HARNESS_API_KEY" -H "Content-Type: application/json" \
  -H "X-Harness-Search-Evidence: true" \
  -d '{"model":"harness-api-codex","stream":true,"tool_ids":["server:websearch"],"messages":[{"role":"user","content":"Research the latest developments in quantum computing and compare three recent announcements."}]}'
```

Read `X-Harness-Conversation-Id` and `X-Harness-Run-Id` from the response. Render only `choices[].delta.content` as answer text. Evidence chunks have an empty delta and carry the native event at `harness.event`. Omit the header for ordinary streams. The opt-in requires `stream:true`, conversation read and source read. Invalid use returns 400 and missing permission returns 403. Keep the same header when retrying with an idempotency key. Responses and native runs use the event endpoint below.

An illustrative chunk with a returned source follows.

```text
data: {"id":"chatcmpl_example","object":"chat.completion.chunk","model":"harness-api-codex","created":1798156800,"choices":[{"index":0,"delta":{},"finish_reason":null}],"harness":{"event":{"id":44,"type":"source.discovered","conversation_id":"conv_example","run_id":"run_example","created_at":1798156801,"data":{"turn_id":"research_example","output_id":"resp_example","search_id":"ws_gateway_example","adapter":"codex-app-server","mode":"live","provenance":"provider_result","details":"retained","source_id":"source_example","position":1,"url":"https://www.python.org/downloads/","title":"Download Python","snippet":"Download the latest version of Python","expires_at":1800748801}}}}
```

Check the model's `web_search.evidence` in `GET /v1/harness/capabilities` for default availability, `inline_chat_events`, `source_details` and `detail_retention_days`. Inspect `web_search.variants[].evidence` for the specific effort, mode and run mode. The flags `structured_results`, `result_titles`, `result_snippets`, `search_retrieval_confirmation`, `page_access_confirmation` and `page_extraction_confirmation` describe qualified capabilities. Any one action may have fewer fields.

Deduplicate replay by conversation and event ID. Group results by run, `turn_id` and `search_id`. A native `source.discovered` precedes the matching completion. Preserve each occurrence and the one-based `position`, including gaps. Optional `rank` and `ref_id` come from the provider. Identical returned URLs share a `source_id` within a run while retained. Render all fields as untrusted text. An opened URL request has relation `requested` in the source list. Require `web_page.opened` for verified page access. Do not infer a read or citation from matching URLs.

For an inline Markdown link, `source.mentioned` records the destination once even if the label repeats the URL. A label alone cannot establish which site the link points to. An observed search action and a mentioned link are separate pieces of evidence.

Public answer links retain ordinary query parameters and fragments such as `https://example.org/article?id=42#summary`, including when automatic search observes no actions. Search-enabled plain-text answers remove the entire query and fragment when a recognized credential or signature is present. Permanent research metadata groups sources by base URL. With finite detail collection enabled, event replay and authorized expanded sources include safe targets until expiry. Distinguish targets by their full URL within a shared source ID. The gateway omits ambiguous citation annotations. Use the answer text for navigation and the events for evidence of retrieval.

```bash
curl --fail-with-body "$HARNESS_BASE_URL/harness/runs/$RID" -H "Authorization: Bearer $DEVICE_KEY"
curl --fail-with-body "$HARNESS_BASE_URL/harness/runs/$RID?include=web_search.sources&after=0" -H "Authorization: Bearer $DEVICE_KEY"
curl --no-buffer "$HARNESS_BASE_URL/harness/conversations/$CID/events?run_id=$RID" \
  -H "Authorization: Bearer $DEVICE_KEY" -H "Last-Event-ID: 42"
```

The `sources.data` page returns at most 50 edges with an optional `sources.next_cursor`. Pass it as `after`. Conversation events also accept `after` or `poll=true`. A replay gap returns 410. The shared application key must specify its own run ID. An administrator can enable `application_source_details` for those runs. Enrolled devices need `search:sources:read` and ordinary access to the run. After expiry, returned sources and requested page targets disappear from the source list. Their activity remains in the timeline with `details:expired` or `restricted` according to access. Replays never dispatch work.

Check `web_search.query_details` and `query_retention_days` in model capabilities. When enabled, authorized subscribers can see `data.query` on the action event where Codex exposed it, sometimes only on completion. For a batch, `query` joins observed search terms with newlines, in order. The controller accepts up to 16 terms per action, each at most 1,024 characters. Oversized terms and recognized credentials are omitted. A page-open display label is never a query. Match `search_id` within the turn. Missing terms can indicate unavailable data, redaction, expiry or access restrictions. The shared application needs explicit opt-in and its own run ID. Query permission grants no expanded source or session access. All holders of the application key act as the same application.

An illustrative search event follows.

```text
id: 43
event: web_search.started
data: {"id":43,"type":"web_search.started","conversation_id":"conv_example","run_id":"run_example","created_at":1798156800,"data":{"turn_id":"research_example","output_id":"resp_example","search_id":"ws_gateway_example","adapter":"codex-app-server","action":"search","mode":"live","status":"started","provenance":"structured","steering_seq":39}}
```

| Event | Interpretation |
| --- | --- |
| `web_search.policy` | Effective mode and observation capability |
| `web_search.started`, `web_search.searching` | Actual observed action or progress |
| `web_search.completed` | Item ended. Status `ended` leaves retrieval unknown. Only `verified` confirms retrieval |
| `web_search.failed`, `web_search.unconfirmed` | Observed failure or unresolved delivery |
| `source.discovered` | Structured source returned for an action |
| `web_page.opened`, `web_page.extracted` | Verified page access or extraction |
| `source.mentioned` | Link in answer, with no retrieval claim |
| `citation.created` | Verified attribution to a Unicode code-point range with exclusive end |
| `web_search.summary` | Turn-level outcome, observation count and truncation |

For a native `web_search.completed` with `action:search`, inspect the individual fields before displaying a confirmation.

| Observed evidence | Interpretation |
| --- | --- |
| No usable array, unqualified data or missing matching start | `results_available:false`, `retrieval:unknown`, no result count |
| Explicit empty array on a qualified action | `results_available:true`, `result_count:0`, `retrieval:empty` |
| Recognized results on a qualified action | `results_available:true`. Only `retrieval:verified` confirms that the provider returned search results |
| `partial:true` or `truncated:true` | Some entries or fields were unavailable, withheld or limited. `result_count` counts reported entries and `returned_count` counts recorded discoveries |
| `action:openPage` or `findInPage` | Codex reports the action. `page_access:unknown` leaves successful access unconfirmed |

The summary includes separate counts of verified searches, empty searches, unknown actions, failures, unconfirmed actions, verified pages and verified extractions. A mixed outcome requires inspecting each completion. Even a verified search cannot establish a complete result set, successful page access, factual correctness or precise citation spans. A preceding steering sequence records chronology only. Search turn references cannot be used as steering authorization tokens.

A malformed declaration gives 400, a denied request gives 403, and a policy conflict at continuation gives 409. Missing qualification gives 503. Unsupported contracts give 501. Timeouts, exhausted capacity and provider failures use the existing 504, 429 and 502 responses. After streaming starts, Chat sends an error object and Responses uses `response.failed`. Review uncertain dispatches before explicit recovery.

### Managed workspace clients

Use a dedicated enrolled Codex device. Replacing idle context requires conversations:sync or conversations:delete in addition to read and write. File event paths require files:read. Ignore activity marked answer_echo when rendering the separate final answer. Discover managed_actions and steering before submission. The optional commands:read scope authorizes sanitized command.started and command.finished evidence when both the executor and observer have access. A start means dispatch into the isolated launcher. A failed launch, interruption or absent finish never confirms success. Only allowlisted arguments and bounded test summaries are retained. File and tool requests remain separate evidence.

GET /v1/harness/conversations/{cid}/snapshot returns an authorized run, answer, interactions, plan, versions and resumable cursor. Optional run_id selects an earlier run in the same conversation. Pass a client_turn identifier on managed submissions to recover correlation across lost responses.

PUT /v1/harness/conversations/{cid}/context takes user and assistant items, a replace boolean, If-Match and Idempotency-Key. An idle sync invalidates native context, plans and grants while retaining execution records and files.

POST /v1/harness/conversations/{cid}/goal-preview accepts an objective and If-Match. Show effective checks and workspace to the user. For a confirmed direct goal send the returned confirmation as goal_confirmation with the same input and revision. A change requires another review. When direct is false request a read-only plan.

### Managed command previews and plan correction

Authorized command events may also include `description`, `preview`, `readonly` and `redacted`. The description identifies the observed invocation. A preview displays recognized Python or shell syntax for the final inline argument. Treat all fields as plain text. Never execute a displayed preview. The gateway withholds other inline code, sensitive paths and unrecognized arguments. Output filtering, execution isolation and the `commands:read` requirement still apply.

During planning, a recoverable proposal validation error returns field guidance to Codex in the current turn. The gateway allows one correction. A `plan.validation` event and the snapshot's `run.plan_validation` expose `status` (correcting, corrected or draft) with optional `field` and `reason`. These diagnostics omit rejected inputs. Security, authorization and budget errors retain their normal handling.

An unresolved proposal completes as a read-only plan with `draft: true` and an empty checks list, even if operator defaults are configured. Approval and goal submission return `plan_revision_required`. Request a revised plan with /plan and review the new checks. Existing plans without the draft flag retain their original semantics.

### Readable verification checks

Planning and scope revision tools may include `check_descriptions`, one plain-language sentence of up to 240 characters per command in order. When present, the plan snapshot, approved goal and portable plan retain these descriptions. Missing or mismatched descriptions are omitted. Operator substitutions discard descriptions unless the effective commands match exactly. Clients should keep each original argument array available for inspection before approval. A description explains intent and provides no evidence of success.
