import asyncio
import os
import re
from pathlib import Path

import pytest

from harness_api.config import CODEX, Policy
from harness_api.services.monitor import process_table

BASE = "/v1/harness/dashboard"
ORIGIN = {"Origin": "https://localhost"}


def test_dashboard_web_auth_and_controls(env):
    api, svc, h, t = env
    cid = api.post("/v1/conversations", json={}).json()["id"]
    pair = api.post(BASE + "/pair")
    assert pair.status_code == 200
    code = pair.json()["code"]
    api.client.headers.pop("authorization")
    assert api.get(BASE).status_code == 401
    for path in ("/dashboard", "/dashboard/dashboard.css", "/dashboard/dashboard.js"):
        result = api.get(path)
        assert result.status_code == 200
        assert "frame-ancestors 'none'" in result.headers["content-security-policy"]
        assert h[0]["Authorization"] not in result.text
    login = "/dashboard/login"
    assert api.post(login, json={"code": code}).status_code == 403
    assert api.post(login, json={"code": code}, headers={"origin": "https://other"}).status_code == 403
    ok = api.post(login, json={"code": code}, headers=ORIGIN)
    assert ok.status_code == 200, ok.text
    assert all(x in ok.headers["set-cookie"] for x in ("Secure", "HttpOnly", "SameSite=strict"))
    assert api.post(login, json={"code": code}, headers=ORIGIN).status_code == 401
    assert api.get(BASE).status_code == 200
    assert api.get("/v1/harness/conversations").status_code == 403
    assert api.post("/v1/responses", headers=ORIGIN, json={"input": "hello"}).status_code == 403
    csrf = {**ORIGIN, "X-CSRF-Token": api.get("/dashboard/session").json()["csrf"]}
    url = "/v1/harness/sessions/" + cid + "/start"
    assert api.post(url, json={}, headers=ORIGIN).status_code == 403
    assert api.post(url, json={}, headers=csrf).status_code == 200
    assert api.get(BASE).json()["counts"]["running"] == 1
    assert api.post("/dashboard/logout", json={}, headers=csrf).status_code == 200
    assert api.get(BASE).status_code == 401


def test_pairing_expiry_rate_limit_and_revocation(env):
    api, svc, auth, t = env
    api.client.headers.pop("authorization")

    def issue():
        return api.post(BASE + "/pair", headers=auth[0]).json()["code"]

    def redeem(code):
        return api.post("/dashboard/login", json={"code": code}, headers=ORIGIN).status_code

    code = issue()
    t.value += 300
    assert redeem(code) == 401
    for _ in range(4):
        assert redeem("bad") == 401
    good = issue()
    assert redeem(good) == 429
    t.value += 61
    assert redeem(good) == 200
    assert api.get(BASE).status_code == 200
    t.value += 8 * 3600
    assert api.get(BASE).status_code == 401
    assert redeem(issue()) == 200
    kid = auth[0]["Authorization"].split("_")[1].split(".")[0]
    svc.db.sql("UPDATE keys SET revoked=? WHERE id=?", t.now(), kid)
    assert api.get(BASE).status_code == 401


def test_terminals_share_one_active_code_per_key(env):
    api, svc, auth, t = env
    current = BASE + "/pair/current"
    api.client.headers.pop("authorization")
    assert api.post(current).status_code == 401

    def read(key=0):
        return api.post(current, headers=auth[key]).raise_for_status().json()

    def login(code):
        return api.post("/dashboard/login", headers=ORIGIN, json={"code": code})

    first = read()
    assert re.fullmatch("[0-9A-F]{12}", first["code"]) and first["expires_in"] == 300
    t.value += 61
    assert read() == dict(code=first["code"], expires_in=239)
    assert svc.db.sql("SELECT COUNT(*) FROM audit WHERE action='dashboard.pair'").fetchone()[0] == 1
    second = read(1)
    assert second["code"] != first["code"]
    assert first["code"] not in api.get(BASE, headers=auth[0]).text
    assert login(first["code"]).is_success
    assert login(first["code"]).status_code == 401
    csrf = api.get("/dashboard/session").json()["csrf"]
    assert api.post(current, headers={**ORIGIN, "X-CSRF-Token": csrf}).status_code == 403
    fresh = read()
    assert fresh["code"] != first["code"] and fresh["expires_in"] == 300
    assert read(1) == second
    manual = api.post(BASE + "/pair", headers=auth[0]).json()
    assert manual == read() and manual["code"] != fresh["code"]
    assert login(fresh["code"]).status_code == 401
    t.value += 300
    assert read()["code"] != manual["code"]
    assert login(manual["code"]).status_code == 401
    assert login(second["code"]).status_code == 401


