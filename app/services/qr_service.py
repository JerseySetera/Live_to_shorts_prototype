"""A small QR code encoder (byte mode, error correction M, versions 1-6).

Enough for a LAN link such as http://192.168.1.23:8765/s/abc123... (up to 106
characters). Written here so the app needs no extra package. Follows ISO/IEC
18004; the structure mirrors Project Nayuki's reference encoder.
"""

from __future__ import annotations

# version -> (ec codewords per block, number of blocks, data codewords per block), level M
_BLOCKS_M = {1: (10, 1, 16), 2: (16, 1, 28), 3: (26, 1, 44), 4: (18, 2, 32), 5: (24, 2, 43), 6: (16, 4, 27)}
_ALIGN = {1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34]}
_REMAINDER_BITS = {1: 0, 2: 7, 3: 7, 4: 7, 5: 7, 6: 7}


class QRError(ValueError):
    pass


# ------------------------------------------------------------ Reed-Solomon ---

_EXP = [0] * 512
_LOG = [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _mul(a: int, b: int) -> int:
    return 0 if a == 0 or b == 0 else _EXP[_LOG[a] + _LOG[b]]


def _rs_generator(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        nxt = [0] * (len(poly) + 1)
        for j, coef in enumerate(poly):
            nxt[j] ^= coef
            nxt[j + 1] ^= _mul(coef, _EXP[i])
        poly = nxt
    return poly[1:]


def _rs_remainder(data: list[int], degree: int) -> list[int]:
    gen = _rs_generator(degree)
    rem = [0] * degree
    for byte in data:
        factor = byte ^ rem.pop(0)
        rem.append(0)
        for k in range(degree):
            rem[k] ^= _mul(gen[k], factor)
    return rem


# --------------------------------------------------------------- encoding ---


def _codewords(data: bytes) -> tuple[int, list[int]]:
    for version in range(1, 7):
        ec_len, blocks, per_block = _BLOCKS_M[version]
        capacity = blocks * per_block
        if 4 + 8 + len(data) * 8 <= capacity * 8:
            break
    else:
        raise QRError("Text too long for a small QR code")
    bits: list[int] = []

    def put(value: int, length: int) -> None:
        bits.extend((value >> i) & 1 for i in range(length - 1, -1, -1))

    put(0b0100, 4)
    put(len(data), 8)
    for byte in data:
        put(byte, 8)
    put(0, min(4, capacity * 8 - len(bits)))
    put(0, (-len(bits)) % 8)
    words = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    pad = 0xEC
    while len(words) < capacity:
        words.append(pad)
        pad ^= 0xEC ^ 0x11
    split = [words[b * per_block:(b + 1) * per_block] for b in range(blocks)]
    ecc = [_rs_remainder(block, ec_len) for block in split]
    out = [block[i] for i in range(per_block) for block in split]
    out += [block[i] for i in range(ec_len) for block in ecc]
    return version, out


def _penalty(m: list[list[bool]]) -> int:
    size = len(m)
    score = 0
    lines = m + [list(col) for col in zip(*m)]
    for line in lines:
        run, prev = 0, None
        for cell in line:
            if cell == prev:
                run += 1
            else:
                if run >= 5:
                    score += 3 + run - 5
                run, prev = 1, cell
        if run >= 5:
            score += 3 + run - 5
        text = "".join("1" if c else "0" for c in line)
        score += 40 * (text.count("10111010000") + text.count("00001011101"))
    for y in range(size - 1):
        for x in range(size - 1):
            if m[y][x] == m[y][x + 1] == m[y + 1][x] == m[y + 1][x + 1]:
                score += 3
    dark = sum(map(sum, m))
    score += 10 * (abs(dark * 20 - size * size * 10) // (size * size))
    return score


_MASKS = [
    lambda y, x: (x + y) % 2 == 0,
    lambda y, x: y % 2 == 0,
    lambda y, x: x % 3 == 0,
    lambda y, x: (x + y) % 3 == 0,
    lambda y, x: (x // 3 + y // 2) % 2 == 0,
    lambda y, x: x * y % 2 + x * y % 3 == 0,
    lambda y, x: (x * y % 2 + x * y % 3) % 2 == 0,
    lambda y, x: ((x + y) % 2 + x * y % 3) % 2 == 0,
]


def matrix(text: str) -> list[list[bool]]:
    """The QR modules (True = dark), without the quiet zone."""
    version, words = _codewords(text.encode("utf-8"))
    size = version * 4 + 17
    mods = [[False] * size for _ in range(size)]
    func = [[False] * size for _ in range(size)]

    def setf(x: int, y: int, dark: bool) -> None:
        mods[y][x] = dark
        func[y][x] = True

    for i in range(size):  # timing patterns
        setf(6, i, i % 2 == 0)
        setf(i, 6, i % 2 == 0)
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):  # finders + separators
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                x, y = cx + dx, cy + dy
                if 0 <= x < size and 0 <= y < size:
                    dist = max(abs(dx), abs(dy))
                    setf(x, y, dist not in (2, 4))
    pos = _ALIGN[version]
    last = len(pos) - 1
    for i, cy in enumerate(pos):
        for j, cx in enumerate(pos):
            if (i, j) in ((0, 0), (0, last), (last, 0)):
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    setf(cx + dx, cy + dy, max(abs(dx), abs(dy)) != 1)

    def draw_format(mask: int) -> None:
        data = (0 << 3) | mask  # level M = 00
        rem = data
        for _ in range(10):
            rem = (rem << 1) ^ ((rem >> 9) * 0x537)
        bits = ((data << 10) | rem) ^ 0x5412
        bit = lambda i: (bits >> i) & 1 == 1  # noqa: E731
        for i in range(6):
            setf(8, i, bit(i))
        setf(8, 7, bit(6))
        setf(8, 8, bit(7))
        setf(7, 8, bit(8))
        for i in range(9, 15):
            setf(14 - i, 8, bit(i))
        for i in range(8):
            setf(size - 1 - i, 8, bit(i))
        for i in range(8, 15):
            setf(8, size - 15 + i, bit(i))
        setf(8, size - 8, True)  # the dark module

    draw_format(0)  # reserve the format areas before placing data

    data_bits = [(w >> (7 - k)) & 1 for w in words for k in range(8)] + [0] * _REMAINDER_BITS[version]
    i = 0
    right = size - 1
    while right >= 1:
        if right == 6:
            right = 5
        for vert in range(size):
            for j in range(2):
                x = right - j
                upward = ((right + 1) & 2) == 0
                y = size - 1 - vert if upward else vert
                if not func[y][x] and i < len(data_bits):
                    mods[y][x] = data_bits[i] == 1
                    i += 1
        right -= 2

    base = [row[:] for row in mods]
    best, best_score = None, None
    for mask in range(8):
        for y in range(size):
            for x in range(size):
                mods[y][x] = base[y][x] ^ (not func[y][x] and _MASKS[mask](y, x))
        draw_format(mask)
        score = _penalty(mods)
        if best_score is None or score < best_score:
            best, best_score = [row[:] for row in mods], score
    return best


def svg(text: str, scale: int = 8, border: int = 4) -> str:
    """An SVG QR code: black on white, works in dark mode too."""
    m = matrix(text)
    size = len(m) + border * 2
    path = "".join(f"M{x + border},{y + border}h1v1h-1z" for y, row in enumerate(m) for x, dark in enumerate(row)
                   if dark)
    px = size * scale
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}" width="{px}" height="{px}" '
            f'shape-rendering="crispEdges" role="img" aria-label="QR code"><rect width="{size}" height="{size}" '
            f'fill="#fff"/><path d="{path}" fill="#000"/></svg>')
