"""Local sign-in with real Web Crypto compatible signatures and no listening socket."""

import asyncio
import base64
import json
import os
import sys
from contextlib import contextmanager

import pytest
from conftest import gateway
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from harness_api.cli import confirm_browser, parser, prepare_enrollment, provision
from harness_api.common import Fault
from harness_api.services.local_dashboard import Enrollment
from harness_api.storage import Store

ORIGIN = "https://localhost:9443"
ROOT = "/v1/harness/dashboard"
PROOF = "X-Harness-Local-Proof"
LOCAL = "/dashboard/local/"


def encode(data):
    return base64.b64encode(data).decode()


class Browser:
    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.public = encode(
            self.key.public_key().public_bytes(
                serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
            )
        )

    def challenge(self, api, target):
        return api.post(
            LOCAL + "challenge",
            headers={"Origin": ORIGIN},
            json={"target": target, "public_key": self.public},
        )

    def sign(self, nonce, target):
        message = f"Harness API local dashboard v1\n{ORIGIN}\n{target}\n{nonce}".encode()
        der = self.key.sign(message, ec.ECDSA(hashes.SHA256()))
        r, s = decode_dss_signature(der)
        return nonce + "." + encode(r.to_bytes(32, "big") + s.to_bytes(32, "big"))

    def proof(self, api, target=ROOT):
        packet = self.challenge(api, target).raise_for_status().json()
        return self.sign(packet["challenge"], target)

    def read(self, api, target=ROOT):
        return api.get(target, headers={PROOF: self.proof(api, target)})

    def enroll(self, api):
        packet = self.challenge(api, "enroll").raise_for_status().json()
        self.phrase = packet["phrase"]
        return api.post(
            LOCAL + "enroll",
            headers={"Origin": ORIGIN},
            json={"proof": self.sign(packet["challenge"], "enroll")},
        )


async def accept(phrase):
    return True


def key_id(deployment):
    return deployment[2][0]["Authorization"].split("_")[1].split(".")[0]


@contextmanager
def service(deployment, confirm=accept):
    invitation = Enrollment(key_id(deployment), confirm) if confirm else None
    with gateway(deployment, enrollment=invitation) as (api, svc, h, t):
        api.client.headers.pop("authorization")
        api.client.base_url = ORIGIN
        yield api, svc, h, t


def status(api):
    return (
        api.post(LOCAL + "status", headers={"Origin": ORIGIN}, json={})
        .raise_for_status()
        .json()["enrollment"]
    )


def test_enrollment_confirmation_restart_owner_and_remote_pairing(deployment):
    browser = Browser()
    seen = []

    async def confirm(phrase):
        seen.append(phrase)
        return phrase == browser.phrase

    with service(deployment, confirm) as (api, svc, h, t):
        for auth in [h[0], h[2]]:
            assert api.post("/v1/responses", headers=auth, json={"input": "private contents"}).is_success
        assert status(api)
        assert browser.challenge(api, ROOT).status_code == 401
        assert browser.enroll(api).is_success
        assert seen == [browser.phrase] and not status(api)
        assert not api.client.cookies
        assert browser.read(api, "/dashboard/session").json() == {"mode": "local"}
        t.value += 90
        result = browser.read(api)
        assert result.is_success and "private contents" not in result.text
        assert result.json()["total"] == 1
        item = result.json()["data"][0]
        assert not item["actions"] and item["idle_remaining_seconds"] == 1710
        assert all(e["id"] == item["id"] for e in browser.read(api, ROOT + "/history").json()["data"])
        assert Browser().challenge(api, "enroll").status_code == 403
        unused = browser.proof(api)
    with service(deployment, None) as (api, svc, h, t):
        assert not status(api)
        assert api.get(ROOT, headers={PROOF: unused}).status_code == 401
        assert browser.read(api).is_success
        assert Browser().challenge(api, ROOT).status_code == 401
        code = api.post(ROOT + "/pair", headers=h[0]).json()["code"]
        api.client.base_url = "https://vpn.example:9443"
        api.client._transport.client = ("192.0.2.42", 3333)
        assert api.get(ROOT).status_code == 401
        assert api.post(
            "/dashboard/login", headers={"Origin": "https://vpn.example:9443"}, json={"code": code}
        ).is_success
        assert api.get("/dashboard/session").json()["mode"] == "paired"
        assert "start" in api.get(ROOT).json()["data"][0]["actions"]


