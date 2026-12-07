# -*- coding: utf-8 -*-
"""Failure modes from the v0.5.0 performance review: each test fails or measures worse on v0.5.0."""

import importlib
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
LIB_DIR = os.path.join(ROOT, 'resources', 'lib')
if LIB_DIR not in sys.path:
    sys.path.insert(0, LIB_DIR)

import innertube  # noqa: E402
import js_solver  # noqa: E402
import kodi_bridge  # noqa: E402
import store as store_mod  # noqa: E402
from tests.test_plugin import _FakeClient, _FakeOAuth, _install_kodi_stubs  # noqa: E402


ADDON_ID = 'plugin.audio.ytm4k'


def _track(vid, title='Song'):
    return {'type': 'track', 'video_id': vid, 'title': title, 'artist': 'Artist', 'album': '', 'duration': 180, 'thumbnail': ''}


def _wait_until(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _run_with_deadline(fn, timeout):
    """Run fn on a thread; return (finished_in_time, result)."""
    box = {}

    def _target():
        try:
            box['result'] = fn()
        except Exception as exc:  # pragma: no cover - surfaced through the assertion
            box['result'] = exc

    worker = threading.Thread(target=_target, daemon=True)
    worker.start()
    worker.join(timeout)
    return (not worker.is_alive()), box.get('result')


# --- H1: stale-while-revalidate TV player metadata and background daemon swap ---


class SolverStaleWhileRevalidateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = store_mod.Store(self._tmp.name)
        self.ejs_dir = os.path.join(self._tmp.name, 'ejs')
        os.makedirs(self.ejs_dir, exist_ok=True)

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def _seed(self, player_id, prefix, age):
        with open(os.path.join(self.ejs_dir, 'preprocessed_%s.js' % player_id), 'w', encoding='utf-8') as fh:
            fh.write('_result.n = function(v) { return "%s" + v; };\n' % prefix)
        self.store.set_kv('tv_player_meta', {
            'player_id': player_id,
            'js_url': 'https://www.youtube.com/s/player/%s/tv-player-ias.vflset/tv-player-ias.js' % player_id,
            'sts': 20000,
            'client_version': '7.old',
            'updated_at': time.time() - age,
        })

    @staticmethod
    def _tv_html(player_id, client_version):
        return ('{"INNERTUBE_CLIENT_VERSION":"%s","jsUrl":"/s/player/%s/tv-player-ias.vflset/tv-player-ias.js"}'
                % (client_version, player_id))

    def _solver(self, fetcher):
        solver = js_solver.YouTubeJsSolver(addon_path=ROOT, profile_dir=self._tmp.name, store=self.store, fetcher=fetcher)
        self.addCleanup(solver.close)
        return solver

    def test_expired_metadata_is_served_at_once_and_refreshed_once_in_the_background(self):
        self._seed('samePlayer', 'OLD_', age=js_solver.PLAYER_META_TTL + 60)
        gate = threading.Event()
        fetched = []

        def fetcher(url):
            fetched.append(url)
            gate.wait(10)
            return self._tv_html('samePlayer', '7.new')

        solver = self._solver(fetcher)
        try:
            finished, version = _run_with_deadline(solver.get_client_version, 1.0)
            # A play request never waits on the refresh while valid stale metadata exists.
            self.assertTrue(finished, 'get_client_version() blocked on the youtube.com/tv refresh')
            self.assertEqual(version, '7.old')
            for _ in range(5):
                self.assertEqual(solver.get_sts(), 20000)
            # Single flight: one TV page request for all callers.
            self.assertTrue(_wait_until(lambda: len(fetched) == 1, 2.0))
            self.assertEqual(len(fetched), 1)
        finally:
            gate.set()
        self.assertTrue(_wait_until(lambda: solver.get_client_version() == '7.new'))
        self.assertEqual(self.store.get_kv('tv_player_meta')['client_version'], '7.new')
        self.assertEqual(len(fetched), 1)

    def test_failed_refresh_keeps_serving_stale_metadata_and_backs_off(self):
        self._seed('samePlayer', 'OLD_', age=js_solver.PLAYER_META_TTL + 60)
        fetched = []

        def fetcher(url):
            fetched.append(url)
            raise OSError('offline')

        solver = self._solver(fetcher)
        finished, sts = _run_with_deadline(solver.get_sts, 1.0)
        self.assertTrue(finished)
        self.assertEqual(sts, 20000)
        self.assertTrue(_wait_until(lambda: len(fetched) == 1, 2.0))
        time.sleep(0.2)
        for _ in range(5):
            self.assertEqual(solver.get_sts(), 20000)
        time.sleep(0.2)
        # A failed refresh waits for the retry interval instead of fetching on every track.
        self.assertEqual(len(fetched), 1)

    def test_player_rollout_swaps_the_daemon_after_ready_and_prunes_the_old_player_afterwards(self):
        solver_probe = js_solver.YouTubeJsSolver(addon_path=ROOT, profile_dir=self._tmp.name)
        if not solver_probe.has_qjs_binary():
            self.skipTest('No bundled qjs binary for host arch')
        self._seed('oldPlayer', 'OLD_', age=js_solver.PLAYER_META_TTL - 30)
        gate = threading.Event()
        fetched = []

        def fetcher(url):
            fetched.append(url)
            if url == js_solver.TV_PAGE_URL:
                gate.wait(10)
                return self._tv_html('newPlayer', '7.new')
            return 'var x={signatureTimestamp:20999};'

        solver = self._solver(fetcher)

        def fake_preprocess(player_id, player_js):
            # The new player loads slowly into QuickJS: the old daemon must keep answering meanwhile.
            with open(solver._preprocessed_path(player_id), 'w', encoding='utf-8') as fh:
                fh.write('var t0 = Date.now(); while (Date.now() - t0 < 700) {}\n'
                         '_result.n = function(v) { return "NEW_" + v; };\n')

        solver._preprocess_player = fake_preprocess
        self.assertEqual(solver.solve_n('abc'), 'OLD_abc')
        old_proc = solver._proc
        self.assertIsNotNone(old_proc)

        # The metadata expires while the old daemon runs.
        meta = self.store.get_kv('tv_player_meta')
        meta['updated_at'] = time.time() - js_solver.PLAYER_META_TTL - 1
        self.store.set_kv('tv_player_meta', meta)
        solver._meta['updated_at'] = meta['updated_at']
        try:
            finished, solved = _run_with_deadline(lambda: solver.solve_n('abc'), 1.5)
            self.assertTrue(finished, 'solve_n() blocked on the player refresh')
            self.assertEqual(solved, 'OLD_abc')
        finally:
            gate.set()

        worst = 0.0
        results = []
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            start = time.monotonic()
            results.append(solver.solve_n('abc'))
            worst = max(worst, time.monotonic() - start)
            if results[-1] == 'NEW_abc':
                break
            # The old player file stays on disk until the new daemon is ready.
            self.assertTrue(os.path.isfile(os.path.join(self.ejs_dir, 'preprocessed_oldPlayer.js')))
            time.sleep(0.05)
        self.assertEqual(results[-1], 'NEW_abc')
        self.assertTrue(all(r in ('OLD_abc', 'NEW_abc') for r in results))
        # The 700 ms QuickJS load never ran under the solver lock.
        self.assertLess(worst, 0.5)
        self.assertTrue(_wait_until(lambda: old_proc.poll() is not None, 5.0))
        self.assertFalse(os.path.isfile(os.path.join(self.ejs_dir, 'preprocessed_oldPlayer.js')))
        self.assertTrue(os.path.isfile(os.path.join(self.ejs_dir, 'preprocessed_newPlayer.js')))
        stored = self.store.get_kv('tv_player_meta')
        self.assertEqual((stored['player_id'], stored['sts']), ('newPlayer', 20999))
        self.assertEqual(solver.get_sts(), 20999)


# --- Service-level tests (H1 restart, H2, M1, M4, L3, M2 receiver) ---


class _ServiceHarness(unittest.TestCase):
    _SETTINGS = {
        'webcast_enabled': False,
        'webcast_port': '0',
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

    def _service(self, client, settings=None, rpc=None, signed_in=True):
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
            store=st, oauth=_FakeOAuth(signed_in=signed_in), client=client,
            home_win=xbmcgui.Window(10000), sync_workers=True,
        )
        self.addCleanup(svc.js_solver.close)
        return svc, st, xbmc, xbmcgui, xbmcplugin, service_mod


class SabrEligibilityTests(_ServiceHarness):
    def _profile(self, st, premium):
        st.set_kv('auth_profile', {'status': 'valid', 'premium': premium, 'checked_at': time.time()})

    def test_solver_warms_whenever_the_sabr_gate_is_open(self):
        seen_allow_sabr = []

        class _AudioClient(_FakeClient):
            def resolve_audio_stream(self, video_id, preferred_codec='opus', js_solver=None, allow_sabr=False):
                seen_allow_sabr.append(allow_sabr)
                return {'url': 'https://example.invalid/a', 'mime': 'audio/webm'}

        for premium, expect in (('unknown', True), ('', True), ('yes', True), ('no', False)):
            svc, st, *_rest = self._service(_AudioClient())
            svc.js_solver.has_qjs_binary = lambda: True
            warmed = []
            svc.js_solver.warm_async = lambda: warmed.append(True)
            if premium:
                self._profile(st, premium)
            else:
                st.delete_kv('auth_profile')
                svc.ctrl.verify_account = lambda now=None: None
            seen_allow_sabr.clear()
            svc.start_subsystems()
            try:
                svc._resolve_audio('90bn6IuaNdc')
                self.assertEqual(bool(warmed), expect, 'premium=%r start warm-up' % premium)
                self.assertEqual(seen_allow_sabr, [expect], 'premium=%r SABR gate' % premium)
                warmed.clear()
                svc.handle_settings_changed()
                self.assertEqual(bool(warmed), expect, 'premium=%r settings warm-up' % premium)
            finally:
                svc.stop_subsystems()

    def test_subsystem_restart_keeps_the_solver_usable(self):
        svc, st, *_rest = self._service(_FakeClient())
        svc.js_solver.warm_async = lambda: None
        svc.start_subsystems()
        svc.stop_subsystems()
        svc.start_subsystems()
        try:
            # A network settings change restarts the subsystems; 256 kbps playback must keep working.
            self.assertFalse(svc.js_solver._closed)
        finally:
            svc.stop_subsystems()


class PremiumNegativeTests(_ServiceHarness):
    def test_innertube_flags_a_definitive_premium_negative_only(self):
        std = {'playabilityStatus': {'status': 'OK'}, 'videoDetails': {'lengthSeconds': '200'},
               'streamingData': {'adaptiveFormats': [
                   {'itag': 251, 'url': 'https://rr.googlevideo.com/251', 'mimeType': 'audio/webm; codecs="opus"', 'bitrate': 160000}]}}

        class _OAuth(object):
            def is_signed_in(self):
                return True

            def get_access_token(self):
                return 'tok'

        def opener_for(tv_reply):
            def opener(url, data, headers, timeout):
                if json.loads(data.decode('utf-8'))['context']['client']['clientName'] == 'TVHTML5':
                    if isinstance(tv_reply, Exception):
                        raise tv_reply
                    return json.dumps(tv_reply).encode('utf-8')
                return json.dumps(std).encode('utf-8')
            return opener

        no_premium = {'playabilityStatus': {'status': 'OK'}, 'streamingData': {'adaptiveFormats': [
            {'itag': 251, 'mimeType': 'audio/webm; codecs="opus"', 'bitrate': 160000},
            {'itag': 140, 'mimeType': 'audio/mp4; codecs="mp4a.40.2"', 'bitrate': 131000}]}}
        info = innertube.YTMClient(oauth=_OAuth(), opener=opener_for(no_premium)).resolve_audio_stream(
            'khnokW3Mw24', allow_sabr=True)
        self.assertEqual(info['itag'], 251)
        self.assertTrue(info.get('premium_absent'))

        for transient in (OSError('timeout'), {'playabilityStatus': {'status': 'UNPLAYABLE'}}, {'playabilityStatus': {'status': 'OK'}}):
            info = innertube.YTMClient(oauth=_OAuth(), opener=opener_for(transient)).resolve_audio_stream(
                'khnokW3Mw24', allow_sabr=True)
            self.assertEqual(info['itag'], 251)
            self.assertFalse(info.get('premium_absent'), repr(transient))

    def test_definitive_negative_records_premium_no_and_skips_the_tv_request_afterwards(self):
        seen_allow_sabr = []
        probes = []
        probe_answer = ['no']

        class _AudioClient(_FakeClient):
            def resolve_audio_stream(self, video_id, preferred_codec='opus', js_solver=None, allow_sabr=False):
                seen_allow_sabr.append(allow_sabr)
                return {'url': 'https://example.invalid/a', 'mime': 'audio/webm', 'premium_absent': bool(allow_sabr)}

            def probe_premium_audio(self, access_token=None, js_solver=None):
                probes.append(True)
                return probe_answer[0]

        svc, st, *_rest = self._service(_AudioClient())
        svc.js_solver.has_qjs_binary = lambda: True
        checked = time.time() - 3600
        st.set_kv('auth_profile', {'status': 'valid', 'premium': 'unknown', 'checked_at': checked})
        svc._resolve_audio('90bn6IuaNdc')
        self.assertEqual(st.get_kv('auth_profile')['premium'], 'no')
        self.assertGreater(st.get_kv('auth_profile')['checked_at'], checked)
        svc._resolve_audio('qz0W4XPCiQs')
        svc._resolve_audio('dQw4w9WgXcQ')
        self.assertEqual(seen_allow_sabr, [True, False, False])
        self.assertEqual(len(probes), 1)

        # A Premium account plays a track without 256 kbps formats: the answer stays "yes".
        st.set_kv('auth_profile', {'status': 'valid', 'premium': 'yes', 'checked_at': time.time()})
        probes.clear()
        svc._resolve_audio('90bn6IuaNdc')
        self.assertEqual(probes, [])
        self.assertEqual(st.get_kv('auth_profile')['premium'], 'yes')

        # An inconclusive probe (error) records nothing.
        st.set_kv('auth_profile', {'status': 'valid', 'premium': 'unknown', 'checked_at': time.time()})
        probe_answer[0] = 'unknown'
        svc._premium_probe_at = 0.0
        svc._resolve_audio('90bn6IuaNdc')
        self.assertEqual(st.get_kv('auth_profile')['premium'], 'unknown')


def _playing_rpc(rpc_log, url1, url2, speed=1):
    state = {'speed': speed, 'file': url1}

    def fake_rpc(raw):
        method = json.loads(raw)['method']
        rpc_log.append(method)
        if method == 'Application.GetProperties':
            return json.dumps({'result': {'volume': 75, 'muted': False}})
        if method == 'Player.GetActivePlayers':
            return json.dumps({'result': [{'playerid': 0, 'type': 'audio'}]})
        if method == 'Player.GetProperties':
            return json.dumps({'result': {'speed': state['speed'], 'position': 0,
                                          'time': {'minutes': 0, 'seconds': 5}, 'totaltime': {'minutes': 3, 'seconds': 20}}})
        if method == 'Player.GetItem':
            return json.dumps({'result': {'item': {'title': 'Song', 'artist': ['Art'], 'file': state['file']}}})
        if method == 'Playlist.GetItems':
            return json.dumps({'result': {'items': [{'title': 'Song 2', 'artist': ['Art'], 'file': url2}]}})
        return json.dumps({'result': []})

    return fake_rpc, state


class _Player(object):
    def __init__(self, url, t=5.0, total=200.0):
        self.url = url
        self.t = t
        self.total = total

    def isPlaying(self):
        return bool(self.url)

    def getPlayingFile(self):
        return self.url

    def getTime(self):
        return self.t

    def getTotalTime(self):
        return self.total


class LoungeSnapshotTests(_ServiceHarness):
    def test_lounge_reports_come_from_the_tick_snapshot_without_jsonrpc(self):
        vid1, vid2 = '90bn6IuaNdc', 'qz0W4XPCiQs'
        url1 = 'plugin://plugin.audio.ytm4k/play?video_id=%s&title=Song+1&artist=Art' % vid1
        url2 = 'plugin://plugin.audio.ytm4k/play?video_id=%s&title=Song+2&artist=Art' % vid2
        rpc_log = []
        rpc, kodi = _playing_rpc(rpc_log, url1, url2)
        svc, _st, xbmc, *_rest = self._service(_FakeClient(), rpc=rpc)
        player = _Player(url1)
        xbmc.Player = lambda: player
        svc.tick(player, now=1000.0)
        rpc_log.clear()
        state = svc._lounge_state()
        self.assertEqual(rpc_log, [])
        self.assertTrue(state['playing'])
        self.assertEqual(state['video_id'], vid1)
        self.assertEqual(state['position'], 5.0)
        self.assertFalse(state['has_previous'])
        self.assertTrue(state['has_next'])

        # A player event before the next tick: the report reads Kodi once instead of the old snapshot.
        kodi['speed'] = 0
        svc.handle_notification('xbmc', 'Player.OnPause', '{}')
        state = svc._lounge_state()
        self.assertIn('Player.GetActivePlayers', rpc_log)
        self.assertTrue(state['paused'])
        player.t = 6.0
        svc.tick(player, now=1001.0)
        rpc_log.clear()
        self.assertTrue(svc._lounge_state()['paused'])
        self.assertEqual(rpc_log, [])

        # Kodi stopped YTM4K playback: idle report, still without JSON-RPC.
        player.url = ''
        svc.tick(player, now=1002.0)
        rpc_log.clear()
        self.assertFalse(svc._lounge_state()['playing'])
        self.assertEqual(rpc_log, [])


class PositionSaveTests(_ServiceHarness):
    def test_position_is_saved_on_pause_stop_and_track_change_not_every_30_seconds(self):
        vid1, vid2 = '90bn6IuaNdc', 'qz0W4XPCiQs'
        url1 = 'plugin://plugin.audio.ytm4k/play?video_id=%s&title=Song+1&artist=Art' % vid1
        url2 = 'plugin://plugin.audio.ytm4k/play?video_id=%s&title=Song+2&artist=Art' % vid2
        rpc_log = []
        rpc, kodi = _playing_rpc(rpc_log, url1, url2)
        svc, st, *_rest = self._service(_FakeClient(), rpc=rpc)
        writes = []
        orig = st.record_play

        def counting(track, position=0.0, duration=0.0, increment=True, now=None):
            writes.append((track['video_id'], round(position), increment))
            return orig(track, position=position, duration=duration, increment=increment, now=now)

        st.record_play = counting
        player = _Player(url1, t=1.0)
        for second in range(120):
            player.t = 1.0 + second
            svc.tick(player, now=1000.0 + second)
        # Steady playback writes nothing to SQLite.
        self.assertEqual([w for w in writes if not w[2]], [])

        svc.handle_notification('xbmc', 'Player.OnPause', '{}')
        self.assertEqual(writes[-1], (vid1, 120, False))
        self.assertEqual(st.get_history(limit=1)[0]['resume_position'], 120.0)
        count = len(writes)
        svc.handle_notification('xbmc', 'Player.OnPause', '{}')
        self.assertEqual(len(writes), count, 'an unchanged position is not written again')

        svc.handle_notification('xbmc', 'Player.OnResume', '{}')
        player.t = 150.0
        svc.tick(player, now=1150.0)
        # Track change: the previous track keeps the last position.
        player.url = url2
        kodi['file'] = url2
        player.t = 1.0
        svc.handle_notification('xbmc', 'Player.OnPlay', '{}')
        svc.tick(player, now=1151.0)
        self.assertIn((vid1, 150, False), writes)
        player.t = 30.0
        svc.tick(player, now=1180.0)
        svc.handle_notification('xbmc', 'Player.OnStop', '{}')
        self.assertEqual(writes[-1][:2], (vid2, 30))


# --- M2: large-queue fill handed to the service ---


class _SharedPlayList(object):
    lists = {}

    def __init__(self, pid):
        self.pid = pid
        self.items = _SharedPlayList.lists.setdefault(pid, [])

    def clear(self):
        self.items.clear()

    def unshuffle(self):
        pass

    def add(self, url, li, index=-1):
        if index >= 0:
            self.items.insert(index, url)
        else:
            self.items.append(url)


class QueueFillHandoffTests(_ServiceHarness):
    def setUp(self):
        super(QueueFillHandoffTests, self).setUp()
        _SharedPlayList.lists = {}

    def _plugin(self, xbmc, xbmcgui, xbmcplugin, st):
        plugin_mod = importlib.import_module('plugin')
        return plugin_mod.YTMPlugin(
            addon=sys.modules['xbmcaddon'].Addon(), xbmc_mod=xbmc, xbmcgui_mod=xbmcgui, xbmcplugin_mod=xbmcplugin,
            xbmcvfs_mod=sys.modules['xbmcvfs'], store=st, oauth=_FakeOAuth(signed_in=True), client=_FakeClient(),
            home_win=xbmcgui.Window(10000),
        )

    def _setup(self):
        notified = []
        played = []

        def rpc(raw):
            req = json.loads(raw)
            if req['method'] == 'JSONRPC.NotifyAll':
                notified.append(req['params'])
                return json.dumps({'result': 'OK'})
            return json.dumps({'result': []})

        svc, st, xbmc, xbmcgui, xbmcplugin, _mod = self._service(_FakeClient(), rpc=rpc)
        home = xbmcgui.Window(10000)
        # One Home window shared by the plugin and the service, as in Kodi.
        xbmcgui.Window = lambda _wid=10000: home
        svc.home = home

        class _RecPlayer(object):
            def play(self, item, startpos=0):
                played.append(startpos)

        xbmc.PlayList = _SharedPlayList
        xbmc.Player = _RecPlayer
        tracks = [_track('big%08d' % i, 'Track %d' % i) for i in range(65)]
        st.cache_set('listctx:big', tracks, ttl=1800)
        plug = self._plugin(xbmc, xbmcgui, xbmcplugin, st)
        return svc, st, xbmc, xbmcgui, home, plug, notified, played

    @staticmethod
    def _ids(pid=0):
        return [url.split('video_id=', 1)[1][:11] for url in _SharedPlayList.lists.get(pid, [])]

    def _fill_threads(self):
        return [t for t in threading.enumerate() if t.name == 'ytm4k-queue-fill']

    def test_plugin_hands_the_rest_of_a_large_queue_to_the_service_in_exact_order(self):
        svc, st, _xbmc, _xbmcgui, home, plug, notified, played = self._setup()
        home.setProperty('YTM4K.HttpPort', '8765')
        started = []
        real_thread = threading.Thread

        def recording_thread(*args, **kwargs):
            started.append(kwargs.get('name'))
            return real_thread(*args, **kwargs)

        with mock.patch.object(kodi_bridge.threading, 'Thread', side_effect=recording_thread):
            plug.dispatch('plugin://plugin.audio.ytm4k/play_queue', 1, '?ctx=listctx%3Abig&index=20')
        # The plugin invocation leaves no thread behind, so Kodi can reuse the interpreter at once.
        self.assertNotIn('ytm4k-queue-fill', started)
        self.assertEqual(played, [20])
        self.assertEqual(self._ids(), ['big%08d' % i for i in range(21)])
        fills = [n for n in notified if n['message'] == 'FillQueue']
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0]['sender'], ADDON_ID)
        payload = fills[0]['data']
        self.assertLess(len(json.dumps(payload)), 300, 'the tracks travel through the Store, not the notification')

        svc.handle_notification(ADDON_ID, 'Other.FillQueue', json.dumps(payload))
        self.assertEqual(self._ids(), ['big%08d' % i for i in range(65)])
        self.assertEqual(home.getProperty(kodi_bridge.PLAY_FILL_PROP), '')
        self.assertIsNone(st.cache_get_stale(payload['key'])[0])

    def test_service_fill_stops_when_the_user_starts_another_queue(self):
        svc, _st, _xbmc, _xbmcgui, home, plug, notified, _played = self._setup()
        home.setProperty('YTM4K.HttpPort', '8765')
        plug.dispatch('plugin://plugin.audio.ytm4k/play_queue', 1, '?ctx=listctx%3Abig&index=0')
        payload = [n for n in notified if n['message'] == 'FillQueue'][0]['data']
        # A newer play request owns the playlist before the service picks the fill up.
        home.setProperty(kodi_bridge.PLAY_GEN_PROP, 'newer-play')
        _SharedPlayList.lists[0][:] = ['plugin://x/play?video_id=new00000001']
        svc.handle_notification(ADDON_ID, 'Other.FillQueue', json.dumps(payload))
        self.assertEqual(self._ids(), ['new00000001'])

    def test_without_a_running_service_the_plugin_fills_the_queue_itself(self):
        _svc, _st, _xbmc, _xbmcgui, home, plug, notified, played = self._setup()
        home.clearProperty('YTM4K.HttpPort')
        plug.dispatch('plugin://plugin.audio.ytm4k/play_queue', 1, '?ctx=listctx%3Abig&index=20')
        for thread in self._fill_threads():
            thread.join(5)
        self.assertEqual([n for n in notified if n['message'] == 'FillQueue'], [])
        self.assertEqual(played, [20])
        self.assertEqual(self._ids(), ['big%08d' % i for i in range(65)])


