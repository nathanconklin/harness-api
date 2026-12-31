[![A laptop sends image, Chat and planning requests through Harness API.](docs/images/11-request-overview.png)](docs/images/11-request-overview.png)

# Harness API

Harness API gives your applications a personal HTTPS gateway to persistent Codex CLI sessions.

Its interfaces fall into two categories: established OpenAI-compatible APIs for ordinary AI applications, and native Harness APIs for advanced agent execution and lifecycle management.

Clients can use normal chat without invoking `/plan` or `/goal`. Normal chat still runs through the underlying harness rather than directly against a foundation model.

### Optional web research

A chatbot can request current information in one Chat Completions or Responses request. Add `"harness": {"web_search": {"mode": "live", "usage": "auto"}}` to the JSON body. Codex decides when to search and can return links inline. Search never requires a client tool callback. A following turn can select `"mode": "disabled"` on the same conversation.

Search stays off on upgrade. An administrator must [authorize and qualify native search](docs/operations.md#qualify-native-web-search) on the isolated Codex App Server text route. The existing provider connection can disclose query text and consume quota. Optional search-detail retention supports authorized replay without changing conversation retention. See [client examples, capability limits and event replay](docs/api.md#web-research).

To display research alongside a streaming answer, send `X-Harness-Search-Evidence: true` with `"stream": true` on Chat Completions. The [one-request Python example](examples/chatbot/search_evidence.py) separates answer text from [search events and returned sources](docs/api.md#evidence-and-reconnect). Search results and page reads have separate confirmation states. Missing evidence stays unknown.

The [existing chatbot](docs/api.md#chatbot-compatibility) can use the same private `HARNESS_API_KEY` for chat, research, document tools and image generation. Plain application calls inherit the installation's authorized search default. Send an explicit opt-out to prevent search. Assistant answers preserve ordinary article IDs and section links, including `?id=42#summary`.

## 2. OpenAI Compatibility Layer

These API families originate with OpenAI; they are not inventions of the Harness API project. Chat Completions in particular is a widely adopted de facto industry convention, rather than a formal interoperability standard.

| API family | Representative endpoint | Purpose |
|---|---|---|
| Chat Completions API | `POST /v1/chat/completions` | Conversational inference and streaming |
| Responses API | `POST /v1/responses` | Richer inference and agentic interactions |
| Images API | `POST /v1/images/generations` | Image generation |
| Models API | `GET /v1/models` | Model discovery |
| Files API | `POST /v1/files` | File upload and management |
| Conversations API | `/v1/conversations` | Persistent conversation management |

Chat Completions provides a familiar interface for existing chat applications. Responses provides a newer OpenAI interface for richer interactions. Files and Conversations manage resources, while Models provides discovery.

### Execution modes

Harness API distinguishes three execution modes, independently of the API family used to access it:

- **Normal:** General chat and ordinary requests.
- **Plan:** Read-only planning, revision and approval.
- **Goal:** Execution against an approved objective with independent verification.

Model and reasoning-effort overrides, streaming and persistent context are available subject to configuration and permissions.

**Compatibility note:** An endpoint with an OpenAI-compatible name does not necessarily implement the entire OpenAI specification. The table identifies interface families and representative routes; exact coverage should be documented and verified against the current implementation.

<div style="page-break-after: always;"></div>

## 3. Native Harness API Layer

The `/v1/harness/` namespace contains project-specific extensions that expose agent execution and operational controls beyond ordinary inference APIs.

| Capability | Purpose |
|---|---|
| Sessions | Start, stop, restart and monitor harness sessions |
| Runs | Pause, resume and cancel execution |
| Plans | Manage and approve execution plans |
| Interactions | Answer agent questions and permission requests |
| Events | Stream and replay conversation activity |
| Workspace management | Attach, list, replace and remove files |
| [Real-time steering](docs/steering.md) | Submit free-form instructions to an active turn |

Files are associated with persistent conversation workspaces rather than temporary terminals. Removing a file does not guarantee that information already read by the agent disappears from its context.

Real-time steering is distinct from deterministic pause, resume and cancellation controls. On a qualified Codex text route, `POST /v1/harness/runs/{run_id}/steer` sends an instruction to the active turn and reports delivery status without restarting execution.

## 4. Logical Architecture

```text
                    Client Applications
                            |
          +-----------------+-----------------+
          |                                   |
  OpenAI Compatibility Layer          Native Harness API Layer
  Chat Completions, Responses         Sessions, Runs, Plans
  Images, Models, Files               Interactions, Events
  Conversations                       Workspace, Steering*
          |                                   |
          +-----------------+-----------------+
                            |
                     Harness API Core
           Execution, persistence, security,
                  isolation and streaming
                            |
                    Harness Adapter Layer
          +-----------------+-----------------+
          |                 |                 |
       Codex CLI        Claude Code       Antigravity
       Implemented        Future            Future

  * Requires live Codex App Server qualification
```

## 5. Start the app

From the project folder, run the command for your terminal.

| Terminal | Start the app |
| --- | --- |
| Windows PowerShell | `.\start.ps1` |
| WSL 2 | `./start.sh` |

**The first terminal starts the API and both dashboards.** Press **Q**, press Ctrl+C or close that terminal to stop the session and its workers.

**You can use both terminals at once.** Run the other command with the same WSL distribution, Linux user and installation. It opens another dashboard on the running API without sending another Codex prompt. Press **Q** in a dashboard marked **Attached** to close just that view. PowerShell defaults to Ubuntu. WSL uses the current distribution and needs no Windows interop.

- Applications must send an API key to [https://localhost:9443/v1](https://localhost:9443/v1), even on this computer. Press **K** in the launcher terminal or choose **API key → Reveal** in the local web dashboard to see the application key for 30 seconds. [Connect an application](docs/api.md#application-api-key).
- Open [https://localhost:9443/dashboard](https://localhost:9443/dashboard) on this computer for immediate access to the launcher's dashboard controls. On another device, use your private VPN address and the **12-character pairing code** shown in the terminal. [Dashboard access and security](docs/dashboard.md).
- In Codex in this folder, say **“Please start my app”** or **“Can you start my app?”**. [Project instructions](AGENTS.md) select the command for the current shell.

**First run** uses a private installation inside WSL 2. Choose `auto` for guided qualification. Review the native Codex CLI, launcher and dedicated login. Press Enter to accept `gpt-6.3-astra`, `xhigh` and `gpt-image-2`, or enter your own values. Type `skip` at the image prompt for text only.

Typing `test` starts real requests, including an extra image test if selected. Review the evidence and type `approve` to save passing capabilities privately. See [first launch](docs/operations.md#first-launch) for prerequisites, certificate trust and troubleshooting. To repeat qualification, stop the session and run `.\start.ps1 -Qualify` or `./start.sh --qualify`.

**After a Codex update**, Harness API keeps the approved WSL binary selected. To test the installed version with your current features, stop the app and run `./start.sh --upgrade-codex` or `.\start.ps1 -UpgradeCodex`. The switch takes effect after the live checks, approval and first dashboard render. Use `./start.sh --rollback-codex` or `.\start.ps1 -RollbackCodex` to verify and restore the previous selection. See [upgrade and rollback](docs/operations.md#upgrade-or-roll-back-codex).

**To retest image generation alone**, stop the app and run `.\start.ps1 -QualifyImage` or `./start.sh --qualify-image`. This reuses valid text and isolation evidence. Type `test` for one live image request and `approve` to save a successful result. Start the app normally afterward. [Image qualification and troubleshooting](docs/operations.md#qualify-image-generation).

**The application key** lives in `.env` at the configured project root. The launcher generates it on first setup or asks you to type `yes` once to register an existing key. Confirm only if you trust the file. Keep it private and preserve it through rebuilds. [Registration, deployment and rotation](docs/operations.md#application-key).

**Each new API session** sends one small real prompt to Codex. This uses provider capacity. The app waits up to 60 seconds for the exact reply, checks authenticated HTTPS access, and opens for requests when the terminal displays live data. Failure stops the launch. The test leaves no saved conversation.

## 6. Capabilities

[![Applications connect through one HTTPS gateway to separate Codex workspaces.](docs/images/01-what-is-harness-api.png)](docs/images/01-what-is-harness-api.png)

| Available features | Text, files and images |
| --- | --- |
| [![Conversations, file transfers, planning, verification and session controls depend on your permissions.](docs/images/02-capabilities.svg)](docs/images/02-capabilities.svg) | [![Clients can submit files and images for analysis or request a new PNG from a prompt.](docs/images/10-text-files-and-images.png)](docs/images/10-text-files-and-images.png) |

| Connect a client | Send your first request |
| --- | --- |
| [![Python, Node.js and command-line clients connect over HTTPS. Browser apps use a trusted backend.](docs/images/09-application-integration.svg)](docs/images/09-application-integration.svg) | [![Start the launcher, authenticate, discover a model, send a Chat request and save the conversation ID.](docs/images/04-getting-started.svg)](docs/images/04-getting-started.svg) |

Select an illustration to enlarge it, or browse the [visual guide](docs/images/README.md).

## Three requests for a lighthouse guide

An application can use Harness API to illustrate the cover, suggest a title and ask Codex CLI to write the guide.

### Generate the cover

With [image generation enabled](docs/api.md#images-and-the-existing-chatbot), send “A lighthouse at sunset” to `POST /v1/images/generations`. Decode `data[0].b64_json` to save the PNG.

[![Harness API returns a PNG of a lighthouse overlooking the sea at sunset.](docs/images/12-image-generation.png)](docs/images/12-image-generation.png)

### Stream a title suggestion

Send “Name this lighthouse guide.” to `POST /v1/chat/completions` with `stream: true`. Display [public activity](docs/api.md#public-activity-and-final-answers) from `choices[0].delta.reasoning_content` separately from the final answer in `choices[0].delta.content`. [Qualified Codex App Server turns](docs/operations.md#enable-codex-public-summaries) request detailed native summaries by default, independently of `xhigh`. Commentary, progress, tool and status updates have visible labels. The enhanced path keeps the answer out of activity. Older non-search streams may repeat it.

[![The Chat stream shows “Drafting a title…” in reasoning_content and “Lights Along the Coast” in content.](docs/images/13-chat-stream.png)](docs/images/13-chat-stream.png)

### Create the guide with Codex CLI

From a remote client with the required [device key permissions](docs/api.md#application-api-key), send `/plan Write a lighthouse guide.` for a read-only plan. [Review and approve the revision](docs/api.md#conversations-interaction-and-replay), then send `/goal` in the same conversation to create `guide.md`.

[![A remote client sends /plan through Harness API to Codex CLI. After approval, /goal creates the Markdown guide Lights Along the Coast.](docs/images/14-remote-codex-cli.png)](docs/images/14-remote-codex-cli.png)

## How it works

[![FastAPI routes authorized requests to a supervisor that manages SQLite records, isolated tools and Codex CLI sessions.](docs/images/03-system-architecture.svg)](docs/images/03-system-architecture.svg)

A personal HTTPS gateway for persistent, local agent sessions. The FastAPI service owns conversations, files, approvals, replay and idle timers. One supervisor owns each SQLite data root. Portable protocol adapters communicate with a separate isolation launcher.

**Codex on WSL 2 supports [real-time steering](docs/steering.md) after live qualification.** Guided setup selects the isolated Codex App Server for text. Clients can send instructions during normal work, planning and goal execution without starting another turn. The terminal transport remains available for images and explicit text rollback. Compatible conversations reuse one worker until shutdown or idle expiry. Claude Code, Antigravity and other native execution profiles remain deferred. See the [verification report](docs/verification.md) for release checks.

| Persistent conversations | Access and isolation |
| --- | --- |
| [![Reuse a conversation ID to continue with saved history after a terminal stops.](docs/images/05-persistent-conversations.svg)](docs/images/05-persistent-conversations.svg) | [![The gateway and tool broker check access before an isolated worker runs commands.](docs/images/07-security-and-isolation.svg)](docs/images/07-security-and-isolation.svg) |

## Working with a project

[![Upload a project, review and approve a plan, then run the goal. Inspect paused work if independent checks cannot finish.](docs/images/06-project-to-goal.svg)](docs/images/06-project-to-goal.svg)

Use the [client commands](docs/api.md#connection-profiles-and-bookmarks) from Windows, Linux or macOS. Upload a project and use `/plan` to inspect it read-only. Review the proposed tasks, success criteria and exact commands before approving the plan. A live `/goal` runs the checks independently in an isolated read-only workspace. Failed or unavailable verification leaves work paused when the supervisor cannot continue.

Use [private VPN access](docs/operations.md#tls-and-credentials) for a remote dashboard. An optional [Internet API listener](docs/operations.md#optional-public-api) runs under the same terminal session and is **disabled by default**. Both dashboards and pairing stay private.

## Advanced usage

### Offline fixture in WSL 2

Use Python 3.12 or newer, a private Linux home directory, and a trusted TLS certificate for the hostname you will use. The example separates source on the shared drive from Linux runtime data. For a disposable fixture installation, run in Bash from the repository root.

```bash
export HARNESS_HOME="$HOME/.local/share/harness-api-evaluation"
export HARNESS_CONFIG="$HARNESS_HOME/harness.yaml"
export HARNESS_EXTRAS='[dev]'
bash scripts/bootstrap.sh "$PWD"
export PATH="$HARNESS_HOME/runtime/bin:$PATH"
```

Edit the generated private configuration. Set `server.certificate` and `server.private_key` to absolute paths to your certificate chain and private key. Use `server.access: loopback` and retain `localhost` in `trusted_hosts`. Do not commit this configuration. Leave live placeholders alone for the fixture.

```bash
harness-admin validate
harness-admin init
harness-admin owner create --name personal
harness-admin key issue --owner '<owner_id>' --device laptop --reveal-once
harness-admin serve --simulate
```

Run initialization only once. Replace the owner placeholder with the printed ID. Use a private interactive terminal and transfer the one-time key through a trusted secret manager. A second device gets a second key issued to the same owner. The first server startup binds its database to either fixture or live mode. Use separate installation directories for each.

In a second terminal with the client installed, supply a CA bundle if your issuer is private. Use a secure OS keyring or inject `HARNESS_API_KEY` through your secret manager. The keyring command prompts without echo.

```bash
export HARNESS_BASE_URL=https://localhost:9443/v1
export HARNESS_CA='/absolute/path/to/trusted-ca.pem'
harness-client credentials
harness-client models
harness-client create
```

### Monitor harnesses

[![Browser and terminal dashboards show working, idle, waiting and paused sessions alongside 30 minutes of activity. The illustration uses sample data.](docs/images/08-dashboard-management.png)](docs/images/08-dashboard-management.png)

*Dashboard concept with sample sessions.*

With `.\start.ps1` or `./start.sh`, open [the local dashboard](https://localhost:9443/dashboard) after the terminal appears. The browser must trust the HTTPS certificate. **Local · Connected** gives you the launcher's dashboard permissions without entering a code. The launcher leaves your browser closed.

Use this mode on a trusted computer. Other local users and processes can access the same controls and reveal the application key. A TCP tunnel can make a remote connection look local. For a separately managed `harness-admin serve` installation, use pairing or [read-only browser enrollment](docs/dashboard.md#trust-a-local-browser).

For the terminal view or remote browser pairing, run one of these commands from an authorized client.

```bash
harness-client dashboard
harness-client dashboard pair
```

The first opens a separate client for an already running API. Quitting that client leaves the API running. Every interactive terminal dashboard displays a single-use code that refreshes after use or five minutes. The second command replaces the current code immediately. Keep the terminal private and the API key in your client.

Both views show running terminals, work in progress, idle time remaining, paused and waiting tasks, recent starts and stops, and a 30-minute activity band. A paused task can outlast its terminal. Select a row to inspect it and confirm permitted controls. The [dashboard guide](docs/dashboard.md) covers device access, keyboard shortcuts and read-only standalone sessions.

The default [session limits](docs/operations.md#session-capacity) allow 20 resident workers and two simultaneous executions. Two slots are reserved for [single-use visual workflows](docs/api.md#single-use-visual-workflows). Codex image generation uses these slots automatically and closes its worker after saving the PNG. For a separate text request that prepares the image prompt, add `X-Harness-Session-Mode: visual-once` to release that worker too.

### Use a real Codex CLI

Set up a separate live installation using the [WSL 2 qualification steps](docs/isolation.md#wsl-2-and-linux). Run `harness-admin doctor` to see which routes are available. After qualification, use `.\start.ps1` in Windows PowerShell or `./start.sh` in WSL 2. For a separately managed server without the terminal dashboard, use `harness-admin serve` with an independently managed relay. Only approved routes appear in discovery. The service never falls back to another provider.

### Reopen a project from a second device

Use the IDs printed at each step. In the fixture the question, plan, and generated file are synthetic. The ZIP should contain ordinary project files without credentials, VCS metadata or links.

```bash
harness-client upload project.zip
harness-client attach '<conv_id>' '<file_id>' --extract
harness-client plan '<conv_id>' 'Review the project and plan the change.'
harness-client questions '<conv_id>'
```

On another authorized computer, configure the same trusted server name and its own device key. The connection to the first device may be closed.

```bash
harness-client conversations
harness-client questions '<conv_id>'
harness-client answer '<question_id>' '{"choice":"sqlite"}'
harness-client show '<conv_id>'
harness-client goal '<conv_id>' '<plan_id>@1'
harness-client run '<run_id>'
harness-client files '<conv_id>'
harness-client download '<result_file_id>' --output result.txt
harness-client stop '<conv_id>'
harness-client session '<conv_id>'
```

Read the plan before submitting the versioned goal. Commands that start work return immediately. Wait for a pending question or terminal run status before the next dependent step. Stopping a worker keeps the conversation. The default idle window is 1,800 seconds from each accepted invocation.

## Integrate and operate

- [HTTP and SDK guide](docs/api.md) covers binding, files, streaming, overrides, interactions, images and the chatbot configuration.
- [Installation and recovery](docs/operations.md) covers all four profiles, service management, remote access, backup and restore.
- [Isolation and adapter qualification](docs/isolation.md) describes the security boundary and live dependencies.
- [Test and release report](docs/verification.md) lists commands, evidence and remaining checks.
- [Configuration reference by example](config/harness.example.yaml) includes the Codex routes, policy scopes, budgets and per-model settings.

Run `bash scripts/test.sh` or `./scripts/test.ps1` in a development environment installed with the dev extra. No provider login is used by the offline tests.
