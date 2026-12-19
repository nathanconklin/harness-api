# Starting Harness API

When the user asks to start, launch, open or run the app in this repository, run the root PowerShell launcher. This includes “Please start my app” and “Can you start my app?”. The normal user command is `.\start.ps1`.

From a Codex session, use the launcher's `-NewWindow` option so the user sees and controls the terminal dashboard. Run from this directory. On Windows PowerShell use `.\start.ps1 -NewWindow`. From WSL invoke the very same script with Windows PowerShell.

```bash
powershell.exe -NoProfile -File "$(wslpath -w "$PWD/start.ps1")" -NewWindow
```

- Allow the launcher to manage setup, the live Codex test, HTTPS, the browser dashboard and the terminal. Leave the dashboard window open. Do not start another server, open a browser, issue pairing codes, or substitute a simulated backend unless separately requested.
- If setup is waiting, direct the user to the visible window. Keep keys, tokens and login files out of chat. Wait for the launcher to confirm the first dashboard render before reporting success.
- If Windows interop, private setup, qualification or the live check fails, report the blocker and point to [startup troubleshooting](docs/operations.md#start-the-app). Never bypass qualification, TLS or isolation to claim success.
- Tell the user that Q or closing the terminal dashboard stops the entire session. Closing a browser tab leaves it running.
