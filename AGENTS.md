# Starting Harness API

When the user asks to start, launch, open or run the app in this repository, choose the command for the current shell. This includes “Please start my app” and “Can you start my app?”. Run from the repository root.

- **WSL 2** — Run `./start.sh` directly in an interactive terminal with a PTY. Leave the session open. This path works without calling Windows PowerShell or `wsl.exe`.
- **Windows PowerShell** — Run `.\start.ps1 -NewWindow` so the user controls the dashboard in a visible terminal. The normal user command in an existing PowerShell window is `.\start.ps1`.

Both commands use the same WSL installation when the distribution, Linux user and runtime root match. The first terminal owns startup and shutdown. A second launch attaches an authenticated dashboard without a second provider test.

- Allow the launcher to manage setup, the live Codex test, HTTPS, the browser dashboard and the terminal. Do not start a separate server, open a browser, issue pairing codes or substitute a simulated backend unless separately requested.
- If setup is waiting, direct the user to their terminal. If they cannot interact with the PTY, stop that pending setup and give them the command for their own terminal. Keep keys, tokens and login files out of chat.
- Wait for the first dashboard render or the PowerShell readiness message before reporting success. If setup, systemd, qualification or the live check fails, report the blocker and point to [startup troubleshooting](docs/operations.md#start-the-app). Never bypass qualification, TLS or isolation.
- Tell the user which terminal controls shutdown. Q or closing the first terminal stops the entire session. Q in an **Attached** terminal closes only that view. Closing a browser tab leaves the session running.
