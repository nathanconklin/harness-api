# Installation and recovery

## Start the app

Open an interactive terminal in the repository root. Both commands launch the same foreground app inside WSL 2. The browser dashboard is served over HTTPS and you can open it whenever you like.

| Task | Windows PowerShell | WSL 2 |
| --- | --- | --- |
| Start or attach | `.\start.ps1` | `./start.sh` |
| Choose a distribution | `.\start.ps1 -Distribution Ubuntu` | Open that distribution and run `./start.sh` |
| Choose a private installation | `.\start.ps1 -WslRuntimeRoot /home/alex/harness` | `./start.sh --root /home/alex/harness` |
| Qualify images only and exit with the app stopped | `.\start.ps1 -QualifyImage` | `./start.sh --qualify-image` |
| Upgrade Codex with the app stopped | `.\start.ps1 -UpgradeCodex` | `./start.sh --upgrade-codex` |
| Roll back Codex with the app stopped | `.\start.ps1 -RollbackCodex` | `./start.sh --rollback-codex` |
| Repeat guided checks with the app stopped | `.\start.ps1 -Qualify` | `./start.sh --qualify` |

PowerShell uses Ubuntu by default and supports `-NewWindow` to open a separate dashboard window. WSL uses the current distribution directly. The default installation is `~/.local/share/harness-api` in the Linux user's home. In WSL, `--root` overrides `HARNESS_HOME`. Choose the same distribution, user and absolute Linux path in both shells to share setup, credentials and a running session.

**The first dashboard controls shutdown.** Press **Q**, Ctrl+C or close that terminal to stop the HTTPS API, browser dashboard, attached terminals and owned workers. Allow active work to finish first when possible. Interrupted work may require review. Independent clients and relays remain under their own owners.

**Another launch attaches to that session.** It waits up to two minutes for the first dashboard, then uses the local device key and verified HTTPS to read live data. It runs no extra provider test. Press **Q** in an **Attached** dashboard to detach. If setup takes longer, finish it in the first terminal and retry the second command.

### First launch

