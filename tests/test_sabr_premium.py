# -*- coding: utf-8 -*-
import base64
import http.client
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
sys.path.insert(0, str(Path(__file__).parents[1] / 'resources' / 'lib'))

import audio_proxy  # noqa: E402
import innertube  # noqa: E402
import oauth  # noqa: E402
import store as store_mod  # noqa: E402


_NETWORK_GUARD = mock.patch(
    'urllib.request.urlopen',
    side_effect=AssertionError('unexpected network access in sabr/premium tests'),
)


def setUpModule():
    _NETWORK_GUARD.start()


def tearDownModule():
    _NETWORK_GUARD.stop()


def _ump_varint(val):
    if val < 0x80:
        return bytes([val])
    if val < 0x4000:
        return bytes([0x80 | (val & 0x3F), (val >> 6) & 0xFF])
    if val < 0x200000:
        return bytes([0xC0 | (val & 0x1F), (val >> 5) & 0xFF, (val >> 13) & 0xFF])
    if val < 0x10000000:
        return bytes([0xE0 | (val & 0x0F), (val >> 4) & 0xFF, (val >> 12) & 0xFF, (val >> 20) & 0xFF])
    return bytes([0xF0, val & 0xFF, (val >> 8) & 0xFF, (val >> 16) & 0xFF, (val >> 24) & 0xFF])


def _ump_part(ptype, body):
    return _ump_varint(ptype) + _ump_varint(len(body)) + body


def _pb_varint(val):
    out = bytearray()
    val = int(val)
    while val > 0x7F:
        out.append((val & 0x7F) | 0x80)
        val >>= 7
    out.append(val)
    return bytes(out)


def _pb_field_varint(field_num, val):
    return _pb_varint((field_num << 3) | 0) + _pb_varint(val)


def _pb_field_bytes(field_num, data):
    return _pb_varint((field_num << 3) | 2) + _pb_varint(len(data)) + data