# --- H3: direct TV grid reads instead of whole-tree walks ---


def _tv_tile(i):
    vid = ('tv%09d' % i)[:11]
    thumbs = [{'url': 'https://i.ytimg.com/vi/%s/%s.jpg' % (vid, size), 'width': w, 'height': h}
              for size, w, h in (('default', 120, 90), ('mqdefault', 320, 180), ('hqdefault', 480, 360),
                                 ('sddefault', 640, 480), ('maxresdefault', 1280, 720))]
    menu_items = []
    for label, endpoint in (
        ('Start radio', {'watchEndpoint': {'videoId': vid, 'playlistId': 'RDAMVM' + vid, 'params': 'wAEB'}}),
        ('Play next', {'queueAddEndpoint': {'queueTarget': {'videoId': vid}, 'queueInsertPosition': 'INSERT_AFTER_CURRENT'}}),
        ('Add to queue', {'queueAddEndpoint': {'queueTarget': {'videoId': vid}, 'queueInsertPosition': 'INSERT_AT_END'}}),
        ('Remove from liked music', {'likeEndpoint': {'status': 'INDIFFERENT', 'target': {'videoId': vid}}}),
        ('Save to playlist', {'addToPlaylistServiceEndpoint': {'videoId': vid}}),
        ('Go to album', {'browseEndpoint': {'browseId': 'MPREb_%08d' % i}}),
        ('Go to artist', {'browseEndpoint': {'browseId': 'UC%020d' % i}}),
        ('Share', {'shareEntityServiceEndpoint': {'serializedShareEntity': 'Cgs' + vid * 3}}),
    ):
        menu_items.append({'menuServiceItemRenderer': {
            'text': {'runs': [{'text': label}]},
            'serviceEndpoint': dict(endpoint, clickTrackingParams='CAAQ' + 'x' * 40),
            'trackingParams': 'CAAQ' + 'y' * 40,
            'accessibility': {'accessibilityData': {'label': label}},
        }})
    return {'tileRenderer': {
        'style': 'TILE_STYLE_YTLR_DEFAULT',
        'contentType': 'TILE_CONTENT_TYPE_VIDEO',
        'contentId': vid,
        'header': {'tileHeaderRenderer': {
            'thumbnail': {'thumbnails': thumbs},
            'thumbnailOverlays': [{'thumbnailOverlayTimeStatusRenderer': {
                'text': {'simpleText': '3:%02d' % (i % 60), 'accessibility': {'accessibilityData': {'label': '3 minutes'}}},
                'style': 'DEFAULT'}}],
        }},
        'metadata': {'tileMetadataRenderer': {
            'title': {'simpleText': 'Song %d' % i},
            'lines': [{'lineRenderer': {'items': [
                {'lineItemRenderer': {'text': {'runs': [{'text': 'Artist %d' % (i % 37)}]}}},
                {'lineItemRenderer': {'text': {'simpleText': '•'}}},
                {'lineItemRenderer': {'text': {'simpleText': '%d.%dM views' % (i % 9 + 1, i % 10)}}},
            ]}}],
        }},
        'onSelectCommand': {'clickTrackingParams': 'CAAQ' + 'z' * 40, 'watchEndpoint': {
            'videoId': vid, 'playlistId': 'LM', 'index': i,
            'watchEndpointMusicSupportedConfigs': {'watchEndpointMusicConfig': {'musicVideoType': 'MUSIC_VIDEO_TYPE_ATV'}}}},
        'onLongPressCommand': {'showMenuCommand': {'menu': {'menuRenderer': {'items': menu_items}}}},
        'trackingParams': 'CAAQ' + 't' * 40,
        'accessibility': {'accessibilityData': {'label': 'Song %d by Artist %d' % (i, i % 37)}},
    }}


