# Trust boundaries and live qualification

For everyday use run `.\start.ps1` in Windows PowerShell or `./start.sh` in WSL 2 from the project root. The launcher manages the relay and runs one short live check per API session. The independent qualification steps below establish the evidence required for [that launch](operations.md#start-the-app).

The private administrator controls installation, account entitlement, the launcher, credential profiles and the qualification reports. All project content, network responses, vendor protocol data, model requests and client-supplied filenames are untrusted. Never give a tool process a gateway key or the provider login.

```mermaid
flowchart LR
    Devices[Authorized Windows, macOS and Linux clients] -->|HTTPS and Bearer key| API
    subgraph Service account
        API[Auth and authorization] --> Router[Route and settings validation]
        Router --> Supervisor[Run queue and session manager]
        Supervisor --> Records[(SQLite and checkpoints)]
        Supervisor --> Driver[Provider protocol adapter]
        Supervisor --> Broker[Workspace and permission broker]
    end
    Driver -->|JSON over stdio| Launcher[Qualified OS launcher]
    Launcher --> Controller[Private controller and native session]
    Controller -->|Provider-only relay| Vendor[Authorized personal account]
    Broker --> Worker[Isolated command process]
    Worker --> Workspace[One conversation workspace]
```

The API holds short SQLite transactions and an exclusive supervisor lock per data root. It persists dispatch intent before sending input. A crash between a provider side effect and an acknowledgement is ambiguous. The service holds the run for reconciliation. A stopped session may still have an unanswered question.

```mermaid
sequenceDiagram
    participant A as Device A
    participant G as Gateway
    participant W as Worker
    participant B as Device B
    A->>G: Attach project and request /plan
    G->>G: Authenticate, bind, enqueue and renew timer
    G->>W: Start or restore read-only session
    W->>G: Request clarification
    G->>G: Commit interaction and pending run
    G-->>A: Question and conversation ID
    Note over A,G: Client disconnects
    opt Idle deadline passes
        G->>W: Checkpoint and close
    end
    B->>G: Authenticate and answer interaction
    G->>W: Reuse, resume or reconstruct before dispatch
    W-->>G: Plan
    G-->>B: Versioned plan
    B->>G: Approve via /goal plan_ID@revision
    G->>W: Replace read-only worker and run goal
    W->>G: Request an exact operation
    G->>G: Save operation digest
    G-->>B: Request permission
    B->>G: Decide with original digest
    G->>W: Recheck authorization and continue
    W-->>G: Artifact and checks
    G-->>B: Progress and result
```

## Live enablement depends on evidence

1. Confirm the specific personal account allows the intended headless, personal-device deployment. Use only official authorized authentication. Do not copy credentials from another application, interchange subscription and API accounts or add a paid fallback. Preserve the fail-closed configuration if entitlement or process isolation is unclear.
2. Pin a native executable, its documented version, and an independently protected absolute launcher path for the active OS. The launcher receives a policy as a single argument and must verify the provider and platform, deny undeclared mounts and separate the controller from tool execution. A self-reported readiness message alone proves nothing.
3. On an isolated test host exercise the launcher, controller and protocol end to end with disposable data outside the production listener. Verify all the denial probes below and the exact commands and settings delivered to the provider. Capture only non-sensitive evidence such as OS build, versions, hashes, feature names and test outcomes. Run under the actual service identity.
4. Create a private JSON evidence summary indexed by canonical route. The [example](../config/qualification.example.json) is intentionally incomplete. A reviewer must compare it to the test records. Each route must match the active profile, qualified version, executable and launcher SHA-256, credential reference, and approved model and effort pairs. The login, isolation and live verification flags are required. Qualify image and Internet access independently. Do not attest by editing flags without running tests. The service trusts its local administrator and cannot independently certify a sandbox.
5. Set `isolation.qualification` and the profile entries in `launcher`, `launcher_sha256` and each adapter's `executable`. Use `harness-admin doctor`. Only qualified routes are exposed. Keep the report and binaries outside the writable workspace. Restart and revoke stale evidence after updates. Provider sessions and data stay private to this deployment.

The launcher receives `--policy <json> -- <executable> <args...>` using an argument array and a minimal environment. The [launcher protocol](../src/harness_api/platforms/process.py) includes mode, access, profile, workspace and session home paths, provider credential reference, limits and network denial. On Windows the launcher must wait for the Job attachment handshake. Emit one JSON line such as `{"sandbox_ready":true,"profile":"wsl2","access":"read_only"}` only after enforcement. The controller then exchanges newline-delimited JSON with the supervisor and owns the interactive pseudo-terminal. Child process cleanup, CPU, memory, PID and storage limits must hold under failure and shutdown. Never use a shell to interpolate those fields.

## Adapter status

Guided qualification defaults to `codex-app-server` for text and `codex-cli` for images. The registry verifies the approved WSL 2 binary, launcher, environment and capability report. Claude Code and Antigravity remain deferred. The optional [adapter contract](../src/harness_api/adapters/steering.py) declares eligible modes, ordering, acknowledgment and delivery evidence.

The [App Server driver](../src/harness_api/adapters/codex_app_server.py) uses private stdio inside the same isolated controller. It checks login, workspace, read-only sandbox, model, thread and session identity. The only native user input paths are the original `turn/start` and a guarded `turn/steer` with `expectedTurnId`. Managed MCP calls must match both session and thread. Unsolicited native server requests are denied. The controller checks a prepared digest for each human input and waits for native completion as well as a matching Stop hook. Native resume uses `thread/resume`. A steering request never starts or resumes a worker.

### Public Codex activity

Harness uses the [App Server](https://developers.openai.com/codex/app-server/) `turn/start.summary` option on each qualified turn. This keeps the [summary preference](https://developers.openai.com/codex/config-reference/) independent of effort, including on reused workers. No change to a user or global Codex configuration is required. The controller accepts only the four enumerated levels. Steering and continuations cannot change them.

The controller constructs new packets for `item/reasoning/summaryTextDelta`, `item/reasoning/summaryPartAdded`, reasoning item identities and completed `summary[]` strings. It accepts completed `agentMessage` text with explicit commentary phase and no questions, moderation block or hidden display. Raw reasoning text and `content`, encrypted material, unclassified assistant deltas, partial answers, terminal assistant messages and repeated turn snapshots cannot supply activity. The final text still requires the matching Stop hook and successful turn completion. The host correlates thread and turn before publishing. The API uses new public item identifiers.

A turn buffers unfinished words and URLs for inspection, filters recognized credentials, private paths, control characters and URL details, and only appends matching completion suffixes. Identical tokens can be legitimate. The delta protocol has no unique per-token identifier, so the gateway preserves consecutive identical fragments. It ignores repeated item completions, stale sections and duplicate boundaries. Conflicting snapshots cannot overwrite emitted text. Public prose is untrusted model output and may describe user-provided material. Apply the same access, rendering and retention precautions used for answers.

Optional text defaults to 1 MiB and 8,192 updates per exchange, independently of existing tool and progress limits. It also has bounded per-turn assembly, section and queue limits. The first safe fragment can stream immediately. Later fragments coalesce for up to 75 ms or 1,024 characters. Source changes and completion flush pending data. Capacity pressure drops optional activity and marks truncation, preserving queue room for control traffic. Interruptions discard unpublished text. No activity is injected into reconstructed prompts or counted against the final answer limit. Upstream usage and latency can still increase. No estimated usage is reported as provider consumption.

Events and saved outputs retain sanitized public text under the configured event and conversation policies. The template has no automatic expiry for either. Search detail expiry applies separately and cannot erase model prose. Assess storage and backup growth before enabling long runs. The portable history manifest continues to export event metadata separately from message history.

### Terminal transport

A compatible conversation reuses one pseudo-terminal. Codex receives `--no-daemon --no-alt-screen --sandbox read-only --ask-for-approval never` and the selected model and effort at startup. Project tools are separate from this controller.

Codex 0.179.0 can defer `SessionStart` until the first request. The launcher checks raw input mode, bracketed paste and the visible prompt editor before submitting that request once. Opening an idle terminal sends no warm-up prompt. The terminal display alone cannot confirm a session or provide an answer. Managed hooks must confirm the session UUID, the matching `UserPromptSubmit` digest and a new turn ID. Only the corresponding `Stop` can supply the final message. A missing or mismatched completion interrupts the run for review.

While a confirmed turn is active, the controller blocks a second `SessionStart` with `source=startup`, a different valid UUID and no turn ID. It returns `continue: false` to that session and keeps waiting for the original answer under the same deadline. It never resubmits the prompt. A foreign submission, completion or interruption still fails the request.

The controller checks each MCP tool call against the active session using [Codex 0.179.0 request metadata](https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/core/src/mcp_tool_call.rs#L1632-L1664). Calls with a missing or mismatched `_meta.sessionId` cannot reach the tool broker. A queued call also expires when its turn ends.

Codex can emit another [`SessionStart` after context compaction](https://developers.openai.com/codex/hooks/). The controller accepts `source=compact` only for the confirmed session. Compaction preserves the prepared prompt and current turn. An `Interrupt` ends the turn without an answer. See [private failure diagnostics](operations.md#private-codex-failure-summary) for startup errors.

If qualified for resume, the terminal driver tries `codex resume <uuid>` on a compatible restart. An exit or timeout before submission permits one reconstruction from bounded durable context. A mismatched session fails closed. An uncertain dispatch requires review before continuing. Changes to model, effort, instructions, tools or mode trigger a new worker. The separate image route accepts one new regular PNG under the active thread's private `generated_images` directory after the matching stop hook. Image tasks have no project tools. The service validates image dimensions and format, stores a normalized artifact and returns its bytes in base64.

### Managed tool authorization

Every eligible tool in the [server registry](../src/harness_api/adapters/tools.py) receives a named Codex approval automatically. This applies to future registrations too. Review the registry and release notes before upgrading. To opt out, set exclusions under the existing `harnesses.codex` entry in the private `harness.yaml`.

```yaml
harnesses:
  codex:
    disabled_managed_tools: [harness_fetch, harness_read_reference]
    allow_client_tools: true
```

The defaults are an empty exclusion list and enabled client functions. An unknown exclusion or disabling `harness_exec` or `harness_progress` on an enabled installation fails validation. Both are mandatory for live text qualification. Stop the service and run `./start.sh --qualify` after a policy change. Review the executable hashes and the passing evidence. Earlier permissions and incompatible sessions cannot grant new access.

| Tool | Conditions |
| --- | --- |
| `harness_progress` | Text work updates |
| `harness_exec` | Qualified isolated commands. Planning and independent checks use read-only workspaces |
| `harness_fetch` | Configured sources and a matching attached dependency lock entry. Unavailable during planning |
| `harness_read_reference` | Qualified permission flow, configured public reference and exact approval before reading |
| `harness_question`, `harness_questions` | Qualified questions. The user must supply the answer |
| `harness_view_image` | Qualified image input and an image supplied for this turn |
| `harness_propose_checks` | Planning with isolated commands. Recording commands does not authorize execution |
| `harness_goal_scope` | Assesses goal steering and holds a pending material change for explicit review. Excluding this tool disables steering for goals. |
| `harness_task` | Goal with approved tasks. Independent checks determine success |

The controller limits `mcp_servers.harness.enabled_tools` to the resolved names and sets [per-tool approval](https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/codex-mcp/src/server.rs#L559-L583) to `approve` in a read-only, session-specific configuration. It checks the registration against that configuration before launching Codex. Tool-free startup and image generation omit the MCP server. Other Codex installations and global settings are unaffected.

For sessions with managed project tools, the adapter selects `mcp__harness` in [Codex's direct tool namespaces](https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/core/config.schema.json#L677-L683). This makes the registered functions visible to code-mode-only models at turn start, including after resume. It leaves the controller's shell disabled and all broker checks in effect.

[Codex 0.179.0 tool selection](https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/core/src/tools/spec_plan.rs#L921-L950) excludes hosted tool specifications for Responses Lite models. The provider reserves the direct `web` namespace. On search-enabled App Server workers, Codex can invoke [built-in web.run](https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/ext/web-search/src/tool.rs#L45-L86) through its [code mode helper](https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/core/src/code_mode_host.rs#L310-L339). This permits model-generated JavaScript in a private child process that communicates over standard I/O. The shell remains disabled and the same network, workspace, CPU and process limits apply.

Codex 0.179.0 and 0.180.0 use the same App Server request formats for the gateway. A later stable release can attempt the same checks. The executable, companion and controller hashes remain release-specific. The [upgrade procedure](operations.md#upgrade-or-roll-back-codex) keeps new search evidence separate from the previous approval.

[Codex 0.180.0 terminal diagnostics](https://github.com/openai/codex/pull/68619) default to `$CODEX_HOME/log/tui/`. The controller sets `CODEX_HOME` to the private per-conversation session mount. Treat that directory and any backups containing it as sensitive. The gateway does not publish these logs through the workspace file API.

The controller checks the pinned companion executable beside Codex, mounts it read-only and verifies the digest again inside the sandbox. Harness API checks the worker receipt before dispatch. Disabled workers omit this mount and keep their empty search allowlist. Requalify search after changing the helper. A controller change also requires full guided qualification.

V8 reserves a large virtual address range before executing even a small expression. Only WSL search workers use an address-space ceiling (`RLIMIT_AS`) of at least 16 GiB. The configured `isolation.memory_mib` still caps aggregate memory in the worker cgroup and bounds each process's data segment. The supervisor verifies `memory.max` and disables swap in that group before launching. If it cannot confirm those limits, the search worker fails to start. The address-space allowance does not apply to project commands, image workers or disabled turns.

Validated client functions use reserved-name checks and must be declared for the request. They require qualified client tools, are excluded during planning and return to the client for execution. Disable them with `allow_client_tools: false`. A client cannot register a managed handler or claim a reserved `harness_` name.

## WSL 2 and Linux

Image workers instead expose the built-in `image_gen` namespace directly and run without project tools. After a matching stop hook the adapter waits up to ten seconds within the request deadline for one complete, stable PNG in the confirmed session directory. An image probe can use the temporary session's structured tool events for diagnostic categories. It never selects output from a transcript, terminal message or another session.

### Guided live checks

Select `auto` on first setup. After changes, stop the app and use `.\start.ps1 -Qualify` or `./start.sh --qualify`. Install a native Linux Codex executable and use a separate WSL profile outside your project and data root. Keep the profile at 0700 and its file-backed `auth.json` at 0600. Check the displayed binary and launcher hashes and confirm the account permits this automation. If prompted, sign in through the official CLI using the dedicated `CODEX_HOME` shown by the wizard. Never copy credentials into the checkout.

Guided setup suggests `gpt-6.3-astra` and `xhigh`. Press Enter to accept each suggestion or enter the exact CLI model ID and a supported effort. For multiple efforts enter a comma-separated list such as `xhigh,medium`. The first entry becomes the text default. Requalification offers your saved choices.

Provide a verified `o200k_base` or `cl100k_base` encoding per model if clients supply token limits. Loading an encoding may require a first download. The launcher keeps its cache in the private installation. Leave a new field blank to reject token-limited requests on that model.

At the image prompt, Enter accepts `gpt-image-2` on first setup. Type another verified ID to override it or `skip` to disable image generation. Selecting images adds `provider_default` to the tested efforts for the first model and uses additional capacity for an image request. Codex controls the built-in generator. The gateway can confirm a new image from the correct session but cannot independently verify the upstream generator ID.

Type `test` once to authorize the selected checks on disposable projects. The checks exercise case sensitivity, Bash, isolation between directories, write restrictions, missing host paths, network interfaces and document processing. They then check Codex progress, reading a withheld value, recall, native resume, a question, client tools, a registered read, image input and any selected image generation. A failed required text test stops setup. A failed optional test leaves that capability disabled. Read the printed results and type `approve` to save the reviewed evidence to the private installation. Declining preserves the previous configuration. These checks are separate from the one short prompt on every normal launch.

The generated report binds the executable, launcher, model settings, WSL kernel and distribution, profile and isolation settings. Repeat qualification after a change. Review host quotas, Windows forwarding, real billing, login renewal and provider-side settings independently. The manual process below remains available for separately reviewed installations.

With a current guided text qualification and configured image model, use the [image-only check](operations.md#qualify-image-generation) to retest generation independently. Its report preserves the text entry and grants no new public access.

### Prepare a disposable qualification installation

1. Use a private Linux filesystem and the same unprivileged identity planned for the service. Install a reviewed native Linux Codex binary, Python 3.12+, bubblewrap, dash and trusted system CA certificates. Give the supervisor a delegated cgroup v2 subtree. The [systemd example](../scripts/service/harness-api.service) places the supervisor in a leaf called `harness-supervisor`. Run the controller and project probes under equivalent delegation. If the host lacks the controllers, user namespaces or cgroup.kill, leave live routes disabled.
2. From the repository root, install the launcher and relay in a protected location. The following uses a distinct directory for the live installation. Use the installation steps in the [README](../README.md#offline-fixture-in-wsl-2) with this base and a separate data root. Leave the listener stopped while gathering evidence.

```bash
export HARNESS_HOME="$HOME/.local/share/harness-api"
export HARNESS_CONFIG="$HARNESS_HOME/harness.yaml"
export PATH="$HARNESS_HOME/runtime/bin:$PATH"
umask 077
install -d -m 700 "$HARNESS_HOME/private" "$HARNESS_HOME/private/codex" "$HARNESS_HOME/bin"
install -m 700 scripts/codex-cli-linux.py scripts/provider-proxy.py "$HARNESS_HOME/bin/"
sha256sum "$HARNESS_HOME/bin/codex-cli-linux.py" /absolute/path/to/native/codex
python scripts/check-isolation.py
```

3. Set the absolute WSL paths, launcher hash, exact Codex version, private credential directory, allowed models and efforts in your private YAML. Provision the authorized account in the dedicated profile using the official CLI login flow. For manual qualification only, start the relay in a separate terminal using `"$HARNESS_HOME/bin/provider-proxy.py" "$HARNESS_HOME/private/codex"`. Keep the private profile outside the workspace and the data root. Use mode 0700 for the directory and 0600 for its login file.
4. Prepare a private copy of the [report template](../config/qualification.example.json) and point `isolation.qualification` to its absolute path. Record matching hashes and settings. Remove any untested features or models and omit the image entry unless testing it separately. Record login permission and isolation verification only after checking both. Keep `live_verified` false during the probe. The probe checks the pins and earlier attestations, uses a temporary workspace, and never publishes a route or changes the report.
5. The following commands use real provider capacity. Run the text probe for each intended model and effort. It checks confirmed progress, repeated turns, marker recall, and, when configured, isolated file access and native resume. The optional image probe checks a separately configured image route. Independently check the actual delivered settings, controls and denial cases below. A probe alone cannot establish all these properties.

```bash
harness-admin validate
harness-admin probe-cli --live
harness-admin probe-cli --live --model '<qualified-model>' --effort xhigh
harness-admin probe-cli --live --image
```

6. After reviewing evidence for each route, record the verified features and live result in its private report. Run `harness-admin doctor`. For a normal live start, close the manual relay from qualification and run `.\start.ps1` in PowerShell or `./start.sh` in WSL 2. Run the [client smoke tests](verification.md#live-smoke-test) against the private listener. A changed executable, launcher or report invalidates discovery until requalification and restart.

### Controller and tool isolation

The [interactive controller launcher](../scripts/codex-cli-linux.py) uses bubblewrap and a per-conversation session home. It expects a native Linux Codex executable and a protected absolute profile directory as the credential reference. The profile contains a separately provisioned official `auth.json` and a provider-only `provider.sock`. The [CONNECT relay](../scripts/provider-proxy.py) runs under the service identity with that profile path as its only argument. It permits a fixed set of HTTPS destinations with public-IP checks. Confirm actual provider requirements and token refresh behavior. A read-only token mount may require re-authentication. The controller has an empty project directory. Its own shell, plugins and implicit credential-bearing execution stay disabled. Native web search is disabled unless a supported text worker passes [separate qualification](operations.md#qualify-native-web-search) and admission policy permits it.

The WSL controller mounts a generated read-only configuration and managed requirements. A disabled launch has an empty web-search allowlist. An authorized launch permits a single active source mode. The controller rejects model-side configuration overrides and returns only the relevant configuration fields from the two read RPCs. It drops unapproved notifications, raw result objects and nested turn item copies. The controller receipt and policy-bound worker generation are checked before dispatch. The terminal, image, startup test and legacy paths keep search disabled.

For [Codex 0.179.0 search results](https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/app-server/tests/suite/v2/web_search.rs#L637-L685), the controller projects at most 100 entries per action. Recognized `text_result` entries may supply a public URL, position, provider reference, rank, title (512 characters) and short excerpt (1,024 characters). The gateway validates the fields again and matches the worker, turn and action before accepting result evidence. It drops unsupported payloads, local destinations and recognized credentials. Handle all displayed values as untrusted text. The [native tool](https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/ext/web-search/src/tool.rs#L158-L210) can end an action without usable results. A request to open a URL carries no independent proof of page access.

Native search uses the existing authenticated provider connection. The CONNECT relay cannot see query contents. The provider may derive queries from the supplied conversation, attachments, tool results or steering messages. The [native Codex search client](https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/ext/web-search/src/tool.rs#L132-L144) can include recent conversation context in its request. A displayed search term therefore does not describe every byte the provider receives. Granting search access accepts this risk, including document-derived queries in the chatbot research bundle. Use disabled mode if every query needs inspection, per-query approval, domain restrictions, or an enforceable query count. Project tools keep their existing network restrictions. There is no gateway page-fetch proxy.

Treat external text as untrusted. A page cannot grant permission, alter plan approval or replace independent goal checks. Research actions during a goal require a scope assessment before further project tools. Material changes enter the existing revision review flow. Rejection preserves the original plan. An interrupted review requires recovery.

With verified `isolated_commands`, project commands run through [the Linux broker](../src/harness_api/platforms/linux.py) with a clean environment, private temporary storage and the selected workspace at `/workspace`. Planning and verification mount it read-only. An operator may set `goal_checks: [[python3, -B, -m, unittest, discover, -s, uploads/tests]]` if appropriate. Otherwise review the proposed commands before approval. A test only proves the condition it checks. Require cgroup v2 memory, pids and CPU controllers plus cgroup.kill. Review filesystem quotas separately.

Document and archive processing uses a disposable workspace holding a copy of the input and a small parser. The parent verifies output names, sizes and contents after the worker exits. Dependency downloads must also pass bounded archive inspection before publication. Live parsing requires the same delegated cgroups and bubblewrap as project commands.

The optional `read_reference` feature uses `approved_read_mounts` as a fixed mapping from public labels to individual small public UTF-8 files. It exposes their content through the broker after approval. No directory is mounted. A changed file identity requires fresh approval. Never register private material.

The optional fetch broker takes a snapshot of an explicitly attached `uploads/harness-dependencies.json`. Operator-authorized sources are limited to public npm tarballs, PyPI wheels and GitHub codeload commit archives. Each package needs a SHA-256 and either an immutable version or a 40-hex revision. For PyPI include the wheel's `packages/…/*.whl` path. The broker checks addresses, TLS, redirects, length and hash, then stores bytes under `downloads/<sha256>`. It does not install or execute dependencies. Keep development sources empty if unneeded.

## Native Windows and macOS

The Windows adapter provides DPAPI and a kill-on-close Job Object. A production launcher still needs a restricted identity or verified application container with explicit ACLs, denied network and no escape through child processes, reparse points or UNC. On macOS use a dedicated VM or a qualified sandbox launcher that denies other volumes, home directories, network and user services. Check Apple silicon and Intel executables independently. Command isolation currently has a Linux implementation only. Neither native target is qualified for live execution in this release.

## Denial and recovery checklist

- Run `python scripts/check-isolation.py` in the intended Linux service context. Verify Bash and `find . -type f -name '*.py'`, case-distinct names, Unicode and spaces, denial of host paths, interop, sibling links, sockets, network interfaces and writes during planning. Extend with native child, CPU, PID, memory, disk and timeout checks. Require cleanup of all descendants.
- Use disposable canaries in another workspace, server state, tool home, provider cache, credential directory and host home. Test read, modification and path alias attempts, including through children. Check Windows junctions, drive paths, UNC, macOS volumes and WSL /mnt/c. Confirm the controller cannot transfer a login to the project environment.
- Exercise allow, deny, scope expiry, changed operations, revoked devices, restart, cancellation and a process crash between action and acknowledgement. Verify a stale operation cannot be replayed.
- Require a real application test over verified TLS before enrolling devices. Check open stream revocation, proxy behavior, device certificate failure, wrong key, ownership isolation and secret-free logs. Keep the public listener disabled pending independent review.
