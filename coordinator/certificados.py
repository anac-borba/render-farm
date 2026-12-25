"""Certificados da farm: uma autoridade, um para o coordenador e um para cada máquina que renderiza.

python -m coordinator.certificados iniciar --enderecos localhost,192.168.0.10
python -m coordinator.certificados maquina "PC da sala"
python -m coordinator.certificados cancelar "PC da sala"
"""
from __future__ import annotations

import argparse
import datetime as dt
import ipaddress
import os
import re
import shutil
import sys
import threading
import unicodedata
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

DIAS_CA, DIAS = 3650, 365

class Erro(Exception):
    pass

def _nome(texto: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, texto)])

def _gravar(caminho: Path, dados: bytes, modo: int) -> None:
    with os.fdopen(os.open(caminho, os.O_CREAT | os.O_EXCL | os.O_WRONLY, modo), "wb") as f:
        f.write(dados)

def _salvar_par(pasta: Path, nome: str, cert: x509.Certificate, chave) -> None:
    _gravar(pasta / f"{nome}.key", chave.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                       serialization.NoEncryption()), 0o600)
    _gravar(pasta / f"{nome}.crt", cert.public_bytes(serialization.Encoding.PEM), 0o644)

def _molde(assunto: str, emissor: x509.Name, publica, dias: int) -> x509.CertificateBuilder:
    agora = dt.datetime.now(dt.timezone.utc)
    return (x509.CertificateBuilder().subject_name(_nome(assunto)).issuer_name(emissor).public_key(publica)
            .serial_number(x509.random_serial_number())
            .not_valid_before(agora - dt.timedelta(minutes=5)).not_valid_after(agora + dt.timedelta(days=dias)))

def _uso(**ligados) -> x509.KeyUsage:
    campos = ("digital_signature", "content_commitment", "key_encipherment", "data_encipherment", "key_agreement",
              "key_cert_sign", "crl_sign", "encipher_only", "decipher_only")
    return x509.KeyUsage(**{c: ligados.get(c, False) for c in campos})

def _emitir(pasta: Path, assunto: str, uso, enderecos: list[str] = ()):
    try:
        ca = x509.load_pem_x509_certificate((pasta / "ca.crt").read_bytes())
        chave_ca = serialization.load_pem_private_key((pasta / "ca.key").read_bytes(), None)
    except FileNotFoundError:
        raise Erro(f"não achei a autoridade em {pasta}; rode primeiro o comando iniciar") from None
    chave = ec.generate_private_key(ec.SECP256R1())
    m = (_molde(assunto, ca.subject, chave.public_key(), DIAS)
         .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
         .add_extension(_uso(digital_signature=True), True)
         .add_extension(x509.ExtendedKeyUsage([uso]), False)
         .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca.public_key()), False))
    if enderecos:
        nomes = []
        for e in enderecos:
            try:
                nomes.append(x509.IPAddress(ipaddress.ip_address(e)))
            except ValueError:
                nomes.append(x509.DNSName(e))
        m = m.add_extension(x509.SubjectAlternativeName(nomes), False)
    return m.sign(chave_ca, hashes.SHA256()), chave

def iniciar(pasta: Path, enderecos: list[str]) -> None:
    pasta.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not (pasta / "ca.crt").exists():
        chave = ec.generate_private_key(ec.SECP256R1())
        nome = _nome("Autoridade da render farm")
        ca = (_molde("Autoridade da render farm", nome, chave.public_key(), DIAS_CA)
              .add_extension(x509.BasicConstraints(ca=True, path_length=0), True)
              .add_extension(_uso(key_cert_sign=True, crl_sign=True), True)
              .add_extension(x509.SubjectKeyIdentifier.from_public_key(chave.public_key()), False)
              .sign(chave, hashes.SHA256()))
        _salvar_par(pasta, "ca", ca, chave)
    for sobra in ("coordenador.crt", "coordenador.key"):
        (pasta / sobra).unlink(missing_ok=True)
    _salvar_par(pasta, "coordenador", *_emitir(pasta, "coordenador", ExtendedKeyUsageOID.SERVER_AUTH, enderecos))