def _tv_first_page(count, token='TVNEXT1'):
    return {
        'responseContext': {'serviceTrackingParams': [
            {'service': 'GFEEDBACK', 'params': [{'key': 'browse_id', 'value': 'FEmusic_liked_videos'}] * 20}]},
        'contents': {'tvBrowseRenderer': {'content': {'tvSurfaceContentRenderer': {
            'content': {'gridRenderer': {
                'items': [_tv_tile(i) for i in range(count)],
                'continuations': [{'nextContinuationData': {'continuation': token, 'clickTrackingParams': 'CAAQ'}}],
                'trackingParams': 'CAAQ' + 'g' * 40,
            }},
            'header': {'tvSurfaceHeaderRenderer': {'title': {'runs': [{'text': 'Liked music'}]}, 'buttons': [
                {'buttonRenderer': {'text': {'runs': [{'text': 'Shuffle'}]},
                                    'command': {'watchEndpoint': {'playlistId': 'LM', 'params': 'wAEB'}}}}]}},
        }}}},
        'trackingParams': 'CAAQ' + 'p' * 40,
        'frameworkUpdates': {'entityBatchUpdate': {'mutations': [
            {'entityKey': 'Eg%040d' % i, 'type': 'ENTITY_MUTATION_TYPE_REPLACE',
             'payload': {'likeStatusEntity': {'key': 'Eg%040d' % i, 'likeStatus': 'LIKE'}}} for i in range(count)]}},
    }


