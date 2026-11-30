"""Failure modes of the pure-Python QR encoder used for sign-in and Web-Cast setup.

A phone camera reads a code only when every structure is right: the finder,
timing and alignment patterns, the format and version bits, the codeword
placement, the mask, and the Reed-Solomon codes. The decoder in this file
reads the codes back with its own GF(256) arithmetic. The golden matrix
comes from segno 1.6.6 and decodes in zxing-cpp.
"""
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from xml.etree import ElementTree
import zlib

sys.path.insert(0, str(Path(__file__).parents[1] / 'resources' / 'lib'))
import qr  # noqa: E402

SHORT_URL = 'https://music.youtube.com'
LONG_URL = ('https://music.youtube.com/watch?v=dQw4w9WgXcQ&list=OLAK5uy_kUvM0H4Ma4R0yKhOzTMBaGZq8Cr4tL-'
            '0&si=Zx9kQmS1vB2rT7yP&feature=share&t=42&pp=ygUJcmljayByb2xs&utm_source=ytm4k-webcast-setup')

# segno.make_qr(SHORT_URL, error='m', mode='byte', version=2, mask=3), with
# the ISO/IEC 18004 7.4.10 padding rule (segno 1.6.6 adds one extra zero byte).
GOLDEN_MASK_3 = [
    '#######.#..##.#.#.#######',
    '#.....#.####....#.#.....#',
    '#.###.#..##..#....#.###.#',
    '#.###.#.##..#####.#.###.#',
    '#.###.#..#..#..##.#.###.#',
    '#.....#..#.####...#.....#',
    '#######.#.#.#.#.#.#######',
    '........#...#..##........',
    '#.##.###.####.###.#..#.##',
    '##.##....###....##.#...#.',
    '.###.##...#..##.#..##....',
    '..##...#.###.#..##..###..',
    '##..###.#######.###.#.###',
    '...#.#.....##.###.###...#',
    '.#..###...##.##.#...#.##.',
    '#.#.##.#..##..#.##.##...#',
    '...####..#...############',
    '........#.......#...#.#.#',
    '#######.###..##.#.#.#.###',
    '#.....#.##.##.#.#...#....',
    '#.###.#..#.#..#.######..#',
    '#.###.#.##.#....###.#####',
    '#.###.#.#..####..##.#.##.',
    '#.....#....####...#.#.#..',
    '#######.#######..########',
]

# ISO/IEC 18004 tables for level M, written out apart from qr.py.
CAPACITY_M = {1: 14, 2: 26, 3: 42, 4: 62, 5: 84, 6: 106, 7: 122, 8: 152, 9: 180, 10: 213}
BLOCKS_M = {1: (10, [16]), 2: (16, [28]), 3: (26, [44]), 4: (18, [32] * 2), 5: (24, [43] * 2),
            6: (16, [27] * 4), 7: (18, [31] * 4), 8: (22, [38, 38, 39, 39]),
            9: (22, [36, 36, 36, 37, 37]), 10: (26, [43, 43, 43, 43, 44])}
ALIGNMENT = {2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34],
             7: [6, 22, 38], 8: [6, 24, 42], 9: [6, 26, 46], 10: [6, 28, 50]}
