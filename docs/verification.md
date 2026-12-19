# Verification report

This is an evaluation build. No live provider or operating-system isolation claim follows from an offline result.

| Check | Result in this workspace |
| --- | --- |
| WSL 2 profile detection and configuration | Detected Linux 6.18.33.2-microsoft-standard-WSL2 with Python 3.14.4. Example live discovery correctly advertised zero qualified routes |
| Offline contract suite | 58 tests passed, including all registered routes for missing and malformed authentication, a shutdown race, rotation and interrupted workspace review |
| Official Python SDK | Passed in-process with OpenAI Python 3.6.0, ASGI transport and fixture harnesses. Includes alias lookup, Chat, Responses, streaming, Conversations, uploads and image decoding |
| Codex, Claude Code and Antigravity | Scripted protocol transcripts passed. Live account, model, effort and vendor integration are unverified |
| In-memory mutual TLS | Passed with real TLS handshakes and Uvicorn HTTP parsing. Missing certificates, unrelated keys, missing keys and spoofed certificate headers were rejected |
| Package and file checks | Python wheel built. Ruff lint and formatting passed. Bash and Node syntax, service XML, plist and documentation links checked |
| HTTPS socket smoke test | Blocked by local socket creation restrictions. An in-process transport bypasses the network path |
| Official JavaScript SDK | Node syntax check only. A local SDK installation and network test are outstanding |
| Linux isolation | Blocked by cgroup delegation. The environment also denied bubblewrap namespace setup. No isolated live worker was started |
| Live images | Unverified. PNG fixture, protocol correlation and retry tests cover the offline path. Real artwork and live conversion require a permitted account and Pillow |
| Native Windows, Linux and macOS | Workflow defined, runner results pending. Windows and macOS live isolation launchers remain outstanding |
| Browser, VPN and Internet ingress | Pending. The neighboring chatbot was left unchanged |

## Reproduce on a clean host

Use an isolated environment with the development dependencies. From the repository root run the following.

```bash
python -m pip install '.[dev]'
bash scripts/test.sh --junitxml=/tmp/harness-offline.xml
python -m pip wheel --no-deps . -w dist
npm --prefix examples/javascript install --ignore-scripts
python scripts/sdk-smoke.py
```

On Windows use `./scripts/test.ps1 --junitxml=contracts.xml`. The TLS smoke script creates disposable local test material, runs a loopback fixture server, exercises both SDKs and cleans up. It needs socket access and Node 22+. The [native CI matrix](../.github/workflows/contracts.yml) records contract results separately for Windows, macOS and Linux. The [WSL acceptance script](../scripts/wsl-acceptance.ps1) uses a selected WSL 2 installation with dev dependencies and then runs Linux isolation probes.

## Live smoke test

After independent qualification and enrollment, the [live test](../scripts/verify-live.py) checks the requested profile and rejects simulated responses. It uses the normal CLI credential settings, consumes provider capacity and retains a new conversation. For text it tests restart and context recall. For images it verifies the returned PNG and compares it with a downloaded artifact after worker shutdown.

```bash
python scripts/verify-live.py --profile wsl2 --model harness-api-codex --live
python scripts/verify-live.py --profile wsl2 --model harness-api-codex-image --live
```

## Release gates

1. Produce a dedicated WSL 2 report with authenticated Windows client, native Linux PID and working directory, Bash and find output, canary denials, independent workspaces and an actual Codex session. Reconnect and answer from a second enrolled device. Review a versioned plan, execute a goal with independent checks, and download the result.
2. Repeat with API restart, worker death, WSL shutdown and host reboot separately. Assert no eager dispatch, preserved waiting interactions, reuse before 30 minutes, cleanup after idle, recovery before input, and explicit reconciliation on uncertainty.
3. For every adapter and OS, verify the pinned binary, personal login entitlement, supported capabilities, defaults, overrides and reversion. Confirm delivered settings and isolated credentials. Record unsupported controls and keep those routes unavailable. Repeat for live images and verify the decoded bytes against the stored artifact.
4. Complete separate native Windows, Linux and macOS reports, including process cleanup and all [isolation probes](isolation.md). Test the unchanged chatbot with real document tools in the authorized browser test environment. Check backup recovery under the deployment identity. Do not declare portability complete until all four reports exist.