def _tv_continuation_page(start, count, token=None):
    grid = {'items': [_tv_tile(start + i) for i in range(count)], 'trackingParams': 'CAAQ'}
    if token:
        grid['continuations'] = [{'nextContinuationData': {'continuation': token}}]
    return {'responseContext': {}, 'continuationContents': {'gridContinuation': grid}}


class TvGridReadTests(unittest.TestCase):
    class _OAuth(object):
        def is_signed_in(self):
            return True

        def get_access_token(self):
            return 'tok'

    def _client(self, pages, log=None):
        calls = []

        def opener(url, data, headers, timeout):
            body = json.loads(data.decode('utf-8'))
            calls.append(body.get('continuation') or body.get('browseId'))
            return json.dumps(pages[calls[-1]]).encode('utf-8')

        kwargs = {'log': log} if log is not None else {}
        return innertube.YTMClient(oauth=self._OAuth(), opener=opener, **kwargs), calls

    def test_known_grid_layout_parses_like_the_generic_walk_without_walking_the_page(self):
        first = _tv_first_page(60, token='TVNEXT1')
        cont = _tv_continuation_page(60, 40, token=None)
        # Reference: the generic whole-tree walk of v0.5.0.
        expected = [r for page in (first, cont) for r in innertube._items(page) if r['kind'] == 'track']
        self.assertEqual(innertube._next_token(first, None), ('TVNEXT1', True))
        self.assertEqual(innertube._next_token(cont, None), ('', False))

        client, calls = self._client({'FEmusic_liked_videos': first, 'TVNEXT1': cont})
        roots = []
        real_find = innertube._find

        def tracking_find(obj, keys):
            roots.append(obj)
            return real_find(obj, keys)

        with mock.patch.object(innertube, '_find', side_effect=tracking_find):
            tracks = client._tv_collect('FEmusic_liked_videos', 'track', 5000)
        self.assertEqual(calls, ['FEmusic_liked_videos', 'TVNEXT1'])
        self.assertEqual([t['video_id'] for t in tracks], [r['id'] for r in expected])
        self.assertEqual(tracks, [innertube._track(r) for r in expected])
        self.assertEqual((tracks[0]['artist'], tracks[0]['duration']), ('Artist 0', 180))
        # Only the grid item lists are searched; the page roots are never walked.
        self.assertTrue(roots)
        self.assertFalse(any(isinstance(root, dict) and 'responseContext' in root for root in roots))

    def test_unknown_layout_falls_back_to_the_generic_walk_and_logs_once(self):
        logged = []
        page = {'contents': {'sectionListRenderer': {'contents': [{'shelfRenderer': {'content': {
            'horizontalListRenderer': {'items': [_tv_tile(i) for i in range(3)],
                                       'continuations': [{'nextContinuationData': {'continuation': 'X2'}}]}}}}]}}}
        more = {'onResponseReceivedActions': [{'appendContinuationItemsAction': {'continuationItems': [_tv_tile(3)]}}]}
        client, calls = self._client({'FEmusic_liked_videos': page, 'X2': more}, log=logged.append)
        tracks = client._tv_collect('FEmusic_liked_videos', 'track', 5000)
        self.assertEqual(len(tracks), 4)
        self.assertEqual(calls, ['FEmusic_liked_videos', 'X2'])
        client._tv_collect('FEmusic_liked_videos', 'track', 5000)
        self.assertEqual(len(logged), 1)
        self.assertIn('layout', logged[0])


