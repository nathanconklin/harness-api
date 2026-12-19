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
    server = subprocess.Popen(
        [sys.executable, "-m", "harness_api.cli", "--config", str(path), "serve", "--simulate"]
    )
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
        for exe, example in (
            (sys.executable, "examples/python/smoke.py"),
            (shutil.which("node"), "examples/javascript/smoke.mjs"),
        ):
            env["HARNESS_OUTPUT"] = str(root / (Path(example).suffix + ".png"))
            subprocess.run([exe, example], env=env, check=True, timeout=60)
    finally:
        server.terminate()
        server.wait(timeout=20)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        run(folder)
