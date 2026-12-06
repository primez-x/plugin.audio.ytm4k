# -*- coding: utf-8 -*-
"""Failure-mode tests for YTM4K per-track loudness extraction and OpusHead gain normalization."""

import base64
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import math
import os
import struct
import sys
import threading
import unittest
import urllib.request

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
LIB_DIR = os.path.join(ROOT, 'resources', 'lib')
if LIB_DIR not in sys.path:
    sys.path.insert(0, LIB_DIR)

import audio_proxy  # noqa: E402
import innertube  # noqa: E402


def _make_webm_opus(output_gain_q78=0, payload=b'AUDIO_FRAME_DATA'):
    """Build a minimal WebM-like buffer with an OpusHead before a Matroska Cluster."""
    ebml_prefix = b'\x1a\x45\xdf\xa3' + (b'\x00' * 32)
    opus_head = b'OpusHead' + struct.pack('<BBHIhB', 1, 2, 312, 48000, output_gain_q78, 0)
    cluster = b'\x1f\x43\xb6\x75' + payload
    return ebml_prefix + opus_head + b'\x00' * 16 + cluster


def _read_opus_gain_q78(buf):
    idx = buf.find(b'OpusHead')
    if idx < 0:
        raise AssertionError('OpusHead not found')
    return struct.unpack_from('<h', buf, idx + 16)[0]


class LoudnessExtractionTests(unittest.TestCase):
    def test_standard_stream_extracts_format_and_audio_config_loudness(self):
        payload = {
            'playabilityStatus': {'status': 'OK'},
            'videoDetails': {'lengthSeconds': '472'},
            'playerConfig': {
                'audioConfig': {
                    'loudnessDb': 4.93,
                    'perceptualLoudnessDb': -9.07,
                    'trackAbsoluteLoudnessLkfs': -9.07,
                    'loudnessTargetLkfs': -14,
                },
            },
            'streamingData': {
                'adaptiveFormats': [{
                    'itag': 251,
                    'url': 'https://rr1.googlevideo.com/videoplayback?itag=251',
                    'mimeType': 'audio/webm; codecs="opus"',
                    'bitrate': 140281,
                    'loudnessDb': 4.92,
                }],
            },
        }
        client = innertube.YTMClient(opener=lambda url, data, headers, timeout: json.dumps(payload).encode('utf-8'))
        info = client.resolve_standard_audio_stream('MOyCVZ8rlds', preferred_codec='opus')
        self.assertAlmostEqual(info['track_lufs'], -9.08, places=2)
        self.assertAlmostEqual(info['loudness_db'], 4.92, places=2)

    def test_premium_sabr_stream_extracts_loudness(self):
        class _FakeOAuth(object):
            def is_signed_in(self):
                return True

            def get_access_token(self):
                return 'tok'

        payload = {
            'playabilityStatus': {'status': 'OK'},
            'videoDetails': {'lengthSeconds': '200'},
            'playerConfig': {
                'audioConfig': {
                    'loudnessDb': 6.69,
                    'trackAbsoluteLoudnessLkfs': -7.31,
                    'loudnessTargetLkfs': -14,
                },
            },
            'streamingData': {
                'serverAbrStreamingUrl': 'https://rr1.googlevideo.com/videoplayback?sabr=1',
                'ustreamerConfig': base64.b64encode(b'U' * 32).decode('ascii'),
                'adaptiveFormats': [{
                    'itag': 774,
                    'mimeType': 'audio/webm; codecs="opus"',
                    'bitrate': 277788,
                    'contentLength': '123456',
                    'loudnessDb': 6.69,
                }],
            },
        }
        client = innertube.YTMClient(
            oauth=_FakeOAuth(),
            opener=lambda url, data, headers, timeout: json.dumps(payload).encode('utf-8'),
        )
        info = client.resolve_tv_premium_audio('9bZkp7q19f0', preferred_codec='opus', allow_sabr=True)
        self.assertIsNotNone(info)
        self.assertEqual(info['transport'], 'sabr')
        self.assertAlmostEqual(info['track_lufs'], -7.31, places=2)
        self.assertAlmostEqual(info['loudness_db'], 6.69, places=2)

    def test_malformed_and_missing_loudness_fields_return_none_safely(self):
        for bad_cfg in (
            {},
            {'loudnessDb': 'not-a-number', 'trackAbsoluteLoudnessLkfs': True},
            {'loudnessDb': 9999.0, 'trackAbsoluteLoudnessLkfs': -999.0},
        ):
            payload = {
                'playabilityStatus': {'status': 'OK'},
                'videoDetails': {'lengthSeconds': '100'},
                'playerConfig': {'audioConfig': bad_cfg},
                'streamingData': {
                    'adaptiveFormats': [{
                        'itag': 251,
                        'url': 'https://rr1.googlevideo.com/videoplayback?itag=251',
                        'mimeType': 'audio/webm; codecs="opus"',
                        'bitrate': 140000,
                    }],
                },
            }
            client = innertube.YTMClient(opener=lambda url, data, headers, timeout: json.dumps(payload).encode('utf-8'))
            info = client.resolve_standard_audio_stream('dQw4w9WgXcQ')
            self.assertIsNone(info['track_lufs'])