# --- M3: charts fetch only the playlists that callers render ---


class ChartsFetchTests(_ServiceHarness):
    def test_charts_fetch_only_the_song_chart_playlist(self):
        browsed = []

        def two_row(browse_id, title):
            nav = {'browseEndpoint': {'browseId': browse_id, 'browseEndpointContextSupportedConfigs': {
                'browseEndpointContextMusicConfig': {'pageType': 'MUSIC_PAGE_TYPE_PLAYLIST'}}}}
            return {'musicTwoRowItemRenderer': {'title': {'runs': [{'text': title, 'navigationEndpoint': nav}]},
                                                'subtitle': {'runs': [{'text': 'Chart'}]}, 'navigationEndpoint': nav}}

        charts_page = {'contents': {'singleColumnBrowseResultsRenderer': {'tabs': [{'tabRenderer': {'content': {
            'sectionListRenderer': {'contents': [{'musicCarouselShelfRenderer': {'contents': [
                two_row('VLPLvideos', 'Top 100 Music Videos United States'),
                two_row('VLPLsongs', 'Top 100 Songs United States')]}}]}}}}]}}}

        def playlist(vid):
            nav = {'watchEndpoint': {'videoId': vid}}
            return {'contents': {'singleColumnBrowseResultsRenderer': {'tabs': [{'tabRenderer': {'content': {
                'sectionListRenderer': {'contents': [{'musicPlaylistShelfRenderer': {'contents': [
                    {'musicResponsiveListItemRenderer': {
                        'flexColumns': [{'musicResponsiveListItemFlexColumnRenderer': {'text': {'runs': [
                            {'text': 'Hit', 'navigationEndpoint': nav}]}}}],
                        'playlistItemData': {'videoId': vid}}}]}}]}}}}]}}}

        replies = {'FEmusic_charts': charts_page, 'VLPLsongs': playlist('song0000001'), 'VLPLvideos': playlist('vide0000001')}

        def opener(url, data, headers, timeout):
            browse_id = json.loads(data.decode('utf-8')).get('browseId')
            browsed.append(browse_id)
            return json.dumps(replies[browse_id]).encode('utf-8')

        svc, *_rest = self._service(innertube.YTMClient(opener=opener), signed_in=False)
        data = svc.ctrl.get_charts()
        self.assertEqual([t['video_id'] for t in data['songs']], ['song0000001'])
        self.assertEqual(browsed, ['FEmusic_charts', 'VLPLsongs'])
        # Quick Picks and Home read the cached songs chart: no further requests.
        svc.ctrl.get_home()
        self.assertEqual(browsed, ['FEmusic_charts', 'VLPLsongs'])

        # Without a song chart the video chart still fills the Charts folder.
        del replies['VLPLsongs']
        charts_page['contents']['singleColumnBrowseResultsRenderer']['tabs'][0]['tabRenderer']['content'][
            'sectionListRenderer']['contents'][0]['musicCarouselShelfRenderer']['contents'].pop()
        browsed.clear()
        data = innertube.YTMClient(opener=opener).get_charts(country='US', videos=False)
        self.assertEqual([t['video_id'] for t in data['videos']], ['vide0000001'])


