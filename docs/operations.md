# Installation and recovery

## Start the app

Open an interactive terminal in the repository root. Both commands launch the same foreground app inside WSL 2. The browser dashboard is served over HTTPS and you can open it whenever you like.

| Task | Windows PowerShell | WSL 2 |
| --- | --- | --- |
| Start or attach | `.\start.ps1` | `./start.sh` |
| Choose a distribution | `.\start.ps1 -Distribution Ubuntu` | Open that distribution and run `./start.sh` |
| Choose a private installation | `.\start.ps1 -WslRuntimeRoot /home/alex/harness` | `./start.sh --root /home/alex/harness` |
| Repeat guided checks with the app stopped | `.\start.ps1 -Qualify` | `./start.sh --qualify` |

PowerShell uses Ubuntu by default and supports `-NewWindow` to open a separate dashboard window. WSL uses the current distribution directly. The default installation is `~/.local/share/harness-api` in the Linux user's home. In WSL, `--root` overrides `HARNESS_HOME`. Choose the same distribution, user and absolute Linux path in both shells to share setup, credentials and a running session.

**The first dashboard controls shutdown.** Press **Q**, Ctrl+C or close that terminal to stop the HTTPS API, browser dashboard, attached terminals and owned workers. Allow active work to finish first when possible. Interrupted work may require review. Independent clients and relays remain under their own owners.

**Another launch attaches to that session.** It waits up to two minutes for the first dashboard, then uses the local device key and verified HTTPS to read live data. It runs no extra provider test. Press **Q** in an **Attached** dashboard to detach. If setup takes longer, finish it in the first terminal and retry the second command.

### First launch

