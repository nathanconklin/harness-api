"""Keyboard-friendly monitor backed by the same paged snapshot as the web client."""

import asyncio
import uuid
from datetime import datetime

import httpx
from rich.text import Text
from textual.app import App, ComposeResult
from textual.containers import VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Static

COLORS = {
    "working": "#60e6ae",
    "idle": "#7dacff",
    "paused": "#c8a0ff",
    "external": "#6cdaef",
    "waiting": "#ffc570",
    "stopped": "#98a5b5",
    "failed": "#ff807e",
    "none": "#354450",
    "starting": "#6cdaef",
    "stopping": "#ffab74",
    "queued": "#ffc570",
    "running": "#edf3f9",
}
KEYS = {"s": "start", "p": "pause", "r": "resume", "x": "stop", "t": "restart", "c": "cancel"}


def stamp(s):
    return datetime.fromisoformat(s).astimezone().strftime("%H:%M:%S") if s else "—"


def elapsed(n):
    return f"{n // 3600:02}:{n // 60 % 60:02}:{n % 60:02}" if n is not None else "—"


def render(data, index, dashboard_url=None, *, attached=False):
    text = Text(no_wrap=True, overflow="ellipsis")
    pages = max(1, (data["total"] + data["limit"] - 1) // data["limit"])
    text.append("  HARNESS API   ", style="bold #73e1c9")
    mode = "Simulation" if data["simulation"] else "Live"
    text.append(
        f"{data['profile'].upper()}  /  {mode}     Updated {stamp(data['as_of'])}      Page {data['page']}/{pages}\n\n"
    )
    for status in ("running", "working", "idle", "paused", "waiting", "external"):
        label = "Standalone" if status == "external" else status.title()
        text.append(f"  ● {label} {data['counts'][status]}   ", style="bold " + COLORS[status])
    text.append(
        "\n\n  HARNESS                    STATUS      STARTED    ELAPSED    IDLE LEFT     LAST 30 MIN                 NOW\n",
        style="#9baaba",
    )
    for i, row in enumerate(data["data"]):
        status = row["status"]
        model = "Standalone" if row["external"] else row["model"].removeprefix("harness-api-")
        text.append(
            f"{'▸' if i == index else ' '} {model[:15]:16} {row['id'][-8:]}  ",
            style="bold reverse" if i == index else "",
        )
        text.append(f"{status.title():12}", style=COLORS[status])
        text.append(
            f"{stamp(row['started_at']):11}{elapsed(row['elapsed_seconds']):11}{elapsed(row['idle_remaining_seconds']):14}"
        )
        for state in row["timeline"]:
            text.append(
                {"none": "·", "idle": "▄", "paused": "=", "stopped": "·", "waiting": "?"}.get(state, "█"),
                style=COLORS[state],
            )
        text.append("\n")
    if not data["data"]:
        text.append("  No recent harnesses. Start a conversation to see activity here.\n")
    else:
        row = data["data"][index]
        text.append(f"\n  {row['id']}    ", style="#73e1c9")
        text.append(
            "Read-only · activity unknown"
            if row["external"]
            else f"Run {row['run_status'] or '—'}   Mode {row.get('mode') or '—'}   Queued {row['queued']}"
        )
        text.append(
            f"\n  Start {row['started_at'] or '—'}   Stop {row['stopped_at'] or '—'}   {row.get('last_shutdown_reason') or ''}\n"
        )
        text.append(f"  Recovery {row.get('recovery_outcome') or '—'}    ")
        for key, action in KEYS.items():
            text.append(f" [{key}]{action}", style="#73e1c9" if action in row["actions"] else "#667582")
    text.append("\n\n  RECENT ACTIVITY\n", style="bold #9baaba")
    for e in data["recent"][:3]:
        text.append(f"  {stamp(e['at'])}    {e['id'][-8:]}    {e['event']}   {e['reason'] or ''}\n")
    text.append("\n  ↑↓ Select     ←→ Page     ", style="#9baaba")
    if attached:
        text.append("Attached   q Detach    " + (dashboard_url or ""), style="#73e1c9")
    elif dashboard_url:
        text.append("q Quit", style="#9baaba")
        text.append(" and stop API    " + dashboard_url, style="#73e1c9")
    else:
        text.append("q Quit", style="#9baaba")
    if data["host_monitoring"] is False:
        text.append("   Host monitoring unavailable", style="yellow")
    return text


class Review(ModalScreen[bool]):
    BINDINGS = [("y", "yes", "Confirm"), ("n,escape", "no", "Back")]

    def __init__(self, prompt):
        super().__init__()
        self.prompt = prompt

    def compose(self):
        with VerticalScroll():
            yield Static(Text(self.prompt + "\n\n[Y] Confirm   [N] Back"))

    def action_yes(self):
        self.dismiss(True)

    def action_no(self):
        self.dismiss(False)


class Dashboard(App):
    CSS = """
    Screen { background: #0b0f14; color: #edf3f9; padding: 1 0; }
    #board { height: 1fr; }
    #notice { height: 2; color: #ffc570; }
    Review { align: center middle; }
    Review VerticalScroll { width: 80%; height: 75%; background: #12181f; border: round #73e1c9; padding: 1 2; }
    """
    BINDINGS = [
        ("q,ctrl+c", "quit", "Quit"),
        ("up", "move(-1)", "Up"),
        ("down", "move(1)", "Down"),
        ("left", "page(-1)", "Previous"),
        ("right", "page(1)", "Next"),
    ] + [(key, f"control('{action}')", action) for key, action in KEYS.items()]

    def __init__(self, api, *, dashboard_url=None, ready=None, attached=False):
        super().__init__()
        self.api = api
        self.dashboard_url = dashboard_url
        self.attached = attached
        self.ready = ready
        self.data = None
        self.page = 1
        self.index = 0
        self.busy = False
        self.stale = True

    def compose(self) -> ComposeResult:
        self.board = Static("  Connecting…", id="board")
        self.notice = Static("", id="notice", markup=False)
        yield self.board
        yield self.notice

    def on_mount(self):
        self.set_interval(2, self.poll)
        self.run_worker(self.poll())

    async def request(self, method, url, **options):
        if isinstance(self.api, httpx.AsyncClient):
            return await self.api.request(method, url, **options)
        return await asyncio.to_thread(self.api.request, method, url, **options)

    async def poll(self):
        if self.busy:
            return
        self.busy = True
        try:
            response = await self.request(
                "GET", "harness/dashboard", params={"page": self.page, "limit": 8}, timeout=6
            )
            response.raise_for_status()
            new = response.json()
            if self.data and self.data["page"] == self.page and self.data["data"]:
                old = self.data["data"][self.index]["id"]
                self.index = next((i for i, r in enumerate(new["data"]) if r["id"] == old), 0)
            if not new["data"] and self.page > 1:
                self.page = 1
                self.stale = True
                return
            self.data = new
            if self.stale:
                self.notice.update("")
            self.stale = False
            self.paint()
            if self.ready:
                self.call_after_refresh(self.ready)
                self.ready = None
        except httpx.HTTPError:
            self.stale = True
            self.notice.update(
                "  Disconnected · stale data. Controls disabled. Check credentials and connectivity."
            )
        finally:
            self.busy = False

    def paint(self):
        self.board.update(render(self.data, self.index, self.dashboard_url, attached=self.attached))

    def action_move(self, step):
        if self.data and self.data["data"]:
            self.index = (self.index + step) % len(self.data["data"])
            self.paint()

    async def action_page(self, step):
        if self.busy or not self.data:
            return
        if 0 < self.page + step and (self.page + step - 1) * 8 < self.data["total"]:
            self.page += step
            self.index = 0
            await self.poll()

    def action_control(self, action):
        if self.busy or self.stale or not self.data or not self.data["data"]:
            return
        row = self.data["data"][self.index]
        if action not in row["actions"]:
            self.notice.update("  Unavailable for this state or your permissions.")
            return
        self.busy = True
        self.run_worker(self.confirm_control(row, action))

    async def confirm_control(self, row, action):
        try:
            session = action in ("start", "stop", "restart")
            url = "harness/" + ("sessions/" + row["id"] if session else "runs/" + row["run_id"])
            msg = action.title() + " " + row["id"] + "?"
            data = {}
            if action == "resume":
                check = (await self.request("GET", url + "/recovery", timeout=10)).raise_for_status().json()
                if check["uncertain"] or check["changes"]:
                    msg += "\nConfirm only after reconciling all external effects and changed files."
                    for x in check["changes"]:
                        msg += f"\n{x['path']}\n{x['before']} → {x['after']}"
                    data = dict(side_effects_reconciled=True, workspace_digest=check["workspace_digest"])
            if await self.push_screen_wait(Review(msg)):
                response = await self.request(
                    "POST",
                    url + "/" + action,
                    json=data,
                    headers={"Idempotency-Key": str(uuid.uuid4())},
                )
                self.notice.update(
                    "  Action accepted."
                    if response.is_success
                    else "  " + response.json()["error"]["message"]
                )
        except (httpx.HTTPError, ValueError):
            self.notice.update("  Control request failed. Refresh and check the current state.")
        finally:
            self.busy = False
            await self.poll()
