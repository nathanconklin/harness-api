# Installation and recovery

## Host layout

Run one unprivileged service identity per deployment. Install Python 3.12+ with venv support. The bootstrap scripts install the local Python package and dependencies, create a private configuration if absent and run discovery diagnostics. They leave system services, provider credentials, TLS and firewall policy to the operator. Set all paths in the actual runtime's syntax. The server checks its detected OS against the selected profile and refuses mismatches.

| Target | Bootstrap from source root | Default base |
| --- | --- | --- |
| WSL 2 | `./scripts/bootstrap.ps1 -ExecutionProfile wsl2 -Distribution Ubuntu` from Windows, or `bash scripts/bootstrap.sh /src/harness-api` inside WSL | `~/.local/share/harness-api` in Linux |
| Native Windows | `./scripts/bootstrap.ps1 -ExecutionProfile windows -ProjectRoot C:\src\harness-api` | `%LOCALAPPDATA%\HarnessAPI` |
| Linux | `bash scripts/bootstrap.sh "$PWD"` | `$XDG_DATA_HOME/harness-api` or `~/.local/share/harness-api` |
| macOS | `bash scripts/bootstrap.sh "$PWD"` using a native Python for the CPU | `~/Library/Application Support/HarnessAPI` |

PowerShell auto selection requires the named WSL 2 distribution. Choose native Windows explicitly to stay on Windows. The Windows bootstrap accepts a Windows source path and resolves its WSL path. Set `wsl_distribution` for a strict server-side check. Bash accepts `HARNESS_HOME`. Windows accepts `-RuntimeRoot` for native installation. Set `HARNESS_CONFIG` or use `harness-admin --config PATH COMMAND` for a custom configuration. Set `project_root` independently of `data_root`, the virtual environment and the verifier secret. Use native, local filesystems. Keep WSL writable state on ext4 outside /mnt. On macOS keep names NFC-normalized and distinct under case folding. Check the CPU architecture and absolute executable path even if a tool is visible in an interactive shell.

Apply private access controls to the base, TLS private key, configuration, verifier and backup keys. Use directories 0700 and files 0600 on POSIX, and a dedicated Windows account with restricted inherited ACLs on NTFS. Windows additionally protects the verifier secret with per-account DPAPI. Use encrypted host storage. SQLite and ordinary workspaces contain readable content for that service identity.

## Provision, start and stop