REMAINDER_BITS = {1: 0, 2: 7, 3: 7, 4: 7, 5: 7, 6: 7, 7: 0, 8: 0, 9: 0, 10: 0}
MASKS = [lambda x, y: (x + y) % 2 == 0, lambda x, y: y % 2 == 0, lambda x, y: x % 3 == 0,
         lambda x, y: (x + y) % 3 == 0, lambda x, y: (x // 3 + y // 2) % 2 == 0,
         lambda x, y: (x * y) % 2 + (x * y) % 3 == 0, lambda x, y: ((x * y) % 2 + (x * y) % 3) % 2 == 0,
         lambda x, y: ((x + y) % 2 + (x * y) % 3) % 2 == 0]


def gf_multiply(a, b):
    """GF(256) product without tables (x^8 + x^4 + x^3 + x^2 + 1)."""
    result = 0
    while b:
        if b & 1:
            result ^= a
        a <<= 1
        if a & 0x100:
            a ^= 0x11D
        b >>= 1
    return result


def bch_codewords(data_bits, generator, check_bits):
    words = set()
    for value in range(1 << data_bits):
        remainder = value << check_bits
        for shift in range(data_bits + check_bits - 1, check_bits - 1, -1):
            if remainder & (1 << shift):
                remainder ^= generator << (shift - check_bits)
        words.add(value << check_bits | remainder)
    return words


FORMAT_WORDS = {word ^ 0x5412 for word in bch_codewords(5, 0b10100110111, 10)}
VERSION_WORDS = bch_codewords(6, 0b1111100100101, 12)


def version_of(matrix):
    return (len(matrix) - 17) // 4


def reserved(version, x, y):
    size = 4 * version + 17
    if (x < 9 and y < 9) or (x >= size - 8 and y < 9) or (x < 9 and y >= size - 8):
        return True
    if x == 6 or y == 6:
        return True
    centers = ALIGNMENT.get(version, [])
    for cx in centers:
        for cy in centers:
            if (cx, cy) in ((6, 6), (6, centers[-1]), (centers[-1], 6)):
                continue
            if abs(x - cx) <= 2 and abs(y - cy) <= 2:
                return True
    if version >= 7 and ((x < 6 and size - 11 <= y < size - 8) or (y < 6 and size - 11 <= x < size - 8)):
        return True
    return False


def read_format(matrix, copy):
    size = len(matrix)
    if copy == 1:
        cells = [(8, i) for i in range(6)] + [(8, 7), (8, 8), (7, 8)] + [(14 - i, 8) for i in range(9, 15)]
    else:
        cells = [(size - 1 - i, 8) for i in range(8)] + [(8, size - 15 + i) for i in range(8, 15)]
    return sum(matrix[y][x] << index for index, (x, y) in enumerate(cells))


def read_version(matrix, copy):
    size = len(matrix)
    value = 0
    for index in range(18):
        a, b = size - 11 + index % 3, index // 3
        x, y = (a, b) if copy == 1 else (b, a)
        value |= matrix[y][x] << index
    return value


def decode(matrix):
    """Read a QR code back to its bytes; fail on any structural error."""
    version = version_of(matrix)
    size = len(matrix)
    word = read_format(matrix, 1)
    assert word == read_format(matrix, 2), 'format copies differ'
    assert word in FORMAT_WORDS, 'format bits are no BCH codeword'
    data = (word ^ 0x5412) >> 10
    assert data >> 3 == 0b00, 'error correction level is not M'
    mask = MASKS[data & 7]
    bits = []
    right, upward = size - 1, True
    while right > 0:
        if right == 6:
            right -= 1  # The vertical timing pattern is no part of a column pair.
        for y in range(size - 1, -1, -1) if upward else range(size):
            for x in (right, right - 1):
                if not reserved(version, x, y):
                    bits.append(int(matrix[y][x] != mask(x, y)))
        right, upward = right - 2, not upward
    ec_size, sizes = BLOCKS_M[version]
    total = sum(sizes) + ec_size * len(sizes)
    assert len(bits) == total * 8 + REMAINDER_BITS[version], 'module count'
    codewords = [int(''.join(map(str, bits[i:i + 8])), 2) for i in range(0, total * 8, 8)]
    blocks = [[] for _ in sizes]
    position = 0
    for index in range(max(sizes)):
        for block, length in zip(blocks, sizes):
            if index < length:
                block.append(codewords[position])
                position += 1
    for _ in range(ec_size):
        for block in blocks:
            block.append(codewords[position])
            position += 1
    for block in blocks:
        alpha = 1
        for _ in range(ec_size):
            syndrome = 0
            for byte in block:
                syndrome = gf_multiply(syndrome, alpha) ^ byte
            assert syndrome == 0, 'Reed-Solomon syndrome is not zero'
            alpha = gf_multiply(alpha, 2)
    stream = ''.join('{:08b}'.format(byte) for block, length in zip(blocks, sizes) for byte in block[:length])
    assert stream[:4] == '0100', 'not byte mode'
    count_bits = 8 if version < 10 else 16
    length = int(stream[4:4 + count_bits], 2)
    start = 4 + count_bits
    payload = bytes(int(stream[start + 8 * i:start + 8 * i + 8], 2) for i in range(length))
    assert stream[start + 8 * length:start + 8 * length + 4].strip('0') == '', 'no terminator'
    return payload


def rows(matrix):
    return [''.join('#' if dark else '.' for dark in line) for line in matrix]


class MatrixTests(unittest.TestCase):
    def test_the_matrix_matches_the_reference_encoder(self):
        self.assertEqual(GOLDEN_MASK_3, rows(qr.encode_matrix(SHORT_URL, mask=3)))

    def test_codes_decode_back_to_the_text(self):
        for text in ('A', SHORT_URL, LONG_URL, 'http://192.168.1.20:8765/setup?code=AB12',
                     'caf\u00e9 \u266b', 'x' * 213, b'\x00\xff\x10'):
            with self.subTest(text=text[:30]):
                expected = text.encode('utf-8') if isinstance(text, str) else text
                self.assertEqual(expected, decode(qr.encode_matrix(text)))

    def test_every_mask_decodes(self):
        for mask in range(8):
            with self.subTest(mask=mask):
                matrix = qr.encode_matrix(LONG_URL, mask=mask)
                self.assertEqual(mask, ((read_format(matrix, 1) ^ 0x5412) >> 10) & 7)
                self.assertEqual(LONG_URL.encode(), decode(matrix))

    def test_the_lowest_penalty_mask_is_chosen(self):
        for text in (SHORT_URL, LONG_URL):
            scores = [qr.penalty(qr.encode_matrix(text, mask=mask)) for mask in range(8)]
            self.assertEqual(min(scores), qr.penalty(qr.encode_matrix(text)))

    def test_finder_patterns_and_separators(self):
        finder = ['#######', '#.....#', '#.###.#', '#.###.#', '#.###.#', '#.....#', '#######']
        for text in (SHORT_URL, LONG_URL):
            matrix = qr.encode_matrix(text)
            size = len(matrix)
            for left, top in ((0, 0), (size - 7, 0), (0, size - 7)):
                with self.subTest(text=text[:10], left=left, top=top):
                    self.assertEqual(finder, [row[left:left + 7] for row in rows(matrix)[top:top + 7]])
            # The separators around the finders are light.
            for index in range(8):
                for x, y in ((7, index), (index, 7), (size - 8, index), (size - 1 - index, 7),
                             (7, size - 1 - index), (index, size - 8)):
                    self.assertFalse(matrix[y][x], (x, y))

    def test_timing_patterns_alternate(self):
        matrix = qr.encode_matrix(LONG_URL)
        for index in range(8, len(matrix) - 8):
            self.assertEqual(index % 2 == 0, matrix[6][index])
            self.assertEqual(index % 2 == 0, matrix[index][6])

    def test_alignment_patterns(self):
        pattern = ['#####', '#...#', '#.#.#', '#...#', '#####']
        for text in (SHORT_URL, LONG_URL):
            matrix = qr.encode_matrix(text)
            centers = ALIGNMENT[version_of(matrix)]
            for cx in centers:
                for cy in centers:
                    if (cx, cy) in ((6, 6), (6, centers[-1]), (centers[-1], 6)):
                        continue
                    self.assertEqual(pattern, [row[cx - 2:cx + 3] for row in rows(matrix)[cy - 2:cy + 3]])

    def test_the_dark_module(self):
        for text in (SHORT_URL, LONG_URL):
            matrix = qr.encode_matrix(text)
            self.assertTrue(matrix[len(matrix) - 8][8])

    def test_format_bits_are_valid_level_m_in_both_copies(self):
        for mask in range(8):
            self.assertIn(qr.format_bits(mask), FORMAT_WORDS)
            self.assertEqual(mask, (qr.format_bits(mask) ^ 0x5412) >> 10)

    def test_version_bits_from_version_7(self):
        for length in (CAPACITY_M[6] + 1, CAPACITY_M[8], CAPACITY_M[10]):
            matrix = qr.encode_matrix('a' * length)
            version = version_of(matrix)
            self.assertGreaterEqual(version, 7)
            for copy in (1, 2):
                word = read_version(matrix, copy)
                self.assertIn(word, VERSION_WORDS)
                self.assertEqual(version, word >> 12)
        self.assertEqual(0x07C94, qr.version_bits(7))  # ISO/IEC 18004 Annex D

    def test_versions_grow_with_the_text(self):
        for version, capacity in CAPACITY_M.items():
            with self.subTest(version=version):
                self.assertEqual(version, version_of(qr.encode_matrix('a' * capacity)))
                if version < 10:
                    self.assertEqual(version + 1, version_of(qr.encode_matrix('a' * (capacity + 1))))
        self.assertEqual(2, version_of(qr.encode_matrix(SHORT_URL)))
        self.assertEqual(10, version_of(qr.encode_matrix(LONG_URL)))
        self.assertEqual(213, qr.max_bytes())

    def test_text_longer_than_version_10_is_refused(self):
        with self.assertRaises(ValueError):
            qr.encode_matrix('a' * 214)
        with self.assertRaises(ValueError):
            qr.encode_matrix('\u266b' * 72)  # 216 UTF-8 bytes

    def test_the_tables_fill_every_module(self):
        for version in range(1, 11):
            free = sum(not reserved(version, x, y) for y in range(4 * version + 17) for x in range(4 * version + 17))
            ec_size, sizes = BLOCKS_M[version]
            self.assertEqual(free, (sum(sizes) + ec_size * len(sizes)) * 8 + REMAINDER_BITS[version])


def png_chunks(data):
    assert data[:8] == b'\x89PNG\r\n\x1a\n'
    position, chunks = 8, []
    while position < len(data):
        length, kind = struct.unpack('>I4s', data[position:position + 8])
        body = data[position + 8:position + 8 + length]
        crc, = struct.unpack('>I', data[position + 8 + length:position + 12 + length])
        assert crc == zlib.crc32(kind + body) & 0xFFFFFFFF, kind
        chunks.append((kind, body))
        position += 12 + length
    return chunks


class PngTests(unittest.TestCase):
    def pixels(self, data):
        chunks = png_chunks(data)
        self.assertEqual([b'IHDR', b'IDAT', b'IEND'], [kind for kind, _ in chunks])
        width, height, depth, color, compression, filtering, interlace = struct.unpack('>IIBBBBB', chunks[0][1])
        self.assertEqual((8, 0, 0, 0, 0), (depth, color, compression, filtering, interlace))
        raw = zlib.decompress(chunks[1][1])
        self.assertEqual(height * (width + 1), len(raw))
        lines = [raw[y * (width + 1):(y + 1) * (width + 1)] for y in range(height)]
        self.assertEqual({0}, {line[0] for line in lines})
        return width, height, [line[1:] for line in lines]

    def test_the_png_shows_the_modules_in_a_light_quiet_zone(self):
        scale, border = 3, 4
        matrix = qr.encode_matrix(SHORT_URL)
        width, height, lines = self.pixels(qr.render_png(SHORT_URL, scale=scale, border=border))
        extent = (len(matrix) + 2 * border) * scale
        self.assertEqual((extent, extent), (width, height))
        self.assertTrue(all(set(line) <= {0, 255} for line in lines))
        quiet = border * scale
        for line in lines[:quiet] + lines[-quiet:]:
            self.assertEqual({255}, set(line))
        for line in lines:
            self.assertEqual({255}, set(line[:quiet]) | set(line[-quiet:]))
        sampled = [[lines[quiet + y * scale + scale // 2][quiet + x * scale + scale // 2] == 0
                    for x in range(len(matrix))] for y in range(len(matrix))]
        self.assertEqual(matrix, sampled)

    def test_default_png_size(self):
        width, _, _ = self.pixels(qr.render_png(LONG_URL))
        self.assertEqual((57 + 8) * 8, width)

    def test_bad_sizes_are_refused(self):
        for scale, border in ((0, 4), (True, 4), (8, -1), (2.5, 4), (65, 4), (8, None)):
            with self.subTest(scale=scale, border=border):
                with self.assertRaises(ValueError):
                    qr.render_png(SHORT_URL, scale=scale, border=border)
                with self.assertRaises(ValueError):
                    qr.render_svg(SHORT_URL, scale=scale, border=border)

    def test_write_png_replaces_the_file_atomically(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'sub', 'signin.png')
            self.assertEqual(path, qr.write_png(SHORT_URL, path, scale=2))
            self.assertEqual(qr.render_png(SHORT_URL, scale=2), Path(path).read_bytes())
            qr.write_png(LONG_URL, path)
            self.assertEqual(qr.render_png(LONG_URL), Path(path).read_bytes())
            with self.assertRaises(ValueError):
                qr.write_png('a' * 300, path)
            self.assertEqual(qr.render_png(LONG_URL), Path(path).read_bytes())
            self.assertEqual(['signin.png'], os.listdir(os.path.dirname(path)))


class SvgTests(unittest.TestCase):
    def test_the_svg_is_well_formed_and_draws_exactly_the_dark_modules(self):
        scale, border = 6, 4
        matrix = qr.encode_matrix(LONG_URL)
        root = ElementTree.fromstring(qr.render_svg(LONG_URL, scale=scale, border=border))
        extent = len(matrix) + 2 * border
        self.assertEqual('{http://www.w3.org/2000/svg}svg', root.tag)
        self.assertEqual((str(extent * scale), str(extent * scale), '0 0 %d %d' % (extent, extent)),
                         (root.get('width'), root.get('height'), root.get('viewBox')))
        rect, path = list(root)
        self.assertEqual(('#fff', str(extent), str(extent)), (rect.get('fill'), rect.get('width'), rect.get('height')))
        self.assertEqual('#000', path.get('fill'))
        drawn = set()
        for command in path.get('d').split('M')[1:]:
            head, _, rest = command.partition('h')
            x, y = map(int, head.split())
            length = int(rest.partition('v')[0])
            self.assertEqual('h%dv1h-%dz' % (length, length), 'h' + rest)
            drawn.update((x - border + offset, y - border) for offset in range(length))
        expected = {(x, y) for y, line in enumerate(matrix) for x, dark in enumerate(line) if dark}
        self.assertEqual(expected, drawn)


if __name__ == '__main__':
    unittest.main()
