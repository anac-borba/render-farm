"""Confere se um PNG chegou inteiro e junta pedaços de um quadro, só com a biblioteca padrão."""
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

CANAIS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
MAX_LINHAS = 1 << 30

def _partes(dados: bytes):
    pos = len(ASSINATURA)
    while pos < len(dados):
        tamanho, tipo = struct.unpack_from(">I4s", dados, pos)
        yield tipo, dados[pos + 8:pos + 8 + tamanho]
        pos += 12 + tamanho

def _primeira_linha(linha: bytes, bpp: int) -> bytes:
    """Refaz a primeira linha sem filtro. No pedaço ela não tinha nenhuma acima; no quadro inteiro, passa a ter."""
    filtro, x = linha[0], bytearray(linha[1:])
    if filtro in (1, 4):
        for i in range(bpp, len(x)):
            x[i] = (x[i] + x[i - bpp]) & 255
    elif filtro == 3:
        for i in range(bpp, len(x)):
            x[i] = (x[i] + (x[i - bpp] >> 1)) & 255
    return b"\0" + bytes(x)

def empilhar(pedacos: list[bytes]) -> bytes:
    """Junta faixas horizontais, de cima para baixo. Só a primeira linha de cada faixa precisa ser refeita."""
    formato, altura, extras, saida, compressor = None, 0, [], [], zlib.compressobj(6)
    for n, dados in enumerate(pedacos):
        partes = list(_partes(dados))
        w, h, *resto = struct.unpack(">IIBBBBB", partes[0][1])
        profundidade, cor, _, _, entrelacado = resto
        if cor not in CANAIS or entrelacado or not w or not h:
            raise ValueError("este tipo de PNG não pode ser montado em pedaços")
        if formato not in (None, (w, resto)):
            raise ValueError("os pedaços têm larguras ou formatos diferentes")
        formato = (w, resto)
        bits = CANAIS[cor] * profundidade
        linha = (w * bits + 7) // 8 + 1
        if linha * h > MAX_LINHAS:
            raise ValueError("o pedaço é grande demais")
        d = zlib.decompressobj()
        cru = d.decompress(b"".join(c for t, c in partes if t == b"IDAT"), linha * h)
        if len(cru) != linha * h or cru[0] > 4:
            raise ValueError("o pedaço tem menos linhas do que diz")
        saida += [compressor.compress(_primeira_linha(cru[:linha], max(1, bits // 8))), compressor.compress(memoryview(cru)[linha:])]
        altura += h
        if n == 0:
            extras = [(t, c) for t, c in partes[1:] if t in (b"PLTE", b"tRNS", b"gAMA", b"cHRM", b"sRGB", b"iCCP", b"sBIT", b"pHYs", b"cICP")]
    saida.append(compressor.flush())
    w, resto = formato
    def parte(tipo, c):
        return struct.pack(">I", len(c)) + tipo + c + struct.pack(">I", zlib.crc32(tipo + c))
    return b"".join([ASSINATURA, parte(b"IHDR", struct.pack(">IIBBBBB", w, altura, *resto)), *(parte(t, c) for t, c in extras),
                     parte(b"IDAT", b"".join(saida)), parte(b"IEND", b"")])
