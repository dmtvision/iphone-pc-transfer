"""Minimal QR code generator, no dependencies.

Byte mode, error correction level M, versions 1 to 6 (up to 106 bytes):
more than enough for an address like http://192.168.1.10:8765/t/xxxxxxxx.
Follows ISO/IEC 18004.
"""

# version -> (error correction bytes per block, [data bytes of each block])
_BLOCKS = {
    1: (10, [16]),
    2: (16, [28]),
    3: (26, [44]),
    4: (18, [32, 32]),
    5: (24, [43, 43]),
    6: (16, [27, 27, 27, 27]),
}
_ALIGN = {1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34]}

# Galois field GF(256) tables, polynomial 0x11D.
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


def _mul(a, b):
    return 0 if a == 0 or b == 0 else _EXP[_LOG[a] + _LOG[b]]


def _rs_generator(degree):
    """Reed-Solomon generator polynomial, leading coefficient (1) first."""
    gen = [1]
    for i in range(degree):
        nxt = [0] * (len(gen) + 1)
        for j, c in enumerate(gen):
            nxt[j] ^= c
            nxt[j + 1] ^= _mul(c, _EXP[i])
        gen = nxt
    return gen


def _rs_remainder(data, gen):
    rem = [0] * (len(gen) - 1)
    for byte in data:
        factor = byte ^ rem[0]
        rem = rem[1:] + [0]
        for i in range(len(rem)):
            rem[i] ^= _mul(gen[i + 1], factor)
    return rem


def _codewords(data, version):
    ec_len, blocks = _BLOCKS[version]
    capacity = sum(blocks)
    bits = []

    def put(value, count):
        bits.extend((value >> i) & 1 for i in range(count - 1, -1, -1))

    put(0b0100, 4)  # byte mode
    put(len(data), 8)
    for byte in data:
        put(byte, 8)
    put(0, min(4, capacity * 8 - len(bits)))  # terminator
    put(0, -len(bits) % 8)
    words = [
        sum(bit << (7 - k) for k, bit in enumerate(bits[i:i + 8]))
        for i in range(0, len(bits), 8)
    ]
    pad = 0
    while len(words) < capacity:
        words.append((0xEC, 0x11)[pad & 1])
        pad += 1

    gen = _rs_generator(ec_len)
    data_blocks, ec_blocks, pos = [], [], 0
    for n in blocks:
        block = words[pos:pos + n]
        pos += n
        data_blocks.append(block)
        ec_blocks.append(_rs_remainder(block, gen))

    out = []
    for i in range(max(blocks)):
        out.extend(b[i] for b in data_blocks if i < len(b))
    for i in range(ec_len):
        out.extend(b[i] for b in ec_blocks)
    return out


_MASKS = (
    lambda x, y: (x + y) % 2 == 0,
    lambda x, y: y % 2 == 0,
    lambda x, y: x % 3 == 0,
    lambda x, y: (x + y) % 3 == 0,
    lambda x, y: (x // 3 + y // 2) % 2 == 0,
    lambda x, y: x * y % 2 + x * y % 3 == 0,
    lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0,
    lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0,
)

_FINDER_A = [True, False, True, True, True, False, True, False, False, False, False]
_FINDER_B = _FINDER_A[::-1]


def _penalty(mod):
    size = len(mod)
    lines = [row for row in mod] + [[mod[y][x] for y in range(size)] for x in range(size)]
    score = 0
    for line in lines:
        run = 1
        for i in range(1, size):
            if line[i] == line[i - 1]:
                run += 1
            else:
                if run >= 5:
                    score += run - 2
                run = 1
        if run >= 5:
            score += run - 2
        for i in range(size - 10):
            window = line[i:i + 11]
            if window == _FINDER_A or window == _FINDER_B:
                score += 40
    for y in range(size - 1):
        for x in range(size - 1):
            if mod[y][x] == mod[y][x + 1] == mod[y + 1][x] == mod[y + 1][x + 1]:
                score += 3
    dark = sum(sum(row) for row in mod)
    total = size * size
    score += (abs(dark * 20 - total * 10) // total) * 10
    return score


def make(text):
    """Return the QR code matrix: a list of rows of booleans (True = black)."""
    data = text.encode("utf-8")
    for version in sorted(_BLOCKS):
        if len(data) <= sum(_BLOCKS[version][1]) - 2:
            break
    else:
        raise ValueError("text too long for this QR code generator")

    size = version * 4 + 17
    mod = [[False] * size for _ in range(size)]
    func = [[False] * size for _ in range(size)]

    def setf(x, y, dark):
        mod[y][x] = dark
        func[y][x] = True

    for i in range(size):  # timing lines
        setf(6, i, i % 2 == 0)
        setf(i, 6, i % 2 == 0)

    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):  # corner finders
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                x, y = cx + dx, cy + dy
                if 0 <= x < size and 0 <= y < size:
                    setf(x, y, max(abs(dx), abs(dy)) not in (2, 4))

    last = size - 7
    for ax in _ALIGN[version]:  # alignment patterns
        for ay in _ALIGN[version]:
            if (ax, ay) in ((6, 6), (6, last), (last, 6)):
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    setf(ax + dx, ay + dy, max(abs(dx), abs(dy)) != 1)

    def draw_format(mask):
        fmt = mask  # level M = 00, followed by the mask number
        rem = fmt
        for _ in range(10):
            rem = (rem << 1) ^ ((rem >> 9) * 0x537)
        bits = ((fmt << 10) | rem) ^ 0x5412
        bit = lambda i: (bits >> i) & 1 == 1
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
        setf(8, size - 8, True)

    draw_format(0)  # reserve the format areas before placing the data

    words = _codewords(data, version)
    i = 0
    for right in range(size - 1, 0, -2):  # zigzag from the bottom-right corner
        if right <= 6:
            right -= 1
        for vert in range(size):
            for j in range(2):
                x = right - j
                upward = (right + 1) & 2 == 0
                y = size - 1 - vert if upward else vert
                if not func[y][x] and i < len(words) * 8:
                    mod[y][x] = (words[i >> 3] >> (7 - (i & 7))) & 1 == 1
                    i += 1

    def apply_mask(mask):
        test = _MASKS[mask]
        for y in range(size):
            for x in range(size):
                if not func[y][x] and test(x, y):
                    mod[y][x] = not mod[y][x]

    best, best_score = 0, None
    for mask in range(8):
        apply_mask(mask)
        draw_format(mask)
        score = _penalty(mod)
        if best_score is None or score < best_score:
            best, best_score = mask, score
        apply_mask(mask)  # undo (XOR)
    apply_mask(best)
    draw_format(best)
    return mod


def svg(text, border=4):
    """QR code as SVG, black on white, with the required quiet zone."""
    matrix = make(text)
    n = len(matrix)
    total = n + border * 2
    path = []
    for y, row in enumerate(matrix):
        x = 0
        while x < n:
            if row[x]:
                start = x
                while x < n and row[x]:
                    x += 1
                path.append(f"M{start + border},{y + border}h{x - start}v1h-{x - start}z")
            else:
                x += 1
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total} {total}" '
        f'shape-rendering="crispEdges"><rect width="{total}" height="{total}" fill="#fff"/>'
        f'<path d="{"".join(path)}" fill="#000"/></svg>'
    )