def test_monitor_owner_paging_timers_and_permissions(env):
    api, svc, h, t = env
    for name in ["sensitive prompt", "another"]:
        assert api.post("/v1/responses", json={"input": name}).is_success
    t.value += 60
    first = api.get(BASE + "?limit=1").json()
    second = api.get(BASE + "?limit=1&page=2").json()
    assert first["counts"]["running"] == first["counts"]["idle"] == first["total"] == 2
    assert first["data"][0]["id"] != second["data"][0]["id"]
    assert first["data"][0]["idle_remaining_seconds"] == 1740
    assert "sensitive prompt" not in str(first)
    assert api.get(BASE, headers=h[2]).json()["total"] == 0
    assert not api.get(BASE + "/history", headers=h[2]).json()["data"]
    assert api.get(BASE + "?limit=0").status_code == 400
    svc.cfg.key_policies["viewer"] = Policy(
        scopes={"dashboard:read", "conversations:read"}, allowed_routes={CODEX}
    )
    viewer = {"Authorization": "Bearer " + svc.auth.issue("alice", "display", "viewer")}
    assert not api.get(BASE, headers=viewer).json()["data"][0]["actions"]
    item = first["data"][0]
    api.post("/v1/harness/sessions/" + item["id"] + "/stop")
    stopped = next(x for x in api.get(BASE).json()["data"] if x["id"] == item["id"])
    assert stopped["elapsed_seconds"] == 60 and stopped["stopped_at"]
    assert stopped["timeline"][-1] == "stopped" and len(stopped["timeline"]) == 30
    assert "start" in stopped["actions"]
    assert api.get(BASE + "/history").json()["total"] > 0
    t.value += 86401
    assert api.get(BASE).json()["total"] == 1


def test_paused_work_outlives_terminal(env):
    api, svc, h, t = env
    cid = api.post("/v1/conversations", json={}).json()["id"]
    r = api.post("/v1/harness/conversations/" + cid + "/runs", json={"input": "[hold]"}).json()
    api.runner.run(asyncio.sleep(0.05))
    assert api.get(BASE).json()["counts"]["working"] == 1
    url = "/v1/harness/runs/" + r["id"]
    assert api.post(url + "/pause", json={}).status_code == 200
    paused = api.get(BASE).json()
    assert paused["counts"]["paused"] == 1 and paused["counts"]["running"] == 0
    assert "resume" in paused["data"][0]["actions"]
    t.value += 120
    assert api.get(BASE).json()["data"][0]["timeline"][-3:] == ["paused"] * 3
    assert api.post(url + "/resume", json={}).status_code == 409
    assert api.post(url + "/cancel", json={}).is_success


def test_standalone_observation(env, monkeypatch):
    api, svc, h, t = env
    m = api.client._transport.app.state.monitor
    monkeypatch.setattr(svc.cfg, "execution_profile", "wsl2")
    svc.cfg.key_policies["operator"] = Policy(
        scopes={"dashboard:read", "conversations:read", "dashboard:host"}
    )
    headers = {"Authorization": "Bearer " + svc.auth.issue("alice", "monitor", "operator")}
    m.scan = lambda: {"external_89": t.now() - 90}
    m.observe()
    assert api.get(BASE).json()["total"] == 0
    d = api.get(BASE, headers=headers).json()
    assert d["counts"]["external"] == 1 and d["counts"]["running"] == 0
    assert d["data"][0]["actions"] == [] and d["data"][0]["elapsed_seconds"] == 90
    m.scan = lambda: {}
    m.observe()
    assert api.get(BASE, headers=headers).json()["data"][0]["status"] == "stopped"


@pytest.mark.skipif(os.name != "posix" or not Path("/proc/stat").exists(), reason="Linux process metadata")
def test_proc_deduplicates_descendants(tmp_path):
    (tmp_path / "stat").write_text("btime 1\n")
    for pid, parent in [(11, 1), (12, 11), (13, os.getpid()), (14, 13)]:
        path = tmp_path / str(pid)
        path.mkdir()
        (path / "exe").symlink_to("/bin/codex")
        (path / "stat").write_text(f"{pid} (codex) S {parent} 0 0 1 " + "0 " * 14 + "50")
    assert len(process_table(tmp_path)) == 1


def test_terminal_dashboard_headless(env):
    import httpx

    from harness_api.terminal import Dashboard

    api, svc, h, t = env
    for n in range(8):
        res = api.post("/v1/responses", json={"input": "ok"})
        if n < 7:
            api.post("/v1/harness/sessions/" + res.headers["x-harness-conversation-id"] + "/stop")
    snap = api.get(BASE).json()

    def transport(request):
        if request.url.path == BASE + "/pair/current":
            assert request.method == "POST"
            return httpx.Response(200, json={"code": "123456ABCDEF", "expires_in": 300})
        return httpx.Response(200, json=snap)

    async def check():
        with httpx.Client(
            transport=httpx.MockTransport(transport), base_url="https://localhost/v1/"
        ) as client:
            app = Dashboard(client)
            async with app.run_test(size=(120, 32)) as pilot:
                await pilot.pause(0.2)
                assert app.data["total"] == 8
                display = app.board.render().plain
                assert "https://localhost/dashboard" in display
                assert "123456ABCDEF" in display and "Expires in 05:00" in display
                assert "q Quit" in display and "and stop API" not in display
                assert len(display.splitlines()) <= 28
                assert app.board.virtual_size.height <= 28
                assert app.board.virtual_size.width <= 120
                await pilot.press("x")
                assert len(app.screen_stack) == 2
                await pilot.press("n")
                await pilot.pause(0.1)
                assert len(app.screen_stack) == 1

    api.runner.run(check())
