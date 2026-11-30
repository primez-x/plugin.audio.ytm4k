# -*- coding: utf-8 -*-
"""
    YTM4K - QR codes in pure Python, for sign-in and Web-Cast setup links.

    QR Code Model 2 (ISO/IEC 18004) in byte mode with error correction
    level M, versions 1 to 10: up to 213 bytes, enough for a long URL. The
    encoder picks the smallest version and the mask with the lowest
    penalty. PNG output uses zlib and struct only, so every Kodi platform
    can show a code in a ControlImage without Pillow.

    Pure standard-library Python; zero Kodi imports.

    SPDX-License-Identifier: GPL-2.0-only
"""

import os
import struct
import tempfile
import zlib

MAX_VERSION = 10

# Error correction level M per version: (EC codewords per block,
# ((block count, data codewords per block), ...)).
_EC_M = {
    1: (10, ((1, 16),)),
    2: (16, ((1, 28),)),
    3: (26, ((1, 44),)),
    4: (18, ((2, 32),)),
    5: (24, ((2, 43),)),
    6: (16, ((4, 27),)),
    7: (18, ((4, 31),)),
    8: (22, ((2, 38), (2, 39))),
    9: (22, ((3, 36), (2, 37))),
    10: (26, ((4, 43), (1, 44))),
}

_ALIGNMENT = {
    1: (), 2: (6, 18), 3: (6, 22), 4: (6, 26), 5: (6, 30), 6: (6, 34),
    7: (6, 22, 38), 8: (6, 24, 42), 9: (6, 26, 46), 10: (6, 28, 50),
}

_EC_LEVEL_M = 0b00
_MODE_BYTE = 0b0100

# GF(256) with the QR polynomial x^8 + x^4 + x^3 + x^2 + 1.
_EXP = [0] * 512
_LOG = [0] * 256
_value = 1
for _power in range(255):
    _EXP[_power] = _value
    _LOG[_value] = _power
    _value <<= 1
    if _value & 0x100:
        _value ^= 0x11D
for _power in range(255, 512):
    _EXP[_power] = _EXP[_power - 255]
del _value, _power


def _multiply(a, b):
    return 0 if a == 0 or b == 0 else _EXP[_LOG[a] + _LOG[b]]


def _generator(degree):
    """The Reed-Solomon generator polynomial, highest power first, leading 1 left out."""
    poly = [1]
    for power in range(degree):
        poly = [a ^ _multiply(b, _EXP[power]) for a, b in zip(poly + [0], [0] + poly)]
    return poly[1:]


def _ec_codewords(data, degree):
    generator = _generator(degree)
    remainder = [0] * degree
    for byte in data:
        factor = byte ^ remainder.pop(0)
        remainder.append(0)
        if factor:
            for index, coefficient in enumerate(generator):
                remainder[index] ^= _multiply(coefficient, factor)
    return remainder


def _data_capacity(version):
    return sum(count * size for count, size in _EC_M[version][1])


def _count_bits(version):
    return 8 if version < 10 else 16


def _version_for(length):
    for version in range(1, MAX_VERSION + 1):
        if 4 + _count_bits(version) + 8 * length <= 8 * _data_capacity(version):
            return version
    raise ValueError('QR text is longer than %d bytes' % max_bytes())


def max_bytes():
    """The longest byte string one code holds."""
    return (8 * _data_capacity(MAX_VERSION) - 4 - _count_bits(MAX_VERSION)) // 8


