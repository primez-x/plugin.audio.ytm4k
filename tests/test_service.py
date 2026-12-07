# -*- coding: utf-8 -*-
import importlib
import json
import os
import sys
import tempfile
import unittest

from tests.test_plugin import _FakeClient, _FakeOAuth, _install_kodi_stubs


ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))


class _FakePlaybackPlayer(object):
    def __init__(self, stream_url, total=200.0):
        self.stream_url = stream_url
        self.time = 0.0
        self.total = total
        self.seeks = []
        self.stopped = False

    def isPlaying(self):
        return bool(self.stream_url) and not self.stopped

    def getPlayingFile(self):
        return self.stream_url

    def getTime(self):
        return self.time

    def getTotalTime(self):
        return self.total

    def seekTime(self, target):
        self.seeks.append(target)
        self.time = target

    def stop(self):
        self.stopped = True

    def playnext(self):
        self.seeks.append('PLAYNEXT')


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        if ROOT not in sys.path:
            sys.path.insert(0, ROOT)

    def tearDown(self):
        self._tmp.cleanup()

    def test_service_subsystems_notification_and_sponsorblock_tick(self):
        settings = {
            'webcast_enabled': True,
            'webcast_lan_access': False,
            'webcast_port': '0',
            'lan_discovery': False,
            'lounge_enabled': False,
            'dial_enabled': False,
            'sponsorblock': True,
            'sponsorblock_music_offtopic': True,
            'prebuffer_next': True,
            'autoplay_radio': False,
        }
        addon, xbmc, xbmcgui, _xp, xbmcvfs = _install_kodi_stubs(self._tmp.name, settings)
        xbmc.executeJSONRPC = lambda raw: json.dumps({'result': []})
        sys.modules.pop('service', None)
        service_mod = importlib.import_module('service')

        # Stub SponsorBlock network call offline
        orig_fetch = service_mod.sponsorblock.fetch_segments
        service_mod.sponsorblock.fetch_segments = lambda vid, categories=None: [
            {'category': 'music_offtopic', 'start': 10.0, 'end': 35.0, 'uuid': 'u1'}
        ]
        try:
            home = xbmcgui.Window(10000)
            svc = service_mod.YTMService(
                addon=addon,
                xbmc_mod=xbmc,
                xbmcgui_mod=xbmcgui,
                xbmcvfs_mod=xbmcvfs,
                oauth=_FakeOAuth(signed_in=False),
                client=_FakeClient(),
                home_win=home,
                sync_workers=True,
            )
            svc.start_subsystems()
            self.assertTrue(home.getProperty('YTM4K.HttpPort').isdigit())

            stream_url = 'http://127.0.0.1:%s/dash/dash-a5uQMwRMHcs.mpd' % home.getProperty('YTM4K.HttpPort')
            home.setProperty('YTM4K.StreamUrl', stream_url)
            home.setProperty('YTM4K.IsVideo', 'true')
            home.setProperty('YTM4K.VideoId', 'a5uQMwRMHcs')
            home.setProperty('YTM4K.CurrentTrackId', 'khnokW3Mw24')
            home.setProperty('YTM4K.CurrentTrackTitle', 'Instant Crush')
            home.setProperty('YTM4K.CurrentTrackArtist', 'Daft Punk')

            player = _FakePlaybackPlayer(stream_url, total=240.0)
            player.time = 10.0
            svc.tick(player, now=1000.0)
            self.assertEqual(player.seeks, [])  # First sample not steady yet
            player.time = 11.0
            svc.tick(player, now=1001.0)
            self.assertEqual(player.seeks, [35.0])  # Skipped music_offtopic segment cleanly

            # Skin OSD ToggleLike notification
            svc.handle_notification('plugin.audio.ytm4k', 'Other.ToggleLike', 'true')
            self.assertEqual(home.getProperty('YTM4K.CurrentTrackLiked'), 'true')
            self.assertTrue(svc.store.is_favorite('khnokW3Mw24'))

            svc.stop_subsystems()
            self.assertEqual(home.getProperty('YTM4K.HttpPort'), '')
        finally:
            service_mod.sponsorblock.fetch_segments = orig_fetch

    def test_volume_commands_and_kodi_volume_notifications(self):
        settings = {
            'webcast_enabled': False,
            'lan_discovery': False,
            'lounge_enabled': False,
            'dial_enabled': False,
        }
        addon, xbmc, xbmcgui, _xp, xbmcvfs = _install_kodi_stubs(self._tmp.name, settings)
        rpc_calls = []
        vol_state = {'volume': 80, 'muted': False}

        def fake_rpc(raw):
            req = json.loads(raw)
            method = req.get('method')
            params = req.get('params') or {}
            rpc_calls.append((method, params))
            if method == 'Application.SetVolume':
                vol_state['volume'] = int(params['volume'])
                return json.dumps({'result': vol_state['volume']})
            if method == 'Application.SetMute':
                vol_state['muted'] = bool(params['mute'])
                return json.dumps({'result': vol_state['muted']})
            if method == 'Application.GetProperties':
                return json.dumps({'result': dict(vol_state)})
            return json.dumps({'result': []})

        xbmc.executeJSONRPC = fake_rpc
        sys.modules.pop('service', None)
        service_mod = importlib.import_module('service')

        home = xbmcgui.Window(10000)
        svc = service_mod.YTMService(
            addon=addon,
            xbmc_mod=xbmc,
            xbmcgui_mod=xbmcgui,
            xbmcvfs_mod=xbmcvfs,
            oauth=_FakeOAuth(signed_in=False),
            client=_FakeClient(),
            home_win=home,
            sync_workers=True,
        )

        # Absolute setVolume calls Application.SetVolume directly without Player.GetActivePlayers.
        res = svc.ctrl.handle_lounge_command('setVolume', {'volume': '72'})
        self.assertEqual(res, {'volume': 72})
        self.assertEqual(rpc_calls, [('Application.SetVolume', {'volume': 72})])

        # Delta-only setVolume steps from current volume.
        rpc_calls.clear()
        res = svc.ctrl.handle_lounge_command('setVolume', {'delta': '-6'})
        self.assertEqual(res, {'volume': 66})
        self.assertEqual(vol_state['volume'], 66)

        # Mute flag in setVolume calls Application.SetMute.
        rpc_calls.clear()
        res = svc.ctrl.handle_lounge_command('setVolume', {'volume': '66', 'muted': 'true'})
        self.assertEqual(res, {'volume': 66, 'muted': True})
        self.assertTrue(vol_state['muted'])

        # Kodi Application.OnVolumeChanged forwards to connected Lounge receivers.
        local_events = []

        class _FakeRecv(object):
            has_senders = True

            def notify_local_volume(self, volume, muted):
                local_events.append((volume, muted))

        svc.lounge_receivers = {'m': _FakeRecv()}
        svc.handle_notification('xbmc', 'Application.OnVolumeChanged', json.dumps({'volume': 55, 'muted': False}))
        self.assertEqual(local_events, [(55, False)])

    def test_gapless_paplayer_transition_prequeue_and_non_ytm_isolation(self):
        settings = {
            'webcast_enabled': False,
            'lan_discovery': False,
            'lounge_enabled': False,
            'dial_enabled': False,
            'prebuffer_next': False,
            'autoplay_radio': False,
        }
        addon, xbmc, xbmcgui, xbmcplugin, xbmcvfs = _install_kodi_stubs(self._tmp.name, settings)

        vid1 = '90bn6IuaNdc'
        vid2 = 'qz0W4XPCiQs'
        vid3 = 'B7Z1dOCJA5Y'
        plugin_url_1 = (
            'plugin://plugin.audio.ytm4k/play?video_id=%s&title=Qui+Gon+Gin+And+Juice'
            '&artist=Ai+Ruins+Everything&duration=155&thumb=https%%3A%%2F%%2Fi.ytimg.com%%2Fvi%%2F%s%%2Fhq720.jpg'
            % (vid1, vid1)
        )
        plugin_url_2 = (
            'plugin://plugin.audio.ytm4k/play?video_id=%s&title=Morning+Can+Wait'
            '&artist=FiveStacks&duration=199&thumb=https%%3A%%2F%%2Fi.ytimg.com%%2Fvi%%2F%s%%2Fhq720.jpg'
            % (vid2, vid2)
        )
        plugin_url_3 = (
            'plugin://plugin.audio.ytm4k/play?video_id=%s&title=Ten+Toes+Down'
            '&artist=Ai+Ruins+Everything&duration=147' % vid3
        )
        queue_items = [
            {'title': 'Qui Gon Gin And Juice', 'artist': ['Ai Ruins Everything'], 'album': '', 'duration': 155, 'thumbnail': '', 'file': plugin_url_1},
            {'title': 'Morning Can Wait', 'artist': ['FiveStacks'], 'album': '', 'duration': 199, 'thumbnail': '', 'file': plugin_url_2},
            {'title': 'Ten Toes Down', 'artist': ['Ai Ruins Everything'], 'album': '', 'duration': 147, 'thumbnail': '', 'file': plugin_url_3},
        ]

        player_state = {
            'active': True,
            'type': 'audio',
            'position_idx': 0,
            'time': 10.0,
            'total': 155.0,
            'speed': 1,
            'item': queue_items[0],
            'playing_file': 'http://127.0.0.1:8765/audio/' + vid1,
        }

        class _LivePlayer(object):
            def isPlaying(self):
                return player_state['active']

            def getPlayingFile(self):
                if not player_state['active']:
                    raise RuntimeError('not playing')
                return player_state['playing_file']

            def getTime(self):
                return player_state['time']

            def getTotalTime(self):
                return player_state['total']

            def seekTime(self, target):
                player_state['time'] = target

            def stop(self):
                player_state['active'] = False

        xbmc.Player = _LivePlayer

        def fake_rpc(raw):
            req = json.loads(raw)
            method = req.get('method')
            params = req.get('params') or {}
            if method == 'Application.GetProperties':
                return json.dumps({'result': {'volume': 80, 'muted': False}})
            if method == 'Player.GetActivePlayers':
                if not player_state['active']:
                    return json.dumps({'result': []})
                pid = 1 if player_state['type'] == 'video' else 0
                return json.dumps({'result': [{'playerid': pid, 'type': player_state['type']}]})
            if method == 'Player.GetProperties':
                sec = int(player_state['time'])
                tot = int(player_state['total'])
                return json.dumps({'result': {
                    'speed': player_state['speed'],
                    'position': player_state['position_idx'],
                    'time': {'hours': 0, 'minutes': sec // 60, 'seconds': sec % 60, 'milliseconds': 0},
                    'totaltime': {'hours': 0, 'minutes': tot // 60, 'seconds': tot % 60, 'milliseconds': 0},
                }})
            if method == 'Player.GetItem':
                return json.dumps({'result': {'item': player_state['item']}})
            if method == 'Playlist.GetItems':
                limits = params.get('limits') or {}
                start = int(limits.get('start', 0))
                end = int(limits.get('end', len(queue_items)))
                return json.dumps({'result': {'items': queue_items[start:end]}})
            return json.dumps({'result': []})

        xbmc.executeJSONRPC = fake_rpc
        sys.modules.pop('service', None)
        sys.modules.pop('plugin', None)
        service_mod = importlib.import_module('service')
        plugin_mod = importlib.import_module('plugin')

        home = xbmcgui.Window(10000)
        home.setProperty('YTM4K.HttpPort', '8765')
        svc = service_mod.YTMService(
            addon=addon,
            xbmc_mod=xbmc,
            xbmcgui_mod=xbmcgui,
            xbmcvfs_mod=xbmcvfs,
            oauth=_FakeOAuth(signed_in=False),
            client=_FakeClient(),
            home_win=home,
            sync_workers=True,
        )
        plug = plugin_mod.YTMPlugin(
            addon=addon,
            xbmc_mod=xbmc,
            xbmcgui_mod=xbmcgui,
            xbmcplugin_mod=xbmcplugin,
            xbmcvfs_mod=xbmcvfs,
            store=svc.store,
            oauth=_FakeOAuth(signed_in=False),
            client=_FakeClient(),
            home_win=home,
        )

        reported = []

        class _CaptureRecv(object):
            has_senders = True

            def report_now_playing(self):
                reported.append(svc._lounge_state())

            def request_report(self):
                self.report_now_playing()

            def notify_local_volume(self, volume, muted):
                pass

        svc.lounge_receivers = {'m': _CaptureRecv()}
        player = _LivePlayer()

        # 1. Cold start of track 1 (direct play: getPlayingFile returns local proxy URL).
        player_state['active'] = False
        plug.dispatch('plugin://plugin.audio.ytm4k/play', 1, '?' + plugin_url_1.split('?', 1)[1])
        player_state['active'] = True
        svc.tick(player, now=1000.0)
        self.assertEqual(home.getProperty('YTM4K.CurrentTrackId'), vid1)
        self.assertEqual(home.getProperty('YTM4K.NextTrackTitle'), 'Morning Can Wait')
        self.assertTrue(reported[-1]['playing'])
        self.assertEqual(reported[-1]['video_id'], vid1)

        # 2. PAPlayer pre-resolves track 2 ~5 seconds before track 1 finishes.
        player_state['time'] = 150.0
        plug.dispatch('plugin://plugin.audio.ytm4k/play', 2, '?' + plugin_url_2.split('?', 1)[1])
        # Track 1 is still active: Home properties, status, Lounge, and history must not jump to track 2 early.
        self.assertEqual(home.getProperty('YTM4K.CurrentTrackId'), vid1)
        self.assertEqual(svc.ctrl.get_status()['video_id'], vid1)
        self.assertEqual(svc._lounge_state()['video_id'], vid1)
        self.assertEqual([h['video_id'] for h in svc.store.get_history()], [vid1])

        # 3. PAPlayer gaplessly starts track 2: Kodi sets CurrentFileItem to the unresolved playlist plugin:// URL!
        reported.clear()
        player_state['position_idx'] = 1
        player_state['time'] = 1.0
        player_state['total'] = 199.0
        player_state['item'] = queue_items[1]
        player_state['playing_file'] = plugin_url_2

        # Tick several times (> LOUNGE_IDLE_TICKS) and verify track 2 stays recognized as YTM4K.
        for offset in range(5):
            player_state['time'] = 1.0 + offset
            svc.tick(player, now=1005.0 + offset)
        self.assertTrue(reported, 'Lounge must receive nowPlaying on gapless track transition')
        self.assertTrue(reported[-1]['playing'])
        self.assertEqual(reported[-1]['video_id'], vid2)
        self.assertEqual(reported[-1]['queue_index'], 1)
        self.assertEqual(home.getProperty('YTM4K.CurrentTrackId'), vid2)
        self.assertEqual(home.getProperty('YTM4K.CurrentTrackTitle'), 'Morning Can Wait')
        self.assertEqual(home.getProperty('YTM4K.NextTrackTitle'), 'Ten Toes Down')
        self.assertIn(vid2, [h['video_id'] for h in svc.store.get_history()])

        # Same-bucket seek notification still triggers an immediate Lounge report.
        reported.clear()
        player_state['time'] = 2.5
        svc.handle_notification('xbmc', 'Player.OnSeek', '{}')
        self.assertEqual(len(reported), 1)
        self.assertEqual(reported[0]['video_id'], vid2)

        # 4. Kodi switches to non-YTM4K playback (Plex movie): Lounge reports not playing and status does not leak YTM4K ID.
        reported.clear()
        player_state['type'] = 'video'
        player_state['item'] = {'title': 'Silo S01E01', 'artist': [], 'album': '', 'duration': 3000, 'thumbnail': '', 'file': 'smb://192.168.0.10/Media/TV/Silo.mkv'}
        player_state['playing_file'] = 'smb://192.168.0.10/Media/TV/Silo.mkv'
        self.assertFalse(svc._lounge_state()['playing'])
        non_ytm_status = svc.ctrl.get_status()
        self.assertEqual(non_ytm_status['video_id'], '')
        self.assertEqual(non_ytm_status['title'], 'Silo S01E01')
        for offset in range(service_mod.LOUNGE_IDLE_TICKS):
            svc.tick(player, now=1050.0 + offset)
        self.assertEqual(len(reported), 1)
        self.assertFalse(reported[0]['playing'])

    def test_settings_change_only_invalidates_proxy_when_audio_settings_change(self):
        settings = {
            'webcast_enabled': False,
            'lan_discovery': False,
            'lounge_enabled': False,
            'dial_enabled': False,
            'audio_codec': 'opus',
            'language': 'en',
            'region': 'US',
        }
        addon, xbmc, xbmcgui, _xp, xbmcvfs = _install_kodi_stubs(self._tmp.name, settings)
        sys.modules.pop('service', None)
        service_mod = importlib.import_module('service')

        home = xbmcgui.Window(10000)
        svc = service_mod.YTMService(
            addon=addon,
            xbmc_mod=xbmc,
            xbmcgui_mod=xbmcgui,
            xbmcvfs_mod=xbmcvfs,
            oauth=_FakeOAuth(signed_in=False),
            client=_FakeClient(),
            home_win=home,
            sync_workers=True,
        )
        svc.start_subsystems()
        invalidations = []
        orig_inv = svc.proxy.invalidate
        svc.proxy.invalidate = lambda video_id=None: (invalidations.append(video_id), orig_inv(video_id))
        try:
            # Updating a display-only status row must NOT wipe proxy cache.
            addon.setSetting('auth_quality', 'Premium: Opus 256 kbps (itag 774)')
            svc.handle_settings_changed()
            self.assertEqual(invalidations, [])

            # Changing audio_codec MUST invalidate proxy cache.
            addon.setSetting('audio_codec', 'aac')
            svc.handle_settings_changed()
            self.assertEqual(len(invalidations), 1)
        finally:
            svc.stop_subsystems()

    def test_service_syncs_full_library_on_boot_and_notification_and_clears_on_signout(self):
        settings = {
            'webcast_enabled': False,
            'lan_discovery': False,
            'lounge_enabled': False,
            'dial_enabled': False,
        }
        addon, xbmc, xbmcgui, _xp, xbmcvfs = _install_kodi_stubs(self._tmp.name, settings)
        sys.modules.pop('service', None)
        service_mod = importlib.import_module('service')

        seen_limits = []
        all_liked = [
            {'video_id': 'lib%08d' % i, 'title': 'Liked %d' % i, 'artist': 'Artist', 'duration': 180}
            for i in range(350)
        ]

        class _LibraryClient(_FakeClient):
            def get_liked_songs(self, limit=100):
                seen_limits.append(limit)
                return all_liked[:limit]

            def get_library_playlists(self, limit=50):
                return [{'id': 'PL1', 'title': 'Cloud Mix'}]

            def get_library_albums(self, limit=50):
                return [{'id': 'MPRE1', 'title': 'Cloud Album'}]

            def get_library_artists(self, limit=50):
                return [{'id': 'UC1', 'title': 'Cloud Artist'}]

        home = xbmcgui.Window(10000)
        svc = service_mod.YTMService(
            addon=addon,
            xbmc_mod=xbmc,
            xbmcgui_mod=xbmcgui,
            xbmcvfs_mod=xbmcvfs,
            oauth=_FakeOAuth(signed_in=True),
            client=_LibraryClient(),
            home_win=home,
            sync_workers=True,
        )
        # The open SABR gate warms the QuickJS solver, which needs youtube.com: keep the test offline.
        svc.js_solver.warm_async = lambda: None
        svc.start_subsystems()
        try:
            self.assertTrue(seen_limits and seen_limits[0] >= 5000)
            cached, is_fresh = svc.store.cache_get_stale('lib:liked')
            self.assertTrue(is_fresh)
            self.assertTrue(cached.get('complete'))
            self.assertEqual(len(cached.get('tracks') or []), 350)

            # SyncLibrary notification forces a fresh full sync.
            before_count = len(seen_limits)
            svc.handle_notification('plugin.audio.ytm4k', 'Other.SyncLibrary', '{}')
            self.assertGreater(len(seen_limits), before_count)

            # Sign-out wipes cached library entries.
            svc.ctrl.sign_out_oauth()
            cleared, _ = svc.store.cache_get_stale('lib:liked')
            self.assertIsNone(cleared)
        finally:
            svc.stop_subsystems()


if __name__ == '__main__':
    unittest.main()