class SabrProtocolTests(unittest.TestCase):
    def test_ump_varint_roundtrip_all_widths(self):
        import sabr
        for val in (0, 1, 127, 128, 16383, 16384, 2097151, 2097152, 268435455, 300000000):
            raw = _ump_varint(val)
            decoded, next_pos = sabr.ump_read_varint(raw, 0)
            self.assertEqual(decoded, val)
            self.assertEqual(next_pos, len(raw))

    def test_demux_ump_filters_target_itag_and_extracts_cookie_and_redirect(self):
        import sabr
        hdr_774 = (
            _pb_field_varint(1, 1)
            + _pb_field_varint(3, 774)
            + _pb_field_varint(8, 1)
            + _pb_field_varint(9, 0)
            + _pb_field_varint(11, 0)
            + _pb_field_varint(12, 0)
        )
        hdr_other = (
            _pb_field_varint(1, 2)
            + _pb_field_varint(3, 251)
            + _pb_field_varint(8, 0)
            + _pb_field_varint(9, 1)
        )
        cookie_msg = _pb_field_bytes(7, b'cookie-xyz')
        redir_msg = _pb_field_bytes(1, b'https://rr2.googlevideo.com/videoplayback?expire=9999&id=abc')
        packet = (
            _ump_part(20, hdr_774)
            + _ump_part(20, hdr_other)
            + _ump_part(21, _ump_varint(1) + b'INIT774BYTES')
            + _ump_part(21, _ump_varint(2) + b'WRONG251BYTES')
            + _ump_part(35, cookie_msg)
            + _ump_part(42, redir_msg)
        )
        res = sabr.demux_ump(packet, target_itag=774)
        self.assertEqual(len(res['segments']), 1)
        self.assertTrue(res['segments'][0]['is_init'])
        self.assertEqual(res['segments'][0]['data'], b'INIT774BYTES')
        self.assertEqual(res['playback_cookie'], b'cookie-xyz')
        self.assertTrue(res['redirect_url'].startswith('https://rr2.googlevideo.com/videoplayback?'))

    def test_sabr_fetcher_follows_redirect_and_assembles_track(self):
        import sabr
        calls = []

        def fake_post(url, body, headers, timeout):
            calls.append(url)
            if len(calls) == 1:
                # Redirect first
                redir = _pb_field_bytes(1, b'https://rr9.googlevideo.com/videoplayback?id=ok&expire=9999')
                return 200, _ump_part(42, redir)
            if len(calls) == 2:
                # Init + seg 1
                h0 = _pb_field_varint(1, 0) + _pb_field_varint(3, 774) + _pb_field_varint(8, 1)
                h1 = (
                    _pb_field_varint(1, 1) + _pb_field_varint(3, 774)
                    + _pb_field_varint(9, 1) + _pb_field_varint(11, 0) + _pb_field_varint(12, 5000)
                )
                return 200, (
                    _ump_part(20, h0)
                    + _ump_part(21, _ump_varint(0) + b'WEBM_INIT_')
                    + _ump_part(20, h1)
                    + _ump_part(21, _ump_varint(1) + b'AUDIO_PART_1_')
                    + _ump_part(35, _pb_field_bytes(7, b'ck1'))
                )
            if len(calls) == 3:
                # Seg 2 reaches duration (10000 ms)
                h2 = (
                    _pb_field_varint(1, 2) + _pb_field_varint(3, 774)
                    + _pb_field_varint(9, 2) + _pb_field_varint(11, 5000) + _pb_field_varint(12, 5000)
                )
                return 200, _ump_part(20, h2) + _ump_part(21, _ump_varint(2) + b'AUDIO_PART_2')
            return 200, b''

        desc = {
            'sabr_url': 'https://rr1.googlevideo.com/videoplayback?n=deciphered',
            'ustreamer_config': base64.b64encode(b'U' * 32).decode('ascii'),
            'itag': 774,
            'last_modified': 1700000000000000,
            'xtags': '',
            'duration': 10,
            'client_version': '7.20261202.16.00',
            'hl': 'en',
            'gl': 'US',
            'headers': {'User-Agent': 'TestTV'},
        }
        streamed_chunks = []
        data = sabr.fetch_sabr_audio(desc, post_fn=fake_post, on_chunk=streamed_chunks.append)
        # When on_chunk is provided, fetch_sabr_audio avoids duplicating the track buffer and returns b''.
        self.assertEqual(data, b'')
        self.assertEqual(b''.join(streamed_chunks), b'WEBM_INIT_AUDIO_PART_1_AUDIO_PART_2')
        self.assertGreaterEqual(len(streamed_chunks), 2)
        self.assertTrue(calls[1].startswith('https://rr9.googlevideo.com/videoplayback?'))

        # Without on_chunk, fetch_sabr_audio assembles and returns the full audio bytes.
        calls.clear()
        full_data = sabr.fetch_sabr_audio(desc, post_fn=fake_post)
        self.assertEqual(full_data, b'WEBM_INIT_AUDIO_PART_1_AUDIO_PART_2')

    def test_sabr_fetcher_raises_on_http_403(self):
        import sabr
        desc = {
            'sabr_url': 'https://rr1.googlevideo.com/videoplayback?n=bad',
            'ustreamer_config': base64.b64encode(b'U' * 32).decode('ascii'),
            'itag': 774,
            'last_modified': 0,
            'duration': 10,
        }
        with self.assertRaises(sabr.SabrError):
            sabr.fetch_sabr_audio(desc, post_fn=lambda u, b, h, t: (403, b''))

    def test_sabr_fetcher_retries_one_transient_connection_failure_per_request(self):
        import http.client
        import sabr
        desc = {
            'sabr_url': 'https://rr1.googlevideo.com/videoplayback?n=ok',
            'ustreamer_config': base64.b64encode(b'U' * 32).decode('ascii'),
            'itag': 774,
            'duration': 5,
        }
        init = _pb_field_varint(1, 0) + _pb_field_varint(3, 774) + _pb_field_varint(8, 1)
        seg = (
            _pb_field_varint(1, 1) + _pb_field_varint(3, 774) + _pb_field_varint(9, 1)
            + _pb_field_varint(11, 0) + _pb_field_varint(12, 5000)
        )
        reply = (
            _ump_part(20, init) + _ump_part(21, _ump_varint(0) + b'INIT_')
            + _ump_part(20, seg) + _ump_part(21, _ump_varint(1) + b'AUDIO')
        )
        calls = []

        def flaky_post(url, body, headers, timeout):
            calls.append(url)
            if len(calls) == 1:
                # A fresh connection reset or timeout: the same rn request is safe to send again.
                raise ConnectionResetError('reset by peer')
            return 200, reply

        self.assertEqual(sabr.fetch_sabr_audio(desc, post_fn=flaky_post), b'INIT_AUDIO')
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])

        # A second consecutive failure of the same request fails the download.
        calls.clear()

        def dead_post(url, body, headers, timeout):
            calls.append(url)
            raise http.client.RemoteDisconnected('gone')

        with self.assertRaises(sabr.SabrError):
            sabr.fetch_sabr_audio(desc, post_fn=dead_post)
        self.assertEqual(len(calls), 2)


class JsSolverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_persistent_qjs_daemon_solves_n_and_deciphers_urls(self):
        import js_solver
        solver = js_solver.YouTubeJsSolver(addon_path=ROOT, profile_dir=self.tmp.name)
        self.assertTrue(solver.has_qjs_binary(), 'bundled qjs binary should exist for host arch')
        # Synthetic preprocessed script (same contract as yt-dlp-ejs preprocessed_player)
        synthetic_pre = (
            '_result.n = function(v) { return "SOLVED_" + v; };\n'
            '_result.sig = function(s) { return s.split("").reverse().join(""); };\n'
        )
        solver.load_preprocessed_for_test('test1234', synthetic_pre)
        try:
            self.assertEqual(solver.solve_n('abc123'), 'SOLVED_abc123')
            self.assertEqual(solver.solve_sig('hello'), 'olleh')
            out = solver.decipher_url('https://rr1.googlevideo.com/videoplayback?itag=774&n=abc123&expire=999')
            self.assertIn('n=SOLVED_abc123', out)
            self.assertIn('itag=774', out)
            self.assertIn('expire=999', out)
            # URL without n= is untouched
            plain = 'https://rr1.googlevideo.com/videoplayback?itag=251&expire=999'
            self.assertEqual(solver.decipher_url(plain), plain)
        finally:
            solver.close()

    def test_solver_extracts_and_caches_tv_client_version(self):
        import js_solver
        store = store_mod.Store(self.tmp.name)
        tv_html = (
            '{"INNERTUBE_CLIENT_VERSION":"7.20261202.16.00",'
            '"jsUrl":"/s/player/abc12345/tv-player-ias.vflset/tv-player-ias.js"}'
        )
        # Pre-seed preprocessed file so _discover_tv_player skips QuickJS preprocess.
        ejs_dir = os.path.join(self.tmp.name, 'ejs')
        os.makedirs(ejs_dir, exist_ok=True)
        with open(os.path.join(ejs_dir, 'preprocessed_abc12345.js'), 'w', encoding='utf-8') as fh:
            fh.write('_result.n = function(v) { return v; };')

        def fake_fetch(url):
            if url.endswith('/tv'):
                return tv_html
            return 'signatureTimestamp:20999'

        solver = js_solver.YouTubeJsSolver(
            addon_path=ROOT, profile_dir=self.tmp.name, store=store, fetcher=fake_fetch,
        )
        self.assertEqual(solver.get_client_version(), '7.20261202.16.00')
        self.assertEqual(solver.get_sts(), 20999)
        meta = store.get_kv('tv_player_meta')
        self.assertEqual(meta.get('client_version'), '7.20261202.16.00')


class BuiltinOAuthAndInnertubePremiumTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = store_mod.Store(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_builtin_tv_oauth_works_without_custom_gcp_credentials(self):
        calls = []

        def fake_post(url, fields):
            calls.append((url, dict(fields)))
            return {
                'device_code': 'dc1',
                'user_code': 'ABCD-EFGH',
                'verification_url': 'https://www.google.com/device',
                'expires_in': 1800,
                'interval': 5,
            }

        mgr = oauth.OAuthManager(self.store, post_form=fake_post, allow_builtin=True)
        self.assertTrue(mgr.is_configured())
        self.assertEqual(mgr.client_mode(), 'builtin_tv')
        flow = mgr.start_device_flow()
        self.assertEqual(flow['user_code'], 'ABCD-EFGH')
        self.assertEqual(calls[0][1]['client_id'], oauth.BUILTIN_TV_CLIENT_ID)

    def test_innertube_drops_dead_android_vr_and_prefers_256k_over_standard(self):
        self.assertNotIn('android_vr', innertube.PLAYER_CLIENT_ORDER)
        self.store.save_oauth({
            'access_token': 'tv-tok',
            'refresh_token': 'tv-ref',
            'expires_at': 9999999999.0,
        })
        mgr = oauth.OAuthManager(self.store, allow_builtin=True)

        def fake_opener(url, data, headers, timeout):
            body = json.loads(data.decode('utf-8'))
            cname = body['context']['client']['clientName']
            if cname == 'TVHTML5':
                self.assertEqual(headers.get('Authorization'), 'Bearer tv-tok')
                self.assertIn('music.youtube.com/youtubei/v1/player', url)
                self.assertIn('key=', url)
                self.assertEqual(headers.get('Origin'), 'https://music.youtube.com')
                self.assertEqual(headers.get('X-Origin'), 'https://music.youtube.com')
                self.assertEqual(body['context']['client'].get('deviceMake'), 'Samsung')
                self.assertEqual(body['context']['client'].get('deviceModel'), 'SmartTV')
                self.assertEqual(body['context']['client'].get('clientVersion'), '7.20261202.16.00')
                return json.dumps({
                    'playabilityStatus': {'status': 'OK'},
                    'playerConfig': {
                        'mediaCommonConfig': {
                            'mediaUstreamerRequestConfig': {
                                'videoPlaybackUstreamerConfig': base64.b64encode(b'U' * 32).decode('ascii'),
                            }
                        }
                    },
                    'streamingData': {
                        'serverAbrStreamingUrl': 'https://rr1.googlevideo.com/videoplayback?n=rawN&expire=9999',
                        'adaptiveFormats': [
                            {'itag': 251, 'mimeType': 'audio/webm; codecs="opus"', 'bitrate': 160000, 'approxDurationMs': '210000'},
                            {'itag': 774, 'mimeType': 'audio/webm; codecs="opus"', 'bitrate': 256000, 'contentLength': '11871389', 'lastModified': '1700000000000000', 'approxDurationMs': '210000'},
                            {'itag': 141, 'mimeType': 'audio/mp4; codecs="mp4a.40.2"', 'bitrate': 256000, 'contentLength': '10868071', 'lastModified': '1700000000000000', 'approxDurationMs': '210000'},
                        ],
                    },
                }).encode('utf-8')
            return json.dumps({
                'playabilityStatus': {'status': 'OK'},
                'streamingData': {
                    'adaptiveFormats': [
                        {'itag': 251, 'url': 'https://rr1.googlevideo.com/std251', 'mimeType': 'audio/webm; codecs="opus"', 'bitrate': 160000, 'approxDurationMs': '210000'},
                    ],
                },
            }).encode('utf-8')

        class _FakeSolver(object):
            def get_sts(self):
                return 20788

            def get_client_version(self):
                return '7.20261202.16.00'

            def decipher_url(self, u):
                return u.replace('n=rawN', 'n=solvedN')

        client = innertube.YTMClient(oauth=mgr, opener=fake_opener)
        opus_info = client.resolve_audio_stream('khnokW3Mw24', preferred_codec='opus', js_solver=_FakeSolver(), allow_sabr=True)
        self.assertEqual(opus_info['transport'], 'sabr')
        self.assertEqual(opus_info['itag'], 774)
        self.assertEqual(opus_info['tier'], 'premium_256k')
        self.assertEqual(opus_info['content_length'], 11871389)
        self.assertIn('n=solvedN', opus_info['sabr_url'])

        aac_info = client.resolve_audio_stream('khnokW3Mw24', preferred_codec='aac', js_solver=_FakeSolver(), allow_sabr=True)
        self.assertEqual(aac_info['transport'], 'sabr')
        self.assertEqual(aac_info['itag'], 141)
        self.assertEqual(aac_info['tier'], 'premium_256k')
        self.assertEqual(aac_info['content_length'], 10868071)

    def test_probe_premium_audio_distinguishes_premium_standard_and_unknown(self):
        self.store.save_oauth({
            'access_token': 'tv-tok',
            'refresh_token': 'tv-ref',
            'expires_at': 9999999999.0,
        })
        mgr = oauth.OAuthManager(self.store, allow_builtin=True)

        prem_client = innertube.YTMClient(
            oauth=mgr,
            opener=lambda u, d, h, t: json.dumps({
                'playabilityStatus': {'status': 'OK'},
                'streamingData': {'adaptiveFormats': [
                    {'itag': 251, 'mimeType': 'audio/webm; codecs="opus"', 'bitrate': 160000},
                    {'itag': 774, 'mimeType': 'audio/webm; codecs="opus"', 'bitrate': 309000},
                ]},
            }).encode('utf-8'),
        )
        self.assertEqual(prem_client.probe_premium_audio(), 'yes')

        std_client = innertube.YTMClient(
            oauth=mgr,
            opener=lambda u, d, h, t: json.dumps({
                'playabilityStatus': {'status': 'OK'},
                'streamingData': {'adaptiveFormats': [
                    {'itag': 251, 'mimeType': 'audio/webm; codecs="opus"', 'bitrate': 160000},
                    {'itag': 140, 'mimeType': 'audio/mp4; codecs="mp4a.40.2"', 'bitrate': 131000},
                ]},
            }).encode('utf-8'),
        )
        self.assertEqual(std_client.probe_premium_audio(), 'no')

        err_client = innertube.YTMClient(
            oauth=mgr,
            opener=lambda u, d, h, t: json.dumps({
                'playabilityStatus': {'status': 'UNPLAYABLE'},
            }).encode('utf-8'),
        )
        self.assertEqual(err_client.probe_premium_audio(), 'unknown')


class AudioProxySabrAndFallbackTests(unittest.TestCase):
    def test_proxy_serves_sabr_with_ranges_and_falls_back_on_sabr_error(self):
        import sabr
        recorded = []
        sabr_payload = b'0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ'

        def sabr_resolver(vid):
            if vid == 'sabrOK00001':
                return {
                    'transport': 'sabr',
                    'sabr_url': 'https://rr1.googlevideo.com/videoplayback?n=ok',
                    'ustreamer_config': base64.b64encode(b'U' * 32).decode('ascii'),
                    'itag': 774,
                    'bitrate': 256000,
                    'mime': 'audio/webm',
                    'duration': 10,
                    'tier': 'premium_256k',
                    'headers': {'User-Agent': 'TestTV'},
                }
            return {
                'transport': 'sabr',
                'sabr_url': 'https://rr1.googlevideo.com/videoplayback?n=fail',
                'ustreamer_config': base64.b64encode(b'U' * 32).decode('ascii'),
                'itag': 774,
                'bitrate': 256000,
                'mime': 'audio/webm',
                'duration': 10,
                'tier': 'premium_256k',
                'headers': {'User-Agent': 'TestTV'},
            }

        def fallback_resolver(vid):
            return {
                'url': 'https://rr1.googlevideo.com/fallback/' + vid,
                'mime': 'audio/webm',
                'itag': 251,
                'bitrate': 160000,
                'duration': 10,
                'tier': 'standard',
                'headers': {'User-Agent': 'StdUA'},
            }

        def fake_sabr_fetch(desc, cancel_event=None):
            if 'n=fail' in desc['sabr_url']:
                raise sabr.SabrError('SABR 403')
            return sabr_payload

        fallback_body = b'FALLBACK_STANDARD_OPUS_251'

        class _FakeUpstreamResp(object):
            status = 206

            def __init__(self, data, start, end):
                self._buf = io.BytesIO(data[start:end + 1])
                self.headers = {'Content-Range': 'bytes %d-%d/%d' % (start, end, len(data))}

            def read(self, n=-1):
                return self._buf.read(n)

            def close(self):
                pass

        def fake_opener(req):
            spec = audio_proxy.parse_range(req.get_header('Range'))
            start, end = audio_proxy.satisfy(spec, len(fallback_body))
            return _FakeUpstreamResp(fallback_body, start, end)

        proxy = audio_proxy.AudioProxyManager(
            resolver=sabr_resolver,
            fallback_resolver=fallback_resolver,
            sabr_fetcher=fake_sabr_fetch,
            upstream_opener=fake_opener,
            on_stream_resolved=lambda vid, info: recorded.append((vid, info.get('itag'), info.get('tier'))),
        )

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                proxy.serve_request(self, self.path.split('/')[-1])

            def do_HEAD(self):
                proxy.serve_request(self, self.path.split('/')[-1])

        srv = HTTPServer(('127.0.0.1', 0), _Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            conn = http.client.HTTPConnection('127.0.0.1', srv.server_address[1], timeout=5)
            # 1. Full GET on SABR track
            conn.request('GET', '/audio/sabrOK00001')
            r1 = conn.getresponse()
            self.assertEqual(r1.status, 200)
            self.assertEqual(r1.getheader('Content-Type'), 'audio/webm')
            self.assertEqual(r1.read(), sabr_payload)

            # 2. Range seek on cached SABR track
            conn.request('GET', '/audio/sabrOK00001', headers={'Range': 'bytes=10-19'})
            r2 = conn.getresponse()
            self.assertEqual(r2.status, 206)
            self.assertEqual(r2.getheader('Content-Range'), 'bytes 10-19/%d' % len(sabr_payload))
            self.assertEqual(r2.read(), sabr_payload[10:20])

            # 3. SABR failure transparently falls back to standard resolver
            conn.request('GET', '/audio/sabrFAIL001')
            r3 = conn.getresponse()
            self.assertEqual(r3.status, 200)
            self.assertEqual(r3.read(), fallback_body)
            conn.close()

            self.assertIn(('sabrOK00001', 774, 'premium_256k'), recorded)
            self.assertIn(('sabrFAIL001', 251, 'standard'), recorded)
        finally:
            srv.shutdown()
            srv.server_close()
            proxy.close()

    def test_proxy_streams_sabr_progressively_before_download_completes(self):
        chunk1 = b'CHUNK_ONE_HEADER_'
        chunk2 = b'CHUNK_TWO_PAYLOAD'
        full_body = chunk1 + chunk2
        allow_chunk2 = threading.Event()
        chunk2_released = threading.Event()

        def sabr_resolver(vid):
            return {
                'transport': 'sabr',
                'sabr_url': 'https://rr1.googlevideo.com/videoplayback?n=prog',
                'ustreamer_config': base64.b64encode(b'U' * 32).decode('ascii'),
                'itag': 774,
                'bitrate': 309000,
                'mime': 'audio/webm',
                'duration': 10,
                'content_length': len(full_body),
                'tier': 'premium_256k',
                'headers': {'User-Agent': 'TestTV'},
            }

        def progressive_fetch(desc, cancel_event=None, on_chunk=None):
            if on_chunk is not None:
                on_chunk(chunk1)
            allow_chunk2.wait(timeout=5.0)
            chunk2_released.set()
            if on_chunk is not None:
                on_chunk(chunk2)
            return full_body

        proxy = audio_proxy.AudioProxyManager(
            resolver=sabr_resolver,
            sabr_fetcher=progressive_fetch,
        )

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                proxy.serve_request(self, self.path.split('/')[-1])

            def do_HEAD(self):
                proxy.serve_request(self, self.path.split('/')[-1])

        srv = HTTPServer(('127.0.0.1', 0), _Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            conn = http.client.HTTPConnection('127.0.0.1', srv.server_address[1], timeout=5)
            conn.request('GET', '/audio/progSABR001')
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            self.assertEqual(int(resp.getheader('Content-Length')), len(full_body))
            # First chunk MUST arrive before chunk 2 is unblocked.
            first = resp.read(len(chunk1))
            self.assertEqual(first, chunk1)
            self.assertFalse(chunk2_released.is_set())
            allow_chunk2.set()
            rest = resp.read()
            self.assertEqual(rest, chunk2)

            # Subsequent Range seek serves straight from RAM cache.
            conn.request('GET', '/audio/progSABR001', headers={'Range': 'bytes=6-16'})
            r2 = conn.getresponse()
            self.assertEqual(r2.status, 206)
            self.assertEqual(r2.read(), full_body[6:17])
            conn.close()
        finally:
            allow_chunk2.set()
            srv.shutdown()
            srv.server_close()
            proxy.close()


if __name__ == '__main__':
    unittest.main()