def _codewords(payload, version):
    """Data codewords with padding, split in blocks, with EC codewords, interleaved."""
    bits = []

    def put(value, length):
        bits.extend((value >> shift) & 1 for shift in range(length - 1, -1, -1))

    capacity = 8 * _data_capacity(version)
    put(_MODE_BYTE, 4)
    put(len(payload), _count_bits(version))
    for byte in payload:
        put(byte, 8)
    put(0, min(4, capacity - len(bits)))
    put(0, -len(bits) % 8)
    data = [int(''.join(map(str, bits[index:index + 8])), 2) for index in range(0, len(bits), 8)]
    pad = (0xEC, 0x11)
    data += [pad[index % 2] for index in range(capacity // 8 - len(data))]

    ec_size, groups = _EC_M[version]
    blocks, offset = [], 0
    for count, size in groups:
        for _ in range(count):
            blocks.append(data[offset:offset + size])
            offset += size
    ec_blocks = [_ec_codewords(block, ec_size) for block in blocks]
    result = [block[index] for index in range(max(map(len, blocks)))
              for block in blocks if index < len(block)]
    result += [block[index] for index in range(ec_size) for block in ec_blocks]
    return result


def _bch(value, generator, degree):
    remainder = value << degree
    for shift in range(remainder.bit_length() - 1, degree - 1, -1):
        if remainder >> shift & 1:
            remainder ^= generator << (shift - degree)
    return value << degree | remainder


def format_bits(mask):
    """The 15 format bits for level M and mask, with BCH code and XOR pattern."""
    return _bch(_EC_LEVEL_M << 3 | mask, 0x537, 10) ^ 0x5412


def version_bits(version):
    """The 18 version bits (versions 7 and up) with BCH code."""
    return _bch(version, 0x1F25, 12)


class _Grid(object):
    def __init__(self, version):
        self.version = version
        self.size = 4 * version + 17
        self.dark = [[False] * self.size for _ in range(self.size)]
        self.function = [[False] * self.size for _ in range(self.size)]

    def set(self, x, y, dark):
        self.dark[y][x] = dark
        self.function[y][x] = True

    def draw_function_patterns(self):
        size = self.size
        for index in range(size):
            self.set(6, index, index % 2 == 0)
            self.set(index, 6, index % 2 == 0)
        for x, y in ((3, 3), (size - 4, 3), (3, size - 4)):
            for dy in range(-4, 5):
                for dx in range(-4, 5):
                    if 0 <= x + dx < size and 0 <= y + dy < size:
                        self.set(x + dx, y + dy, max(abs(dx), abs(dy)) not in (2, 4))
        positions = _ALIGNMENT[self.version]
        last = len(positions) - 1
        for i, x in enumerate(positions):
            for j, y in enumerate(positions):
                if (i, j) in ((0, 0), (0, last), (last, 0)):
                    continue  # The finder patterns sit there.
                for dy in range(-2, 3):
                    for dx in range(-2, 3):
                        self.set(x + dx, y + dy, max(abs(dx), abs(dy)) != 1)
        self.draw_format(0)  # Reserve the format areas; the mask choice redraws them.
        if self.version >= 7:
            bits = version_bits(self.version)
            for index in range(18):
                dark = bits >> index & 1 == 1
                a, b = size - 11 + index % 3, index // 3
                self.set(a, b, dark)
                self.set(b, a, dark)

    def draw_format(self, mask):
        size, bits = self.size, format_bits(mask)

        def bit(index):
            return bits >> index & 1 == 1

        for index in range(6):
            self.set(8, index, bit(index))
        self.set(8, 7, bit(6))
        self.set(8, 8, bit(7))
        self.set(7, 8, bit(8))
        for index in range(9, 15):
            self.set(14 - index, 8, bit(index))
        for index in range(8):
            self.set(size - 1 - index, 8, bit(index))
        for index in range(8, 15):
            self.set(8, size - 15 + index, bit(index))
        self.set(8, size - 8, True)  # The dark module.

    def draw_codewords(self, codewords):
        size, index, total = self.size, 0, len(codewords) * 8
        right = size - 1
        while right >= 1:
            if right == 6:
                right = 5  # Skip the vertical timing pattern.
            upward = (right + 1) & 2 == 0
            for vertical in range(size):
                y = size - 1 - vertical if upward else vertical
                for x in (right, right - 1):
                    if not self.function[y][x] and index < total:
                        self.dark[y][x] = codewords[index >> 3] >> (7 - (index & 7)) & 1 == 1
                        index += 1
            right -= 2

    def masked(self, mask):
        test = _MASKS[mask]
        return [[self.dark[y][x] != (not self.function[y][x] and test(x, y))
                 for x in range(self.size)] for y in range(self.size)]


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

# Dark-light-dark-dark-dark-light-dark with four light modules on one side.
_FINDER_LIKE = ((False,) * 4 + (True, False, True, True, True, False, True),
                (True, False, True, True, True, False, True) + (False,) * 4)


def penalty(matrix):
    """The ISO/IEC 18004 mask penalty (rules N1 to N4) of a module matrix."""
    size = len(matrix)
    score = 0
    lines = matrix + [list(column) for column in zip(*matrix)]
    for line in lines:
        run, previous = 0, None
        for dark in line:
            run = run + 1 if dark == previous else 1
            previous = dark
            if run == 5:
                score += 3
            elif run > 5:
                score += 1
        # The quiet zone outside the code is light.
        padded = (False,) * 4 + tuple(line) + (False,) * 4
        for start in range(len(padded) - 10):
            if padded[start:start + 11] in _FINDER_LIKE:
                score += 40
    for y in range(size - 1):
        for x in range(size - 1):
            if matrix[y][x] == matrix[y][x + 1] == matrix[y + 1][x] == matrix[y + 1][x + 1]:
                score += 3
    dark = sum(map(sum, matrix))
    score += 10 * (abs(dark * 100 - 50 * size * size) // (5 * size * size))
    return score


def encode_matrix(text, mask=None):
    """Return the QR code for text as rows of booleans (True is dark).

    text is a str (encoded as UTF-8) or bytes. mask forces one of the eight
    masks; by default the mask with the lowest penalty wins.
    """
    payload = text.encode('utf-8') if isinstance(text, str) else bytes(text)
    version = _version_for(len(payload))
    grid = _Grid(version)
    grid.draw_function_patterns()
    grid.draw_codewords(_codewords(payload, version))
    best = None
    for candidate in range(8) if mask is None else (mask,):
        grid.draw_format(candidate)
        matrix = grid.masked(candidate)
        score = penalty(matrix)
        if best is None or score < best[0]:
            best = (score, matrix)
    return best[1]


def _check_size(scale, border):
    if isinstance(scale, bool) or not isinstance(scale, int) or not 1 <= scale <= 64:
        raise ValueError('scale must be an integer from 1 to 64')
    if isinstance(border, bool) or not isinstance(border, int) or not 0 <= border <= 64:
        raise ValueError('border must be an integer from 0 to 64')


def render_png(text, scale=8, border=4):
    """Return a black-on-white 8-bit grayscale PNG of the QR code."""
    _check_size(scale, border)
    matrix = encode_matrix(text)
    width = (len(matrix) + 2 * border) * scale
    light_row = b'\x00' + b'\xff' * width
    edge = b'\xff' * (border * scale)
    rows = [light_row] * (border * scale)
    for line in matrix:
        pixels = b'\x00' + edge + b''.join(b'\x00' * scale if dark else b'\xff' * scale
                                          for dark in line) + edge
        rows += [pixels] * scale
    rows += [light_row] * (border * scale)

    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack(
            '>I', zlib.crc32(kind + data) & 0xFFFFFFFF)

    header = struct.pack('>IIBBBBB', width, width, 8, 0, 0, 0, 0)
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', header)
            + chunk(b'IDAT', zlib.compress(b''.join(rows), 9)) + chunk(b'IEND', b''))


def render_svg(text, scale=6, border=4):
    """Return an SVG document of the QR code; one path, with crisp module edges."""
    _check_size(scale, border)
    matrix = encode_matrix(text)
    extent = len(matrix) + 2 * border
    commands = []
    for y, line in enumerate(matrix):
        x = 0
        while x < len(line):
            if not line[x]:
                x += 1
                continue
            start = x
            while x < len(line) and line[x]:
                x += 1
            commands.append('M%d %dh%dv1h-%dz' % (start + border, y + border, x - start, x - start))
    return ('<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d" viewBox="0 0 %d %d" '
            'shape-rendering="crispEdges"><rect width="%d" height="%d" fill="#fff"/>'
            '<path fill="#000" d="%s"/></svg>'
            % (extent * scale, extent * scale, extent, extent, extent, extent, ''.join(commands)))


def write_png(text, path, scale=8, border=4):
    """Write the PNG of the QR code to path atomically and return path."""
    data = render_png(text, scale, border)
    path = str(path)
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    handle, temp = tempfile.mkstemp(prefix='.qr-', suffix='.tmp', dir=directory)
    try:
        with os.fdopen(handle, 'wb') as stream:
            stream.write(data)
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    return path