class GainCalculationAndOpusPatchTests(unittest.TestCase):
    def test_compute_gain_db_attenuates_loud_tracks_and_never_clips_quiet_tracks(self):
        self.assertAlmostEqual(audio_proxy.compute_gain_db(-9.07, target_lufs=-23.0, enabled=True), -13.93, places=2)
        self.assertAlmostEqual(audio_proxy.compute_gain_db(-7.31, target_lufs=-23.0, enabled=True), -15.69, places=2)
        # Quiet track below target stays at 0.0 dB so peaks never clip.
        self.assertEqual(audio_proxy.compute_gain_db(-26.0, target_lufs=-23.0, enabled=True), 0.0)
        # Disabled normalization applies zero gain.
        self.assertEqual(audio_proxy.compute_gain_db(-7.0, target_lufs=-23.0, enabled=False), 0.0)
        # Missing metadata falls back to -14 LUFS baseline so loud unmeasured tracks stay safe.
        self.assertEqual(audio_proxy.compute_gain_db(None, target_lufs=-23.0, enabled=True), -9.0)
        self.assertEqual(audio_proxy.compute_gain_db(None, target_lufs=-14.0, enabled=True), 0.0)
        # Invalid target falls back to default -23 LUFS.
        self.assertAlmostEqual(audio_proxy.compute_gain_db(-9.0, target_lufs='bad', enabled=True), -14.0, places=2)

    def test_patch_opus_head_gain_updates_header_in_place_without_changing_length(self):
        raw = _make_webm_opus(output_gain_q78=0)
        buf = bytearray(raw)
        patched = audio_proxy.patch_opus_head_gain(buf, -13.93, mime='audio/webm')
        self.assertTrue(patched)
        self.assertEqual(len(buf), len(raw))
        expected_q78 = int(round(-13.93 * 256.0))
        self.assertEqual(_read_opus_gain_q78(buf), expected_q78)

    def test_patch_opus_head_gain_adds_to_existing_gain_and_clamps_int16(self):
        buf = bytearray(_make_webm_opus(output_gain_q78=-512))  # -2.0 dB existing
        self.assertTrue(audio_proxy.patch_opus_head_gain(buf, -10.0, mime='audio/webm'))
        self.assertEqual(_read_opus_gain_q78(buf), -3072)  # -12.0 dB

        extreme = bytearray(_make_webm_opus(output_gain_q78=-30000))
        self.assertTrue(audio_proxy.patch_opus_head_gain(extreme, -30.0, mime='audio/webm'))
        self.assertEqual(_read_opus_gain_q78(extreme), -32768)

    def test_patch_opus_head_gain_ignores_non_opus_and_post_cluster_magic(self):
        mp4_buf = bytearray(_make_webm_opus(output_gain_q78=0))
        self.assertFalse(audio_proxy.patch_opus_head_gain(mp4_buf, -12.0, mime='audio/mp4'))
        self.assertEqual(_read_opus_gain_q78(mp4_buf), 0)

        # Fake OpusHead inside payload after Cluster marker must never change.
        fake_head = b'OpusHead' + struct.pack('<BBHIhB', 1, 2, 312, 48000, 0, 0)
        after_cluster = bytearray(b'\x1a\x45\xdf\xa3' + b'\x00' * 16 + b'\x1f\x43\xb6\x75' + fake_head)
        self.assertFalse(audio_proxy.patch_opus_head_gain(after_cluster, -12.0, mime='audio/webm'))
        self.assertEqual(_read_opus_gain_q78(after_cluster), 0)


