"""Bind the actual TLS peer to the request. Proxy-supplied identity headers are ignored."""

import hashlib

from uvicorn.protocols.http.h11_impl import H11Protocol


class PeerProtocol(H11Protocol):
    def connection_made(self, transport):
        super().connection_made(transport)
        tls = transport.get_extra_info("ssl_object")
        der = tls.getpeercert(binary_form=True) if tls else None
        if der:
            inner = self.app
            fingerprint = hashlib.sha256(der).hexdigest()

            async def bound(scope, receive, send):
                scope["client_cert_sha256"] = fingerprint
                return await inner(scope, receive, send)

            self.app = bound
