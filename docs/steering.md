# Steering a running Codex turn

Steering sends a human instruction to the active turn. The run, conversation, workspace, worker and native turn stay in place. Codex decides how to act on the words. “Pause.” and “Continue.” are ordinary text. To control execution use the existing pause, resume or cancel endpoints. A tool that is already running can finish before Codex acts on new input.

## Submit an instruction

1. Check `GET /v1/harness/capabilities` for the selected model's `steering` object. Look for `supported`, `native`, `authorized`, `modes`, `ordered`, `acknowledgment`, `delivery_evidence` and `max_message_bytes`. The simulated adapter reports `native: false`.
2. Start a streaming Responses or Chat request. Read `X-Harness-Run-Id` and `X-Harness-Conversation-Id` from the response headers as soon as the stream opens. A device can also submit an asynchronous run with `POST /v1/harness/conversations/{cid}/runs`.
3. Subscribe to `GET /v1/harness/conversations/{cid}/events?run_id={rid}` or poll `GET /v1/harness/runs/{rid}`. Enable the input when `steering.available` is true. Capture `steering.active_turn_id` at submission. The opaque token is only valid for this continuous period of availability.
4. Generate and save a unique idempotency key. Send one request per instruction. Keep the existing stream open while the request is in flight.

```http
POST /v1/harness/runs/run_…/steer HTTP/1.1
Authorization: Bearer <key>
Content-Type: application/json
X-Harness-Turn-Id: turn_…
Idempotency-Key: <unique request ID>

{"message":"Please prioritize backward compatibility."}
```

The body accepts one nonblank string. Unicode, ordinary whitespace and line breaks are preserved. Credentials, unsafe control characters and additional fields are rejected. The default limit is 32,768 UTF-8 bytes.

A new request returns HTTP 202 after the receipt is committed. An identical retry returns HTTP 200 with the current record, including after turn completion. Retry a lost response with the **original token, message and key**. Never automatically resubmit with a fresh token.

```json
{
  "id": "steer_…", "conversation_id": "conv_…", "run_id": "run_…", "turn_id": "turn_…",
  "source": "human", "message": "Please prioritize backward compatibility.",
  "status": "received", "submitted_at": 1800000000.25,
  "sending_at": null, "acknowledged_at": null, "delivered_at": null,
  "received_event_seq": 18, "last_event_seq": 18,
  "delivery_evidence": null, "error": null
}
```

Use the [Python helper](../examples/python/steer.py), [JavaScript helper](../examples/javascript/steer.mjs) or management client. Run the events command in another terminal. Treat your shell history as sensitive.

```bash
harness-client run '<rid>'
harness-client events '<cid>' --run-id '<rid>'
harness-client steer '<rid>' 'Focus on backward compatibility.' --turn '<turn_id>' --key '<request_id>'
harness-client steering '<cid>' --run-id '<rid>'
```

## Delivery, streaming and history

The supervisor serializes requests in committed receipt order for each active turn. It attempts each at most once. The next send waits for the preceding native response. Concurrent clients should sort by event sequence, including when timestamps match.

| SSE event | What the client can conclude |
| --- | --- |
| `turn.steering_opened` | The authorized initiating client can target `data.turn_id`. Confirm current state after reconnecting. |
| `steering.received` | The API recorded the instruction. |
| `steering.sending` | Dispatch started. |
| `steering.acknowledged` | Codex returned the expected native turn ID. |
| `steering.delivered` | A matching native user message and submission hook confirmed the content on the intended turn. |
| `steering.rejected` | The turn closed before dispatch, access changed or the adapter explicitly refused the instruction. |
| `steering.failed` | A recorded request could not be dispatched, for example after a supervisor restart. |
| `steering.uncertain` | The request may have reached Codex. Check subsequent evidence before deciding what to do. |
| `turn.steering_closed` | Discard the token. Check the run for pending interactions or a later turn. |

Each steering event carries a `steering_id` and current `status`. A late acknowledgment can follow delivery. Neither proves that Codex followed the instruction. Compare later public activity, tool and task events, output and verification results. The existing SDK streams and message lists keep their original formats.

Use `GET /v1/harness/runs/{rid}/steering/{sid}` for status and `GET /v1/harness/conversations/{cid}/steering?run_id={rid}` for history. Join records to the conversation sequence using `received_event_seq`, `last_event_seq` and event IDs. Reconnect with `Last-Event-ID` or use `poll=true&after=…`. A 410 replay gap requires a fresh snapshot. The server retains the native IDs privately. A fresh worker gets confirmed past interventions as bounded historical context. Native resume and replay never resend them. Portable format 3 carries historical records under `/imported` with remapped IDs and no dispatch authority.

## Admission and permissions

The initiating device needs `runs:steer`, `runs:execute`, `conversations:read`, `conversations:write`, access to the route and the applicable goal budget. Other same-owner devices cannot steer that run, even if they answered a question. Clients sharing the installation application key act as one application. They can steer their own eligible runs, read limited run status and replay their own run events. They must specify `run_id` for replay and history. The application key does not grant goal execution, plan approval, access to personal runs or execution controls.

| HTTP | Handling |
| --- | --- |
| 400, 413 | Fix invalid input, missing or duplicate headers, or excessive message size. |
| 401, 403, 404 | Check credentials, initiating identity, route and resource ownership. |
| 409 `idempotency_conflict` | The key already identifies a different request. |
| 409 `turn_mismatch` | The original turn token is stale. Ask the user before targeting another turn. |
| 409 `run_not_steerable` | No active window. Includes startup, queued, awaiting answers, permission, tool results or revision review, verification, paused, interrupted, cancelled, failed and completed runs. |
| 429 `steering_capacity` | Wait for pending deliveries. The default is 16 outstanding instructions per turn. |
| 501 `unsupported_capability` | The adapter or mode lacks qualified native steering. There is no fallback submission. |

The default native acknowledgment timeout is 15 seconds. Timeouts and transport loss close admission. Unsent requests are rejected and ambiguous attempts remain uncertain unless additional evidence arrives. Ordinary turn completion, worker loss and restart cannot transfer a request to another turn.

## Plans and goals

Planning stays read-only. A delivered instruction invalidates earlier proposed tasks and checks on the active plan so Codex can restate them. Review the resulting plan normally.

During a goal the model must use `harness_goal_scope` after steering. The broker blocks further project operations until the assessment. Codex identifies material changes to the approved objective, tasks, criteria or checks. This semantic assessment depends on the model. The supervisor enforces the recorded approval, independent checks, tool permissions and budgets. An unassessed goal cannot pass verification.

For a proposed change, `plan.revision_requested` identifies a pending `plan_revision` in `GET /v1/harness/conversations/{cid}/interactions`. The same live turn waits in `awaiting_input`. Inspect the complete plan, workspace and argv checks. The interaction includes the Unix timestamps `review_started_at` and `review_expires_at`. A reviewer with `plans:approve` sends the exact identifiers and digest with a new `Idempotency-Key` to `POST /v1/harness/plans/{pid}/approve` or `/reject`.

```json
{"conversation_id":"conv_…","interaction_id":"revision_…","revision":2,"revision_digest":"<plan.digest>"}
```

Approval binds the revision and clears previous grants. Rejection tells Codex to continue with the original approved objective. Both reopen the same native turn with a fresh token. The review consumes the existing time budget and remains subject to the idle deadline and the managed tool's one-hour timeout. Worker loss or timeout interrupts the run for [explicit recovery](api.md#conversations-interaction-and-replay). Questions, permissions and plan decisions always use their own endpoints.
