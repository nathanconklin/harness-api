"""Temporary TLS fixture for the two SDK suites on socket-capable runners."""

import datetime
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from harness_api.common import Clock
from harness_api.config import Settings
from harness_api.security import Auth, init_secret
from harness_api.storage import Store


def approve_fixture(terminal, phrase):
    """Only confirm the phrase displayed by this test's isolated browser."""
    import select

    deadline = time.monotonic() + 10
    output = bytearray()
    while time.monotonic() < deadline:
        if select.select([terminal], [], [], 0.2)[0]:
            output.extend(os.read(terminal, 4096))
            if b"Type yes within" in output:
                assert phrase and phrase.encode() in output
                os.write(terminal, b"yes\n")
                return
    raise TimeoutError("No browser enrollment prompt")


def dashboard(base, token, pem, terminal):
    """Exercise the shipped assets against the disposable loopback fixture."""
    import ssl

    import httpx
    from playwright.sync_api import expect, sync_playwright

    with httpx.Client(
        base_url=base,
        headers={"Authorization": "Bearer " + token},
        verify=ssl.create_default_context(cafile=str(pem)),
        trust_env=False,
    ) as api:
        for _ in range(9):
            cid = api.post("conversations", json={}).raise_for_status().json()["id"]
            path = "harness/sessions/" + cid
            api.post(path + "/start").raise_for_status()
            api.post(path + "/stop").raise_for_status()
        code = api.post("harness/dashboard/pair/current").raise_for_status().json()["code"]
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            # Only this isolated browser context sees the disposable self-signed fixture.
            page = browser.new_page(viewport={"width": 1366, "height": 768}, ignore_https_errors=True)
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(base.removesuffix("/v1") + "/dashboard")
            page.locator("#code").fill(code)
            page.locator("#login button").click()
            expect(page.locator("#rows .row")).to_have_count(8)
            expect(page.locator("#show-key")).to_be_hidden()
            assert api.post("harness/dashboard/pair/current").raise_for_status().json()["code"] != code
            expect(page.locator("#rows .timeline i")).to_have_count(240)
            assert page.evaluate(
                "document.documentElement.scrollHeight <= innerHeight && document.documentElement.scrollWidth <= innerWidth"
            )
            page.locator("#next").click()
            expect(page.locator("#rows .row")).to_have_count(1)
            page.locator("#prev").click()
            expect(page.locator("#rows .row")).to_have_count(8)
            page.locator("#rows .row").first.click()
            page.locator("#actions").get_by_text("Start", exact=True).click()
            page.locator("#apply").click()
            expect(page.locator("#stats .running strong")).to_have_text("1")
            page.locator("#actions").get_by_text("Stop", exact=True).click()
            page.locator("#apply").click()
            expect(page.locator("#stats .running strong")).to_have_text("0")
            page.locator("#close").click()
            page.locator("#logout").click()
            expect(page.locator("#signin")).to_be_visible()
            if terminal is not None:
                page.locator("#trust").click()
                expect(page.locator("#phrase")).to_be_visible()
                approve_fixture(terminal, page.locator("#phrase").inner_text())
                expect(page.locator("#access")).to_have_text("Local · Read-only")
                expect(page.locator("#rows .row")).to_have_count(8)
                page.reload()
                expect(page.locator("#access")).to_have_text("Local · Read-only")
                expect(page.locator("#show-key")).to_be_hidden()
                page.locator("#rows .row").first.click()
                expect(page.locator("#actions button")).to_have_count(0)
                assert page.evaluate("document.documentElement.scrollHeight <= innerHeight")
                other = browser.new_page(ignore_https_errors=True)
                other.goto(page.url)
                expect(other.locator("#code")).to_be_visible()
                expect(other.locator("#trust")).to_be_hidden()
                other.close()
            assert not errors, errors
            browser.close()


def run(root):
    root = Path(root)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.UTC)
    crt = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=1))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=None,
                decipher_only=None,
            ),
            critical=True,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(key, hashes.SHA256())
    )
    pem = root / "tls.pem"
    secret = root / "key.pem"
    pem.write_bytes(crt.public_bytes(serialization.Encoding.PEM))
    secret.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    cfg = Settings(
        data_root=root / "data",
        runtime_root=root / "runtime",
        verifier_secret=root / "verifier",
        server=dict(port=port, certificate=pem, private_key=secret),
    )
    path = root / "harness.yaml"
    path.write_text(cfg.model_dump_json())
    init_secret(cfg.verifier_secret)
    db = Store(cfg, Clock())
    db.sql("INSERT INTO owners VALUES('fixture','fixture')")
    token = Auth(db).issue("fixture", "ci")
    db.close()
    command = [sys.executable, "-m", "harness_api.cli", "--config", str(path), "serve", "--simulate"]
    terminal = None
    if "--dashboard" in sys.argv and os.name == "posix":
        terminal, slave = os.openpty()
        try:
            server = subprocess.Popen(command + ["--enroll-local-browser"], stdin=slave, stdout=slave)
        finally:
            os.close(slave)
    else:
        server = subprocess.Popen(command)
    try:
        for _ in range(100):
            if server.poll() is not None:
                raise RuntimeError("Server exited")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                    break
            except OSError:
                time.sleep(0.1)
        else:
            raise TimeoutError("No local fixture server")
        env = dict(
            os.environ,
            HARNESS_API_KEY=token,
            HARNESS_BASE_URL=f"https://localhost:{port}/v1",
            NODE_EXTRA_CA_CERTS=str(pem),
            SSL_CERT_FILE=str(pem),
            HARNESS_IMAGE_TEST="1",
            NO_PROXY="localhost,127.0.0.1",
        )
        if "--dashboard" in sys.argv:
            dashboard(env["HARNESS_BASE_URL"], token, pem, terminal)
        for exe, example in (
            (sys.executable, "examples/python/smoke.py"),
            (shutil.which("node"), "examples/javascript/smoke.mjs"),
        ):
            env["HARNESS_OUTPUT"] = str(root / (Path(example).suffix + ".png"))
            subprocess.run([exe, example], env=env, check=True, timeout=60)
    finally:
        server.terminate()
        server.wait(timeout=20)
        if terminal is not None:
            os.close(terminal)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        run(folder)