def test_read_only_allowlist_and_challenge_replay(deployment):
    with service(deployment) as (api, svc, h, t):
        user = Browser()
        assert user.enroll(api).is_success
        proof = user.proof(api)
        for method, path in [
            ("GET", "/v1/conversations/conv_" + "0" * 32),
            ("GET", "/v1/files"),
            ("GET", "/v1/harness/runs/run_" + "a" * 32 + "/recovery"),
            ("POST", ROOT + "/pair"),
            ("POST", "/v1/responses"),
            ("POST", "/v1/harness/sessions/conv_" + "a" * 32 + "/start"),
            ("POST", "/v1/harness/runs/run_" + "a" * 32 + "/cancel"),
        ]:
            assert api.request(method, path, headers={PROOF: proof, "Origin": ORIGIN}).status_code == 403
        assert api.get(ROOT, headers={PROOF: proof}).is_success
        assert api.get(ROOT, headers={PROOF: proof}).status_code == 401
        proof = user.proof(api)
        assert api.get(ROOT + "/history", headers={PROOF: proof}).status_code == 401
        assert api.get(ROOT, headers={PROOF: proof}).status_code == 401
        nonce = user.challenge(api, ROOT).json()["challenge"]
        assert api.get(ROOT, headers={PROOF: Browser().sign(nonce, ROOT)}).status_code == 401
        assert api.get(ROOT, headers={PROOF: user.sign(nonce, ROOT)}).status_code == 401
        proof = user.proof(api)
        t.value += 60
        assert api.get(ROOT, headers={PROOF: proof}).status_code == 401
        assert not svc.router.registry.commands


def test_nonlocal_and_spoofed_requests_fail_closed(deployment):
    with service(deployment) as (api, svc, h, t):
        browser = Browser()
        api.client._transport.client = ("::1", 4321)
        assert browser.enroll(api).is_success
        proof = browser.proof(api)
        for headers in [
            {"Host": "vpn.example:9443"},
            {"Host": "127.0.0.1:9443"},
            {"Host": "localhost:9999"},
            {"Via": "gateway"},
            {"Forwarded": "for=127.0.0.1"},
            {"X-Forwarded-For": "127.0.0.1"},
            {"X-Real-IP": "::1"},
            {"Origin": "https://outside.example"},
            {"Sec-Fetch-Site": "cross-site"},
            h[0],
        ]:
            assert api.get(ROOT, headers={PROOF: proof, **headers}).status_code == 403
        assert api.get(ROOT, headers=[(PROOF, proof), (PROOF, proof)]).status_code == 403
        assert api.post(LOCAL + "status", json={}).status_code == 403
        api.client.base_url = "http://localhost:9443"
        assert api.get(ROOT, headers={PROOF: proof}).status_code == 403
        api.client.base_url = ORIGIN
        for peer in ["192.168.0.5", "172.29.12.1", "2001:db8::1", "not-an-ip"]:
            api.client._transport.client = (peer, 1234)
            assert browser.challenge(api, ROOT).status_code == 403
            assert api.get(ROOT, headers={PROOF: proof}).status_code == 403
            assert api.get(ROOT, headers={PROOF: proof, "X-Forwarded-For": "::1"}).status_code == 403
        api.client._transport.client = ("127.0.0.1", 4321)
        assert api.get(ROOT, headers={PROOF: proof}).is_success
        svc.cfg.server.access = "internet"
        assert not browser.challenge(api, ROOT).is_success


@pytest.mark.parametrize("cause", ["revoke", "key", "scope", "expiry"])
def test_revoke_after_challenge(deployment, cause, capsys):
    with service(deployment) as (api, svc, h, t):
        browser = Browser()
        assert browser.enroll(api).is_success
        proof = browser.proof(api)
        if cause == "revoke":
            other = Store(deployment[0], t)
            try:
                provision(other, parser().parse_args(["browser", "list"]))
                (row,) = json.loads(capsys.readouterr().out)
                assert row["owner"] == "alice" and "public_key" not in row
                provision(other, parser().parse_args(["browser", "revoke", "--browser-id", row["id"]]))
            finally:
                other.close()
        elif cause == "key":
            svc.db.sql("UPDATE keys SET revoked=? WHERE id=?", t.now(), key_id(deployment))
        elif cause == "scope":
            svc.cfg.key_policies["personal"].scopes.discard("dashboard:read")
        else:
            svc.db.sql("UPDATE keys SET expires=? WHERE id=?", t.now(), key_id(deployment))
        assert api.get(ROOT, headers={PROOF: proof}).status_code in (401, 403)
        assert browser.challenge(api, ROOT).status_code in (401, 403)


