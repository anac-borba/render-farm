"""Confere se um PNG chegou inteiro: estrutura, somas de verificação e fim do arquivo."""
import struct
import zlib

ASSINATURA = b"\x89PNG\r\n\x1a\n"

def inteiro(dados: bytes) -> bool:
    if not dados.startswith(ASSINATURA):
        return False
    pos, primeiro = len(ASSINATURA), True
    while pos + 12 <= len(dados):
        tamanho, tipo = struct.unpack_from(">I4s", dados, pos)
        fim = pos + 12 + tamanho
        if fim > len(dados) or (primeiro and tipo != b"IHDR"):
            return False
        if zlib.crc32(memoryview(dados)[pos + 4:fim - 4]) != struct.unpack_from(">I", dados, fim - 4)[0]:
            return False
        if tipo == b"IEND":
            return fim == len(dados)
        pos, primeiro = fim, False
    return False
