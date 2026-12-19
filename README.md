# Harness API

A personal HTTPS gateway for persistent, local agent sessions. The FastAPI service owns conversations, files, approvals, replay and idle timers. One supervisor owns each SQLite data root. Portable protocol adapters communicate with a separate isolation launcher.

**Current release is for offline evaluation.** Run the deterministic fixture to exercise the workflow below. Live discovery starts empty. The Codex, Claude Code and Antigravity protocol drivers require platform qualification. Linux isolation still needs a working delegated host and a live login check. Native Windows and macOS isolation launchers are outstanding. The [verification report](docs/verification.md) separates tested behavior from release requirements.

## Start in WSL 2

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
- [Configuration reference by example](config/harness.example.yaml) includes all routes, policy scopes, budgets and per-model settings.

Run `bash scripts/test.sh` or `./scripts/test.ps1` in a development environment installed with the dev extra. No provider login is used by the offline tests.