def test_enrollment_off_by_default_expiry_and_denial(deployment):
    async def deny(phrase):
        return False

    browser = Browser()
    with service(deployment, None) as (api, *_):
        assert browser.challenge(api, "enroll").status_code == 403
    with service(deployment) as (api, svc, h, t):
        t.value += 300
        assert not status(api)
        assert browser.challenge(api, "enroll").status_code == 403
    with service(deployment, deny) as (api, svc, h, t):
        assert browser.enroll(api).status_code == 403
        assert not status(api)
        assert browser.challenge(api, ROOT).status_code == 401
        assert not svc.db.sql("SELECT * FROM dashboard_browsers").fetchall()


def test_operator_selection_and_private_terminal(deployment, monkeypatch):
    cfg = deployment[0]
    args = parser().parse_args(["serve", "--enroll-local-browser"])
    assert args.enroll_local_browser and not parser().parse_args(["serve"]).enroll_local_browser
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    with pytest.raises(Fault, match="interactive"):
        prepare_enrollment(cfg)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "1")
    assert prepare_enrollment(cfg).kid == key_id(deployment)
    cfg.server.access = "internet"
    with pytest.raises(Fault, match="private"):
        prepare_enrollment(cfg)


@pytest.mark.skipif(os.name != "posix", reason="WSL/Linux console")
def test_console_approval_and_decline(monkeypatch):
    reader, writer = os.pipe()
    with os.fdopen(reader) as console, os.fdopen(writer, "w") as operator:
        monkeypatch.setattr(sys, "stdin", console)

        async def check():
            for answer, expected in [("yes", True), ("no", False)]:
                operator.write(answer + "\n")
                operator.flush()
                assert await asyncio.wait_for(confirm_browser("elm fern 123456"), 1) is expected

        asyncio.run(check())


def test_only_one_enrollment_can_reach_console(deployment):
    entered = []

    async def approve(phrase):
        entered.append(phrase)
        await asyncio.sleep(0.02)
        return True

    with service(deployment, approve) as (api, svc, h, t):
        first, second = Browser(), Browser()
        proofs = [key.proof(api, "enroll") for key in (first, second)]

        async def submit():
            return await asyncio.gather(
                *(
                    api.client.post(LOCAL + "enroll", headers={"Origin": ORIGIN}, json={"proof": proof})
                    for proof in proofs
                )
            )

        results = api.runner.run(submit())
        assert sorted(result.status_code for result in results) == [200, 403]
        assert len(entered) == 1
        assert svc.db.sql("SELECT COUNT(*) FROM dashboard_browsers").fetchone()[0] == 1


def test_unconfirmed_key_and_invalid_inputs(deployment):
    async def timeout(phrase):
        raise TimeoutError

    with service(deployment, timeout) as (api, svc, h, t):
        for invalid in [None, "", "A" * 88, "!" * 88, encode(b"\x04" + b"\x00" * 64)]:
            result = api.post(
                LOCAL + "challenge",
                headers={"Origin": ORIGIN},
                json={"target": "enroll", "public_key": invalid},
            )
            assert result.status_code == 400
        browser = Browser()
        nonce = browser.challenge(api, "enroll").json()["challenge"]
        forged = Browser().sign(nonce, "enroll")
        assert (
            api.post(LOCAL + "enroll", headers={"Origin": ORIGIN}, json={"proof": forged}).status_code
            == 401
        )
        assert status(api)
        assert browser.enroll(api).status_code == 403
        assert not status(api)
        assert browser.challenge(api, ROOT).status_code == 401


def test_local_host_scope_is_checked_on_each_read(deployment):
    with service(deployment) as (api, svc, h, t):
        monitor = api.client._transport.app.state.monitor
        svc.cfg.execution_profile = "wsl2"
        policy = svc.cfg.key_policies["personal"]
        policy.scopes.add("dashboard:host")
        monitor.scan = lambda: {"external_123": t.now() - 100}
        monitor.observe()
        browser = Browser()
        assert browser.enroll(api).is_success
        snap = browser.read(api).json()
        assert snap["counts"]["external"] == 1 and not snap["data"][0]["actions"]
        policy.scopes.remove("dashboard:host")
        assert browser.read(api).json()["total"] == 0
