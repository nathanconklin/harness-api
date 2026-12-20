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

Only the interactive Codex CLI is registered for live use. The registry checks `transport: codex-cli` along with the approved WSL 2 binary, launcher, profile and feature report. Old App Server reports cannot activate this driver. Claude Code and Antigravity remain deferred. The common driver interface handles startup, a sequence of turn events, health and shutdown.

A compatible conversation reuses one pseudo-terminal. Codex receives `--no-daemon --no-alt-screen --sandbox read-only --ask-for-approval never` and the selected model and effort at startup. Project tools are separate from this controller. Managed hooks identify startup and submission, correlate the session, prompt digest and turn, and deliver the final message. A terminal emulator processes redraws and answers cursor queries. Only explicit public activity and confirmed output enter the response. A missing or mismatched completion interrupts the run for review.

If qualified for resume, the driver tries `codex resume <uuid>` on a compatible restart. An exit or timeout before submission permits one reconstruction from bounded durable context. A mismatched session fails closed. An uncertain dispatch requires review before continuing. Changes to model, effort, instructions, tools or mode trigger a new worker. The separate image route accepts one new regular PNG under the active thread's private `generated_images` directory after the matching stop hook. Image tasks have no project tools. The service validates image dimensions and format, stores a normalized artifact and returns its bytes in base64.

## WSL 2 and Linux

### Guided live checks

Select `auto` on first setup. After changes, stop the app and use `.\start.ps1 -Qualify` or `./start.sh --qualify`. Install a native Linux Codex executable and use a separate WSL profile outside your project and data root. Keep the profile at 0700 and its file-backed `auth.json` at 0600. Check the displayed binary and launcher hashes and confirm the account permits this automation. If prompted, sign in through the official CLI using the dedicated `CODEX_HOME` shown by the wizard. Never copy credentials into the checkout.

Choose each supported model and comma-separated effort list. The first effort is the default. Provide a verified `o200k_base` or `cl100k_base` encoding per model if clients supply token limits. Loading an encoding may require a first download. The launcher keeps its cache in the private installation. Leave the field blank to reject token-limited requests on that model. Enter an image generator identifier only when the account has the built-in image tool. The gateway can confirm a correlated output file but cannot independently confirm an undisclosed upstream generator ID.

Type `test` to spend capacity on disposable projects. The checks exercise case sensitivity, Bash, isolation between directories, write restrictions, missing host paths, network interfaces and document processing. They then check Codex progress, reading a withheld value, recall, native resume, a question, client tools, a registered read and image input. Optional capabilities are kept only if their checks pass for each selected pair. Image generation is a separate opt-in test. A failed required text test stops setup. A failed optional test leaves that capability disabled. Read the printed results and type `approve` to publish the reviewed evidence to the private installation. Declining preserves the previous configuration. These checks are separate from the one short prompt on every normal launch.

The generated report binds the executable, launcher, model settings, WSL kernel and distribution, profile and isolation settings. Repeat qualification after a change. Review host quotas, Windows forwarding, real billing, login renewal and provider-side settings independently. The manual process below remains available for separately reviewed installations.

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
harness-admin probe-cli --live --model '<qualified-model>' --effort medium
harness-admin probe-cli --live --image
```

6. After reviewing evidence for each route, record the verified features and live result in its private report. Run `harness-admin doctor`. For a normal live start, close the manual relay from qualification and run `.\start.ps1` in PowerShell or `./start.sh` in WSL 2. Run the [client smoke tests](verification.md#live-smoke-test) against the private listener. A changed executable, launcher or report invalidates discovery until requalification and restart.

### Controller and tool isolation

The [interactive controller launcher](../scripts/codex-cli-linux.py) uses bubblewrap and a per-conversation session home. It expects a native Linux Codex executable and a protected absolute profile directory as the credential reference. The profile contains a separately provisioned official `auth.json` and a provider-only `provider.sock`. The [CONNECT relay](../scripts/provider-proxy.py) runs under the service identity with that profile path as its only argument. It permits a fixed set of HTTPS destinations with public-IP checks. Confirm actual provider requirements and token refresh behavior. A read-only token mount may require re-authentication. The controller has an empty project directory. Its own shell, plugins, web search and implicit credential-bearing execution must be disabled and tested on the pinned build.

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