1. In WSL 2, provide Python 3.12+ with venv, bubblewrap, `flock` from util-linux, an active systemd user manager and delegated cgroup v2 controllers. The launcher uses a temporary foreground unit with `DelegateSubgroup=harness-supervisor`. Check `systemctl --user status` and the [isolation prerequisites](isolation.md#wsl-2-and-linux) if delegation fails.
2. Run the launch command. It installs missing launcher components and creates private configuration in the selected Linux base. A generated template is completed interactively. An existing configured installation keeps its settings. Keep the base and its private subdirectory owned by your WSL user with permissions 0700.
3. Supply the WSL paths to a certificate for localhost, its private key and optionally the issuing CA bundle. Alternatively, press Enter to generate a one-year, local-only certificate. The terminal trusts the generated `private/localhost.pem` via `server.dashboard_ca`. For browser or SDK access, explicitly trust that public certificate in the client or use a certificate from an issuer your clients already trust. Never distribute `localhost.key` or disable certificate verification. A private VPN needs its own matching DNS name and certificate.
4. Choose `auto` at the qualification prompt. Follow [guided live checks](isolation.md#guided-live-checks). You can also supply an existing reviewed text report and select one of its verified model and effort pairs. Guided setup can qualify multiple pairs, input images and the optional image route. If login is missing, use the command shown to sign in privately in WSL, then repeat the launcher. No credentials belong in this repository.
5. On a new database, choose the first owner name. The terminal receives a personal device key in `private/dashboard.key` (0600). For an existing database, supply an active device key when prompted. The underlying `harness-admin start` checks its own `HARNESS_API_KEY`, the saved file and the local HTTPS origin's OS keyring in that order. Require model discovery, conversation reads, dashboard reads and access to the default Codex model. Use [separate device keys](#tls-and-credentials) for other applications. Keep credentials outside the repository.

### Readiness and recovery

A startup test runs a single isolated text turn without project tools, using the configured default model and effort. This consumes Codex capacity on each launch. The CLI startup budget and the 60-second reply deadline are separate. The test session and temporary files are removed even on failure. Authenticated discovery and dashboard reads then run against the reserved loopback listener. Other requests receive HTTP 503 until the first successful terminal refresh. The browser URL defaults to [https://localhost:9443/dashboard](https://localhost:9443/dashboard).

| Symptom | Action |
| --- | --- |
| PowerShell unavailable from WSL | In the checkout, run `./start.sh` directly. If executable permissions were lost, use `bash ./start.sh`. |
| Cannot connect to the user bus | Check `systemctl --user status` in an interactive WSL 2 terminal with systemd enabled. A restricted terminal may deny access to the bus. |
| Port or supervisor in use | Check the WSL distribution, Linux user and installation path. Stop a conflicting server normally. Do not remove the lock file. |
| Login, isolation, qualification or relay failure | Check the dedicated profile, pins and report with `harness-admin doctor`. Confirm the user manager and provider connection work. A private relay already running for that profile is reused. |
| Missing, late or wrong reply | Check the account, model, network and quota. Retry with `.\start.ps1` or `./start.sh` after fixing the cause. There is no automatic retry or fixture fallback. |
| Local TLS or key failure | Verify the certificate covers localhost and the CA bundle is correct. Replace expired or revoked device credentials using the CLI. Move a stale dashboard key out of the private directory to prompt again. Restore a lost verifier from backup. |
| App updated in the checkout | Stop the session and rerun the [bootstrap](#host-layout) for the same base to update an installed package. |

## Host layout

Live workers currently run on WSL 2 only. Other host profiles support clients and fixture evaluation. Run one unprivileged service identity per deployment. Install Python 3.12+ with venv support. The bootstrap scripts install the local Python package and dependencies, create a private configuration if absent and run discovery diagnostics. They leave system services, provider credentials, TLS and firewall policy to the operator. Set all paths in the actual runtime's syntax. The server checks its detected OS against the selected profile and refuses mismatches.

| Target | Bootstrap from source root | Default base |
| --- | --- | --- |
| WSL 2 | `./scripts/bootstrap.ps1 -ExecutionProfile wsl2 -Distribution Ubuntu` from Windows, or `bash scripts/bootstrap.sh /src/harness-api` inside WSL | `~/.local/share/harness-api` in Linux |
| Native Windows | `./scripts/bootstrap.ps1 -ExecutionProfile windows -ProjectRoot C:\src\harness-api` | `%LOCALAPPDATA%\HarnessAPI` |
| Linux | `bash scripts/bootstrap.sh "$PWD"` | `$XDG_DATA_HOME/harness-api` or `~/.local/share/harness-api` |
| macOS | `bash scripts/bootstrap.sh "$PWD"` using a native Python for the CPU | `~/Library/Application Support/HarnessAPI` |

PowerShell auto selection requires the named WSL 2 distribution. Choose native Windows explicitly to stay on Windows. The Windows bootstrap accepts a Windows source path and resolves its WSL path. Set `wsl_distribution` for a strict server-side check. Bash accepts `HARNESS_HOME`. Windows accepts `-RuntimeRoot` for native installation. Set `HARNESS_CONFIG` or use `harness-admin --config PATH COMMAND` for a custom configuration. Set `project_root` independently of `data_root`, the virtual environment and the verifier secret. Use native, local filesystems. Keep WSL writable state on ext4 outside /mnt. On macOS keep names NFC-normalized and distinct under case folding. Check the CPU architecture and absolute executable path even if a tool is visible in an interactive shell.

Apply private access controls to the base, TLS private key, configuration, verifier and backup keys. Use directories 0700 and files 0600 on POSIX, and a dedicated Windows account with restricted inherited ACLs on NTFS. Windows additionally protects the verifier secret with per-account DPAPI. Use encrypted host storage. SQLite and ordinary workspaces contain readable content for that service identity.

## Advanced server-only and fixture operation

Follow the [initialization sequence](../README.md#offline-fixture-in-wsl-2) once per installation. For native Windows, run the same commands with the virtual environment's Scripts folder on PATH. For the standard WSL base, launch via `./scripts/dev.ps1 -Distribution Ubuntu -Simulate`. For a custom Linux installation add `-WslRuntimeRoot /absolute/linux/base`. Native Windows uses `./scripts/dev.ps1 -ExecutionProfile windows -Simulate`. Bash uses `bash scripts/dev.sh --simulate`. For live mode remove the simulation flag only after [qualification](isolation.md). The example placeholders deliberately yield zero qualified routes.

Stop a foreground server with Ctrl+C. For long jobs drain submissions, inspect `harness-client sessions` and wait for active work to settle. An interrupted operation can need a side-effect review. Session stop does not delete work or cancel a waiting question. Service templates under [scripts/service](../scripts/service) run in live mode. Adjust absolute paths and identity before installing a template.

- **Linux and WSL with systemd** — Install the user unit under `~/.config/systemd/user/`. Run `systemctl --user daemon-reload`, then `systemctl --user enable --now harness-api.service`. Use `systemctl --user stop harness-api`, `start`, `restart` or `status`, and `journalctl --user -u harness-api`. Verify the actual cgroup delegation. WSL distributions can terminate independently of systemd. Start the distribution again from Windows when needed. Drain and stop before an intentional distribution shutdown. No global mount, interop or WSL changes are required by the service.
- **Windows** — Use the foreground launcher or adapt the WinSW template in a protected base containing the wrapper, runtime and YAML. Configure the service account that provisioned the DPAPI secret. Install the reviewed wrapper under the matching basename with its `install` command. Use `Start-Service HarnessAPI`, `Stop-Service HarnessAPI`, `Restart-Service HarnessAPI` and `Get-Service HarnessAPI`. Inspect wrapper logs and the Windows event log. A Job Object cleans up children. Live use still requires an independent isolation launcher.
- **macOS** — Replace `__HOME__` in the LaunchAgent template with the absolute home path, validate with `plutil -lint`, then install under `~/Library/LaunchAgents`. Use `launchctl bootstrap "gui/$UID" "$HOME/Library/LaunchAgents/local.harness.api.plist"`, `launchctl kickstart -k "gui/$UID/local.harness.api"` and `launchctl bootout "gui/$UID/local.harness.api"`. Read `~/Library/Logs/HarnessAPI.log`. This template runs after login. Test a dedicated VM or sandbox launcher before enabling live access.

To upgrade, drain, stop, back up, then install the new package into a clean environment. Preserve the configuration and private storage. Run `validate`, `doctor` and the contract suite. Requalify after any executable, account, network, launcher or version change. Start the service and verify a known conversation before allowing submissions. Roll back using the prior runtime and a matching restored snapshot if the schema changed.

## Monitoring

Follow the [dashboard guide](dashboard.md) to enroll a local read-only browser, pair a remote browser or run the terminal monitor. Existing installation policies must explicitly grant `dashboard:read` and `conversations:read`. Add `dashboard:host` only for operators permitted to observe other Codex terminals under the WSL service account. Review command access separately. A server restart clears paired sessions. Local enrollment persists in the existing database. Review trusted browsers with `harness-admin browser list` after a restore and revoke any obsolete entries.

## TLS and credentials

The API binds to loopback. The Windows client can use `https://localhost:9443/v1` when WSL localhost forwarding is available and the certificate covers localhost. Verify connectivity and the CA chain before provisioning remote clients. Do not disable verification. For a private VPN, restrict a TCP forwarder to authorized VPN devices and pass encrypted TLS through to the loopback listener. Set the server certificate SAN and trusted hosts to the VPN DNS name. The VPN and its access controls are external requirements. The access label configures no firewall or routing.

Keep `server.access` set to `loopback` or `personal_vpn` for the launcher. [Public access](#optional-public-api) uses a different port and an explicitly enrolled key per device. Use the following administration commands in a private WSL terminal with the installation's `HARNESS_CONFIG` and runtime on `PATH`.

```bash
harness-admin owner list
harness-admin key list
harness-admin key issue --owner '<owner_id>' --device second-pc --policy personal --days 90 --reveal-once
harness-admin key issue --owner '<owner_id>' --device enrolled --certificate-sha256 '<64_lowercase_hex>' --reveal-once
harness-admin key rotate --key-id '<public_id>' --reveal-once
harness-admin key revoke --key-id '<public_id>'
```

The gateway generates a 32-byte random secret and a public lookup ID. It stores an HMAC-SHA-256 verifier over the whole token and compares verifiers in constant time. Protect the independent verifier secret separately. Rotation immediately revokes the previous key and retains its owner, policy, certificate and expiry. Issue a new key for a new expiry or certificate. Devices sharing a key cannot be distinguished. Existing streams are rechecked, queued or running work is interrupted on revocation, and pending interactions remain available to another authorized device. Invalid tokens get 401, excessive failures get 429, and unavailable verification gets 503. Owner mismatch gives 404. The local SQLite audit table stores public IDs, outcomes and timestamps. Access logs are disabled.

For Windows clients set `$env:HARNESS_BASE_URL = 'https://localhost:9443/v1'` and `$env:HARNESS_CA` to the trusted CA path. Run `harness-client credentials` under the client account to use an OS-backed keyring. Use `HARNESS_CERT` and `HARNESS_PRIVATE_KEY` together with the CLI for mTLS. For SDK examples inject the key into the client process and use the SDK's trusted CA configuration. Never expose keys in URLs, browser bundles, tool input, shell history or source files.

## Optional public API

Leave `internet.enabled` false until the real host, trust chain, firewall and isolation have passed review. Enabling this setting makes both listeners part of the same session started by `.\start.ps1` or `./start.sh`. Invalid public configuration stops the whole startup before the routine live prompt. The public listener serves authenticated API traffic only. Both dashboards, enrollment and pairing remain on the private listener. There is no public key issuance or login endpoint.

1. Use a separate DNS name and server certificate with that exact DNS SAN. Keep the matching key in native private storage with mode 0600. Use one dedicated device CA and its current signed PEM certificate revocation list (CRL), including when the list is empty. Give each device its own client certificate and private key. Record the lowercase SHA-256 fingerprint of the certificate's DER bytes. Use `harness-admin key issue` with `--certificate-sha256`, an appropriate policy and an expiry.
2. Review the live qualification evidence, account permission for this use, isolation and network restrictions independently. Only after approval set `internet_permitted` to `true` in each allowed route's private report while the service is stopped. Every advertised live route must pass. Guided requalification resets this field to false.
3. Configure the following separate section in the private YAML. Keep the existing `server` section. The listener is restricted to 127.0.0.1.

```yaml
internet:
  enabled: true
  port: 9444
  hostname: api.example.net
  certificate: /private/public-chain.pem
  private_key: /private/public.key
  client_ca: /private/device-ca.pem
  client_crl: /private/device.crl
  connections: 32
  requests_per_minute: 60
  active_per_device: 4
  body_seconds: 30
```

4. Stage a separately administered TCP edge on the same WSL host using the [HAProxy example](../scripts/service/haproxy.cfg.example). Validate with `haproxy -c -f /path/to/haproxy.cfg`. The edge passes the TLS connection through to port 9444. Keep TLS termination and client verification in Harness API. Never forward the dashboard port to the public edge. Block direct ingress to all supervisor, worker and relay ports on both Windows and Linux. Only the reviewed public TCP frontend on 443 should be reachable. The launcher makes no firewall, port forwarding or proxy changes.
5. Before permitting general traffic, test from a controlled external client. Verify hostname trust, certificate and key pairing, per-device limits, rejected revoked and mismatched certificates, rejected forwarded headers, blocked dashboard paths, SSE delivery and shutdown. Use the [client profile](api.md#connection-profiles-and-bookmarks) options `--cert` and `--private-key`. A public client sends no browser cookies or Origin header. Revoke a lost key immediately, update the CRL and restart after review. Changed TLS material or an expired CRL stops the session. Quitting the dashboard closes the app listeners. The separately managed proxy has no API backend until the next start.

Review [HAProxy TCP configuration](https://docs.haproxy.org/3.2/configuration.html) and [Python TLS verification flags](https://docs.python.org/3/library/ssl.html#ssl.VERIFY_CRL_CHECK_LEAF) with the deployed versions. This repository contains an example and in-memory TLS tests. External ingress needs independent deployment verification.

## Data and disaster recovery

The SQLite database under `data_root` owns conversation metadata, messages, plans, runs, pending interactions, dispatches, events, key verifiers and deduplication. Relative paths identify files under `conversations/<id>/workspace`. Content hashes detect uncertain changes. The sibling `sessions` area is private to controllers. The `state` directory holds an atomically replaced checkpoint. Other context and event directories are reserved. The database holds their authoritative records. A process lock prevents a second supervisor. Short write transactions and revision checks serialize mutations. Keep automatic retention null for indefinite retention. Opt-in retention permanently prunes eligible data. Deletion cannot erase older backups.

For recovery use a protected, independently provisioned 32-byte binary backup key outside the data root. Stop the service first. Reserve sufficient RAM for an in-memory archive. Backups contain private conversation and native session data. Secure the backup key separately from both the archive and the verifier secret.

```bash
harness-admin backup '/secure/archive.enc' --key-file '/private/backup-key'
harness-admin --config '/private/recovery.yaml' restore '/secure/archive.enc' --key-file '/private/backup-key'
```

The recovery configuration must point to a new, absent data root. The encrypted backup contains a SQLite snapshot, staging and conversation files, schema and application versions, a configuration digest and file checksums. Store your configuration, provider login and verifier separately. Restore checks authenticated encryption, member hashes for format 2, SQLite integrity and foreign keys before publication. Older encrypted archives remain readable. Restore revokes keys, clears grants and plan approvals and drops active native bindings. Issue fresh device keys, verify the provider login and review outstanding work before resuming. A portable conversation ZIP is unencrypted. Protect it in transit and at rest.

After a restart the service loads durable records without dispatching commands. Inspect interrupted runs, compare changed files and reconcile uncertain external effects before resuming. If storage is blocked, preserve the original and restore a known good backup. Do not remove the supervisor lock to bypass a running instance.
