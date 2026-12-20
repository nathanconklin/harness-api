# Harness dashboard

From the repository root, start both dashboards and the live API with **`.\start.ps1`** in Windows PowerShell or **`./start.sh`** in WSL 2. [First-run instructions](operations.md#start-the-app) cover setup. The first terminal shows **q Quit and stop API**. Press **Q**, Ctrl+C or close that terminal to stop the app. Run either launcher again with the same WSL installation to open an **Attached** view. Its **q Detach** command closes only that view. Visit [the web dashboard](https://localhost:9443/dashboard) separately. Closing a browser tab or a separately attached `harness-client dashboard` leaves the app running.

The browser and terminal clients read the same owner-scoped snapshot every two seconds. Opening, paging or refreshing either view leaves the 1,800-second idle timer unchanged. Use the private listener for the dashboard, local enrollment and all remote pairing. The [optional public listener](operations.md#optional-public-api) rejects dashboard and pairing requests. Quitting the first terminal closes both listeners.

## Trust a local browser

The Windows browser and remote clients use the same Harness API process, HTTPS listener and dashboard. Local enrollment is optional. The normal startup command accepts previously trusted browsers and keeps new enrollment closed.

### Prepare the installation

- Complete the [launcher setup](operations.md#start-the-app) and verify HTTPS trust in the Windows browser. Keep `localhost` in `server.trusted_hosts`. Use `loopback` or `personal_vpn` access.
- Stop the launcher with Q before opening the one-time enrollment session. Both must use the same WSL distribution and persistent installation. Enrollment requires exclusive access to the listener.
- For a separate offline fixture, use `.\scripts\dev.ps1 -Simulate -WslRuntimeRoot /home/YOUR_USER/.local/share/harness-api-evaluation` for subsequent starts. Add `-EnrollLocalBrowser` to that fixture command only for enrollment.

### One-time enrollment

In WSL run `bash scripts/dev.sh --enroll-local-browser`. In Windows PowerShell run the following command.

```powershell
.\scripts\dev.ps1 -EnrollLocalBrowser
```

1. If prompted, select the account and device key whose visibility the local browser should inherit. Only active private keys with `dashboard:read` and `conversations:read` are eligible. The terminal lists public IDs. Keep the API key out of the browser.
2. Within five minutes, open [https://localhost:9443/dashboard](https://localhost:9443/dashboard) in the browser profile you use on this PC. Use your configured port if different. Sign out of a paired session first if one is active.
3. Click **Trust this browser**. Confirm the two words and six characters match the phrase shown in the enrollment terminal. Type `yes` in that window within two minutes only if they match. Press Enter to decline. A single approval attempt closes enrollment. Restart with the flag to try again or enroll another browser.
4. Bookmark the page and stop enrollment with Ctrl+C. Use `.\start.ps1` or `./start.sh` for subsequent live starts.

The advanced server-only enrollment command inside WSL is `harness-admin serve --enroll-local-browser`. **Disconnect** clears this tab. Reopening the bookmark signs the browser in again. Clearing the site's IndexedDB, changing browser profiles or changing origins requires fresh enrollment.

### Access checks and revocation

**Local · Read-only** shows status, history and authorized standalone observations. The server denies run and session controls, recovery files, conversation bodies, inference and pairing-code generation through local authentication. The selected device's current owner, route policy and optional `dashboard:host` scope are checked on each read.

The browser keeps a non-exportable signing key in IndexedDB. The service stores the public key and device association in its existing SQLite database. Each read must prove possession by signing a new single-use challenge for that origin and endpoint. Challenges expire after 60 seconds. The service also checks the socket peer, HTTPS localhost authority, request origin and forwarding headers. Local reads send no session cookie. A connection through a tunnel can look local to the server, so keep the enrolled browser profile and the machine protected. These checks cannot establish the physical location of the operator.

Manage trust from the installed WSL environment using the same configuration as the running service.

```bash
harness-admin browser list
harness-admin browser revoke --browser-id '<id from browser list>'
```

Revocation takes effect on the next read. Revoking, rotating or expiring the associated device key also removes access. When verification fails the normal pairing flow remains available.

If Windows cannot enroll, run `.\scripts\wsl-acceptance.ps1 -Dashboard` in another PowerShell window while the service runs. It checks the HTTPS page and locality endpoint from Windows and opens the dashboard. Use `-DashboardPort` for a custom port. If WSL presents a non-loopback peer or a proxy adds forwarding headers, use the paired flow. Keep the local hostname and loopback checks intact.

## Pair a remote device or open the terminal

- Run `harness-client dashboard` with the usual HTTPS client configuration. The terminal layout targets 120 columns by 32 lines.
- Run `harness-client dashboard pair` in a private terminal to connect a browser. Open the printed URL on the same device or another authorized device that can reach that host. A loopback URL refers to the device running the browser. For another device, use the service's trusted VPN DNS name and certificate.
- Enter the 12-character code within five minutes. A newer code for the same key replaces the old one. The browser receives a secure, HTTP-only, same-site cookie valid for eight hours. Sign out to revoke that session. Revoking the issuing key or restarting the service also ends access. Pairing and browser access are disabled in Internet mode.
- The browser layout targets 1366 × 768. It adapts the page size to the viewport. Use the arrows to page through larger lists. Select a row to open details and actions. A disconnected view marks its last snapshot stale and disables controls.

## Read the display

**Running** counts managed sessions resident in the supervisor, including startup and shutdown. **Working** indicates an executing run. **Idle** indicates a ready terminal without pending work. **Waiting** covers questions, permissions and client tool calls. **Paused** includes interrupted runs awaiting review. Waiting and paused work can persist after terminal shutdown, so the counts can overlap. Totals cover all pages.

Each row represents the latest session for a conversation. The activity band samples the last 30 minutes from left to right. Recent activity records exact transitions even for work shorter than a sampling interval. Inspect a row for start and stop times, elapsed session time and the last shutdown reason. Active sessions and pending work remain visible. Inactive rows and lifecycle history cover the last 24 hours. The underlying conversation and event retention settings remain independent.

**Standalone** lists other Codex processes with a controlling terminal under the same WSL Linux user. Only operators with `dashboard:host` see this host-wide view. Observation uses process metadata and executable links. It excludes gateway descendants, ignores terminal content and command arguments, and never attaches to a process. Activity is unknown. Stop times reflect the first scan that observed the process missing. A short session may be missed between scans. An unavailable scanner is labeled separately.

## Control a session

| Terminal key | Action |
| --- | --- |
| Up / down, left / right | Select a row, change page |
| S, X, T | Start, stop, restart the selected terminal |
| P, R, C | Pause, resume, cancel the selected run |
| Y, N or Escape | Confirm, go back |
| Q | Close the terminal dashboard |

Controls depend on the current state and key scopes. Stop releases an eligible worker while keeping its conversation. Pause interrupts work. Check any external effects and review the workspace changes before confirming resume. Cancellation cannot undo a completed effect. An uncertain image invocation requires separate investigation. Use the normal interaction client to answer questions or decide permissions.

## Access and history

All access modes require `dashboard:read`, `conversations:read` and the corresponding allowed routes. A display-only key needs only those scopes. Controls also enforce the existing session, run, execution and file scopes. Paired browser sessions can read the dashboard and authorized recovery summaries and submit the six listed controls. They cannot invoke inference or retrieve file bodies. Browser writes check the exact HTTPS origin and a session-bound CSRF token after login.

Use authenticated `GET /v1/harness/dashboard?page=1&limit=8` for counts, rows, action availability and recent transitions. Use `GET /v1/harness/dashboard/history?page=1&limit=100` for the latest lifecycle events. Pages start at 1. The maximum page size is 100.
