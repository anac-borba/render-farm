"""Liga o TLS do uvicorn e entrega à API a identidade de cada máquina."""
from __future__ import annotations

import ssl
from pathlib import Path

import uvicorn
from uvicorn.protocols.http.h11_impl import H11Protocol

class ComIdentidade(H11Protocol):
    """O uvicorn não repassa o certificado do cliente, então ele vai no estado de cada pedido desta conexão."""

    def connection_made(self, transport) -> None:
        super().connection_made(transport)
        canal = transport.get_extra_info("ssl_object")
        cert = canal.getpeercert() if canal else None
        maquina = None
        if cert:
            nome = next((v for parte in cert["subject"] for k, v in parte if k == "commonName"), "")
            maquina = (nome, int(cert["serialNumber"], 16))
        self.app_state = {**self.app_state, "maquina": maquina}

def configurar(app, certs: Path, **opcoes) -> uvicorn.Config:
    c = uvicorn.Config(app, http=ComIdentidade, ssl_certfile=str(certs / "coordenador.crt"), ssl_keyfile=str(certs / "coordenador.key"),
                       ssl_ca_certs=str(certs / "ca.crt"), ssl_cert_reqs=ssl.CERT_OPTIONAL, **opcoes)
    c.load()
    c.ssl.minimum_version = ssl.TLSVersion.TLSv1_3
    return c