# --- M5: library chains in parallel ---


class ParallelLibrarySyncTests(_ServiceHarness):
    def test_library_chains_run_in_parallel(self):
        barrier = threading.Barrier(4, timeout=3.0)

        class _Client(_FakeClient):
            def get_liked_songs(self, limit=100, stop_ids=None):
                barrier.wait()
                return [_track('lik00000001')]

            def get_library_playlists(self, limit=50):
                barrier.wait()
                return [{'id': 'PL1', 'title': 'P'}]

            def get_library_albums(self, limit=50):
                barrier.wait()
                return [{'id': 'MPRE1', 'title': 'A'}]

            def get_library_artists(self, limit=50):
                barrier.wait()
                return [{'id': 'UC1', 'title': 'R'}]

        svc, st, *_rest = self._service(_Client())
        counts = svc.ctrl.sync_library(force=True)
        self.assertEqual(counts, {'liked': 1, 'lib:playlists': 1, 'lib:albums': 1, 'lib:artists': 1})
        self.assertEqual(st.cache_get('lib:albums'), [{'id': 'MPRE1', 'title': 'A'}])


# --- L2: schema setup once per database ---


class StoreSchemaOnceTests(unittest.TestCase):
    def test_schema_script_runs_once_per_database_and_again_after_deletion(self):
        scripts = []

        class _CountingConnection(sqlite3.Connection):
            def executescript(self, sql):
                scripts.append(sql)
                return super(_CountingConnection, self).executescript(sql)

        real_connect = sqlite3.connect

        def connect(*args, **kwargs):
            kwargs['factory'] = _CountingConnection
            return real_connect(*args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(store_mod.sqlite3, 'connect', side_effect=connect):
            for _ in range(3):
                st = store_mod.Store(tmp)
                st.set_kv('k', 1)
                st.close()
            self.assertEqual(len(scripts), 1)
            # The user deleted the add-on data: the next store creates the schema again.
            os.unlink(os.path.join(tmp, store_mod.DB_FILENAME))
            for suffix in ('-wal', '-shm'):
                path = os.path.join(tmp, store_mod.DB_FILENAME + suffix)
                if os.path.exists(path):
                    os.unlink(path)
            st = store_mod.Store(tmp)
            st.set_kv('k', 2)
            self.assertEqual(st.get_kv('k'), 2)
            st.close()
            self.assertEqual(len(scripts), 2)


if __name__ == '__main__':
    unittest.main()
