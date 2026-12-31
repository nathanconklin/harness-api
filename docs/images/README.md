# Harness API visual guide

Select any image to open it at full size. [Back to the project](../../README.md)

## 01 · What is Harness API?

[![Applications connect through one HTTPS gateway to separate Codex workspaces.](01-what-is-harness-api.png)](01-what-is-harness-api.png)

Applications connect through one HTTPS gateway to separate Codex workspaces. [Read the operations guide](../operations.md).

## 02 · Capabilities

[![Conversations, file transfers, planning, verification and session controls depend on your permissions. Image generation requires separate qualification.](02-capabilities.svg)](02-capabilities.svg)

Conversations, file transfers, planning, verification and session controls depend on your permissions. Image generation requires separate qualification. [Read the api guide](../api.md).

## 03 · System architecture

[![FastAPI routes authorized requests to a supervisor that manages SQLite records, isolated tools and Codex CLI sessions.](03-system-architecture.svg)](03-system-architecture.svg)

FastAPI routes authorized requests to a supervisor that manages SQLite records, isolated tools and Codex CLI sessions. [Read the isolation guide](../isolation.md).

## 04 · Your first request

[![Start the launcher, configure an authenticated SDK, discover a model and send a Chat request. Save the conversation ID.](04-getting-started.svg)](04-getting-started.svg)

Start the launcher, configure an authenticated SDK, discover a model and send a Chat request. Save the conversation ID. [Read the api guide](../api.md).

## 05 · Persistent conversations

[![A terminal can stop after 30 idle minutes by default. Reuse the conversation ID to continue with saved history.](05-persistent-conversations.svg)](05-persistent-conversations.svg)

A terminal can stop after 30 idle minutes by default. Reuse the conversation ID to continue with saved history. [Read the api guide](../api.md).

## 06 · Project workflow

[![Upload a project, review and approve a plan, then run the goal. Inspect paused work if independent checks cannot finish.](06-project-to-goal.svg)](06-project-to-goal.svg)

Upload a project, review and approve a plan, then run the goal. Inspect paused work if independent checks cannot finish. [Read the api guide](../api.md).

## 07 · Isolation

[![The gateway and tool broker check access before an isolated worker runs commands without gateway or provider credentials.](07-security-and-isolation.svg)](07-security-and-isolation.svg)

The gateway and tool broker check access before an isolated worker runs commands without gateway or provider credentials. [Read the isolation guide](../isolation.md).

## 08 · Dashboard concept

[![Browser and terminal dashboards show working, idle, waiting and paused sessions alongside 30 minutes of activity. The illustration uses sample data.](08-dashboard-management.png)](08-dashboard-management.png)

Browser and terminal dashboards show working, idle, waiting and paused sessions alongside 30 minutes of activity. The illustration uses sample data. [Read the dashboard guide](../dashboard.md).

## 09 · Client integration

[![Python, Node.js and command-line clients use the HTTPS API. Browser apps keep credentials in a trusted backend.](09-application-integration.svg)](09-application-integration.svg)

Python, Node.js and command-line clients use the HTTPS API. Browser apps keep credentials in a trusted backend. [Read the api guide](../api.md).

## 10 · Text, files and images

[![Authorized clients can supply files and image inputs for analysis. A separate prompt-based generation request can return a PNG.](10-text-files-and-images.png)](10-text-files-and-images.png)

Authorized clients can supply files and image inputs for analysis. A separate prompt-based generation request can return a PNG. [Read the api guide](../api.md).

## 11 · Three requests for a lighthouse guide

[![A laptop sends image, Chat and planning requests through Harness API.](11-request-overview.png)](11-request-overview.png)

Follow [one publishing project](../../README.md#three-requests-for-a-lighthouse-guide) from cover art and a title suggestion to a finished Markdown guide.

## 12 · Image generation

[![The prompt “A lighthouse at sunset” produces a PNG of a lighthouse above the waves.](12-image-generation.png)](12-image-generation.png)

The [Images endpoint](../api.md#images-and-the-existing-chatbot) returns a base64-encoded PNG in `data[0].b64_json`.

## 13 · Streaming Chat

[![The Chat stream shows “Drafting a title…” in reasoning_content and “Lights Along the Coast” in content.](13-chat-stream.png)](13-chat-stream.png)

Display [public activity and the final answer](../api.md#public-activity-and-final-answers) separately. Qualified Codex summaries keep the answer separate. Legacy non-search streams can repeat the answer in `reasoning_content`.

## 14 · Remote Codex CLI

[![A remote client sends /plan to Codex CLI through Harness API. After approval, /goal creates guide.md.](14-remote-codex-cli.png)](14-remote-codex-cli.png)

Use `/plan` to request a read-only plan. [Review and approve the revision](../api.md#conversations-interaction-and-replay) before running `/goal` in the same conversation.
