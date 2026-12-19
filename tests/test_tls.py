"""Exercise the real TLS peer binding and HTTP parser without OS network sockets."""

import asyncio
import datetime
import hashlib
import ssl
from unittest.mock import Mock

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from uvicorn import Config
from uvicorn.server import ServerState

from harness_api.app import create_app
from harness_api.platforms.tls import PeerProtocol


def issue(folder, label, issuer=None):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, label)])
    now = datetime.datetime.now(datetime.UTC)
    signer, authority = (issuer[0], issuer[1].subject) if issuer else (key, name)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(authority)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(minutes=30))
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(signer.public_key()), critical=False
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=issuer is None,
                crl_sign=issuer is None,
                encipher_only=None,
                decipher_only=None,
            ),
            critical=True,
        )
        .add_extension(x509.BasicConstraints(ca=issuer is None, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(label)]), critical=False)
        .sign(signer, hashes.SHA256())
    )
    pem, private = folder / (label + ".pem"), folder / (label + ".key")
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    private.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    return key, cert, pem, private


def connect(server, client, hostname="localhost"):
    si, so, ci, co = (ssl.MemoryBIO() for _ in range(4))
    server_tls = server.wrap_bio(si, so, server_side=True)
    client_tls = client.wrap_bio(ci, co, server_hostname=hostname)
    ready = set()
    for _ in range(20):
        for peer, source, target in [(client_tls, co, si), (server_tls, so, ci)]:
            try:
                peer.do_handshake()
                ready.add(peer)
            except ssl.SSLWantReadError:
                pass
            if source.pending:
                target.write(source.read())
        if len(ready) == 2:
            return server_tls, client_tls, si, so, ci, co
    raise AssertionError("TLS handshake did not settle")


def test_mutual_tls_and_protected_http(deployment, tmp_path):
    cfg, clock, headers = deployment
    ca = issue(tmp_path, "test-ca")
    gateway = issue(tmp_path, "localhost", ca)
    device = issue(tmp_path, "device", ca)
    fingerprint = hashlib.sha256(device[1].public_bytes(serialization.Encoding.DER)).hexdigest()
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(*gateway[2:])
    server.load_verify_locations(cafile=ca[2])
    server.verify_mode = ssl.CERT_REQUIRED
    client = ssl.create_default_context(cafile=ca[2])
    with pytest.raises(ssl.SSLError):
        connect(server, client)
    client.load_cert_chain(*device[2:])
    cfg.server.access = "internet"
    cfg.server.client_ca = ca[2]
    app = create_app(cfg, clock=clock)

    async def exercise():
        async with app.router.lifespan_context(app):
            auth = app.state.runs.auth
            enrolled = auth.issue("alice", "enrolled", certificate=fingerprint)
            wrong = auth.issue("alice", "other", certificate="a" * 64)
            for value, expected in [
                ("Bearer " + enrolled, 200),
                ("Bearer " + wrong, 401),
                (headers[0]["Authorization"], 401),
                ("", 401),
            ]:
                st, ct, si, so, ci, co = connect(server, client)
                transport = Mock(spec=asyncio.Transport)
                transport.get_extra_info.side_effect = lambda k, *a, st=st: {
                    "ssl_object": st,
                    "sslcontext": server,
                    "peername": ("127.0.0.1", 12345),
                    "sockname": ("127.0.0.1", 9443),
                }.get(k)
                transport.is_closing.return_value = False
                transport.write.side_effect = st.write
                state = ServerState()
                protocol = PeerProtocol(
                    Config(app, http=PeerProtocol, ws="none", proxy_headers=False, log_config=None),
                    state,
                    {},
                )
                protocol.connection_made(transport)
                ct.write(
                    (
                        "GET /v1/models HTTP/1.1\r\nHost: localhost:9443\r\nAuthorization: "
                        + value
                        + "\r\nX-Client-Cert-Sha256: "
                        + "a" * 64
                        + "\r\nConnection: close\r\n\r\n"
                    ).encode()
                )
                si.write(co.read())
                protocol.data_received(st.read())
                await asyncio.gather(*state.tasks)
                ci.write(so.read())
                assert ct.read().split()[1] == str(expected).encode()
                protocol.connection_lost(None)

    asyncio.run(exercise())
