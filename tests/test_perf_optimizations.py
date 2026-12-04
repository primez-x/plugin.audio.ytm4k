# -*- coding: utf-8 -*-
"""Regression and failure-mode tests for YTM4K v0.4.4 performance optimizations."""

import base64
import gzip
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
import importlib
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from xml.etree import ElementTree

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
LIB_DIR = os.path.join(ROOT, 'resources', 'lib')
if LIB_DIR not in sys.path:
    sys.path.insert(0, LIB_DIR)

import audio_proxy  # noqa: E402
import dash  # noqa: E402
import http_pool  # noqa: E402
import js_solver  # noqa: E402
import kodi_bridge  # noqa: E402
import lounge  # noqa: E402
import store as store_mod  # noqa: E402
import webcast  # noqa: E402
from tests.test_plugin import _FakeClient, _FakeOAuth, _install_kodi_stubs  # noqa: E402


class HttpPoolTests(unittest.TestCase):
    def test_pool_reuses_connection_decompresses_gzip_and_never_retries_non_idempotent_post(self):
        seen_ports = []
        post_hits = []

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                seen_ports.append(self.client_address[1])
                raw = json.dumps({'ok': True, 'path': self.path}).encode('utf-8')
                if 'gzip' in (self.headers.get('Accept-Encoding') or '').lower():
                    body = gzip.compress(raw)
                    self.send_response(200)
                    self.send_header('Content-Encoding', 'gzip')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(200)
                    self.send_header('Content-Length', str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

            def do_POST(self):
                length = int(self.headers.get('Content-Length') or '0')
                body = self.rfile.read(length)
                post_hits.append(body)
                # Drop connection abruptly after receiving POST bytes to verify zero duplicate write retry.
                self.close_connection = True
                self.connection.close()

        srv = ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
        srv.daemon_threads = True
        t = threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        t.start()
        pool = http_pool.HTTPPool()
        base = 'http://127.0.0.1:%d' % srv.server_address[1]
        try:
            st1, _h1, raw1 = pool.request('GET', base + '/one', accept_gzip=True)
            st2, _h2, raw2 = pool.request('GET', base + '/two', accept_gzip=True)
            self.assertEqual(st1, 200)
            self.assertEqual(st2, 200)
            self.assertEqual(json.loads(raw1)['path'], '/one')
            self.assertEqual(json.loads(raw2)['path'], '/two')
            # Both GET requests reused the same TCP client port.
            self.assertEqual(len(seen_ports), 2)
            self.assertEqual(seen_ports[0], seen_ports[1])

            # Non-idempotent POST must fail after one attempt when server disconnects after bytes sent.
            with self.assertRaises(Exception):
                pool.request('POST', base + '/mutate', body=b'{"like":true}', idempotent=False)
            self.assertEqual(len(post_hits), 1)
        finally:
            pool.close()
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2.0)


class SabrMemoryAndPrebufferGateTests(unittest.TestCase):
    def test_sabr_prebuffer_pauses_at_cap_and_resumes_on_playback_demand_with_single_buffer(self):
        chunks = [b'A' * 1024, b'B' * 1024, b'C' * 1024, b'D' * 1024]
        full = b''.join(chunks)
        emitted = []
        paused_reached = threading.Event()

        def sabr_resolver(vid):
            return {
                'transport': 'sabr',
                'sabr_url': 'https://rr1.googlevideo.com/videoplayback?n=gate',
                'ustreamer_config': base64.b64encode(b'U' * 32).decode('ascii'),
                'itag': 774,
                'bitrate': 256000,
                'mime': 'audio/webm',
                'duration': 10,
                'content_length': len(full),
                'tier': 'premium_256k',
                'headers': {'User-Agent': 'TestTV'},
            }

        def chunked_fetch(desc, cancel_event=None, on_chunk=None):
            for idx, part in enumerate(chunks):
                emitted.append(idx)
                if idx == 1:
                    paused_reached.set()
                on_chunk(part)
            return b''

        proxy = audio_proxy.AudioProxyManager(
            resolver=sabr_resolver,
            sabr_fetcher=chunked_fetch,
            prebuffer_bytes=2048,
            sabr_prebuffer_bytes=2048,
            max_cache_bytes=6000,
        )

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                proxy.serve_request(self, self.path.split('/')[-1])

        srv = HTTPServer(('127.0.0.1', 0), _Handler)
        t = threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        t.start()
        try:
            ready = proxy.prebuffer('gateSABR001')
            self.assertTrue(ready.wait(timeout=5.0))
            self.assertTrue(paused_reached.wait(timeout=5.0))
            time.sleep(0.05)
            # Producer paused at 2048 bytes (chunks 0 and 1); chunks 2 and 3 have not emitted yet.
            self.assertEqual(emitted, [0, 1])
            self.assertEqual(proxy.cached_bytes(), 2048)

            # Active GET signals demand, unpauses producer, and streams the complete file.
            with urllib.request.urlopen('http://127.0.0.1:%d/audio/gateSABR001' % srv.server_address[1], timeout=5) as resp:
                self.assertEqual(resp.read(), full)
            self.assertEqual(emitted, [0, 1, 2, 3])
            track = proxy._tracks['gateSABR001']
            # Wait briefly for finalization to transfer single bytearray to track.head and clear sabr_buf.
            deadline = time.monotonic() + 2.0
            while track.sabr_buf is not None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertIsNone(track.sabr_buf)
            self.assertEqual(len(track.head), len(full))
            self.assertEqual(proxy.cached_bytes(), len(full))
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2.0)
            proxy.close()


class SyncLibraryAndPluginOptimizationsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self._tmp.cleanup()

    def test_targeted_sync_optimistic_like_delta_sync_and_swr_catalog(self):
        settings = {
            'webcast_enabled': False,
            'lan_discovery': False,
            'lounge_enabled': False,
            'dial_enabled': False,
            'playback_mode': 'video_when_available',
        }
        addon, xbmc, xbmcgui, xbmcplugin, xbmcvfs = _install_kodi_stubs(self._tmp.name, settings)
        builtins = []
        xbmc.executebuiltin = lambda cmd: builtins.append(cmd)
        sys.modules.pop('service', None)
        sys.modules.pop('plugin', None)
        service_mod = importlib.import_module('service')
        plugin_mod = importlib.import_module('plugin')

        liked_calls = []
        album_calls = []
        playlist_calls = []

        class _SmartClient(_FakeClient):
            def get_liked_songs(self, limit=100, stop_ids=None):
                liked_calls.append((limit, stop_ids))
                return [
                    {'video_id': 'new00000001', 'title': 'New Song', 'artist': 'Artist', 'duration': 180},
                    {'video_id': 'old00000001', 'title': 'Old 1', 'artist': 'Artist', 'duration': 180},
                ]

            def get_library_albums(self, limit=50):
                album_calls.append(limit)
                return [{'id': 'MPRE1', 'title': 'Fresh Album'}]

            def get_library_playlists(self, limit=50):
                return []

            def get_library_artists(self, limit=50):
                return []

            def get_playlist(self, pid, limit=2000):
                playlist_calls.append(pid)
                return {'playlist': {'id': pid, 'title': 'Updated PL'}, 'tracks': [
                    {'video_id': 'pl000000001', 'title': 'Fresh Track', 'artist': 'A', 'duration': 120}
                ]}

            def rate_song(self, vid, rating='LIKE'):
                return True

        st = store_mod.Store(self._tmp.name)
        home = xbmcgui.Window(10000)
        client = _SmartClient()
        oauth = _FakeOAuth(signed_in=True)
        svc = service_mod.YTMService(
            addon=addon, xbmc_mod=xbmc, xbmcgui_mod=xbmcgui, xbmcvfs_mod=xbmcvfs,
            store=st, oauth=oauth, client=client, home_win=home, sync_workers=True,
        )
        plug = plugin_mod.YTMPlugin(
            addon=addon, xbmc_mod=xbmc, xbmcgui_mod=xbmcgui, xbmcplugin_mod=xbmcplugin,
            xbmcvfs_mod=xbmcvfs, store=st, oauth=oauth, client=client, home_win=home,
        )
        try:
            now = time.time()
            # Seed complete liked cache and stale albums cache.
            st.cache_set('lib:liked', {
                'tracks': [{'type': 'track', 'video_id': 'old00000001', 'title': 'Old 1', 'artist': 'Artist', 'album': '', 'duration': 180, 'thumbnail': ''}],
                'complete': True,
                'full_synced_at': now - 100.0,
            }, ttl=3600, now=now)
            st.cache_set('lib:albums', [{'id': 'MPRE0', 'title': 'Stale Album'}], ttl=60, now=now - 500.0)

            # Opening stale albums emits targeted SyncLibrary with keys=['lib:albums'] and force=False.
            plug.dispatch('plugin://plugin.audio.ytm4k/albums', 1)
            self.assertTrue(builtins)
            sync_cmd = [c for c in builtins if 'SyncLibrary' in c][-1]
            self.assertIn('"keys":["lib:albums"]', sync_cmd)
            self.assertIn('"force":false', sync_cmd)

            # Service executes targeted sync for lib:albums ONLY without re-downloading lib:liked!
            payload_json = sync_cmd.split('SyncLibrary,', 1)[1].rstrip(')')
            svc.handle_notification('plugin.audio.ytm4k', 'Other.SyncLibrary', payload_json)
            self.assertEqual(len(album_calls), 1)
            self.assertEqual(liked_calls, [])

            # Liking a track patches lib:liked optimistically with ZERO SyncLibrary notification.
            builtins.clear()
            plug.dispatch('plugin://plugin.audio.ytm4k/rate', 1, '?video_id=lik00000001&title=Liked+Now&artist=Art&rating=LIKE')
            self.assertFalse(any('SyncLibrary' in c for c in builtins))
            patched, _ = st.cache_get_stale('lib:liked')
            self.assertEqual(patched['tracks'][0]['video_id'], 'lik00000001')

            # Video-mode liked directory freezes the listed order in a compact listctx snapshot.
            xbmcplugin.entries.clear()
            plug.dispatch('plugin://plugin.audio.ytm4k/liked', 1)
            first_url = xbmcplugin.entries[0][0]
            self.assertIn('ctx=listctx%3Aliked%3A', first_url)
            self.assertIn('video_id=lik00000001', first_url)

            # Incremental delta sync passes stop_ids when lib:liked is stale within reconcile window.
            st.cache_set('lib:liked', {
                'tracks': [
                    {'type': 'track', 'video_id': 'old00000001', 'title': 'Old 1', 'artist': 'Artist', 'album': '', 'duration': 180, 'thumbnail': ''},
                    {'type': 'track', 'video_id': 'old00000002', 'title': 'Old 2', 'artist': 'Artist', 'album': '', 'duration': 180, 'thumbnail': ''},
                ],
                'complete': True,
                'full_synced_at': now - 300.0,
            }, ttl=60, now=now - 500.0)
            svc.ctrl.sync_library(keys=['lib:liked'], force=False, now=now)
            self.assertEqual(len(liked_calls), 1)
            self.assertIsNotNone(liked_calls[0][1])
            merged, _ = st.cache_get_stale('lib:liked')
            self.assertEqual([t['video_id'] for t in merged['tracks']], ['new00000001', 'old00000001', 'old00000002'])

            # Stale cloud playlist serves cached tracks immediately without blocking on network.
            st.cache_set('playlist:PLstale', {
                'playlist': {'id': 'PLstale', 'title': 'Cached PL'},
                'tracks': [{'type': 'track', 'video_id': 'old00000009', 'title': 'Cached Track', 'artist': 'A', 'album': '', 'duration': 100, 'thumbnail': ''}],
            }, ttl=60, now=now - 500.0)
            builtins.clear()
            xbmcplugin.entries.clear()
            plug.dispatch('plugin://plugin.audio.ytm4k/playlist/PLstale', 1)
            self.assertEqual(playlist_calls, [])
            self.assertEqual(len(xbmcplugin.entries), 1)
            self.assertTrue(any('playlist:PLstale' in c for c in builtins))

            # Unchanged digest skips value_json rewrite (returns False).
            self.assertFalse(st.cache_set('lib:albums', [{'id': 'MPRE1', 'title': 'Fresh Album'}], ttl=3600, now=now + 10))
        finally:
            st.close()

    def test_addon_xml_reuselanguageinvoker_and_lazy_plugin_imports(self):
        tree = ElementTree.parse(os.path.join(ROOT, 'addon.xml'))
        root = tree.getroot()
        self.assertEqual(root.attrib.get('version'), '0.4.4')
        meta = root.find(".//extension[@point='xbmc.addon.metadata']")
        self.assertIsNotNone(meta)
        reuse = meta.find('reuselanguageinvoker')
        self.assertIsNotNone(reuse)
        self.assertEqual((reuse.text or '').strip().lower(), 'true')

        # Re-importing plugin with cold modules removed must not eagerly import them.
        _install_kodi_stubs(self._tmp.name, {})
        cold_mods = ('qr', 'lounge', 'dash', 'discovery', 'lyrics')
        saved = {name: sys.modules.pop(name, None) for name in cold_mods}
        sys.modules.pop('plugin', None)
        try:
            importlib.import_module('plugin')
            for name in cold_mods:
                self.assertNotIn(name, sys.modules, '%s should be lazy-imported' % name)
        finally:
            for name, mod in saved.items():
                if mod is not None:
                    sys.modules[name] = mod

    def test_service_steady_ticks_avoid_jsonrpc_and_diff_next_track_and_skip_non_premium_sabr(self):
        settings = {
            'webcast_enabled': False,
            'lan_discovery': False,
            'lounge_enabled': False,
            'dial_enabled': False,
            'prebuffer_next': False,
            'autoplay_radio': False,
        }
        addon, xbmc, xbmcgui, _xp, xbmcvfs = _install_kodi_stubs(self._tmp.name, settings)
        rpc_log = []
        vid1 = '90bn6IuaNdc'
        vid2 = 'qz0W4XPCiQs'
        url1 = 'plugin://plugin.audio.ytm4k/play?video_id=%s&title=Song+1&artist=Art' % vid1
        url2 = 'plugin://plugin.audio.ytm4k/play?video_id=%s&title=Song+2&artist=Art' % vid2

        def fake_rpc(raw):
            req = json.loads(raw)
            method = req['method']
            rpc_log.append(method)
            if method == 'Application.GetProperties':
                return json.dumps({'result': {'volume': 75, 'muted': False}})
            if method == 'Player.GetActivePlayers':
                return json.dumps({'result': [{'playerid': 0, 'type': 'audio'}]})
            if method == 'Player.GetProperties':
                return json.dumps({'result': {'speed': 1, 'position': 0}})
            if method == 'Player.GetItem':
                return json.dumps({'result': {'item': {'title': 'Song 1', 'artist': ['Art'], 'file': url1}}})
            if method == 'Playlist.GetItems':
                return json.dumps({'result': {'items': [{'title': 'Song 2', 'artist': ['Art'], 'file': url2}]}})
            return json.dumps({'result': []})

        xbmc.executeJSONRPC = fake_rpc
        sys.modules.pop('service', None)
        service_mod = importlib.import_module('service')

        prop_writes = []
        home = xbmcgui.Window(10000)
        orig_set = home.setProperty

        def track_set(k, v):
            prop_writes.append((k, v))
            orig_set(k, v)

        home.setProperty = track_set

        class _Player(object):
            def __init__(self):
                self.t = 5.0

            def isPlaying(self):
                return True

            def getPlayingFile(self):
                return url1

            def getTime(self):
                return self.t

            def getTotalTime(self):
                return 200.0

        seen_allow_sabr = []

        class _AudioClient(_FakeClient):
            def resolve_audio_stream(self, video_id, preferred_codec='opus', js_solver=None, allow_sabr=False):
                seen_allow_sabr.append(allow_sabr)
                return super(_AudioClient, self).resolve_audio_stream(video_id, preferred_codec=preferred_codec)

        st = store_mod.Store(self._tmp.name)
        svc = service_mod.YTMService(
            addon=addon, xbmc_mod=xbmc, xbmcgui_mod=xbmcgui, xbmcvfs_mod=xbmcvfs,
            store=st, oauth=_FakeOAuth(signed_in=True), client=_AudioClient(),
            home_win=home, sync_workers=True,
        )
        try:
            player = _Player()
            svc.tick(player, now=1000.0)
            rpc_log.clear()
            prop_writes.clear()

            # Steady playback tick: ZERO JSON-RPC calls and ZERO NextTrack property writes!
            player.t = 6.0
            svc.tick(player, now=1001.0)
            self.assertEqual(rpc_log, [])
            self.assertEqual([k for k, _v in prop_writes if k.startswith('YTM4K.NextTrack')], [])

            # Cached brief state uses service snapshot with zero JSON-RPC.
            brief_title, _mode = svc.get_cached_brief_state()
            self.assertIn('Song 1', brief_title)
            self.assertEqual(rpc_log, [])

            # Non-Premium auth_profile skips TVHTML5 SABR.
            st.set_kv('auth_profile', {'status': 'valid', 'premium': 'no'})
            svc._resolve_audio(vid1)
            self.assertEqual(seen_allow_sabr, [False])
        finally:
            st.close()

    def test_play_tracks_fast_starts_large_playlist_immediately(self):
        addon, xbmc, xbmcgui, _xp, _vfs = _install_kodi_stubs(self._tmp.name, {})
        events = []

        class _RecPlayList(object):
            def __init__(self, pid):
                self.pid = pid

            def clear(self):
                events.append('clear')

            def add(self, url, li, index=-1):
                events.append(('add', url))

        class _RecPlayer(object):
            def play(self, pl, startpos=0):
                events.append(('play', startpos))

        xbmc.PlayList = _RecPlayList
        xbmc.Player = _RecPlayer
        tracks = [
            {'type': 'track', 'video_id': 'big%08d' % i, 'title': 'Track %d' % i, 'artist': 'Art', 'album': '', 'duration': 120, 'thumbnail': ''}
            for i in range(65)
        ]
        ok = kodi_bridge.play_tracks_fast(xbmc, xbmcgui, tracks, start_index=20, playback_mode='audio_only')
        self.assertTrue(ok)
        for thread in threading.enumerate():
            if thread.name == 'ytm4k-queue-fill':
                thread.join(5)
        play_pos = next(i for i, ev in enumerate(events) if isinstance(ev, tuple) and ev[0] == 'play')
        self.assertEqual(events[play_pos], ('play', 20))
        adds_before_play = [ev for ev in events[:play_pos] if isinstance(ev, tuple) and ev[0] == 'add']
        # Playback starts on the clicked track with the earlier tracks in place, so Previous works.
        self.assertEqual(len(adds_before_play), 21)
        self.assertIn('video_id=big00000020', adds_before_play[-1][1])
        # The background fill appends the rest in list order: no rotation of the queue.
        all_adds = [ev[1] for ev in events if isinstance(ev, tuple) and ev[0] == 'add']
        self.assertEqual(
            [url.split('video_id=', 1)[1][:11] for url in all_adds],
            ['big%08d' % i for i in range(65)],
        )

    def test_lounge_timeout_preserves_sid_and_webcast_library_gzip(self):
        st = store_mod.Store(self._tmp.name)
        try:
            recv = lounge.LoungeReceiver(
                st,
                http_request=lambda url, data=None, headers=None, timeout=30: (_ for _ in ()).throw(socket.timeout('idle')),
                http_stream=None,
            )
            recv.sid = 'VALID_SID'
            recv.connected = True
            self.assertEqual(recv.poll_once(timeout=75), [])
            self.assertEqual(recv.sid, 'VALID_SID')
            self.assertTrue(recv.connected)
        finally:
            st.close()

        class _BigLibCtrl(object):
            def get_status(self):
                return {'playing': False}

            def get_library(self):
                return {'liked_songs': [{'video_id': 'vid%08d' % i, 'title': 'Song %d' % i} for i in range(100)]}

        web_dir = os.path.join(ROOT, 'resources', 'web')
        srv = webcast.WebCastServer(_BigLibCtrl(), web_dir=web_dir, bind_address='127.0.0.1', port=0, device_uuid='u1')
        try:
            req = urllib.request.Request(
                'http://127.0.0.1:%d/api/library' % srv.port,
                headers={'Accept-Encoding': 'gzip'},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.headers.get('Content-Encoding'), 'gzip')
                decoded = json.loads(gzip.decompress(resp.read()))
                self.assertEqual(len(decoded['liked_songs']), 100)
        finally:
            srv.close()

    def test_js_solver_enforces_solve_timeout_and_dash_dir_helper(self):
        self.assertTrue(dash.default_manifest_dir(self._tmp.name))
        solver = js_solver.YouTubeJsSolver(addon_path=ROOT, profile_dir=self._tmp.name)
        if not solver.has_qjs_binary():
            self.skipTest('No bundled qjs binary for host arch')
        hung_script = '_result.n = function(v) { while (true) {} };\n'
        orig_timeout = js_solver.SOLVE_TIMEOUT
        js_solver.SOLVE_TIMEOUT = 0.2
        try:
            solver.load_preprocessed_for_test('hangtest1', hung_script)
            with self.assertRaises(js_solver.SolverError):
                solver.solve_n('abc')
        finally:
            js_solver.SOLVE_TIMEOUT = orig_timeout
            solver.close()


if __name__ == '__main__':
    unittest.main()
