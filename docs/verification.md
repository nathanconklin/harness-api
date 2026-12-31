# Verification report

From the project root run `.\start.ps1` in Windows PowerShell or `./start.sh` in WSL 2. Each new API session uses one short Codex request. See [setup and troubleshooting](operations.md#start-the-app).

## Public summary comparison

**Offline result**. All 494 tests passed on Python 3.14.4, with one existing `forkpty` deprecation warning. Ruff checks, formatting, shell syntax and a temporary wheel build passed. The official Python SDK and the unchanged neighboring chatbot parser consumed fixture streams. The burst fixture preserved 200,000 UTF-8 bytes from 100,000 tiny deltas in fewer than 300 queued updates. A separate saturation test reserved space for completion. These are transport measurements only. No live model request was made for this change.

The [offline transcript suite](../tests/test_codex_reasoning.py) exercises the production reader with a synthetic controller, HTTP streaming, the neighboring chatbot parser when installed, and durable replay. The [qualification procedure](operations.md#enable-codex-public-summaries) uses real capacity and must be run separately. Previous live results below predate this capability.

1. With operator authorization, capture a baseline using the current approved installation. For a same-binary comparison, disable `codex_reasoning.enabled` on the reviewed new deployment, run the baseline, then enable it and restart. Keep the controller, account, model, `xhigh`, tools, search policies and prompts fixed. Use isolated disposable conversations and the same client. Save only timings, lengths, event kinds, output hashes and validation results. Never collect raw controller logs.
2. Run at least three paired trials per scenario. Use a constrained scheduling problem without search, a proof with a numerical check, a logic puzzle, a question requiring two independent public sources, a tool call with a continuation, a follow-up with steering, and a task longer than the HTTP wait. Exercise a cancellation and a provider interruption separately. Compare streaming and non-streaming Chat and opt-in Responses. Include a `none` control, any silent variant, and each additional authorized level. Do not force a second generation after an uncertain submission.
3. Measure from request dispatch with a monotonic clock. Record time to first nonempty activity and first native summary separately. Count activity frames by replay source and native UTF-8 bytes after removing presentation prefixes. Exclude empty chunks, heartbeats, evidence, status and the legacy answer echo from native counts. Match Chat updates to the ordered activity log for the same output. For Responses match item and summary indexes. Record missing samples as absent. Compare medians, ranges, zero-summary rates and truncation counts.
4. Compare the observed order with durable sequence numbers across summaries, commentary, search starts and completions, progress, tool interactions and final text. Count missing, duplicated and inverted events. Confirm text arrived before the answer when upstream supplied incremental text. Verify that the unchanged chatbot renders idle updates, that live evidence stays structured, and that restart and replay require no new inference.
5. Require zero disclosure of private fields, zero ordering errors on ordered fixtures and zero answer corruption. For each completed output compare concatenated content with that same stored answer, finish reason, tool arguments, annotations and schema. Check exactly one terminal result and no fabricated result on cancellation. Independent trials may legitimately produce different answers. Inspect replay authorization, retention, database growth and latency. Require observed native output on the intended model before claiming improved detail. A successful silent probe only confirms acceptance. If checks fail, [disable the feature](operations.md#enable-codex-public-summaries) and investigate before widening access.

## Codex 0.179.0 and 0.180.0 compatibility

- **Offline checks** passed on WSL 2 with Python 3.14.4. All 471 tests passed, including rollback after changed evidence, missing capabilities, login failure redaction, version notices, conversation reconstruction and activation after authenticated discovery. Ruff lint and formatting passed. Python issued a forkpty deprecation warning in the terminal test.
- **Installed binaries** accepted the tested App Server configuration switches. Eight representative request parameter sets validated against each binary's generated JSON schemas, including thread resume and steering. Both versions define the same user message and web search item formats used here. The terminal controller keeps Codex diagnostics in its private session mount.
- **Launchers** passed WSL argument forwarding tests. Windows PowerShell parsed the new switches and rejected conflicting upgrade and rollback arguments. The Windows-to-WSL launch was not exercised.
- **Live qualification** first encountered an HTTP 401 during the dedicated account check on both releases. The original installation stayed selected. After the operator refreshed the dedicated login, 0.180.0 passed isolation and document checks. With `gpt-6.3-astra`, both `xhigh` and `provider_default` passed isolated commands, progress, recall, steering, native resume, questions, client functions, reference approvals and image input.
- **Image generation** produced one new valid 1024 × 1024 PNG of 2,160,006 bytes through the route configured for `gpt-image-2`. The temporary worker's diagnostics appeared only under its private session. Its image directory and logs were removed after the check. This confirms the image output and does not independently identify the upstream generator.
- **Native search** passed a disabled control and live normal, planning and goal checks at `xhigh`. All three returned structured results with titles, excerpts and retrieval evidence against the independently checked [Python 3.15.3 release](https://www.python.org/downloads/release/python-3153/). Page read and extraction confirmation remain unavailable.
- **Activation and shutdown** passed the live startup prompt, TLS, authenticated discovery and first dashboard render. The selected 0.180.0 release matched the prior 0.179.0 capabilities. After **Q**, the listener, supervisor lock and provider relay were released. Database integrity and the sets of conversation, run, file and device key IDs matched the private backup. Both releases' pins and reports verified. Rollback was exercised offline, leaving 0.180.0 selected on the live installation.

## Earlier verification

This is an evaluation build. No live provider or operating-system isolation claim follows from an offline result.

| Check | Result in this workspace |
| --- | --- |
| WSL 2 profile detection and configuration | Detected Linux 6.18.33.2-microsoft-standard-WSL2 with Python 3.14.4. Example live discovery correctly advertised zero qualified routes |
| Offline contract suite | 305 tests passed. Coverage includes guided defaults, optional image failures, Bubblewrap launch arguments, controller upgrades, concurrent startup, Codex and HTTPS timeouts, authorization, revocation, idle expiry, pairing, terminal rendering, CLI reuse, context recovery, mismatched completions and goal verification |
| Codex turn handling | Replaying a second startup after `UserPromptSubmit` reproduced `session_mismatch`. The updated controller blocked repeated secondary starts and accepted the original completion with one submission in both fresh and resumed sessions. Tests covered tool isolation, compaction, foreign hooks, duplicate submissions, interruptions, incorrect turn IDs and private report handling. A temporary installation successfully upgraded from controller `1df0e82176e5118b`. Live resume passed with both configured reasoning settings. |
| Official Python SDK | Passed in-process with OpenAI Python 3.6.0, ASGI transport and fixture harnesses. Includes alias lookup, Chat, Responses, streaming, Conversations, uploads and image decoding |
| Combined launcher | Passed offline tests with a simulated Codex controller, real in-memory TLS and headless Textual. Covered exact replies, timeout, credential and certificate failures, startup gating, authenticated requests, Q, Ctrl+C, hangup, a dashboard crash, cleanup and immediate restart. [Shell tests](../tests/test_launch_shell.py) verified argument forwarding in a Linux PTY with systemd stubbed. Attached dashboard tests covered one provider check, independent detach and exit when the owner stops. The WSL launcher passed its live startup prompt and rendered the owner dashboard under the real systemd user manager. A second terminal attached and detached without stopping the API. The Windows launcher remains unverified. |
| Interactive Codex CLI | On WSL 2, Codex 0.179.0 listed the broker but initially exposed zero direct tools to the selected model. An offline Bubblewrap comparison confirmed both probe tools appeared with the direct namespace setting. Live qualification with `gpt-6.3-astra` passed isolated commands, progress, marker recall, native resume, questions, client functions, reference approvals and image input at both `xhigh` and `provider_default`. |
| App Server steering | Offline tests cover RPC correlation, hooks, ordering, pending interactions, review, streaming, replay and recovery. A disposable isolated Codex 0.179.0 process acknowledged a steer on the active turn without a login or provider connection. Authenticated delivery and model behavior remain unverified. Each configured model and effort requires a live withheld-marker check before discovery. The live procedure below also tests planning and goals. |
| Deferred transports | Claude Code and Antigravity are excluded from live discovery. Their legacy transcript tests remain offline |
| In-memory mutual TLS | Passed with real TLS handshakes and Uvicorn HTTP parsing. Missing certificates, unrelated keys, missing keys and spoofed certificate headers were rejected |
| Package and file checks | Python wheel built. Ruff lint and formatting passed. Bash and Node syntax, service XML, plist and documentation links checked |
| HTTPS socket smoke test | The verified localhost HTTPS listener returned 200 for authenticated discovery, conversation and session lists, file listings, dashboard data and browser assets. Missing and invalid keys returned 401, with 429 at the configured failure limit. Provider-backed HTTP inference and browser interactions remain unverified. |
| Official JavaScript SDK | OpenAI JavaScript 7.79.0 passed over an in-process ASGI bridge with Node 22. The fixture image retry produced one byte-identical PNG artifact |
| Linux isolation | The WSL 2 sandbox probe passed in a transient systemd user unit with delegated CPU, memory and PID controllers. It verified case-sensitive file lookup, read-only operation, hidden sibling data, blocked Windows interop, hidden Docker socket and loopback-only networking. |
| Live images | Input passed. The separate generation probe reported `image_count` because it could not identify exactly one new PNG for the active thread. Generation remains excluded from live discovery. |
| Native Windows, Linux and macOS | Native test results remain unverified. Windows and macOS still need live isolation launchers. |
| Local browser enrollment | Passed in-memory checks for operator approval, competing and declined requests, signed status reads, origin and peer restrictions, expiry, replay, restart, scope changes and revocation. Node Web Crypto and emulated IndexedDB exercised the dashboard JavaScript against the API |
| Dashboard | Textual exercised at 120 × 32 with eight rows. JavaScript exercised in a Node DOM with the in-process API for pairing, counts, paging, activity bands, stop confirmation and logout. Real browser rendering at 1366 × 768 and private VPN access still require verification |
| External ingress | Both listeners started and stopped under the same simulated launcher. A real in-memory TLS handshake rejected a revoked certificate. Tests rejected unbound keys, forwarded identity, dashboard requests and pairing on the public listener. Public ingress and VPN routing remain untested |

## Completion checks for 0.4.0

The suite ran with the local Python environment. The wheel built and its entry modules and bundled configuration loaded in a temporary installation using the available dependencies. A temporary copy of pypdf 6.16.2 from the neighboring installation was checked against its package manifest. PDF text extraction and encrypted-document rejection passed, as did CSV, JSON, Office, malformed input, archive member and isolated-reader packaging tests. Package downloads, OS keyring integration and real tiktoken encoding data were unavailable here. The real sandbox probe returned `cgroup_unavailable`. No live model was qualified or published. No public ingress or browser was started.

| Original acceptance check | Evidence and remaining verification |
| --- | --- |
| A01 SDK compatibility | [Python SDK tests](../tests/test_sdk.py) and prior JavaScript bridge coverage. Repeat both over sockets. |
| A02 Windows to WSL | [Launcher tests](../tests/test_startup.py) include the guided review, optional capability failure and two-listener shutdown. Run PowerShell on the host. |
| A03 Workspace isolation | [File tests](../tests/test_completion.py) exercise parser staging and integrity. Use the guided sandbox canaries under delegated cgroups. |
| A04 Two devices | [CLI tests](../tests/test_cli_adapter.py) use a second key to approve proposed checks. The live workspace check below accepts a second profile. A physical second device remains untested. |
| A05 Recovery | Stop and restart, reconstruction, stale checkpoint rejection and restored pending questions pass offline. Verify actual WSL and Windows restarts. |
| A06 Authentication | Key checks and in-memory mutual TLS passed. Test the public edge with a separate device, invalid certificates and the deployed CRL. |
| A07 Authorization | Owner isolation, revocation and restricted credentials passed in process. |
| A08 Permissions | Digest validation, grouped answers and grant removal passed. Repeat with a real registered reference on WSL. |
| A09 Interruption | Paused, interrupted and uncertain effects have offline coverage. Test supervisor loss during an actual file change. |
| A10 Chatbot | [Optional compatibility test](../tests/test_chatbot_contract.py) loaded the neighboring application's registry, host policy and SSE decoder, read the tool schemas and exercised a synthetic document match and PNG. Full browser research, Python sandbox and live image results remain pending. Docker access was denied here. |
| A11 Live Codex CLI | Guided evidence approval and disabled optional routes tested offline. A real account, progress, resume, vision, tool and image checks need the target host. Other live adapters and execution platforms are deferred. |
| A12 Portability and backup | Pending question import, hash mismatches, approval removal and encrypted restore tested. Repeat on a fresh machine. |

## Reproduce on a clean host

Use an isolated environment with the development dependencies. From the repository root run the following.

```bash
python -m pip install '.[dev]'
bash scripts/test.sh --junitxml=/tmp/harness-offline.xml
python -m pip wheel --no-deps . -w dist
npm --prefix examples/javascript install --ignore-scripts
python scripts/sdk-smoke.py
```

On Windows, run `./scripts/test.ps1 --junitxml=harness-offline.xml` in PowerShell. The TLS smoke script creates disposable local test material, runs a loopback fixture server, exercises both SDKs and cleans up. It needs socket access and Node 22+. The [WSL acceptance script](../scripts/wsl-acceptance.ps1) uses a selected WSL 2 installation with dev dependencies and then runs Linux isolation probes.

To exercise the single-screen browser layout on a socket-capable host, install `playwright`, run `python -m playwright install chromium`, then run `python scripts/sdk-smoke.py --dashboard`. The script opens a disposable HTTPS fixture at 1366 × 768, verifies no page overflow, pages through nine sessions, starts and stops a worker, then signs out. On Linux it also checks console enrollment, read-only access after reloading the bookmark and a separate untrusted browser profile. For Windows-to-WSL verification, start the service and run `.\scripts\wsl-acceptance.ps1 -Dashboard` in a second PowerShell terminal. Verify that the local bookmark reopens after a restart and a private VPN browser still prompts for pairing.

## Windows launcher acceptance

On the qualified Windows host with the default WSL storage layout, trust the localhost certificate in Windows and start with no other server running. In PowerShell run `.\scripts\wsl-acceptance.ps1 -Launcher`. This calls `.\start.ps1 -NewWindow`, uses one real Codex request and waits for the dashboard's first render. The check verifies the browser page, launcher session and dashboard data from Windows without a device key or code. Before quitting, open a fresh browser profile and check that **Local · Connected** appears immediately. Verify Disconnect offers pairing and reloading restores local access. Follow the prompt to quit and confirm the Linux port and database lock are released.

For a two-terminal check, start `./start.sh` in WSL. Once ready, run `.\start.ps1` in PowerShell using the same distribution, user and installation. Verify that the second dashboard shows **Attached**, with no second live test or port conflict. Press Q there and check the browser dashboard remains reachable. Reattach, quit the first terminal and verify both views exit and the listener closes. Repeat with PowerShell starting first.

Repeat with the window close button. Check that unrelated Codex terminals remain open, the temporary launch unit exits, an owned relay socket disappears and a fresh `.\start.ps1` succeeds. Check that terminals using the same device key display the same code and that pairing from a private VPN device refreshes it on every view. Verify automatic rotation after five minutes. Check signed read-only enrollment separately with `harness-admin serve`.

To check launcher argument handling without calling WSL, run `.\tests\launcher.ps1` in Windows PowerShell.

## Live smoke test

Use the [guided qualification steps](isolation.md#guided-live-checks) first. After independent qualification and enrollment, the [live test](../scripts/verify-live.py) checks the requested profile and rejects simulated responses. It uses the normal CLI credential settings, consumes provider capacity and retains a new conversation. For text it tests restart and context recall. For images it verifies the returned PNG and compares it with a downloaded artifact after worker shutdown.

```bash
python scripts/verify-live.py --profile wsl2 --model harness-api-codex --live
python scripts/verify-live.py --profile wsl2 --model harness-api-codex-image --live
```

For [steering](steering.md) use an enrolled device with execution, steering, plan approval, session control and a goal budget. The test retains a project and consumes additional provider capacity. It checks each mode using a fresh random label generated after public activity begins, verifies a single uninterrupted turn and worker, compares SSE replay and history, and checks late rejection. Review the test plan and every command before approving the goal. A declined review stops the test.

```bash
python scripts/verify-live.py --profile wsl2 --model harness-api-codex --live --steering
```

For the [image-only qualification](operations.md#qualify-image-generation), stop the app first. Start it normally after approval. You can substitute `--model gpt-image-2` in the image smoke test to exercise the verified alias. The test sends an image request without a session header, checks for automatic shutdown before replay, then verifies the stored PNG matches the response. Use a device credential with conversation and file read access for these checks. The application key can generate images but cannot perform the separate session and artifact checks.

To test a real project, use distinct same-owner keys. Configure a second [named client profile](api.md#connection-profiles-and-bookmarks) with approval and file permissions. This check creates retained conversations, sends additional prompts, stops the first worker, displays the plan and waits for explicit review. Only approve appropriate read-only verification commands. It verifies the resulting file independently and compares its digest after portable import.

```bash
python scripts/verify-live.py --profile wsl2 --model harness-api-codex --live --workspace --second-profile reviewer
```

For the unmodified chatbot, merge [the registry example](../examples/chatbot/registry.env.example) into a private configuration, verify trusted HTTPS, select the Harness models and run a document-only research turn, a Python analysis and a square image request. Check the returned evidence, download and dimensions. Use the chatbot's own isolated browser test runner when available. Do not launch a host browser for automated testing.

## Release gates

1. Produce a dedicated WSL 2 report with authenticated Windows client, native Linux PID and working directory, Bash and find output, canary denials, independent workspaces and an actual Codex session. Reconnect and answer from a second enrolled device. Review a versioned plan, execute a goal with independent checks, and download the result.
2. Repeat with API restart, worker death, WSL shutdown and host reboot separately. Assert no eager dispatch, preserved waiting interactions, reuse before 30 minutes, cleanup after idle, recovery before input, and explicit reconciliation on uncertainty.
3. For this release, verify the WSL 2 Codex CLI using the pinned binary, personal login entitlement, supported capabilities, defaults, overrides and reversion. Confirm delivered settings and isolated credentials. Record unsupported controls and keep those routes unavailable. Repeat for live images and verify the decoded bytes against the stored artifact.
4. Validate the browser dashboard on the intended display, confirm enrollment on a second device, and check backup recovery under the deployment identity. New live platforms or providers require separate reports before registration.