def _pasta_da(nome: str) -> str:
    plano = unicodedata.normalize("NFKD", nome).encode("ascii", "ignore").decode().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", plano).strip("-")
    if not slug:
        raise Erro("use um nome com letras ou números")
    return slug

def maquina(pasta: Path, nome: str) -> Path:
    """Cria a pasta para copiar para a máquina: a autoridade e o certificado só dela."""
    nome = nome.strip()[:60]
    destino = pasta / "maquinas" / _pasta_da(nome)
    if destino.exists():
        raise Erro(f"já existe um certificado em {destino}; cancele antes de criar outro")
    par = _emitir(pasta, nome, ExtendedKeyUsageOID.CLIENT_AUTH)
    destino.mkdir(parents=True, mode=0o700)
    _salvar_par(destino, "maquina", *par)
    shutil.copy(pasta / "ca.crt", destino / "ca.crt")
    return destino

def cancelar(pasta: Path, nome: str) -> None:
    origem = pasta / "maquinas" / _pasta_da(nome)
    try:
        serie = x509.load_pem_x509_certificate((origem / "maquina.crt").read_bytes()).serial_number
    except FileNotFoundError:
        raise Erro(f"não achei o certificado de “{nome}”") from None
    with (pasta / "cancelados.txt").open("a", encoding="utf-8") as f:
        f.write(f"{serie:x} {nome.strip()}\n")
    origem.rename(origem.with_name(f"{origem.name}.cancelada-{serie:x}"[:120]))

class Cancelados:
    """Relê a lista quando o arquivo muda, para um cancelamento valer sem reiniciar o coordenador."""

    def __init__(self, pasta: Path):
        self.arquivo, self.lido, self.series, self.trava = pasta / "cancelados.txt", None, frozenset(), threading.Lock()

    def __contains__(self, serie: int) -> bool:
        with self.trava:
            try:
                marca = self.arquivo.stat()
            except FileNotFoundError:
                return serie in self.series
            if (marca.st_mtime_ns, marca.st_size) != self.lido:
                linhas = self.arquivo.read_text(encoding="utf-8").splitlines()
                self.series = frozenset(int(p[0], 16) for x in linhas if (p := x.split(maxsplit=1)))
                self.lido = (marca.st_mtime_ns, marca.st_size)
            return serie in self.series

def main(args=None) -> None:
    p = argparse.ArgumentParser(prog="python -m coordinator.certificados", description="Certificados da render farm")
    p.add_argument("--pasta", type=Path, default=Path("certs"))
    s = p.add_subparsers(dest="comando", required=True)
    i = s.add_parser("iniciar", help="cria a autoridade e o certificado do coordenador")
    i.add_argument("--enderecos", default="localhost,127.0.0.1", help="nomes e IPs em que o coordenador atende")
    for comando, ajuda in (("maquina", "cria o certificado de uma máquina"), ("cancelar", "tira uma máquina da farm")):
        s.add_parser(comando, help=ajuda).add_argument("nome")
    a = p.parse_args(args)
    try:
        if a.comando == "iniciar":
            iniciar(a.pasta, [e.strip() for e in a.enderecos.split(",") if e.strip()])
            print(f"Pronto. O coordenador usa a pasta {a.pasta}. Guarde o ca.key: quem tem esse arquivo cria máquinas novas.")
        elif a.comando == "maquina":
            print(f"Copie a pasta {maquina(a.pasta, a.nome)} para a máquina “{a.nome}”.")
        else:
            cancelar(a.pasta, a.nome)
            print(f"“{a.nome}” não entra mais na farm.")
    except Erro as e:
        sys.exit(str(e))

if __name__ == "__main__":
    main()
