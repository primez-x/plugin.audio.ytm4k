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
        notify_calls = []

        def fake_rpc(raw):
            req = json.loads(raw)
            if req.get('method') == 'JSONRPC.NotifyAll':
                notify_calls.append(req['params'])
                return json.dumps({'result': 'OK'})
            return json.dumps({'result': []})

        xbmc.executeJSONRPC = fake_rpc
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

            # Opening stale albums sends a targeted SyncLibrary with keys=['lib:albums'] and force=False.
            # The NotifyAll builtin splits its arguments on the commas inside JSON data, so Kodi drops the
            # announcement; JSON-RPC JSONRPC.NotifyAll carries the data as a real JSON object.
            plug.dispatch('plugin://plugin.audio.ytm4k/albums', 1)
            self.assertFalse([c for c in builtins if c.startswith('NotifyAll(')])
            self.assertEqual(notify_calls, [{
                'sender': 'plugin.audio.ytm4k',
                'message': 'SyncLibrary',
                'data': {'force': False, 'keys': ['lib:albums']},
            }])

            # Kodi delivers the announcement to Monitor.onNotification as 'Other.<message>' with data as a JSON string.
            # The service executes the targeted sync for lib:albums ONLY without re-downloading lib:liked.
            sent = notify_calls[-1]
            svc.handle_notification(sent['sender'], 'Other.' + sent['message'], json.dumps(sent['data']))
            self.assertEqual(len(album_calls), 1)
            self.assertEqual(liked_calls, [])

            # Liking a track patches lib:liked optimistically with ZERO SyncLibrary notification.
            builtins.clear()
            notify_calls.clear()
            plug.dispatch('plugin://plugin.audio.ytm4k/rate', 1, '?video_id=lik00000001&title=Liked+Now&artist=Art&rating=LIKE')
            self.assertFalse(any('SyncLibrary' in c for c in builtins))
            self.assertEqual(notify_calls, [])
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
            notify_calls.clear()
            xbmcplugin.entries.clear()
            plug.dispatch('plugin://plugin.audio.ytm4k/playlist/PLstale', 1)
            self.assertEqual(playlist_calls, [])
            self.assertEqual(len(xbmcplugin.entries), 1)
            self.assertEqual([c['data'].get('keys') for c in notify_calls], [['playlist:PLstale']])

            # Unchanged digest skips value_json rewrite (returns False).
            self.assertFalse(st.cache_set('lib:albums', [{'id': 'MPRE1', 'title': 'Fresh Album'}], ttl=3600, now=now + 10))
        finally:
            st.close()

    def test_addon_xml_reuselanguageinvoker_and_lazy_plugin_imports(self):
        tree = ElementTree.parse(os.path.join(ROOT, 'addon.xml'))
        root = tree.getroot()
        self.assertEqual(root.attrib.get('version'), '0.5.0')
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

            # A recently verified non-Premium auth_profile skips TVHTML5 SABR.
            st.set_kv('auth_profile', {'status': 'valid', 'premium': 'no', 'checked_at': time.time()})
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



def _track(vid, title='Song'):
    return {'type': 'track', 'video_id': vid, 'title': title, 'artist': 'Artist', 'album': '', 'duration': 180, 'thumbnail': ''}