class AudioProxyNormalizationIntegrationTests(unittest.TestCase):
    def _serve_and_fetch(self, proxy, video_id):
        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                proxy.serve_request(self, self.path.split('/')[-1])

        srv = HTTPServer(('127.0.0.1', 0), _Handler)
        thread = threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        thread.start()
        try:
            url = 'http://127.0.0.1:%d/audio/%s' % (srv.server_address[1], video_id)
            with urllib.request.urlopen(url, timeout=5) as resp:
                return resp.read()
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=2.0)

    def test_sabr_progressive_stream_patches_opus_gain_exactly_once(self):
        init_seg = _make_webm_opus(output_gain_q78=0, payload=b'SEG1')
        media_seg = b'SEG2' * 512
        full_len = len(init_seg) + len(media_seg)

        def resolver(vid):
            return {
                'transport': 'sabr',
                'sabr_url': 'https://rr1.googlevideo.com/videoplayback?n=norm',
                'ustreamer_config': base64.b64encode(b'U' * 32).decode('ascii'),
                'itag': 774,
                'bitrate': 256000,
                'mime': 'audio/webm',
                'duration': 200,
                'content_length': full_len,
                'tier': 'premium_256k',
                'track_lufs': -9.0,
                'headers': {'User-Agent': 'TestTV'},
            }

        def fetcher(desc, cancel_event=None, on_chunk=None):
            on_chunk(init_seg)
            on_chunk(media_seg)
            return b''

        proxy = audio_proxy.AudioProxyManager(
            resolver=resolver,
            sabr_fetcher=fetcher,
            gain_calculator=lambda info: audio_proxy.compute_gain_db(info.get('track_lufs'), target_lufs=-23.0),
        )
        try:
            first = self._serve_and_fetch(proxy, 'normSABR001')
            second = self._serve_and_fetch(proxy, 'normSABR001')
            self.assertEqual(len(first), full_len)
            self.assertEqual(first, second)
            # Patched once to -14.0 dB (-3584), never double-patched to -28.0 dB.
            self.assertEqual(_read_opus_gain_q78(first), int(round(-14.0 * 256.0)))
        finally:
            proxy.close()

    def test_direct_stream_patches_opus_gain_without_prebuffer_and_with_prebuffer(self):
        raw = _make_webm_opus(output_gain_q78=0, payload=b'DIRECT_DATA' * 300)

        class _Resp(object):
            def __init__(self, body, start, end, total):
                self.status = 206
                self.headers = {'Content-Range': 'bytes %d-%d/%d' % (start, end, total)}
                self._buf = memoryview(body)
                self._pos = 0

            def read(self, n=-1):
                if self._pos >= len(self._buf):
                    return b''
                end_pos = len(self._buf) if n < 0 else min(len(self._buf), self._pos + n)
                chunk = self._buf[self._pos:end_pos].tobytes()
                self._pos = end_pos
                return chunk

            def close(self):
                pass

        def resolver(vid):
            return {
                'url': 'https://rr1.googlevideo.com/videoplayback?id=' + vid,
                'mime': 'audio/webm; codecs="opus"',
                'headers': {'User-Agent': 'test'},
                'duration': 200,
                'track_lufs': -8.0,
            }

        def opener(req):
            rng = req.get_header('Range') or 'bytes=0-'
            span = rng.split('=', 1)[1]
            s, e = span.split('-', 1)
            start = int(s) if s else 0
            end = min(int(e), len(raw) - 1) if e else len(raw) - 1
            return _Resp(raw[start:end + 1], start, end, len(raw))

        # Cold unbuffered GET
        proxy_cold = audio_proxy.AudioProxyManager(
            resolver=resolver,
            upstream_opener=opener,
            prebuffer_bytes=0,
            gain_calculator=lambda info: audio_proxy.compute_gain_db(info.get('track_lufs'), target_lufs=-23.0),
        )
        try:
            body = self._serve_and_fetch(proxy_cold, 'normDIR0001')
            self.assertEqual(len(body), len(raw))
            self.assertEqual(_read_opus_gain_q78(body), int(round(-15.0 * 256.0)))
        finally:
            proxy_cold.close()

        # Prebuffered GET
        proxy_pre = audio_proxy.AudioProxyManager(
            resolver=resolver,
            upstream_opener=opener,
            prebuffer_bytes=1024,
            gain_calculator=lambda info: audio_proxy.compute_gain_db(info.get('track_lufs'), target_lufs=-23.0),
        )
        try:
            ready = proxy_pre.prebuffer('normDIR0002')
            self.assertTrue(ready.wait(timeout=5.0))
            body = self._serve_and_fetch(proxy_pre, 'normDIR0002')
            self.assertEqual(len(body), len(raw))
            self.assertEqual(_read_opus_gain_q78(body), int(round(-15.0 * 256.0)))
        finally:
            proxy_pre.close()


if __name__ == '__main__':
    unittest.main()
