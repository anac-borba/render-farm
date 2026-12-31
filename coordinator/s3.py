"""Endereços assinados para um armazenamento compatível com o S3 (Signature V4), só com a biblioteca padrão."""
from __future__ import annotations

import hashlib
import hmac
import os
import shutil
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote, urlsplit

PRAZO = 900


def _hmac(chave: bytes, texto: str) -> bytes:
    return hmac.new(chave, texto.encode(), hashlib.sha256).digest()


class Armazem:
    def __init__(self, onde: str, endereco: str | None = None, regiao: str = "us-east-1", chave: str = "", segredo: str = "",
                 sessao: str | None = None, relogio=time.time):
        partes = urlsplit(onde)
        if partes.scheme != "s3" or not partes.netloc:
            raise ValueError("o armazenamento precisa ser como s3://balde/pasta")
        if not chave or not segredo:
            raise ValueError("faltam AWS_ACCESS_KEY_ID e AWS_SECRET_ACCESS_KEY")
        self.balde, self.pasta = partes.netloc, partes.path.strip("/")
        self.endereco = (endereco or f"https://s3.{regiao}.amazonaws.com").rstrip("/")
        self.regiao, self.chave, self.segredo, self.sessao, self.relogio = regiao, chave, segredo, sessao, relogio

    @classmethod
    def do_ambiente(cls, onde: str, endereco: str | None = None) -> Armazem:
        e = os.environ
        return cls(onde, endereco, e.get("AWS_REGION") or e.get("AWS_DEFAULT_REGION") or "us-east-1",
                   e.get("AWS_ACCESS_KEY_ID", ""), e.get("AWS_SECRET_ACCESS_KEY", ""), e.get("AWS_SESSION_TOKEN"))

    def nome(self, *partes: str) -> str:
        return "/".join([*([self.pasta] if self.pasta else []), *partes])

    def assinar(self, metodo: str, nome: str, cabecalhos: dict[str, str] | None = None, prazo: int = PRAZO) -> str:
        base = urlsplit(self.endereco)
        caminho = f"{base.path}/{quote(self.balde)}/{quote(nome, safe='/~')}"
        agora = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(self.relogio()))
        escopo = f"{agora[:8]}/{self.regiao}/s3/aws4_request"
        cab = {"host": base.netloc, **{k.lower(): v for k, v in (cabecalhos or {}).items()}}
        nomes = ";".join(sorted(cab))
        busca = {"X-Amz-Algorithm": "AWS4-HMAC-SHA256", "X-Amz-Credential": f"{self.chave}/{escopo}", "X-Amz-Date": agora,
                 "X-Amz-Expires": str(prazo), "X-Amz-SignedHeaders": nomes}
        if self.sessao:
            busca["X-Amz-Security-Token"] = self.sessao
        texto = "&".join(f"{quote(k, safe='~')}={quote(v, safe='~')}" for k, v in sorted(busca.items()))
        pedido = "\n".join([metodo, caminho, texto, *(f"{k}:{cab[k].strip()}" for k in sorted(cab)), "", nomes, "UNSIGNED-PAYLOAD"])
        chave = f"AWS4{self.segredo}".encode()
        for parte in (agora[:8], self.regiao, "s3", "aws4_request"):
            chave = _hmac(chave, parte)
        assinatura = _hmac(chave, "\n".join(["AWS4-HMAC-SHA256", agora, escopo, hashlib.sha256(pedido.encode()).hexdigest()])).hex()
        return f"{base.scheme}://{base.netloc}{caminho}?{texto}&X-Amz-Signature={assinatura}"

    def vaga(self, nome: str, soma: str, tamanho: int) -> dict:
        """Só serve para este arquivo: o tamanho e a soma entram na assinatura, e o armazenamento confere os dois."""
        cab = {"Content-Length": str(tamanho), "Content-Type": "image/png", "x-amz-checksum-sha256": soma}
        return {"endereco": self.assinar("PUT", nome, cab), "cabecalhos": cab, "chave": nome}

    def tamanho(self, nome: str) -> int | None:
        try:
            with urllib.request.urlopen(urllib.request.Request(self.assinar("HEAD", nome), method="HEAD"), timeout=30) as r:
                return int(r.headers["Content-Length"])
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise

    def trazer(self, nome: str, destino: Path) -> Path:
        if not destino.exists():
            destino.parent.mkdir(parents=True, exist_ok=True)
            tmp = destino.with_suffix(f".{os.urandom(3).hex()}.tmp")
            try:
                with urllib.request.urlopen(self.assinar("GET", nome), timeout=60) as r, tmp.open("wb") as f:
                    shutil.copyfileobj(r, f)
                tmp.replace(destino)
            finally:
                tmp.unlink(missing_ok=True)
        return destino
