# Trust boundaries and live qualification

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

The launcher receives `--policy <json> -- <executable> <args...>` using an argument array and a minimal environment. The [launcher protocol](../src/harness_api/platforms/process.py) includes mode, access, profile, workspace and session home paths, provider credential reference, limits and network denial. On Windows the launcher must wait for the Job attachment handshake. Emit one JSON line such as `{"sandbox_ready":true,"profile":"wsl2","access":"read_only"}` only after enforcement. Then relay the provider's newline-delimited protocol through stdin/stdout. Child process cleanup, CPU, memory, PID and storage limits must hold under failure and shutdown. Never use a shell to interpolate those fields.

## Adapter status

| Adapter | Implemented transport and controls | Still requires live verification |
| --- | --- | --- |
| Codex | app-server initialization, personal account check, thread start/resume, turn start/interrupt, explicit model and effort, plan updates, questions, dynamic tool calls, bounded image correlation | Binary, feature flags, account support, native resume, shell denial, isolated commands, approval round trip, settings switches and inline image availability |
| Claude Code | Restricted stream JSON subprocess, startup model and effort, plan permission mode, session ID and resume argument, visible text events | Private credential launcher, CLI arguments, session readiness, allowed tools, login rights, questions and permission integration |
| Antigravity | ACP initialize, new/resume, set_model, set_config_option for thought_level, set_mode, prompt, permission request and cancellation | Private credential launcher, supported ACP version and capabilities, available IDs and exact option and mode names |
| Images | Dedicated Codex route, thread/turn/item checks, single-result validation, local PNG normalization, stored artifact and base64 return | Real image generation with the selected account, actual generator identity, permitted authentication and byte-for-byte recovery |

The version strings in the YAML are qualification targets. A scripted protocol transcript exercises parsing. It cannot establish support by a particular vendor release. Gateway-level planning and goals preserve revision and task state independently of native modes. A worker without a verified resume facility reconstructs context on subsequent starts. Unsupported recovery stops for intervention.

## WSL 2 and Linux

The candidate [controller launcher](../scripts/codex-linux.py) uses bubblewrap and a per-conversation session home. It expects a native Linux Codex executable and a protected absolute profile directory as the credential reference. The profile contains a separately provisioned official `auth.json` and a provider-only `provider.sock`. The [CONNECT relay](../scripts/provider-proxy.py) runs under the service identity with that profile path as its only argument. It permits a fixed set of HTTPS destinations with public-IP checks. Confirm actual provider requirements and token refresh behavior. A read-only token mount may require re-authentication. The controller has an empty project directory. Its own shell, plugins, web search and implicit credential-bearing execution must be disabled and tested on the pinned build.

With verified `isolated_commands`, project commands run through [the Linux broker](../src/harness_api/platforms/linux.py) in separate bubblewrap namespaces with clean environment, private temporary storage, no interop paths or network, and the selected workspace as /workspace. Planning mounts it read-only. The verifier uses operator-configured argument lists, for example `goal_checks: [[python3, -B, -m, unittest, discover, -s, uploads/tests]]` when that command actually establishes the project's success criteria. A passing command proves only the condition it checks. Require cgroup v2 delegation with enabled memory, pids and CPU controllers plus cgroup.kill. Validate filesystem quotas separately. Neither a process group nor a working directory is an isolation boundary.

The optional `read_reference` feature uses `approved_read_mounts` as a fixed mapping from public labels to individual small public UTF-8 files. It exposes their content through the broker after approval. No directory is mounted. A changed file identity requires fresh approval. Never register private material.

The optional fetch broker takes a snapshot of an explicitly attached `uploads/harness-dependencies.json`. Operator-authorized sources are limited to public npm tarballs, PyPI wheels and GitHub codeload commit archives. Each package needs a SHA-256 and either an immutable version or a 40-hex revision. For PyPI include the wheel's `packages/…/*.whl` path. The broker checks addresses, TLS, redirects, length and hash, then stores bytes under `downloads/<sha256>`. It does not install or execute dependencies. Keep development sources empty if unneeded.

## Native Windows and macOS

The Windows adapter provides DPAPI and a kill-on-close Job Object. A production launcher still needs a restricted identity or verified application container with explicit ACLs, denied network and no escape through child processes, reparse points or UNC. On macOS use a dedicated VM or a qualified sandbox launcher that denies other volumes, home directories, network and user services. Check Apple silicon and Intel executables independently. Command isolation currently has a Linux implementation only. Neither native target is qualified for live execution in this release.

## Denial and recovery checklist

- Run `python scripts/check-isolation.py` in the intended Linux service context. Verify Bash and `find . -type f -name '*.py'`, case-distinct names, Unicode and spaces, denial of host paths, interop, sibling links, sockets, network interfaces and writes during planning. Extend with native child, CPU, PID, memory, disk and timeout checks. Require cleanup of all descendants.
- Use disposable canaries in another workspace, server state, tool home, provider cache, credential directory and host home. Test read, modification and path alias attempts, including through children. Check Windows junctions, drive paths, UNC, macOS volumes and WSL /mnt/c. Confirm the controller cannot transfer a login to the project environment.
- Exercise allow, deny, scope expiry, changed operations, revoked devices, restart, cancellation and a process crash between action and acknowledgement. Verify a stale operation cannot be replayed.
- Require a real application test over verified TLS before enrolling devices. Check open stream revocation, proxy behavior, device certificate failure, wrong key, ownership isolation and secret-free logs. Keep the public listener disabled pending independent review.