Follow the [initialization sequence](../README.md#start-in-wsl-2) once per installation. For native Windows, run the same commands with the virtual environment's Scripts folder on PATH. For the standard WSL base, launch via `./scripts/dev.ps1 -Distribution Ubuntu -Simulate`. For a custom Linux installation add `-WslRuntimeRoot /absolute/linux/base`. Native Windows uses `./scripts/dev.ps1 -ExecutionProfile windows -Simulate`. Bash uses `bash scripts/dev.sh --simulate`. For live mode remove the simulation flag only after [qualification](isolation.md). The example placeholders deliberately yield zero qualified routes.

Stop a foreground server with Ctrl+C. For long jobs drain submissions, inspect `harness-client sessions` and wait for active work to settle. An interrupted operation can need a side-effect review. Session stop does not delete work or cancel a waiting question. Service templates under [scripts/service](../scripts/service) run in live mode. Adjust absolute paths and identity before installing a template.

- **Linux and WSL with systemd** — Install the user unit under `~/.config/systemd/user/`. Run `systemctl --user daemon-reload`, then `systemctl --user enable --now harness-api.service`. Use `systemctl --user stop harness-api`, `start`, `restart` or `status`, and `journalctl --user -u harness-api`. Verify the actual cgroup delegation. WSL distributions can terminate independently of systemd. Start the distribution again from Windows when needed. Drain and stop before an intentional distribution shutdown. No global mount, interop or WSL changes are required by the service.
- **Windows** — Use the foreground launcher or adapt the WinSW template in a protected base containing the wrapper, runtime and YAML. Configure the service account that provisioned the DPAPI secret. Install the reviewed wrapper under the matching basename with its `install` command. Use `Start-Service HarnessAPI`, `Stop-Service HarnessAPI`, `Restart-Service HarnessAPI` and `Get-Service HarnessAPI`. Inspect wrapper logs and the Windows event log. A Job Object cleans up children. Live use still requires an independent isolation launcher.
- **macOS** — Replace `__HOME__` in the LaunchAgent template with the absolute home path, validate with `plutil -lint`, then install under `~/Library/LaunchAgents`. Use `launchctl bootstrap "gui/$UID" "$HOME/Library/LaunchAgents/local.harness.api.plist"`, `launchctl kickstart -k "gui/$UID/local.harness.api"` and `launchctl bootout "gui/$UID/local.harness.api"`. Read `~/Library/Logs/HarnessAPI.log`. This template runs after login. Test a dedicated VM or sandbox launcher before enabling live access.

To upgrade, drain, stop, back up, then install the new package into a clean environment. Preserve the configuration and private storage. Run `validate`, `doctor` and the contract suite. Requalify after any executable, account, network, launcher or version change. Start the service and verify a known conversation before allowing submissions. Roll back using the prior runtime and a matching restored snapshot if the schema changed.

## TLS and credentials

The API binds to loopback. The Windows client can use `https://localhost:9443/v1` when WSL localhost forwarding is available and the certificate covers localhost. Verify connectivity and the CA chain before provisioning remote clients. Do not disable verification. For a private VPN, restrict a TCP forwarder to authorized VPN devices and pass encrypted TLS through to the loopback listener. Set the server certificate SAN and trusted hosts to the VPN DNS name. The VPN and its access controls are external requirements. The access label configures no firewall or routing.

Internet exposure is disabled by default. It requires an externally hardened, rate-limited TCP listener, `access: internet`, a distinct device CA in `client_ca`, separate certificates and enrolled SHA-256 fingerprints over DER for each device, plus a qualifying platform report. The transport must preserve the TLS peer. Certificate identity headers are ignored. Do not expose this evaluation release to the Internet. Internet mode refuses simulation. A VPN installation may also restrict clients at its network edge.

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

## Data and disaster recovery

The SQLite database under `data_root` owns conversation metadata, messages, plans, runs, pending interactions, dispatches, events, key verifiers and deduplication. Relative paths identify files under `conversations/<id>/workspace`. Content hashes detect uncertain changes. The sibling `sessions` area is private to controllers. The `state` directory holds an atomically replaced checkpoint. Other context and event directories are reserved. The database holds their authoritative records. A process lock prevents a second supervisor. Short write transactions and revision checks serialize mutations. Keep automatic retention null for indefinite retention. Opt-in retention permanently prunes eligible data. Deletion cannot erase older backups.

For recovery use a protected, independently provisioned 32-byte binary backup key outside the data root. Stop the service first. Reserve sufficient RAM for an in-memory archive. Backups contain private conversation and native session data. Secure the backup key separately from both the archive and the verifier secret.

```bash
harness-admin backup '/secure/archive.enc' --key-file '/private/backup-key'
harness-admin --config '/private/recovery.yaml' restore '/secure/archive.enc' --key-file '/private/backup-key'
```

The recovery configuration must point to a new, absent data root. Authenticated AES-GCM decryption and SQLite integrity checking precede publication. Restore revokes all device keys. Reuse the separately protected verifier secret or initialize a fresh one with `init` if the configured verifier path is absent. Reissue keys against the restored owners. Check platform and credential compatibility before restoring native sessions. Portable ZIP export is for moving history and files between installations. It omits live grants and login material.

After a restart the service loads durable records without dispatching commands. Inspect interrupted runs, compare changed files and reconcile uncertain external effects before resuming. If storage is blocked, preserve the original and restore a known good backup. Do not remove the supervisor lock to bypass a running instance.