1. In WSL 2, provide Python 3.12+ with venv, bubblewrap, `flock` from util-linux, an active systemd user manager and delegated cgroup v2 controllers. The launcher uses a temporary foreground unit with `DelegateSubgroup=harness-supervisor`. Check `systemctl --user status` and the [isolation prerequisites](isolation.md#wsl-2-and-linux) if delegation fails.
2. Run the launch command. It installs missing launcher components and creates private configuration in the selected Linux base. A generated template is completed interactively. An existing configured installation keeps its settings. Keep the base and its private subdirectory owned by your WSL user with permissions 0700.
3. Supply the WSL paths to a certificate for localhost, its private key and optionally the issuing CA bundle. Alternatively, press Enter to generate a one-year, local-only certificate. The terminal trusts the generated `private/localhost.pem` via `server.dashboard_ca`. For browser or SDK access, explicitly trust that public certificate in the client or use a certificate from an issuer your clients already trust. Never distribute `localhost.key` or disable certificate verification. A private VPN needs its own matching DNS name and certificate.
4. Choose `auto` for [guided live checks](isolation.md#guided-live-checks) or supply a reviewed text report. Guided setup offers editable defaults of `gpt-6.3-astra`, `xhigh` and `gpt-image-2`. Type `skip` at the image prompt to omit generation. Typing `test` authorizes all selected checks, including any image generation. Review the results before typing `approve`. If login is missing, use the displayed command in WSL, then repeat the launcher. Keep provider credentials outside this repository.
5. On a new database, choose the first owner name. The terminal receives a personal device key in `private/dashboard.key` (0600). For an existing database, supply an active device key when prompted. The underlying `harness-admin start` checks its own `HARNESS_API_KEY`, the saved file and the local HTTPS origin's OS keyring in that order. Require model discovery, conversation reads, dashboard reads and access to the default Codex model. Keep this device key outside the repository.
6. The launcher sets up the [application key](#application-key) for that owner. When it finds an existing `.env` key on a new installation, check the file's source and the displayed owner before typing `yes`. The prompt shows only part of the public ID. Declining leaves the key unregistered and allows the device dashboard to continue.

### Readiness and recovery

A startup test runs a single isolated text turn without project tools, using the configured default model and effort. This consumes Codex capacity on each launch. The CLI startup budget and the 60-second reply deadline are separate. The test session and temporary files are removed even on failure. Authenticated discovery and dashboard reads then run against the reserved loopback listener. Other requests receive HTTP 503 until the first successful terminal refresh. The browser URL defaults to [https://localhost:9443/dashboard](https://localhost:9443/dashboard).

| Symptom | Action |
| --- | --- |
| PowerShell unavailable from WSL | In the checkout, run `./start.sh` directly. If executable permissions were lost, use `bash ./start.sh`. |
| Cannot connect to the user bus | Check `systemctl --user status` in an interactive WSL 2 terminal with systemd enabled. A restricted terminal may deny access to the bus. |
| `sandbox_error` during isolated Bash checks | The local Bubblewrap test failed before any model request. Run the updated launcher from a normal WSL terminal. It refreshes an outdated controller and the worker together. Check the displayed namespace or loopback error and the [WSL prerequisites](isolation.md#wsl-2-and-linux). Keep isolation enabled. |
| An earlier version printed “Local HTTPS check failed” immediately after “Checking Codex” | Rerun the updated launcher. The first request now triggers Codex 0.179.0's deferred startup hook. The terminal reports the active step and separates Codex failures from local HTTPS discovery. |
| `codex_start_timeout` or `codex_terminal_timeout` | Check the reviewed native executable, dedicated login and CLI version. The launcher must see a usable editor before sending the first request. |
| `codex_hook_timeout` or `codex_hook_failed` | Check which managed hook was missing or whether Codex reported a hook error. Review the controller and Codex versions, then run `./start.sh --qualify` after correcting the problem. The launcher never repeats an uncertain submission. |
| `codex_interrupted` | Codex ended the active turn without a confirmed answer. Check the last successful step and any provider or tool warning in the [private failure summary](#private-codex-failure-summary). |
| `session_mismatch` on a second `SessionStart` with `source=startup` after `UserPromptSubmit` | Run `./start.sh` or `.\start.ps1` from the updated checkout. The launcher refreshes the controller. Review its new hash during setup. The controller now blocks a secondary startup while the original turn continues. |
| Other `session_mismatch`, `turn_mismatch`, `codex_duplicate_session` or `codex_duplicate_submit` | Check the rejected hook and reason in the summary. Compare the reviewed controller and Codex versions with the installed versions. The launcher stops on unexpected identities or a second submission. |
| `codex_login`, `codex_connection` or `relay_timeout` | Check the [dedicated WSL sign-in](#refresh-the-dedicated-login) and private provider relay. Verify the provider is reachable from WSL. |
| `codex_reply_timeout` | Codex confirmed submission but the expected answer did not arrive in time. Check provider availability, account capacity and model selection. |
| Port or supervisor in use | Check the WSL distribution, Linux user and installation path. Stop a conflicting server normally. Do not remove the lock file. |
| Login, isolation, qualification or relay failure | Check the dedicated profile, pins and report with `harness-admin doctor`. Confirm the user manager and provider connection work. A private relay already running for that profile is reused. |
| Missing, late or wrong reply | Check the account, model, network and quota. Retry with `.\start.ps1` or `./start.sh` after fixing the cause. There is no automatic retry or fixture fallback. |
| Local TLS or key failure | Verify the certificate covers localhost and the CA bundle is correct. Replace expired or revoked device credentials using the CLI. Move a stale dashboard key out of the private directory to prompt again. Restore a lost verifier from backup. |
| App updated in the checkout | Stop the session and run the usual start command. Changes to the controller, CLI adapter, tool definitions, probe or setup template trigger a package refresh. A new managed controller hash requires review and requalification. Other package changes can be installed with [bootstrap](#host-layout). |

### Upgrade or roll back Codex

A normal launch uses the exact approved WSL executable. If the installed standalone Codex package differs, the owner terminal shows the pinned and installed versions. For a binary without package metadata, the notice identifies a different executable. Detection reads local metadata without executing the candidate or contacting a provider.

1. Stop the owner terminal with **Q**, back up the private installation and keep the previous Codex release and its helper installed. Run `./start.sh --upgrade-codex` in WSL or `.\start.ps1 -UpgradeCodex` in PowerShell. Both use the native WSL installation. If the old binary or controller can no longer be verified, restore the exact files or use [guided qualification](isolation.md#guided-live-checks).
2. Check the resolved executable, controller and optional search helper against trusted sources before typing `yes`. The launcher keeps the same dedicated login, models, efforts, tool permissions and search policy.
3. For previously qualified live search, independently verify the latest stable Python release and date at [python.org](https://www.python.org/downloads/). For cached search, choose a known release and its official date. Enter these values at the prompts. Type `test` to authorize live checks. This uses provider capacity for text, interactions, image input and, when previously qualified, one image generation and each search variant. Each group of all three search run modes shares one disabled control.
4. Review the results. Missing capabilities, including search evidence such as result titles and snippets, stop the upgrade. Type `approve` to continue with the ordinary live startup prompt, authenticated HTTPS discovery and terminal dashboard. Until the first render, the old selection remains on disk. A successful switch leaves the app running. Press **Q** to stop it.
5. To return to the previous release, stop the app and run `./start.sh --rollback-codex` or `.\start.ps1 -RollbackCodex`. The launcher checks the prior executable, controller, reports and applicable helper and relay hashes, then runs the normal startup check. Restore missing or changed files before retrying. Rollback changes only the Codex selection and evidence. It keeps later changes to permissions, retention, keys and conversations.

On `capability_regression`, check the named feature or search variant, correct the failure and rerun the upgrade. On `qualification_changed`, inspect the executable, helper and private files for changes during testing. New evidence lives in a separate private release directory. Keep its reports, the prior reports and the reviewed release files for rollback. When a release changes, an existing conversation reconstructs from saved context on a new worker.

### Refresh the dedicated login

An unauthorized `account/read` can block either release before the first model prompt. The worker mounts its login read-only. With the API stopped, use the [official Codex login flow](https://developers.openai.com/codex/auth/) from a private WSL terminal. For the default installation run

```bash
CODEX_HOME="$HOME/.local/share/harness-api/private/codex" "$HOME/.local/bin/codex" -c 'cli_auth_credentials_store="file"' login
```

For a custom installation substitute the configured `credential_ref` and reviewed executable. Complete sign-in with the authorized ChatGPT account. Keep the directory at 0700 and the login file at 0600. Never paste tokens, login links or login files into chat. Retry the original launch or upgrade command.

### Qualify image generation

Stop the first terminal with **Q**. In the same installation, run `.\start.ps1 -QualifyImage` in PowerShell or `./start.sh --qualify-image` in WSL. The launcher checks your saved text and isolation evidence, Codex executable, controller, dedicated login and configured generator. If these checks are stale or the generator was skipped, repeat [guided qualification](isolation.md#guided-live-checks) with images selected.

1. Review the displayed generator and model. Type `test` to authorize one live image request. This uses provider capacity.
2. Check for one completed turn and a positive `image_bytes` count. Type `approve` to save the new image qualification. Declining or failing leaves the active report unchanged.
3. The command exits. Start the app normally. The authenticated model list should include `harness-api-codex-image`. When qualified with `gpt-image-2`, either name works for [image requests](api.md#images-and-the-existing-chatbot).

If the disposable probe fails, inspect the private summary in WSL.

```bash
cat "${HARNESS_HOME:-$HOME/.local/share/harness-api}/private/last-image-failure.json"
```

The summary records hook checks, timing, whether the session directory existed, PNG counts and any available tool status. An unconfirmed invocation means the probe could not establish whether the tool ran. Only a validated image can qualify the route. The next successful image check clears this summary. Ordinary startup leaves it in place.

| Failure | Check |
| --- | --- |
| `image_tool_unavailable`, `image_tool_failed` | Check the selected Codex model and whether its native image tool is available. |
| `image_provider_denied`, `codex_capacity` | Check access for the dedicated login and its image limits. |
| `image_directory_missing`, `image_missing` | Check `image.invocation` and `image.save_reported` if present. Codex did not leave a new PNG in the active session directory. |
| `image_ambiguous` | Review the original attempt. Harness cannot safely select a single new PNG. |
| `invalid_image`, `image_timeout` | Check the available disk space, image limits and whether the file finished writing. |

### Codex tool checks

For [managed tool settings](isolation.md#managed-tool-authorization), edit the private installation's `harness.yaml` and requalify while stopped. Keep the isolated controller read-only and leave its CLI approval prompts disabled.

| Failure | Check |
| --- | --- |
| `codex_tools` | Confirm that the installed controller matches the reviewed release and its MCP server can start. |
| `missing_tools` | The probe did not confirm both the progress update and required workspace command. Check the supported Codex version and generated per-tool approvals. The optional hint distinguishes provider reports of an unavailable catalog, missing tool, denied invocation or call error. Only broker events count as evidence of execution. |
| `tool_session_rejected` | A call failed the active session or turn check. Check controller compatibility with the CLI's session metadata. |
| `tool_not_authorized` | Check exclusions, the run mode and declared client functions. An unregistered call cannot reach a handler. |
| `probe_failed` | The expected marker or image was missing. Inspect the last successful step, model selection and provider availability. |

The launcher never infers approval from a terminal message. After correcting the cause, run `./start.sh --qualify` and review the evidence before saving it.

### Private Codex failure summary

If a required live text probe or the routine startup prompt fails, the owner terminal shows the elapsed time and last confirmed step. The launcher keeps one owner-only report in `private/last-codex-failure.json` under the WSL installation. To inspect it from WSL using the default installation or `HARNESS_HOME`, run

```bash
cat "${HARNESS_HOME:-$HOME/.local/share/harness-api}/private/last-codex-failure.json"
```

The report includes the time, CLI version, controller hash prefix, failure code, any recognized diagnostic hint and up to 32 recent events. Match flags describe how the hook compared with the expected session and turn. A `secondary_start_blocked` entry means the controller turned away another session during the active request. Look at the report's `error` field for the reason the check eventually stopped.

The report excludes prompts, replies, tool arguments, identifiers, credentials and terminal contents. Each new failure replaces the file. A successful required Codex check clears it. Optional qualification results stay in the existing review report.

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

With either launcher, the [localhost dashboard](https://localhost:9443/dashboard) automatically provides the first terminal's dashboard permissions. This includes other users and processes on the same computer. A TCP tunnel can present remote requests as local, even in `personal_vpn` mode. Keep this listener private. Protect terminal screens and recordings because every interactive dashboard displays a single-use pairing code. See the [dashboard guide](dashboard.md) for access checks, remote pairing and optional read-only enrollment for standalone servers.

Existing installation policies must explicitly grant `dashboard:read` and `conversations:read`. Add `dashboard:host` only for operators permitted to observe other Codex terminals under the WSL service account. Review command access separately. A server restart clears paired sessions. Local enrollment persists in the existing database. Review trusted browsers with `harness-admin browser list` after a restore and revoke any obsolete entries.

## Enable native text steering

Stop existing sessions and back up the private installation before upgrading. The SQLite schema advances to version 3 on open. Older service binaries require a pre-upgrade backup. To keep using the current service with terminal text transport, set `harnesses.codex.text_transport` to `codex-cli` and requalify. Images continue to use the terminal.

For [steering](steering.md), select `codex-app-server` or use the guided default. Run `./start.sh --qualify` in WSL 2 or `.\start.ps1 -Qualify` in Windows PowerShell. Review the binary and launcher pins and live capacity usage before authorizing tests. The selected model and effort combinations must each demonstrate a matching native turn, delivery and a changed response. Review the evidence before saving. An old qualification cannot enable this transport. A failed check leaves it unavailable.

Existing custom device policies must explicitly include `runs:steer` alongside execution and conversation scopes. The new personal policy template includes it. The shared application key can steer only its own runs. Use [the live client check](verification.md) to test a deployed route.

## Enable Codex public summaries

1. Stop the owning session and back up the private configuration, reviewed pins and reports. Review [codex_reasoning in the example](../config/harness.example.yaml) and the [privacy boundary](isolation.md#public-codex-activity). The setting applies only to the Codex App Server text route. Keep the current model and effort.
2. Run `./start.sh --qualify` in WSL 2 or `.\start.ps1 -Qualify` in PowerShell. Review the changed controller digest, executable and dedicated login. Full qualification uses live capacity. With summaries enabled it adds one isolated, search-disabled arithmetic turn for each of four levels per model and effort. Two efforts add eight requests. Existing image, interaction, steering and isolation checks remain separate. Retain the image generator selection to qualify images again.
3. Review `results.reasoning[model][effort][level]` before approval. `accepted` requires a successful turn with the exact checked answer. Review observed native output, incremental delivery, section boundaries, commentary, update count, UTF-8 bytes, first summary latency and truncation. A failed optional check leaves that level unqualified. No passing `none` control, a missing report, or `enabled: false` keeps the legacy path. The default is `detailed`, falling back to qualified `auto`, `concise`, then `none`. Explicit requests never fall back. Treat the observations as specific to the reviewed binary, model, effort and account. Repeat after changing accounts.
4. Repeat [native web search qualification](#qualify-native-web-search) for the previously approved modes and efforts after a controller change. Verify discovery and run the [comparison procedure](verification.md#public-summary-comparison) before wider use. Startup still uses its single readiness request.
5. To disable overrides, set `codex_reasoning.allow_summary_override: false`. Device policies require `settings:override_summary` for explicit overrides. The private application key receives it only with `application_summary_override: true`. Guided qualification proposes this for an installation without the block. Existing explicit policies are respected. Anyone authorized for the model can use its configured default. Disable commentary independently with `public_commentary: false`.

**Rollback**. Drain or cancel outstanding turns, stop the service, set `codex_reasoning.enabled: false` in the private configuration and restart. This restores the legacy text behavior and rejects explicit summary overrides. Existing retained records survive. To restore an older deployment, restore the matching package, controller, executable, configuration and qualification reports together. Never transfer proof between different pins. Check discovery, a text request, existing images and authorized search after rollback.

## Application key

The private launcher manages one application key per installation in `<project_root>/.env`. Check `project_root` in the installation's `harness.yaml` if you move the checkout. On first setup a missing or empty `HARNESS_API_KEY` causes the launcher to generate and register a random key. An existing registration is reused on restart. The database stores a verifier. Each reveal checks the file against the active registration.

**Protect the file.** Use a regular, private UTF-8 file up to 64 KiB with one literal `HARNESS_API_KEY` assignment. On Linux use mode 0600. On a Windows-mounted checkout, restrict Windows file and directory permissions to trusted accounts. Git ignores `.env` and its temporary files. Only the blank [template](../.env.example) belongs in version control. The launcher reads this one setting without exporting it to the shell. Supply it explicitly to [trusted clients](api.md#application-api-key).

**Keep the same key across deployments.** Preserve the file and the installation's private data during upgrades. A fresh checkout or built package has no secret. To reuse the key on a new installation, transfer `.env` privately to its configured project root before setup and confirm the import once. A new database starts with its own history and revocations. Share a key only with installations that should accept the same clients.

For a standalone server, register the key explicitly in a private terminal with the installed runtime and configuration selected. Use the same setup command to confirm an intentional replacement with a fresh key from a different file.

```bash
harness-admin owner list
harness-admin key setup-env --owner '<owner_id>'
```

Run `harness-admin key rotate-env` to generate a replacement, update `.env` and revoke the old key on this installation. Update clients and revoke the old key on every other installation that accepted it. For immediate revocation use `harness-admin key list` and `harness-admin key revoke --key-id '<public_id>'` for the `env-application` entry.

If the file is lost or changed, the registered key remains valid until revoked. Restore the matching file or rotate after moving a mismatched file somewhere private. A revoked key cannot be imported again on that installation. After restoring an encrypted database backup, issue fresh device credentials and rotate the application key if one was registered.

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

## Session capacity

To upgrade an existing installation, wait for active work and interactions to settle, stop the owning terminal, then merge these settings into the existing sections of `~/.local/share/harness-api/harness.yaml`. Keep all other settings. Start normally and check the [dashboard](dashboard.md#read-the-display).

```yaml
session_idle_timeout_seconds: 1800
limits:
  sessions: 20
  reserved_visual_sessions: 2
  concurrent: 2
isolation:
  memory_mib: 4096
```

These are the defaults. At most 18 ordinary workers can be resident. All Codex image generations and [explicitly marked text requests](api.md#single-use-visual-workflows) can occupy the two reserved visual slots and borrow free ordinary slots. Image generation closes its worker after saving the result, including in an existing image conversation. Manually starting a session without a run uses ordinary capacity. Every call still observes the shared execution limit, key permissions, rate and image budgets. There is no priority queue or guarantee of immediate execution. Any key authorized for the requested model can claim a visual slot. The API cannot verify the purpose of a text prompt.

Use an integer reservation from zero through `sessions - 1`. Zero disables the reservation and keeps automatic cleanup available. If omitted, the reservation defaults to two for a total of 20 and zero for other totals, preserving custom installations such as four sessions. To restore the previous capacity, set `sessions: 4` and `reserved_visual_sessions: 0` together and restart.

**Allocation.** Reuse a compatible worker for the same conversation. For a new worker, use free capacity first. Stopped conversations occupy no slots. When capacity for the request is full, checkpoint and stop the oldest eligible idle ordinary worker, ordered by when it became idle. Reclamation requires the same owner, the same application or personal access boundary and a route authorized for the requester. It skips locked, unhealthy or recovery-blocked workers and unfinished runs, including paused work, questions, permissions and pending tool calls. The saved conversation can resume on a new worker. A failed close keeps its slot charged until a controlled stop succeeds.

**Memory.** Each worker can consume up to 4,096 MiB. The gateway does not reserve the combined 80 GiB up front. Actual use depends on model tools and workspaces. Check the host's available memory and the dashboard's measured worker usage before filling all slots. Reduce the session count if necessary. Lowering execution concurrency alone leaves idle workers resident.

## Qualify native web search

Installations without a search policy and the unapproved template keep search disabled. No new search test runs at startup. Updating the pinned controller requires ordinary guided isolation and Codex qualification followed by separate search qualification. Back up the stopped installation before upgrading. SQLite schema 6 adds expiring result records to the query and URL details in schema 5. The upgrade preserves existing event IDs and history. Older binaries require a compatible pre-upgrade backup.

1. Review the [disclosure and isolation rules](isolation.md) before enabling research. Search can disclose query text, including material derived from documents, and consume provider quota. Stable WSL 2 Codex App Server releases from 0.179.0 onward can attempt qualification. Each release needs its own successful checks. The interactive terminal, images and legacy driver remain disabled.
2. Complete ordinary launcher qualification and stop the first dashboard with Q. Confirm that the app is stopped.
3. In the installation's private `harness.yaml`, replace the entire `web_search` mapping with the desired configuration. Omitting the section on upgrade preserves the disabled policy. Version 1 defaults to native live automatic search when authorized. WSL search also requires the reviewed `codex-code-mode-host` shipped alongside the qualified native Codex executable. Verify its origin and permissions, then run `sha256sum /path/to/reviewed/bin/codex-code-mode-host`. Replace the placeholder below with the 64 lowercase hexadecimal digits. A missing pin or changed helper prevents search qualification.

```yaml
web_search:
  version: 1
  execution: native
  mode: live
  usage: auto
  code_mode_host_sha256: "<reviewed SHA-256>"
  allowed_modes: [disabled, live]
  allowed_run_modes: [normal, plan, goal]
  retain_queries: true
  application_query_details: true
  application_source_details: true
  detail_retention_days: 30
```

This example opts into 30-day search details. Grant `search:queries:read` to the personal device policy for observed terms and `search:sources:read` for returned sources and inline events. Leave global event and conversation retention unchanged. The shared application can access its own runs only. Both application grants default to false. Set either to false independently to withdraw that access. Source access for the application requires finite `detail_retention_days`. Omit all four detail settings to leave collection off. Apply changes with a controlled restart.

For a cached-only installation use the following mapping.

```yaml
web_search:
  version: 1
  mode: cached
  code_mode_host_sha256: "<reviewed SHA-256>"
  allowed_modes: [disabled, cached]
  allowed_run_modes: [normal, plan]
```

4. Add `search:live` and/or `search:cached` to the existing scopes of selected enrolled key policies. Preserve all existing scopes and route restrictions. Optionally narrow individual owners with `owner_modes: {owner_id: [disabled]}` inside the search mapping, using the actual owner ID. The application key inherits only the authorized default mode and supports the [existing chatbot](api.md#chatbot-compatibility) without rotation. An enrolled chatbot key defaults to disabled for plain requests. An enrolled key needs `search:sources:read` to inspect or export expanded source relationships.
5. Independently establish the current stable Python release and date from the public release page. Keep the expected values out of the research prompt. The opt-in command checks one model, effort and source mode at a time. A single run mode authorizes **two provider-backed turns** in isolated disposable workspaces, including a disabled control. Use `--run-mode all` for four turns. The three modes share one disabled control under the same binary, configuration and relay. Each live worker must separately pass its checks. The batch stops on failure and saves no partial qualifications. Limit the initial experiment to 12 turns and 30 minutes in total. Stop on a failure. Provider-internal retrieval counts and charges are outside this turn limit.

```bash
# Replace the variables with independently checked values before authorizing live use.
./scripts/qualify-search.sh --live --mode live --run-mode normal \
  --expected-version "$PYTHON_RELEASE" --expected-date "$RELEASE_DATE"

# Separate cached qualification, only where authorized
./scripts/qualify-search.sh --live --mode cached --run-mode normal \
  --expected-version 3.13.0 --expected-date 2024-10-07
```

Use `--model` and `--effort` for overrides, including the chatbot's configured effort. Repeat with `--run-mode plan` or `--run-mode goal` as needed. Goal qualification checks scope assessment and independent workspace verification. Each test checks a constrained worker receipt, structured action lifecycle and an independently supplied release date and primary link. It cannot prove that every later answer used the provider's index. It saves sanitized evidence next to the active private base qualification file in `web-search-v1.json`. Repeating a test invalidates the prior entry before attempting the new test. Keep this file private. Changed binary, controller, environment or relay identities invalidate the corresponding capability.

The probe asks for a separate page action and measures result arrays, usable entries and public control matches. It qualifies structured results and search retrieval only for matched search actions with usable Python.org entries. Titles and excerpts each require observations. Missing optional fields leave otherwise qualified search available. The pinned adapter cannot verify individual page reads or extraction. Inspect `evidence` per run mode in the report and in `harness-admin doctor`. Reports contain counts and flags only for these observations.

If the live check reports zero native starts, leave search disabled. Check the pinned controller, companion executable and model. The provider rejects exposing the reserved `web` namespace directly. See [Codex isolation](isolation.md) for the code mode path. After a controller change, run full guided qualification with `./start.sh --qualify` in WSL and review the new hash and test results before trusting it. Account for the separate provider budget including any image checks. The resume test reopens the disposable text probe's thread on a fresh worker and checks recall for each effort. Never copy a previous report to a changed launcher. Missing release facts or a missing primary link also fail qualification even when native actions were observed.

6. Inspect `harness-admin doctor` using the installed runtime. Restart normally and check [capabilities and one-request examples](api.md#web-research). The separate public API check below spends two more turns and retains its test conversation. It uses an enrolled client with run, conversation and session access. Account for these turns in the budget.

```bash
python scripts/verify-live.py --live --profile wsl2 --model harness-api-codex \
  --search live --expected-version "$PYTHON_RELEASE" --expected-date "$RELEASE_DATE"
```

For an application-key installation with query access, use the same command with `--application-key` and the existing application credential in the configured HTTPS client environment. This **replaces** the two-turn device check with four turns in a single conversation. It checks explicit live search, streaming `server:websearch`, the five-tool research request, and explicit disablement. It checks query replay without printing search terms. The application cannot stop sessions. Its final disabled worker uses ordinary idle expiry. Three separate run-mode qualifications, one normal startup and the four-turn application check spend eleven turns. Batch qualification brings the total to nine. Include failed attempts in the limit and reserve one turn for restoring service.

To check [inline evidence](api.md#evidence-and-reconnect), use `--application-key --evidence` with both application grants enabled. This version spends **five turns total**. It adds a three-announcement quantum computing comparison and checks the Chat stream against native replay and paginated sources. It requires actual results across the checks if the model advertises them. The script retains the conversation and prints counts without printing source contents.

The test checks observed search activity, a dated source and same-conversation disablement on a fresh worker. Missing required evidence fails the check. No secondary provider is selected. If a mode fails, use disabled search until the issue is corrected or independently qualify and explicitly select another mode.

### Privacy, retention and emergency disablement

Answer text, replayed text events and exported conversation history preserve functional links, including query strings and fragments. By default, research metadata keeps only the base URL. An explicit `detail_retention_days` also saves safe URL targets on expiring event records. The search-enabled answer filter recognizes common tokens, passwords and signed URLs, including encoded parameter names. Detection is best-effort. Keep private links and credentials out of prompts. Structured JSON and search-disabled answers retain their existing behavior. Earlier truncated links cannot be reconstructed from the stored base URL.

Query collection defaults to off. Enabling `retain_queries` requires a finite `web_search.detail_retention_days` or global `event_retention_days`. The shorter applicable limit wins. Only enrolled keys with `search:queries:read` and the explicitly opted-in application on its own runs receive observed terms. Expired fields disappear immediately on read. Startup and periodic cleanup delete the separate detail records. Shortening retention applies on restart and extending it cannot revive expired details. Disabling collection clears retained terms at startup. Event IDs, answer text and conversation retention are independent.

With `detail_retention_days` enabled, the gateway stores native result URLs, titles, positions, short excerpts, references and requested page targets in `search_result_details` until the earlier detail or event limit. Expiry preserves event ordering and confirmation counts. Removing the detail limit disables result storage and clears these records on restart. Event or conversation deletion also removes the corresponding details.

The gateway excludes detail records from portable exports, public event rows and dashboard metadata. Answers, native session files and encrypted backups may independently contain research terms and source material. Apply an appropriate backup rotation policy. The gateway omits raw provider results and full pages. It limits normalized evidence to a 1 MiB accounting budget per run and up to 100 structured results per action. Exports with source access use portable format 4. Imported research is historical and grants no search authority.

To revoke access immediately, stop the owning terminal, wait for worker shutdown, replace the mapping below and restart. Editing YAML alone has no effect on a running supervisor. Device revocation is rechecked during execution. Provider actions already sent cannot be withdrawn.

```yaml
web_search:
  version: 1
  mode: disabled
  allowed_modes: [disabled]
```

Confirm that explicit live requests return 403 and that ordinary inference reports disabled mode. Never add provider hosts or relax project network isolation to resolve qualification failures. Worker changes can increase first-output latency. Check the session events, search status, source availability, bytes and latency separately. The offline overhead comparison runs with `python -m pytest -s tests/test_search_performance.py`.

## Long text streams

Set `limits.text_idle` in the installation YAML to the desired seconds of inactivity (1–7,200, default 300). Existing configurations pick up the default on restart. Active normal text streams have no total execution deadline. The normal execution budget still applies outside streaming, and queue waits remain bounded. The CONNECT relay renews its two-hour transport idle timeout on traffic in either direction. Transport activity alone cannot extend model execution. See [text inactivity and reconnection](api.md#text-inactivity-and-reconnection).

Allow queued, running and waiting work to finish before stopping the owner dashboard. Restart using the normal launcher so the controller, relay and Python package are updated together. The launcher's live startup check remains bounded.