class ReviewRegressionTests(unittest.TestCase):
    """Failure modes from the v0.4.4 review: each test fails on the v0.4.4 code."""

    _SETTINGS = {
        'webcast_enabled': False,
        'lan_discovery': False,
        'lounge_enabled': False,
        'dial_enabled': False,
        'prebuffer_next': False,
        'autoplay_radio': False,
    }

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self._tmp.cleanup()

    def _service(self, client, settings=None, rpc=None):
        addon, xbmc, xbmcgui, xbmcplugin, xbmcvfs = _install_kodi_stubs(self._tmp.name, dict(settings or self._SETTINGS))
        if rpc is not None:
            xbmc.executeJSONRPC = rpc
        sys.modules.pop('service', None)
        sys.modules.pop('plugin', None)
        service_mod = importlib.import_module('service')
        st = store_mod.Store(self._tmp.name)
        self.addCleanup(st.close)
        svc = service_mod.YTMService(
            addon=addon, xbmc_mod=xbmc, xbmcgui_mod=xbmcgui, xbmcvfs_mod=xbmcvfs,
            store=st, oauth=_FakeOAuth(signed_in=True), client=client,
            home_win=xbmcgui.Window(10000), sync_workers=True,
        )
        return svc, st, xbmc, xbmcgui, xbmcplugin, service_mod

    def test_catalog_cache_serves_young_stale_entries_and_fetches_live_beyond_the_age_limit(self):
        import controller as ctrl_mod
        calls = []

        class _Client(_FakeClient):
            def get_playlist(self, pid, limit=2000):
                calls.append(pid)
                if pid == 'PLdown':
                    raise OSError('offline')
                return {'playlist': {'id': pid, 'title': 'Live'}, 'tracks': [_track('liv00000001', 'Live')]}

        svc, st, *_rest = self._service(_Client())
        now = time.time()
        cached = {'playlist': {'id': 'x', 'title': 'Cached'}, 'tracks': [_track('old00000001', 'Cached')]}
        ttl = ctrl_mod.HOME_TTL
        limit = ctrl_mod.CATALOG_STALE_MAX_AGE
        # Expired by less than the limit: instant render from cache, background refresh requested.
        st.cache_set('playlist:PLyoung', cached, ttl=ttl, now=now - ttl - limit + 60)
        data, needs_refresh = svc.ctrl.get_playlist_cached('PLyoung', now=now)
        self.assertEqual(data['tracks'][0]['title'], 'Cached')
        self.assertTrue(needs_refresh)
        self.assertEqual(calls, [])
        # Expired by more than the limit: live fetch, the cache holds the fresh result.
        st.cache_set('playlist:PLold', cached, ttl=ttl, now=now - ttl - limit - 60)
        data, needs_refresh = svc.ctrl.get_playlist_cached('PLold', now=now)
        self.assertEqual(calls, ['PLold'])
        self.assertEqual(data['tracks'][0]['title'], 'Live')
        self.assertFalse(needs_refresh)
        self.assertEqual(st.cache_get('playlist:PLold', now=now)['tracks'][0]['title'], 'Live')
        # A failed live fetch still shows the old entry instead of an error.
        st.cache_set('playlist:PLdown', cached, ttl=ttl, now=now - 7 * 86400 + 60)
        data, needs_refresh = svc.ctrl.get_playlist_cached('PLdown', now=now)
        self.assertEqual(data['tracks'][0]['title'], 'Cached')
        self.assertTrue(needs_refresh)

    def test_successful_refresh_stores_an_emptied_playlist_and_album(self):
        class _Client(_FakeClient):
            def get_playlist(self, pid, limit=2000):
                return {'playlist': {'id': pid, 'title': 'Now Empty'}, 'tracks': []}

            def get_album(self, bid):
                return {'album': {'id': bid, 'title': 'Now Empty'}, 'tracks': []}

        svc, st, *_rest = self._service(_Client())
        now = time.time()
        old = {'playlist': {'id': 'PLe', 'title': 'Old'}, 'tracks': [_track('old00000001')]}
        st.cache_set('playlist:PLempty', old, ttl=60, now=now - 120)
        svc.ctrl.sync_library(keys=['playlist:PLempty'], force=False, now=now)
        self.assertEqual(st.cache_get('playlist:PLempty', now=now)['tracks'], [])

        # The plugin-independent stale-while-revalidate path (Web-Cast) also stores the empty result.
        st.cache_set('album:MPREempty', {'album': {'id': 'MPREempty'}, 'tracks': [_track('old00000002')]}, ttl=60, now=now - 120)
        svc.ctrl.get_album('MPREempty')
        for thread in threading.enumerate():
            if thread.name.startswith('ytm4k-swr-'):
                thread.join(5)
        self.assertEqual(st.cache_get('album:MPREempty')['tracks'], [])

    def test_sync_request_arriving_during_a_running_sync_is_processed_after_it(self):
        entered = threading.Event()
        gate = threading.Event()
        playlist_calls = []

        class _Client(_FakeClient):
            def get_library_albums(self, limit=50):
                entered.set()
                gate.wait(5)
                return [{'id': 'MPRE1', 'title': 'Album'}]

            def get_playlist(self, pid, limit=2000):
                playlist_calls.append(pid)
                return {'playlist': {'id': pid, 'title': 'Late'}, 'tracks': [_track('lat00000001')]}

        svc, st, *_rest = self._service(_Client())
        first = threading.Thread(target=svc.ctrl.sync_library, kwargs={'keys': ['lib:albums'], 'force': True})
        first.start()
        self.assertTrue(entered.wait(5))
        # The second request returns at once; the running sync picks the request up.
        svc.ctrl.sync_library(keys=['playlist:PLlate'], force=False)
        self.assertEqual(playlist_calls, [])
        gate.set()
        first.join(5)
        self.assertFalse(first.is_alive())
        self.assertEqual(playlist_calls, ['PLlate'])
        self.assertEqual(st.cache_get('playlist:PLlate')['tracks'][0]['video_id'], 'lat00000001')

    def test_delta_liked_sync_drops_tracks_unliked_inside_the_fetched_span(self):
        server = {'pages': []}

        class _Client(_FakeClient):
            def get_liked_songs(self, limit=100, stop_ids=None):
                return [dict(_track(v), type=None) for v in server['pages']]

        svc, st, *_rest = self._service(_Client())
        now = time.time()

        def seed():
            st.cache_set('lib:liked', {
                'tracks': [_track(v) for v in ('aaaaaaaaaa1', 'bbbbbbbbbb2', 'cccccccccc3', 'dddddddddd4', 'eeeeeeeeee5')],
                'complete': True,
                'full_synced_at': now - 300.0,
            }, ttl=60, now=now - 500.0)

        def ids():
            return [t['video_id'] for t in st.cache_get_stale('lib:liked')[0]['tracks']]

        # B was unliked on the phone; the fetched pages end at C, so D and E lie beyond the fetched span.
        seed()
        server['pages'] = ['nnnnnnnnnn0', 'aaaaaaaaaa1', 'cccccccccc3']
        svc.ctrl.sync_library(keys=['lib:liked'], force=False, now=now)
        self.assertEqual(ids(), ['nnnnnnnnnn0', 'aaaaaaaaaa1', 'cccccccccc3', 'dddddddddd4', 'eeeeeeeeee5'])

        # D was liked again (moves to the top) and B was unliked: the span ends at C, not at D.
        seed()
        server['pages'] = ['dddddddddd4', 'aaaaaaaaaa1', 'cccccccccc3']
        svc.ctrl.sync_library(keys=['lib:liked'], force=False, now=now)
        self.assertEqual(ids(), ['dddddddddd4', 'aaaaaaaaaa1', 'cccccccccc3', 'eeeeeeeeee5'])

        # An empty reply (for example a failed token refresh) keeps the cached list.
        seed()
        server['pages'] = []
        svc.ctrl.sync_library(keys=['lib:liked'], force=False, now=now)
        self.assertEqual(ids(), ['aaaaaaaaaa1', 'bbbbbbbbbb2', 'cccccccccc3', 'dddddddddd4', 'eeeeeeeeee5'])

    def test_shuffle_or_repeat_change_refreshes_cached_queue_index_and_next_track(self):
        vid1, vid2, vid3 = '90bn6IuaNdc', 'qz0W4XPCiQs', 'dQw4w9WgXcQ'
        url1 = 'plugin://plugin.audio.ytm4k/play?video_id=%s&title=Song+1&artist=Art' % vid1
        queue = {'next': [{'title': 'Song 2', 'artist': ['Art'], 'file': 'plugin://plugin.audio.ytm4k/play?video_id=%s' % vid2}]}
        rpc_log = []

        def fake_rpc(raw):
            method = json.loads(raw)['method']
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
                return json.dumps({'result': {'items': queue['next']}})
            return json.dumps({'result': []})

        svc, _st, _xbmc, xbmcgui, *_rest = self._service(_FakeClient(), rpc=fake_rpc)
        home = svc.home

        class _Player(object):
            t = 5.0

            def isPlaying(self):
                return True

            def getPlayingFile(self):
                return url1

            def getTime(self):
                return self.t

            def getTotalTime(self):
                return 200.0

        player = _Player()
        svc.tick(player, now=1000.0)
        self.assertEqual(home.getProperty('YTM4K.NextTrackTitle'), 'Song 2')
        # Kodi shuffles the queue: Player.OnPropertyChanged is the only notification.
        queue['next'] = [{'title': 'Song 3', 'artist': ['Art'], 'file': 'plugin://plugin.audio.ytm4k/play?video_id=%s' % vid3}]
        rpc_log.clear()
        svc.handle_notification('xbmc', 'Player.OnPropertyChanged', '{"property":{"shuffled":true}}')
        player.t = 6.0
        svc.tick(player, now=1001.0)
        self.assertIn('Player.GetProperties', rpc_log)
        self.assertEqual(home.getProperty('YTM4K.NextTrackTitle'), 'Song 3')

    def test_cached_non_premium_answer_is_reverified_after_the_verification_ttl(self):
        import controller as ctrl_mod
        seen_allow_sabr = []
        verified = []

        class _AudioClient(_FakeClient):
            def resolve_audio_stream(self, video_id, preferred_codec='opus', js_solver=None, allow_sabr=False):
                seen_allow_sabr.append(allow_sabr)
                return {'url': 'https://example.invalid/a', 'mime': 'audio/webm'}

        svc, st, *_rest = self._service(_AudioClient())
        svc.js_solver.has_qjs_binary = lambda: True
        now = time.time()

        def fake_verify(now=None):
            verified.append(True)
            st.set_kv('auth_profile', {'status': 'valid', 'premium': 'yes', 'checked_at': time.time()})

        svc.ctrl.verify_account = fake_verify
        # A recent "no" answer skips SABR without a verification round trip.
        st.set_kv('auth_profile', {'status': 'valid', 'premium': 'no', 'checked_at': now - 60})
        svc._resolve_audio('90bn6IuaNdc')
        self.assertEqual((seen_allow_sabr, verified), ([False], []))
        # After the TTL the "no" answer is verified again; the user bought Premium meanwhile.
        st.set_kv('auth_profile', {'status': 'valid', 'premium': 'no', 'checked_at': now - ctrl_mod.AUTH_VERIFY_TTL - 1})
        svc._resolve_audio('90bn6IuaNdc')
        self.assertEqual(verified, [True])
        self.assertEqual(seen_allow_sabr, [False, True])

    def test_webcast_play_and_queue_normalize_untrusted_tracks(self):
        svc, _st, xbmc, *_rest = self._service(_FakeClient())
        added = []

        class _RecPlayList(object):
            def __init__(self, pid):
                pass

            def clear(self):
                pass

            def add(self, url, li, index=-1):
                added.append(url)

        class _RecPlayer(object):
            def play(self, item, startpos=0):
                pass

        xbmc.PlayList = _RecPlayList
        xbmc.Player = _RecPlayer
        incoming = [{'type': 'track', 'video_id': 'dQw4w9WgXcQ'}, {'type': 'track', 'video_id': '../../evil'}]
        result = svc.ctrl.play_request({'tracks': incoming})
        self.assertTrue(result['ok'])
        self.assertEqual(result['count'], 1)
        self.assertEqual(len(added), 1)
        self.assertIn('video_id=dQw4w9WgXcQ', added[0])
        self.assertNotIn('evil', added[0])
        added.clear()
        result = svc.ctrl.queue_add({'tracks': incoming})
        self.assertEqual(result, {'ok': True, 'added': 1})
        self.assertNotIn('evil', added[0])

    def test_v043_play_queue_favourite_without_video_id_plays_the_snapshot(self):
        _svc, st, xbmc, xbmcgui, xbmcplugin, _service_mod = self._service(
            _FakeClient(), settings=dict(self._SETTINGS, playback_mode='video_when_available'),
        )
        played = []

        class _RecPlayer(object):
            def play(self, item, startpos=0):
                played.append(startpos)

        xbmc.Player = _RecPlayer
        plugin_mod = importlib.import_module('plugin')
        plug = plugin_mod.YTMPlugin(
            addon=sys.modules['xbmcaddon'].Addon(), xbmc_mod=xbmc, xbmcgui_mod=xbmcgui, xbmcplugin_mod=xbmcplugin,
            xbmcvfs_mod=sys.modules['xbmcvfs'], store=st, oauth=_FakeOAuth(signed_in=True), client=_FakeClient(),
            home_win=xbmcgui.Window(10000),
        )
        st.cache_set('listctx:liked', [_track('aaaaaaaaaa1'), _track('bbbbbbbbbb2')], ttl=1800)
        plug.dispatch('plugin://plugin.audio.ytm4k/play_queue', 1, '?ctx=listctx%3Aliked&index=1')
        self.assertEqual(played, [1])

    def test_seek_pushes_the_new_position_to_webcast_on_the_next_tick(self):
        vid1 = '90bn6IuaNdc'
        url1 = 'plugin://plugin.audio.ytm4k/play?video_id=%s&title=Song+1&artist=Art' % vid1

        def fake_rpc(raw):
            method = json.loads(raw)['method']
            if method == 'Application.GetProperties':
                return json.dumps({'result': {'volume': 75, 'muted': False}})
            if method == 'Player.GetActivePlayers':
                return json.dumps({'result': [{'playerid': 0, 'type': 'audio'}]})
            if method == 'Player.GetProperties':
                return json.dumps({'result': {'speed': 1, 'position': 0}})
            if method == 'Player.GetItem':
                return json.dumps({'result': {'item': {'title': 'Song 1', 'artist': ['Art'], 'file': url1}}})
            return json.dumps({'result': []})

        svc, *_rest = self._service(_FakeClient(), rpc=fake_rpc)
        pushed = []

        class _Http(object):
            def has_sse_clients(self):
                return True

            def notify_status_change(self):
                pushed.append(svc.get_cached_status().get('position'))

        class _Player(object):
            t = 5.0

            def isPlaying(self):
                return True

            def getPlayingFile(self):
                return url1

            def getTime(self):
                return self.t

            def getTotalTime(self):
                return 200.0

        svc.http_server = _Http()
        player = _Player()
        svc.tick(player, now=1000.0)
        player.t = 6.0
        svc.tick(player, now=1001.0)
        pushed.clear()
        # The user seeks to 120 s; the next tick (1 s later) must push the new position, not wait 5 s.
        player.t = 120.0
        svc.handle_notification('xbmc', 'Player.OnSeek', '{}')
        svc.tick(player, now=1002.0)
        self.assertTrue(pushed)
        self.assertEqual(pushed[-1], 120.0)
        # Steady playback keeps the 5 s cadence.
        pushed.clear()
        player.t = 121.0
        svc.tick(player, now=1003.0)
        self.assertEqual(pushed, [])


if __name__ == '__main__':
    unittest.main()
